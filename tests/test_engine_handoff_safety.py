import asyncio
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.config import Settings
from app.engine_handoff_safety import (
    count_tokens_with_current_engine,
    install_engine_handoff_safety,
)
from app.model_manager import ModelManager
from app.model_manager_core import ModelNotLoaded
from app.openai_api import EmbeddingRequest
from app.server import _build_prompt_off_thread, create_app

install_engine_handoff_safety()


class FakeHandle:
    def __init__(self, chunks, *, error=None):
        self._chunks = iter(chunks)
        self.error = error

    def next_chunk(self):
        return next(self._chunks, None)

    def request_stop(self):
        return None

    def wait_closed(self):
        return True


class FakeEngine:
    def __init__(self, model_id: str, label: str, *, stream_error=None):
        self.model_id = model_id
        self.device = "CPU"
        self.label = label
        self.stream_error = stream_error
        self.closed = False
        self.generate_calls = []
        self.stream_calls = []

    def generate(self, prompt, params):
        self.generate_calls.append((prompt, params))
        return self.label

    def stream(self, prompt, params):
        self.stream_calls.append((prompt, params))
        chunks = [self.label] if self.stream_error is None else []
        return FakeHandle(chunks, error=self.stream_error)

    def close(self):
        self.closed = True


class FakeManager:
    _await_resilient_future = staticmethod(ModelManager._await_resilient_future)

    def __init__(self, engine: FakeEngine | None, *, managed: bool = True):
        self.engines = {engine.model_id: engine} if engine is not None else {}
        self.catalog = {"demo": SimpleNamespace(name="Demo")} if managed else {}
        self.locks = {"demo": asyncio.Lock()}
        self.devices = {"demo": "CPU"} if engine is not None else {}
        self.load_tasks = {}
        self.status_overrides = {}
        self.progress = {}
        self.events = []
        self.tracking_started = asyncio.Event()
        self.recovery_started = asyncio.Event()

    def get_lock(self, model_id: str):
        return self.locks.setdefault(model_id, asyncio.Lock())

    @asynccontextmanager
    async def _track_generation(self):
        self.tracking_started.set()
        yield

    async def _finish_stream_handle(self, _engine, handle, _loop):
        handle.request_stop()
        handle.wait_closed()
        return None

    async def _recover_cancelled_npu_engine(self, _engine, _loop):
        return None

    def _clear_status(self, model_id: str):
        self.status_overrides.pop(model_id, None)

    def _clear_progress(self, model_id: str):
        self.progress.pop(model_id, None)

    def emit_event(self, level: str, message: str):
        self.events.append((level, message))


def test_queued_generation_rebinds_to_replacement_engine():
    async def scenario():
        old_engine = FakeEngine("demo", "old")
        new_engine = FakeEngine("demo", "new")
        manager = FakeManager(old_engine)
        old_lock = manager.locks["demo"]
        await old_lock.acquire()

        task = asyncio.create_task(ModelManager.generate(manager, old_engine, "hello", object()))
        await manager.tracking_started.wait()
        await asyncio.sleep(0)

        manager.engines["demo"] = new_engine
        manager.locks["demo"] = asyncio.Lock()
        old_lock.release()

        assert await task == "new"
        assert old_engine.generate_calls == []
        assert len(new_engine.generate_calls) == 1

    asyncio.run(scenario())


def test_prompt_waits_for_recovery_and_uses_replacement_engine():
    async def scenario():
        old = FakeEngine("demo", "old")
        replacement = FakeEngine("demo", "new")
        manager = FakeManager(old)
        lock = manager.get_lock("demo")
        await lock.acquire()

        def build(engine):
            assert not engine.closed
            return engine.label, 1

        task = asyncio.create_task(_build_prompt_off_thread(build, old, manager=manager))
        await asyncio.sleep(0)
        assert not task.done()
        old.close()
        manager.engines["demo"] = replacement
        lock.release()
        assert await task == ("new", 1)

    asyncio.run(scenario())


def test_cancelled_prompt_keeps_engine_locked_until_worker_finishes():
    async def scenario():
        engine = FakeEngine("demo", "old")
        manager = FakeManager(engine)
        started = threading.Event()
        finish = threading.Event()

        def build(engine):
            started.set()
            assert finish.wait(5)
            assert not engine.closed
            return "prompt", 1

        task = asyncio.create_task(_build_prompt_off_thread(build, engine, manager=manager))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            assert manager.get_lock("demo").locked()
            assert not task.done()
        finally:
            finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not manager.get_lock("demo").locked()

    asyncio.run(scenario())


