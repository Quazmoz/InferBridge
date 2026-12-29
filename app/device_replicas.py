"""Serve one chat model from several devices at once (CPU, GPU and NPU replicas).

By default a pipeline serves one request at a time; batched CPU/GPU engines have
several slots. A replica is the same model compiled on another device. Each request
leases the engine (primary or replica) expected to finish it first, from free slots
and speeds learned on real generations.

Invariants:

* Replicas are derived from the primary engine. Each one records the primary it was
  built beside; when the primary is replaced (device switch, context change, NPU
  recovery) the stale replicas stop receiving work and a background reconcile
  rebuilds them for the new primary.
* Replica builds hold the manager's load lock, so they never overlap another native
  compile, conversion or context change.
* Only one engine may use the NPU (same conservative policy as resident slots).
* A replica never duplicates a device already used by its primary.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from app import device_modes
from app.engine_capacity import EngineGate, acquire_slot, engine_lock, release_slot
from app.errors import format_model_load_error
from app.model_roles import ROLE_CHAT, role_for_backend
from runtime import device_check

MAX_REPLICAS = 4
_SINGLE_DEVICE_BASES = ("CPU", "GPU", "NPU")
_ALPHA = 0.3  # moving-average weight of the newest generation
_DEFAULT_TOKENS = 64.0


class ReplicaConfigError(ValueError):
    """Invalid replica request (HTTP 400)."""


@dataclass(eq=False)
class Replica:
    device: str
    engine: Any
    base: Any  # the primary engine this replica was built beside
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    retiring: bool = False


def _base(device: object) -> str:
    return str(device or "").split(".", 1)[0].split(":", 1)[0].upper()


def _targets(manager: Any) -> dict[str, list[str]]:
    return manager.__dict__.setdefault("_replica_targets", {})


def _pools(manager: Any) -> dict[str, list[Replica]]:
    return manager.__dict__.setdefault("_replica_pools", {})


def _tasks(manager: Any) -> dict[str, asyncio.Task]:
    return manager.__dict__.setdefault("_replica_tasks", {})


def _errors(manager: Any) -> dict[str, dict[str, str]]:
    return manager.__dict__.setdefault("_replica_errors", {})


def _speeds(manager: Any) -> dict[str, dict[str, float]]:
    """Per model: device -> tokens/s (seeded from benchmarks, then learned)."""

    return manager.__dict__.setdefault("_replica_speeds", {})


def _tokens(manager: Any) -> dict[str, float]:
    """Per model: moving average of completion tokens per generation."""

    return manager.__dict__.setdefault("_replica_tokens", {})


@dataclass
class _Load:
    queued: int = 0
    started: float | None = None
    served: int = 0
    active: int = 0
    overlap: int = 0
    batch_rate: float | None = None
    solo_rate: float | None = None


def _load(manager: Any, model_id: str, device: str) -> _Load:
    loads = manager.__dict__.setdefault("_replica_loads", {}).setdefault(model_id, {})
    return loads.setdefault(device, _Load())


def _service_s(manager: Any, model_id: str, device: str, *, batched: bool = False) -> float:
    """Expected seconds per generation on ``device``; unmeasured devices look fastest."""

    speeds = _speeds(manager).get(model_id, {})
    known = [value for value in speeds.values() if value > 0]
    load = _load(manager, model_id, device)
    measured = load.batch_rate if batched else load.solo_rate
    rate = measured or speeds.get(device) or (max(known) if known else 1.0)
    return _tokens(manager).get(model_id, _DEFAULT_TOKENS) / rate


def _expected_finish(
    manager: Any,
    model_id: str,
    candidate: tuple[asyncio.Lock, Replica | None, str],
    service: dict[str, float],
    now: float,
) -> float:
    lock, _, device = candidate
    load = _load(manager, model_id, device)
    capacity = lock.capacity if isinstance(lock, EngineGate) else 1
    full = lock.full() if isinstance(lock, EngineGate) else lock.locked()
    free = 0 if full else capacity - lock.active if isinstance(lock, EngineGate) else 1
    backlog = max(0, load.queued - free + int(not full)) / capacity * service[device]
    if full:
        elapsed = now - (load.started if load.started is not None else now)
        backlog += max(service[device] - elapsed, 0.1 * service[device])
    return backlog + service[device]


def expected_finish_seconds(manager: Any, model_id: str) -> float | None:
    """Return the primary/replica expected finish time without acquiring a slot."""

    engine = manager.engines.get(model_id)
    primary_lock = manager.locks.get(model_id)
    if engine is None or primary_lock is None:
        return None
    candidates: list[tuple[asyncio.Lock, Replica | None, str]] = [
        (primary_lock, None, str(getattr(engine, "device", "")))
    ]
    candidates.extend(
        (replica.lock, replica, replica.device)
        for replica in dispatchable(manager, model_id, engine)
    )
    now = time.monotonic()
    service = {
        device: _service_s(
            manager, model_id, device, batched=isinstance(lock, EngineGate) and lock.active > 0
        )
        for lock, _, device in candidates
    }
    return min(_expected_finish(manager, model_id, item, service, now) for item in candidates)


def replicas(manager: Any, model_id: str) -> list[Replica]:
    return list(_pools(manager).get(model_id, ()))


def all_replicas(manager: Any) -> list[tuple[str, Replica]]:
    return [(model_id, r) for model_id, pool in _pools(manager).items() for r in pool]


def any_replica_busy(manager: Any, model_id: str | None = None) -> bool:
    return any(r.lock.locked() for mid, r in all_replicas(manager) if model_id in (None, mid))


def npu_replica_owner(manager: Any) -> str | None:
    """Model id whose replica occupies the NPU, if any."""

    return next((mid for mid, r in all_replicas(manager) if _base(r.device) == "NPU"), None)


def find(manager: Any, engine: Any) -> tuple[str, Replica] | None:
    return next(((mid, r) for mid, r in all_replicas(manager) if r.engine is engine), None)


def _primary_bases(engine: Any) -> set[str]:
    executed = getattr(engine, "execution_devices", None)
    if executed and getattr(engine, "execution_devices_source", None) == "openvino":
        return {_base(item) for item in executed}
    try:
        parsed = device_check.parse_device_expression(str(engine.device))
        members = device_modes._members(parsed.kind, parsed.devices, None, parsed.excluded)
    except Exception:  # noqa: BLE001 - fall back to the literal device string
        members = [str(engine.device)]
    return {_base(item) for item in members}


def normalize_targets(manager: Any, model_id: str, devices: list[str]) -> list[str]:
    """Validate requested replica devices (single CPU/GPU[.n]/NPU devices)."""

    cfg = manager.catalog.get(model_id)
    if cfg is None:
        raise ReplicaConfigError(f"Unknown model '{model_id}'")
    if role_for_backend(cfg.backend) != ROLE_CHAT:
        raise ReplicaConfigError("Device replicas are available for chat models only.")
    if len(devices) > MAX_REPLICAS:
        raise ReplicaConfigError(f"Choose at most {MAX_REPLICAS} replica devices.")
    available = None if manager.force_mock else device_check.available_devices()
    normalized: list[str] = []
    for raw in devices:
        try:
            device = device_check.normalize_device(str(raw))
        except Exception as exc:  # noqa: BLE001 - invalid user input
            raise ReplicaConfigError(f"Invalid device '{raw}'.") from exc
        if _base(device) not in _SINGLE_DEVICE_BASES or ":" in device or "," in device:
            raise ReplicaConfigError(
                f"'{device}' is not a single device. Replicas use CPU, GPU or NPU directly."
            )
        if available is not None and not device_check.is_device_available(device, available):
            raise ReplicaConfigError(f"{device} is not available on this PC.")
        if device not in normalized:
            normalized.append(device)
    return normalized


def set_targets(manager: Any, model_id: str, targets: list[str]) -> list[str]:
    """Apply targets already validated by :func:`normalize_targets`."""

    if targets:
        _targets(manager)[model_id] = list(targets)
    else:
        _targets(manager).pop(model_id, None)
    _errors(manager).pop(model_id, None)
    schedule_reconcile(manager, model_id)
    return targets


# --- dispatch ----------------------------------------------------------------------


def dispatchable(manager: Any, model_id: str, primary: Any) -> list[Replica]:
    """Replicas that may serve a request leased against ``primary``."""

    pool = _pools(manager).get(model_id)
    if not pool:
        return []
    ready = [r for r in pool if r.base is primary and not r.retiring]
    if any(r.base is not primary for r in pool):
        schedule_reconcile(manager, model_id)  # the primary changed; rebuild for it
    return ready


def is_current(manager: Any, model_id: str, replica: Replica) -> bool:
    return (
        not replica.retiring
        and replica in _pools(manager).get(model_id, ())
        and replica.base is manager.engines.get(model_id)
    )


async def acquire_fastest_free(
    manager: Any, model_id: str, primary_lock: asyncio.Lock, pool: list[Replica]
) -> Replica | None:
    """Acquire the engine expected to finish this request first; ``None`` = primary.

    Each engine's expected finish is its in-flight remainder plus queued work plus one
    service time, from measured speeds. The request waits on every engine whose service
    time alone beats the best expected finish and takes the first one to free, so it
    never finishes later than estimated, and a much slower device is only used once
    the faster queue is long enough to make it worthwhile.
    """

    primary_engine = manager.engines.get(model_id)
    candidates: list[tuple[asyncio.Lock, Replica | None, str]] = [
        (primary_lock, None, str(getattr(primary_engine, "device", "")))
    ]
    candidates += [(r.lock, r, r.device) for r in pool]
    now = time.monotonic()
    service = {
        device: _service_s(
            manager, model_id, device, batched=isinstance(lock, EngineGate) and lock.active > 0
        )
        for lock, _, device in candidates
    }

    target = min(
        candidates, key=lambda item: _expected_finish(manager, model_id, item, service, now)
    )
    best = _expected_finish(manager, model_id, target, service, now)
    candidates = sorted(
        (c for c in candidates if service[c[2]] <= best), key=lambda c: service[c[2]]
    )
    target_load = _load(manager, model_id, target[2])
    target_load.queued += 1
    try:
        index = await _acquire_first([lock for lock, _, _ in candidates])
    finally:
        target_load.queued -= 1
    _, replica, device = candidates[index]
    _load(manager, model_id, device).started = time.monotonic()
    return replica


async def _acquire_first(locks: list[asyncio.Lock]) -> int:
    """Acquire whichever lock frees first (earlier wins ties); cancellation leaks none."""

    while True:
        tasks = [asyncio.ensure_future(acquire_slot(lock)) for lock in locks]
        cancelled: asyncio.CancelledError | None = None
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError as exc:
            cancelled = exc
        for task in tasks:
            task.cancel()
        # Settle every acquire so exactly the locks we own are known.
        while not all(task.done() for task in tasks):
            try:
                await asyncio.wait(tasks)
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
        owned = [i for i, t in enumerate(tasks) if not t.cancelled() and t.exception() is None]
        keep = None if cancelled is not None or not owned else owned[0]
        for i in owned:
            if i != keep:
                release_slot(locks[i])
        if cancelled is not None:
            raise cancelled
        if keep is not None:
            return keep


@contextlib.asynccontextmanager
async def observe_generation(manager: Any, engine: Any) -> AsyncIterator[Callable[[], bool]]:
    """Track overlap even when the first request in a batch finishes last."""
    load = _load(manager, str(engine.model_id), str(engine.device))
    load.active += 1
    if load.active > 1:
        load.overlap += 1
    overlap_at_start = load.overlap
    shared_at_start = load.active > 1
    try:
        yield lambda: shared_at_start or load.overlap != overlap_at_start
    finally:
        load.active -= 1


def record_generation(
    manager: Any, model_id: str, engine: Any, tokens: int, seconds: float, *, batched: bool = False
) -> None:
    """Learn an engine's real speed (incl. prefill and contention) from one generation."""

    if model_id not in getattr(manager, "catalog", {}) or tokens <= 0 or seconds <= 0:
        return
    device = str(getattr(engine, "device", ""))
    load = _load(manager, model_id, device)
    load.served += 1
    speeds = _speeds(manager).setdefault(model_id, {})
    rate = tokens / seconds
    if getattr(engine, "generation_capacity", 1) > 1:
        bucket = "batch_rate" if batched else "solo_rate"
        last = getattr(load, bucket)
        setattr(load, bucket, rate if last is None else last + _ALPHA * (rate - last))
    # The first real measurement replaces any benchmark seed.
    previous = speeds.get(device) if load.served > 1 else None
    speeds[device] = rate if previous is None else previous + _ALPHA * (rate - previous)
    learned = _tokens(manager)
    mean = learned.get(model_id)
    learned[model_id] = tokens if mean is None else mean + _ALPHA * (tokens - mean)


