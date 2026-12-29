"""Chat model replicas: concurrent requests are served in parallel across devices."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app import device_replicas, model_slots
from app.config import BASE_DIR, Settings
from app.engine_capacity import EngineGate
from app.server import create_app
from runtime.openvino_engine import GenResult, MockEngine

CHAT = "tinyllama-1.1b-chat-fp16"
EMBED = "bge-small-en-v1.5"
SLOW_SECONDS = 0.4


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(
        "app.hardware_advisor.snapshot.memory_stats",
        lambda: {"total_gb": 64.0, "available_gb": 48.0, "used_percent": 25.0},
    )
    monkeypatch.setattr(
        "app.huggingface_access.HuggingFaceAccessService.preflight",
        AsyncMock(return_value={"code": "hf_access_granted"}),
    )
    settings = Settings(
        models_file=BASE_DIR / "models.json",
        models_dir=BASE_DIR / "models" / "openvino",
        device="CPU",
        force_mock=True,
    )
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def _wait(predicate, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.03)
    raise AssertionError("condition not reached")


def _load(client, model_id, **extra):
    assert client.post("/v1/models/load", json={"model": model_id, **extra}).status_code == 200
    _wait(lambda: model_id in client.get("/v1/models/status").json()["models"]["loaded"])


def _replicas(client, devices):
    response = client.post("/v1/models/replicas", json={"model": CHAT, "devices": devices})
    assert response.status_code == 200, response.text
    _wait(lambda: not client.get(f"/v1/models/replicas?model={CHAT}").json()["building"])
    return {
        row["device"]: row
        for row in client.get(f"/v1/models/replicas?model={CHAT}").json()["replicas"]
    }


def _chat(client):
    return client.post(
        "/v1/chat/completions",
        json={"model": CHAT, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
    )


def _slow_generate(monkeypatch):
    used: list[str] = []
    guard = threading.Lock()

    def generate(self, prompt, params):
        with guard:
            used.append(self.device)
        time.sleep(SLOW_SECONDS)
        return GenResult(text="ok", completion_tokens=1)

    monkeypatch.setattr(MockEngine, "generate", generate)
    return used


def test_concurrent_chat_requests_run_in_parallel_on_every_device(client, monkeypatch):
    _load(client, CHAT, device="NPU")
    rows = _replicas(client, ["GPU", "CPU"])
    assert {device: row["state"] for device, row in rows.items()} == {
        "GPU": "ready",
        "CPU": "ready",
    }
    used = _slow_generate(monkeypatch)

    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=3) as pool:
        responses = list(pool.map(lambda _: _chat(client), range(3)))
    elapsed = time.perf_counter() - start

    assert all(response.status_code == 200 for response in responses)
    assert sorted(used) == ["CPU", "GPU", "NPU"]
    # One engine would take 3 x SLOW_SECONDS; three devices overlap the work.
    assert elapsed < 2 * SLOW_SECONDS


def test_without_replicas_requests_still_serialize(client, monkeypatch):
    _load(client, CHAT, device="NPU")
    used = _slow_generate(monkeypatch)
    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: _chat(client), range(2)))
    assert used == ["NPU", "NPU"]
    assert time.perf_counter() - start >= 2 * SLOW_SECONDS


def test_replica_never_duplicates_the_primary_device(client):
    _load(client, CHAT, device="GPU")
    rows = _replicas(client, ["GPU", "CPU"])
    assert rows["GPU"]["state"] == "error"
    assert "primary" in rows["GPU"]["message"]
    assert rows["CPU"]["state"] == "ready"


def test_replica_status_offers_devices_with_memory_cost_and_safe_errors(client, monkeypatch):
    _load(client, CHAT, device="NPU")
    offered = client.get(f"/v1/models/replicas?model={CHAT}").json()["devices"]
    assert [row["device"] for row in offered] == ["CPU", "GPU", "NPU"]
    assert all(row["memory_estimate_gib"] > 0 for row in offered)

    manager = _manager(client)

    def broken(model_id, device, draft):
        raise RuntimeError(r"Exception from C:\Users\secret\plugin.cpp:42 compile failed")

    monkeypatch.setattr(manager, "_build_engine", broken)
    message = _replicas(client, ["GPU"])["GPU"]["message"]
    assert "secret" not in message and "plugin.cpp" not in message


def test_device_switch_rebuilds_replicas_for_the_new_primary(client):
    _load(client, CHAT, device="CPU")
    _replicas(client, ["GPU", "NPU"])
    manager = _manager(client)
    old = {r.device: r.engine for r in device_replicas.replicas(manager, CHAT)}

    assert client.post("/v1/models/load", json={"model": CHAT, "device": "GPU"}).status_code == 200
    _wait(lambda: manager.devices.get(CHAT) == "GPU")
    _wait(
        lambda: (
            not client.get(f"/v1/models/replicas?model={CHAT}").json()["building"]
            and [r.device for r in device_replicas.replicas(manager, CHAT)] == ["NPU"]
        )
    )
    rows = {
        r["device"]: r for r in client.get(f"/v1/models/replicas?model={CHAT}").json()["replicas"]
    }
    assert rows["GPU"]["state"] == "error"  # now the primary's device
    assert rows["NPU"]["state"] == "ready"
    (npu,) = device_replicas.replicas(manager, CHAT)
    assert npu.base is manager.engines[CHAT]
    assert npu.engine is not old["NPU"]


def test_unload_closes_replicas_and_a_busy_replica_blocks_it(client):
    _load(client, CHAT, device="CPU")
    _replicas(client, ["GPU"])
    manager = _manager(client)
    (replica,) = device_replicas.replicas(manager, CHAT)

    async def hold():
        await replica.lock.acquire()

    client.portal.call(hold)
    assert client.post("/v1/models/unload", json={"model": CHAT}).status_code == 409
    client.portal.call(replica.lock.release)

    closed = []
    replica.engine.close = lambda: closed.append(True)
    assert client.post("/v1/models/unload", json={"model": CHAT}).status_code == 200
    assert closed == [True]
    assert device_replicas.replicas(manager, CHAT) == []


def test_npu_replica_blocks_a_second_npu_engine(client, monkeypatch):
    _load(client, CHAT, device="CPU")
    _replicas(client, ["NPU"])
    monkeypatch.setattr(model_slots, "_simulated", lambda manager: False)
    refused = client.post("/v1/models/load", json={"model": EMBED, "device": "NPU"})
    assert refused.status_code == 409
    assert "replica" in refused.json()["detail"]


def test_replicas_are_for_chat_models_and_single_devices(client):
    bad_role = client.post("/v1/models/replicas", json={"model": EMBED, "devices": ["CPU"]})
    assert bad_role.status_code == 400
    combined = client.post("/v1/models/replicas", json={"model": CHAT, "devices": ["AUTO:GPU,CPU"]})
    assert combined.status_code == 400


def _manager(client):
    for route in client.app.routes:
        for cell in getattr(getattr(route, "endpoint", None), "__closure__", None) or ():
            value = cell.cell_contents
            if hasattr(value, "slot_snapshot") and hasattr(value, "engines"):
                return value
    raise AssertionError("manager not found")


# --- dispatch unit tests -------------------------------------------------------------


def _pool_manager(speeds=None):
    primary = SimpleNamespace(device="NPU")
    manager = SimpleNamespace(engines={"m": primary})
    replicas = [
        device_replicas.Replica("GPU", SimpleNamespace(device="GPU"), primary),
        device_replicas.Replica("CPU", SimpleNamespace(device="CPU"), primary),
    ]
    manager._replica_pools = {"m": replicas}
    manager._replica_speeds = {"m": speeds or {}}
    return manager, replicas


def test_lone_request_goes_to_the_fastest_measured_free_device():
    async def scenario():
        manager, (gpu, cpu) = _pool_manager({"NPU": 9.0, "GPU": 30.0, "CPU": 12.0})
        primary_lock = asyncio.Lock()
        chosen = await device_replicas.acquire_fastest_free(manager, "m", primary_lock, [gpu, cpu])
        assert chosen is gpu
        assert gpu.lock.locked() and not cpu.lock.locked() and not primary_lock.locked()

        # Unmeasured devices keep the primary first.
        manager._replica_speeds = {"m": {}}
        gpu.lock.release()
        assert (
            await device_replicas.acquire_fastest_free(manager, "m", primary_lock, [gpu, cpu])
            is None
        )
        assert primary_lock.locked() and not gpu.lock.locked()

    asyncio.run(scenario())


def test_waiting_request_takes_the_first_device_to_free_up():
    async def scenario():
        manager, (gpu, cpu) = _pool_manager()
        primary_lock = asyncio.Lock()
        for lock in (primary_lock, gpu.lock, cpu.lock):
            await lock.acquire()
        waiter = asyncio.create_task(
            device_replicas.acquire_fastest_free(manager, "m", primary_lock, [gpu, cpu])
        )
        await asyncio.sleep(0.01)
        cpu.lock.release()
        assert await waiter is cpu
        assert primary_lock.locked() and gpu.lock.locked() and cpu.lock.locked()

    asyncio.run(scenario())


def test_slow_free_device_waits_out_a_faster_busy_one_using_learned_speeds():
    async def scenario():
        manager, (gpu, cpu) = _pool_manager({"CPU": 500.0})  # stale benchmark seed
        manager.catalog = {"m": object()}
        for device, seconds in (("NPU", 6.0), ("GPU", 2.0), ("CPU", 20.0)):
            engine = SimpleNamespace(device=device)
            device_replicas.record_generation(manager, "m", engine, 60, seconds)
        assert manager._replica_speeds["m"]["CPU"] == 3.0  # measurement replaced the seed

        primary_lock = asyncio.Lock()
        await primary_lock.acquire()
        await gpu.lock.acquire()
        device_replicas._load(manager, "m", "GPU").started = time.monotonic()
        waiter = asyncio.create_task(
            device_replicas.acquire_fastest_free(manager, "m", primary_lock, [gpu, cpu])
        )
        await asyncio.sleep(0.01)
        # CPU is free but needs 20 s; the busy GPU finishes this request in about 4 s.
        assert not waiter.done() and not cpu.lock.locked()
        gpu.lock.release()
        assert await waiter is gpu

        # Once the fast queue is long enough, the slow free device is worth using.
        device_replicas._load(manager, "m", "GPU").queued = 10
        device_replicas._load(manager, "m", "NPU").queued = 10
        assert (
            await device_replicas.acquire_fastest_free(manager, "m", primary_lock, [gpu, cpu])
            is cpu
        )

    asyncio.run(scenario())


def test_cancelled_waiter_leaks_no_lock():
    async def scenario():
        manager, (gpu, cpu) = _pool_manager()
        primary_lock = asyncio.Lock()
        await primary_lock.acquire()
        await gpu.lock.acquire()
        await cpu.lock.acquire()
        waiter = asyncio.create_task(
            device_replicas.acquire_fastest_free(manager, "m", primary_lock, [gpu, cpu])
        )
        await asyncio.sleep(0.01)
        gpu.lock.release()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not gpu.lock.locked()

    asyncio.run(scenario())


def test_batch_dispatch_fills_fast_slots_and_handoff_drains_every_request():
    async def scenario():
        manager, (gpu, cpu) = _pool_manager({"GPU": 64, "CPU": 40, "NPU": 4})
        primary_lock = asyncio.Lock()
        gpu.lock = gate = EngineGate(2)
        for _ in range(2):
            assert (
                await device_replicas.acquire_fastest_free(manager, "m", primary_lock, [gpu, cpu])
                is gpu
            )
        assert gate.locked() and gate.full()
        assert (
            await device_replicas.acquire_fastest_free(manager, "m", primary_lock, [gpu, cpu])
            is cpu
        )
        cpu.lock.release()

        handoff = asyncio.create_task(gate.acquire())
        await asyncio.sleep(0)
        gate.release_slot()
        await asyncio.sleep(0)
        assert not handoff.done()
        gate.release_slot()
        assert await asyncio.wait_for(handoff, 1)
        gate.release()
        assert not gate.locked()

    asyncio.run(scenario())


def test_unload_is_busy_with_a_partly_occupied_batch(client, monkeypatch):
    monkeypatch.setattr(MockEngine, "generation_capacity", 4)
    _load(client, CHAT, device="GPU")
    gate = _manager(client).get_lock(CHAT)
    assert isinstance(gate, EngineGate)
    client.portal.call(gate.acquire_slot)
    assert not gate.full()
    assert (
        client.get(f"/v1/models/replicas?model={CHAT}").json()["primary_generation_capacity"] == 4
    )
    assert client.post("/v1/models/unload", json={"model": CHAT}).status_code == 409
    client.portal.call(gate.release_slot)
    assert client.post("/v1/models/unload", json={"model": CHAT}).status_code == 200