def test_cancelled_generation_keeps_engine_locked_until_worker_finishes():
    async def scenario():
        engine = FakeEngine("demo", "old")
        manager = FakeManager(engine)
        started = threading.Event()
        finish = threading.Event()

        def generate(_prompt, _params):
            started.set()
            assert finish.wait(5)
            return "reply"

        engine.generate = generate
        task = asyncio.create_task(ModelManager.generate(manager, engine, "hello", object()))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
                assert manager.get_lock("demo").locked()
                assert not task.done()
        finally:
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not manager.get_lock("demo").locked()

    asyncio.run(scenario())


def test_cancelled_stream_startup_stops_handle_before_releasing_engine():
    async def scenario():
        engine = FakeEngine("demo", "old")
        manager = FakeManager(engine)
        started = threading.Event()
        finish = threading.Event()
        stopped = threading.Event()
        handle = FakeHandle(["must not be emitted"])
        handle.request_stop = stopped.set

        def start_stream(_prompt, _params):
            started.set()
            assert finish.wait(5)
            return handle

        engine.stream = start_stream
        stream = ModelManager.stream(manager, engine, "hello", object())
        task = asyncio.create_task(anext(stream))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            assert manager.get_lock("demo").locked()
            assert not task.done()
        finally:
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            await stream.aclose()
        assert stopped.is_set()
        assert not manager.get_lock("demo").locked()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancelled_exception", [False, True])
def test_resilient_wait_propagates_worker_cancellation(cancelled_exception):
    async def scenario():
        worker = asyncio.get_running_loop().create_future()
        if cancelled_exception:
            worker.set_exception(asyncio.CancelledError())
        else:
            worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await ModelManager._await_resilient_future(worker)

    asyncio.run(scenario())


def test_resilient_wait_retains_completed_result_when_request_is_cancelled():
    async def scenario():
        worker = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(ModelManager._await_resilient_future(worker))
        await asyncio.sleep(0)
        task.cancel()
        worker.set_result("reply")
        result, cancellation = await task
        assert result == "reply"
        assert isinstance(cancellation, asyncio.CancelledError)

    asyncio.run(scenario())


@pytest.mark.parametrize("worker_stage", ["embed", "count_tokens"])
def test_embedding_cancellation_keeps_model_busy_until_worker_finishes(tmp_path, worker_stage):
    async def scenario():
        app = create_app(Settings(force_mock=True, default_model=None, models_dir=tmp_path))
        manager = app.state.manager
        engine = FakeEngine("bge-small-en-v1.5", "embedding")
        engine.backend = "openvino-embedding"
        engine.embed = lambda _inputs: [[1.0]]
        engine.count_tokens = lambda _text: 1
        manager.engines[engine.model_id] = engine
        started = threading.Event()
        finish = threading.Event()
        original = getattr(engine, worker_stage)

        def blocking_worker(value):
            started.set()
            assert finish.wait(5)
            assert not engine.closed
            return original(value)

        setattr(engine, worker_stage, blocking_worker)
        endpoint = next(
            route.endpoint
            for route in app.routes
            if getattr(route, "path", None) == "/v1/embeddings"
        )
        task = asyncio.create_task(endpoint(EmbeddingRequest(model=engine.model_id, input="hello")))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            assert manager.get_lock(engine.model_id).locked()
            assert manager._active_generations == 1
            assert not task.done()
            with pytest.raises(ValueError, match="request"):
                manager.unload(engine.model_id)
        finally:
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert manager._active_generations == 0
        assert not manager.get_lock(engine.model_id).locked()
        assert manager.metrics_summary()["totals"]["requests"] == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("guarded", [False, True])
def test_queued_embedding_rebinds_to_replacement_engine(tmp_path, guarded):
    async def scenario():
        app = create_app(Settings(force_mock=True, default_model=None, models_dir=tmp_path))
        manager = app.state.manager
        old = FakeEngine("bge-small-en-v1.5", "old")
        new = FakeEngine(old.model_id, "new")
        old.backend = new.backend = "openvino-embedding"
        old.embed = lambda _inputs: pytest.fail("embedding used a replaced engine")
        new.embed = lambda _inputs: [[2.0]]
        new.count_tokens = lambda _text: 3
        manager.engines[old.model_id] = old
        lock = manager.get_lock(old.model_id)
        await lock.acquire()
        endpoint = next(
            route.endpoint
            for route in app.routes
            if getattr(route, "path", None) == "/v1/embeddings"
        )
        slot_endpoint = next(
            route.endpoint
            for route in app.routes
            if getattr(route, "path", None) == "/v1/models/slots"
        )
        manager.slot_snapshot = lambda: [
            {"role": "embedding", "model": old.model_id, "status": "loaded"}
        ]
        snapshot = await slot_endpoint(model=None, device=None)
        expected = snapshot["slots"][0]["engine_id"] if guarded else None
        request = EmbeddingRequest(
            model=old.model_id, input="hello", inferbridge_engine_id=expected
        )
        task = asyncio.create_task(endpoint(request))
        await asyncio.sleep(0)
        old.close()
        manager.engines[old.model_id] = new
        lock.release()
        if guarded:
            new.embed = lambda _inputs: pytest.fail("guarded request used a replacement engine")
            with pytest.raises(HTTPException) as exc:
                await task
            assert exc.value.status_code == 409
        else:
            response = await task
            assert response.data[0].embedding == [2.0]
            assert response.usage.prompt_tokens == 3

    asyncio.run(scenario())