# --- lifecycle ---------------------------------------------------------------------


def _refusal(manager: Any, model_id: str, device: str, primary: Any) -> str | None:
    if _base(device) in _primary_bases(primary):
        return f"{device} already serves the primary engine."
    simulated = bool(getattr(manager, "force_mock", False))
    if _base(device) == "NPU" and not simulated:
        for other_id, engine in list(manager.engines.items()):
            if device_modes.may_use_npu(getattr(engine, "device", "")) or "NPU" in {
                _base(x) for x in (getattr(engine, "execution_devices", None) or [])
            }:
                return f"The NPU is already used by {other_id}; only one NPU engine is allowed."
        owner = npu_replica_owner(manager)
        if owner is not None:
            return f"The NPU is already used by a replica of {owner}."
    if not simulated:
        from app import model_slots

        estimate = model_slots._estimate_gib(manager, model_id, device)
        memory = model_slots._snapshot(manager).get("memory") or {}
        available = model_slots._positive(memory.get("available_gb"))
        if estimate is not None and available is not None and estimate > available:
            return (
                f"Not enough free memory for another copy on {device}: about {estimate:.1f} GB "
                f"needed, {available:.1f} GB free."
            )
    return None


def _record_speeds(manager: Any, model_id: str) -> None:
    """Seed unmeasured devices from local Benchmark Lab speed (best effort)."""

    advisor = getattr(manager, "advisor", None)
    primary = manager.engines.get(model_id)
    devices = [getattr(primary, "device", None)] + [r.device for r in replicas(manager, model_id)]
    speeds = _speeds(manager).setdefault(model_id, {})
    for device in devices:
        if not device or advisor is None or device in speeds:
            continue
        try:
            row = advisor._latest_benchmark(model_id, device)
            value = advisor._benchmark_tokens_sec(row)
        except Exception:  # noqa: BLE001 - ranking is advisory
            value = None
        if value is not None and value > 0:
            speeds[device] = float(value)


