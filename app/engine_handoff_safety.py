"""Keep generation requests bound to the current managed engine.

A device switch compiles a replacement while the previous engine remains available.
Requests can already be queued on the previous engine's lock when that replacement is
installed. Revalidate the engine/lock pair after acquiring the lock so queued work can
never resume against an engine that has just been closed.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from app import device_replicas
from app.engine_capacity import acquire_slot, release_slot

_INSTALL_FLAG = "_ENGINE_HANDOFF_SAFETY_INSTALLED"
_CURRENT_MODEL_AVAILABLE_COPY = "The currently loaded model remains available…"
_FIRST_LOAD_COPY = "First load can take several minutes…"


class ModelBusyError(ValueError):
    """Raised when an unload would close an engine with queued or active work."""


def _retained_task_cancellation() -> asyncio.CancelledError | None:
    """Recover a cancellation request swallowed by best-effort cleanup code."""

    task = asyncio.current_task()
    if task is None or task.cancelling() <= 0:
        return None
    return asyncio.CancelledError()


def _active(task: asyncio.Task[Any] | None) -> bool:
    return bool(task is not None and not task.done())


def _accurate_load_message(message: str, *, has_loaded_engine: bool) -> str:
    """Avoid claiming continuity when the model is being loaded for the first time."""

    if has_loaded_engine:
        return message
    return message.replace(_CURRENT_MODEL_AVAILABLE_COPY, _FIRST_LOAD_COPY)


def _apply_switching_capabilities(entry: dict[str, Any], *, switching: bool) -> dict[str, Any]:
    """Expose a loaded-but-switching model without pretending it can be unloaded."""

    if not switching or not entry.get("is_loaded"):
        return entry
    entry["is_loading"] = True
    entry["can_unload"] = False
    progress = entry.get("progress")
    if isinstance(progress, dict):
        message = progress.get("message")
        if isinstance(message, str) and message.strip():
            entry["status_label"] = message.strip()
    return entry


@asynccontextmanager
async def current_engine_lease(manager: Any, requested_engine: Any) -> AsyncIterator[Any]:
    """Yield a stable current engine while holding its matching model lock.

    The engine and lock are read twice: once before waiting and once after acquiring the
    lock. If a device switch replaced either object while this request was queued, release
    the stale lock and retry against the replacement.
    """

    model_id = str(requested_engine.model_id)
    while True:
        current_engine = manager.engines.get(model_id)
        if current_engine is None:
            if model_id not in manager.catalog:
                # Preserve support for short-lived engines that are intentionally not
                # registered in the manager, such as isolated benchmark helpers.
                current_engine = requested_engine
            else:
                from app.model_manager_core import ModelNotLoaded

                raise ModelNotLoaded(f"Model '{model_id}' is no longer loaded")

        current_lock = manager.get_lock(model_id)
        pool = (
            device_replicas.dispatchable(manager, model_id, current_engine)
            if model_id in manager.catalog
            else []
        )
        if pool:
            replica = await device_replicas.acquire_fastest_free(
                manager, model_id, current_lock, pool
            )
            if replica is not None:
                if not device_replicas.is_current(manager, model_id, replica):
                    release_slot(replica.lock)
                    continue
                try:
                    yield replica.engine
                finally:
                    release_slot(replica.lock)
                return
        else:
            await acquire_slot(current_lock)

        latest_engine = manager.engines.get(model_id)
        latest_lock = manager.get_lock(model_id)
        unmanaged = model_id not in manager.catalog and latest_engine is None
        stable = (
            unmanaged and current_engine is requested_engine and latest_lock is current_lock
        ) or (latest_engine is current_engine and latest_lock is current_lock)
        if not stable:
            release_slot(current_lock)
            continue

        try:
            yield current_engine
        finally:
            release_slot(current_lock)
        return


async def count_tokens_with_current_engine(manager: Any, engine: Any, text: str) -> int:
    """Keep post-generation token accounting off engines closed by recovery."""
    async with current_engine_lease(manager, engine) as active_engine:
        worker = asyncio.create_task(asyncio.to_thread(active_engine.count_tokens, text))
        result, cancellation = await manager._await_resilient_future(worker)
        if cancellation is not None:
            raise cancellation
        return result


def install_engine_handoff_safety() -> None:
    """Install stale-engine prevention and busy-unload protection."""

    from app import model_manager as manager_module

    manager_class = manager_module.ModelManager
    if getattr(manager_class, _INSTALL_FLAG, False):
        return

    original_unload = manager_class.unload
    original_catalog_entry = manager_class.catalog_entry
    original_set_progress = manager_class._set_progress

    async def generate_with_current_engine(self, engine, prompt, params):
        async with self._track_generation():
            loop = asyncio.get_running_loop()
            async with (
                current_engine_lease(self, engine) as active_engine,
                device_replicas.observe_generation(self, active_engine) as batched,
            ):
                started = time.monotonic()
                worker = loop.run_in_executor(
                    None,
                    active_engine.generate,
                    prompt,
                    params,
                )
                result, cancellation = await self._await_resilient_future(worker)
                if cancellation is not None:
                    raise cancellation
                device_replicas.record_generation(
                    self,
                    str(engine.model_id),
                    active_engine,
                    getattr(result, "completion_tokens", 0),
                    time.monotonic() - started,
                    batched=batched(),
                )
                return result

    async def stream_with_current_engine(self, engine, prompt, params):
        async with self._track_generation():
            loop = asyncio.get_running_loop()
            async with (
                current_engine_lease(self, engine) as active_engine,
                device_replicas.observe_generation(self, active_engine) as batched,
            ):
                started = time.monotonic()
                worker = loop.run_in_executor(
                    None,
                    active_engine.stream,
                    prompt,
                    params,
                )
                handle, pending_cancellation = await self._await_resilient_future(worker)
                completed = False
                generation_failed = False
                chunks = 0
                try:
                    if pending_cancellation is not None:
                        raise pending_cancellation
                    while True:
                        chunk = await loop.run_in_executor(None, handle.next_chunk)
                        if chunk is None:
                            completed = True
                            break
                        chunks += 1
                        yield chunk
                    if handle.error is not None:
                        generation_failed = True
                        raise handle.error
                    # Stream chunks approximate tokens; good enough to rank devices.
                    device_replicas.record_generation(
                        self,
                        str(engine.model_id),
                        active_engine,
                        chunks,
                        time.monotonic() - started,
                        batched=batched(),
                    )
                finally:
                    cleanup_cancellation = await self._finish_stream_handle(
                        active_engine,
                        handle,
                        loop,
                    )
                    pending_cancellation = pending_cancellation or cleanup_cancellation
                    if not completed or generation_failed:
                        recovery_cancellation = await self._recover_cancelled_npu_engine(
                            active_engine,
                            loop,
                        )
                        pending_cancellation = pending_cancellation or recovery_cancellation

                    # Recovery is deliberately best-effort and may catch exceptions to
                    # quarantine a damaged native pipeline. It must never accidentally
                    # convert a client/task cancellation into a generation or recovery
                    # error. Task.cancelling() retains that intent even if a nested
                    # cleanup coroutine caught the CancelledError without returning it.
                    pending_cancellation = pending_cancellation or _retained_task_cancellation()
                    if pending_cancellation is not None:
                        raise pending_cancellation

    def set_progress_with_accurate_load_copy(
        self,
        model_id: str,
        phase: str,
        message: str,
        *,
        percent: float | None = None,
        append_log: str | None = None,
    ) -> None:
        message = _accurate_load_message(
            message,
            has_loaded_engine=model_id in self.engines,
        )
        original_set_progress(
            self,
            model_id,
            phase,
            message,
            percent=percent,
            append_log=append_log,
        )

    def catalog_entry_with_handoff(self, model_id: str) -> dict[str, Any]:
        entry = original_catalog_entry(self, model_id)
        load_task = getattr(self, "load_tasks", {}).get(model_id)
        return _apply_switching_capabilities(entry, switching=_active(load_task))

    def unload_when_idle(self, model_id: str) -> bool:
        # Shutdown must remain able to force cleanup after its bounded generation
        # drain timeout. Normal API requests still reject unloading a busy engine.
        if getattr(self, "_model_manager_shutting_down", False):
            return original_unload(self, model_id)

        load_task = getattr(self, "load_tasks", {}).get(model_id)
        if _active(load_task):
            raise ModelBusyError(
                f"Model '{model_id}' is still loading or switching devices. "
                "Wait for model preparation to finish before unloading it."
            )

        lock = self.locks.get(model_id)
        if (lock is not None and lock.locked()) or device_replicas.any_replica_busy(self, model_id):
            raise ModelBusyError(
                f"Model '{model_id}' is serving or waiting on a request. "
                "Wait for the request to finish before unloading it."
            )
        return original_unload(self, model_id)

    manager_class.generate = generate_with_current_engine
    manager_class.stream = stream_with_current_engine
    manager_class._set_progress = set_progress_with_accurate_load_copy
    manager_class.catalog_entry = catalog_entry_with_handoff
    manager_class.unload = unload_when_idle
    setattr(manager_class, _INSTALL_FLAG, True)