def test_token_accounting_rebinds_after_recovery():
    async def scenario():
        old = FakeEngine("demo", "old")
        replacement = FakeEngine("demo", "new")
        old.close()
        old.count_tokens = lambda text: pytest.fail("Accounting used the closed engine")
        replacement.count_tokens = lambda text: len(text)
        manager = FakeManager(replacement)
        assert await count_tokens_with_current_engine(manager, old, "reply") == 5

    asyncio.run(scenario())


def test_queued_stream_rebinds_to_replacement_engine():
    async def scenario():
        old_engine = FakeEngine("demo", "old")
        new_engine = FakeEngine("demo", "new")
        manager = FakeManager(old_engine)
        old_lock = manager.locks["demo"]
        await old_lock.acquire()

        stream = ModelManager.stream(manager, old_engine, "hello", object())
        first_chunk = asyncio.create_task(anext(stream))
        await manager.tracking_started.wait()
        await asyncio.sleep(0)

        manager.engines["demo"] = new_engine
        manager.locks["demo"] = asyncio.Lock()
        old_lock.release()

        assert await first_chunk == "new"
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        assert old_engine.stream_calls == []
        assert len(new_engine.stream_calls) == 1

    asyncio.run(scenario())


def test_stream_cancellation_wins_when_recovery_swallows_cancelled_error():
    async def scenario():
        engine = FakeEngine(
            "demo",
            "failed",
            stream_error=RuntimeError("native generation failed"),
        )
        manager = FakeManager(engine)

        async def recovery_that_swallows_cancellation(_engine, _loop):
            manager.recovery_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return None

        manager._recover_cancelled_npu_engine = recovery_that_swallows_cancellation
        stream = ModelManager.stream(manager, engine, "hello", object())
        task = asyncio.create_task(anext(stream))

        await manager.recovery_started.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_managed_request_fails_cleanly_after_unload():
    async def scenario():
        engine = FakeEngine("demo", "old")
        manager = FakeManager(None)

        with pytest.raises(ModelNotLoaded, match="no longer loaded"):
            await ModelManager.generate(manager, engine, "hello", object())

    asyncio.run(scenario())


def test_unmanaged_temporary_engine_remains_supported():
    async def scenario():
        engine = FakeEngine("demo", "temporary")
        manager = FakeManager(None, managed=False)

        assert await ModelManager.generate(manager, engine, "hello", object()) == "temporary"

    asyncio.run(scenario())


def test_unload_is_rejected_while_model_lock_is_busy():
    async def scenario():
        engine = FakeEngine("demo", "old")
        manager = FakeManager(engine)
        lock = manager.locks["demo"]
        await lock.acquire()
        try:
            with pytest.raises(ValueError, match="Wait for the request to finish"):
                ModelManager.unload(manager, "demo")
        finally:
            lock.release()

    asyncio.run(scenario())


def test_unload_is_rejected_while_device_switch_is_active():
    async def scenario():
        engine = FakeEngine("demo", "old")
        manager = FakeManager(engine)
        release = asyncio.Event()

        async def switching():
            await release.wait()

        task = asyncio.create_task(switching())
        manager.load_tasks["demo"] = task
        try:
            with pytest.raises(ValueError, match="loading or switching devices"):
                ModelManager.unload(manager, "demo")
            assert manager.engines["demo"] is engine
            assert engine.closed is False
        finally:
            release.set()
            await task

    asyncio.run(scenario())


def test_shutdown_can_force_unload_after_generation_drain_timeout():
    async def scenario():
        engine = FakeEngine("demo", "old")
        manager = FakeManager(engine)
        manager._model_manager_shutting_down = True
        lock = manager.locks["demo"]
        await lock.acquire()
        try:
            assert ModelManager.unload(manager, "demo") is True
        finally:
            lock.release()

        assert engine.closed is True
        assert "demo" not in manager.engines
        assert "demo" not in manager.devices

    asyncio.run(scenario())