def _close(engine: Any) -> None:
    try:
        engine.close()
    except Exception:  # noqa: BLE001 - native close failures must not escape cleanup
        pass
    gc.collect()


async def _retire(manager: Any, model_id: str, replica: Replica) -> None:
    replica.retiring = True
    async with replica.lock:
        pool = _pools(manager).get(model_id, [])
        if replica not in pool:
            return
        close = asyncio.get_running_loop().run_in_executor(None, _close, replica.engine)
        _, cancelled = await manager._await_resilient_future(close)
        pool.remove(replica)
        if not pool:
            _pools(manager).pop(model_id, None)
        if cancelled is not None:
            raise cancelled


def discard_all(manager: Any, model_id: str) -> None:
    """Close every replica synchronously (unload/shutdown; callers checked busy)."""

    task = _tasks(manager).pop(model_id, None)
    if task is not None and not task.done():
        task.cancel()
    for replica in _pools(manager).pop(model_id, []):
        _close(replica.engine)
    for learned in ("_replica_speeds", "_replica_tokens", "_replica_loads"):
        manager.__dict__.get(learned, {}).pop(model_id, None)


async def _build(manager: Any, model_id: str, device: str, primary: Any) -> None:
    errors = _errors(manager).setdefault(model_id, {})
    name = getattr(manager.catalog.get(model_id), "name", model_id)
    async with manager._load_lock:
        if manager.engines.get(model_id) is not primary or device not in _targets(manager).get(
            model_id, []
        ):
            return
        reason = _refusal(manager, model_id, device, primary)
        if reason is not None:
            errors[device] = reason
            return
        draft = getattr(primary, "_ovllm_draft_model_path", None)
        worker = asyncio.get_running_loop().run_in_executor(
            None, manager._build_engine, model_id, device, draft
        )
        try:
            engine, cancelled = await manager._await_resilient_future(worker)
        except Exception as exc:  # noqa: BLE001 - a replica failure must not affect serving
            errors[device] = format_model_load_error(exc, device=device)
            manager.emit_event("warning", f"Replica of {name} on {device} failed to load")
            return
        if cancelled is not None:
            _close(engine)
            raise cancelled
        actual = device_check.normalize_device(engine.device)
        if actual != device or manager.engines.get(model_id) is not primary:
            _close(engine)
            if actual != device:
                errors[device] = f"{device} is not eligible for this model (would use {actual})."
            return
        _pools(manager).setdefault(model_id, []).append(
            Replica(device, engine, primary, engine_lock(engine))
        )
        errors.pop(device, None)
        manager.emit_event("info", f"{name} replica ready on {device}")


async def _reconcile(manager: Any, model_id: str) -> None:
    while True:
        primary = manager.engines.get(model_id)
        wanted = [] if primary is None else list(_targets(manager).get(model_id, []))
        signature = (id(primary), tuple(wanted))
        for replica in replicas(manager, model_id):
            if replica.base is not primary or replica.device not in wanted:
                await _retire(manager, model_id, replica)
        present = {r.device for r in replicas(manager, model_id)}
        primary_bases = _primary_bases(primary) if primary is not None else set()
        errors = _errors(manager).setdefault(model_id, {})
        seen = manager.__dict__.setdefault("_replica_primary_ids", {})
        if seen.get(model_id) != id(primary):
            errors.clear()  # a new primary (switch/reload) retries refused devices
            seen[model_id] = id(primary)
        for device in list(errors):
            if device not in wanted:
                errors.pop(device)
        for device in wanted:
            if _base(device) in primary_bases:
                errors[device] = f"{device} already serves the primary engine."
            elif device not in present and device not in errors:
                await _build(manager, model_id, device, primary)
        await asyncio.to_thread(_record_speeds, manager, model_id)
        latest = manager.engines.get(model_id)
        if signature == (id(latest), tuple(_targets(manager).get(model_id, []) if latest else [])):
            return


def schedule_reconcile(manager: Any, model_id: str) -> None:
    tasks = _tasks(manager)
    running = tasks.get(model_id)
    if running is not None and not running.done():
        manager.__dict__.setdefault("_replica_rerun", set()).add(model_id)
        return
    if getattr(manager, "_model_manager_shutting_down", False):
        return
    if model_id not in _targets(manager) and not _pools(manager).get(model_id):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def run() -> None:
        try:
            await _reconcile(manager, model_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - background work reports via events
            manager.emit_event("warning", f"Replica update for {model_id} failed: {exc}")
        finally:
            if tasks.get(model_id) is asyncio.current_task():
                tasks.pop(model_id, None)
            if model_id in manager.__dict__.get("_replica_rerun", set()):
                manager._replica_rerun.discard(model_id)
                schedule_reconcile(manager, model_id)

    tasks[model_id] = loop.create_task(run())


async def wait_idle(manager: Any, model_id: str) -> None:
    """Await the background reconcile (tests and API callers that want readiness)."""

    while (task := _tasks(manager).get(model_id)) is not None and not task.done():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.shield(task)


async def shutdown(manager: Any) -> None:
    for task in list(_tasks(manager).values()):
        task.cancel()
    for task in list(_tasks(manager).values()):
        with contextlib.suppress(BaseException):
            await task
    _tasks(manager).clear()


async def retire_engine(manager: Any, engine: Any, reason: str) -> None:
    """Drop a damaged replica while its lock is held by the caller; reconcile rebuilds."""

    found = find(manager, engine)
    if found is None:
        return
    model_id, replica = found
    pool = _pools(manager).get(model_id, [])
    if replica in pool:
        pool.remove(replica)
    await asyncio.get_running_loop().run_in_executor(None, _close, engine)
    manager.emit_event("warning", f"Rebuilding {replica.device} replica of {model_id}: {reason}")
    schedule_reconcile(manager, model_id)


def abandon_engine(manager: Any, engine: Any, reason: str) -> None:
    """Drop a replica whose native request would not stop; never reuse or rebuild it."""

    found = find(manager, engine)
    if found is None:
        return
    model_id, replica = found
    pool = _pools(manager).get(model_id, [])
    if replica in pool:
        pool.remove(replica)
    _errors(manager).setdefault(model_id, {})[replica.device] = reason
    manager.emit_event("error", f"Stopped using {replica.device} replica of {model_id}: {reason}")


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


def status(manager: Any, model_id: str, *, estimates: bool = False) -> dict[str, Any]:
    """Replica rows; ``estimates`` adds per-copy memory estimates (UI planning)."""

    from app import model_slots

    primary = manager.engines.get(model_id)
    task = _tasks(manager).get(model_id)
    building = task is not None and not task.done()
    errors = _errors(manager).get(model_id, {})
    present = {r.device: r for r in replicas(manager, model_id)}
    speeds = _speeds(manager).get(model_id, {})
    rows = []
    for device in _targets(manager).get(model_id, []):
        replica = present.get(device)
        if replica is not None and replica.base is primary:
            state = "busy" if replica.lock.locked() else "ready"
        elif device in errors:
            state = "error"
        elif primary is None:
            state = "waiting"
        else:
            state = "building" if building else "pending"
        rows.append(
            {
                "device": device,
                "state": state,
                "served": _load(manager, model_id, device).served,
                "generation_capacity": getattr(replica.engine, "generation_capacity", 1)
                if replica is not None
                else 1,
                "tokens_per_sec": _rounded(speeds.get(device)),
                "message": errors.get(device),
            }
        )
    body = {
        "model": model_id,
        "primary_device": getattr(primary, "device", None),
        "primary_generation_capacity": getattr(primary, "generation_capacity", 1),
        "primary_served": _load(manager, model_id, str(getattr(primary, "device", ""))).served,
        "primary_tokens_per_sec": _rounded(speeds.get(getattr(primary, "device", None))),
        "targets": list(_targets(manager).get(model_id, [])),
        "building": building,
        "replicas": rows,
    }
    if estimates:
        # Devices a copy may be placed on (detected ones), each with its memory cost.
        available = None if manager.force_mock else device_check.available_devices()
        body["devices"] = [
            {
                "device": device,
                "memory_estimate_gib": model_slots._estimate_gib(manager, model_id, device),
            }
            for device in _SINGLE_DEVICE_BASES
            if available is None or device_check.is_device_available(device, available)
        ]
    return body
