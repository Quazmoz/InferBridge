import threading
from collections import deque
from types import SimpleNamespace

import pytest

from app import model_slots
from app.errors import ChatBatchPreflightError, format_model_load_error
from runtime.chat_batching import ChatBatch
from runtime.openvino_engine import StreamHandle


def test_stop_one_stream_does_not_stop_its_peer():
    step_started = threading.Event()
    release_step = threading.Event()
    status = SimpleNamespace(RUNNING="running", FINISHED="finished", IGNORED="ignored")

    class NativeHandle:
        def __init__(self):
            self.chunks = deque()
            self.status = status.RUNNING
            self.remaining = 2

        def stop(self):
            self.status = "stopped"

        def can_read(self):
            return bool(self.chunks)

        def read(self):
            return {0: SimpleNamespace(generated_ids=[self.chunks.popleft()])}

        def get_status(self):
            return self.status

    class Pipeline:
        requests = []

        def get_tokenizer(self):
            return SimpleNamespace(encode=lambda *a, **kw: SimpleNamespace(input_ids=[]))

        def add_request(self, *_args):
            handle = NativeHandle()
            self.requests.append(handle)
            return handle

        def step(self):
            step_started.set()
            assert release_step.wait(3)
            for handle in self.requests:
                if handle.status == status.RUNNING:
                    handle.chunks.append(handle.remaining)
                    handle.remaining -= 1
                    if not handle.remaining:
                        handle.status = status.FINISHED

    genai = SimpleNamespace(
        GenerationStatus=status,
        StreamingStatus=SimpleNamespace(RUNNING=0, STOP=1),
        TextStreamer=lambda _tokenizer, push: SimpleNamespace(
            write=lambda ids: push(str(ids[0])), end=lambda: push("!")
        ),
    )
    pipe = Pipeline()
    batch = ChatBatch(genai, pipe)
    first, peer = StreamHandle(), StreamHandle()
    try:
        batch.submit(first, "first", object())
        assert step_started.wait(3)
        batch.submit(peer, "peer", object())
        first.request_stop()
        release_step.set()
        assert first.wait_closed(3) and peer.wait_closed(3)
        assert pipe.requests[0].status == "stopped"
        assert first.error is None and first.next_chunk() is None
        assert peer.error is None and list(iter(peer.next_chunk, None)) == ["2", "1", "!"]
    finally:
        release_step.set()
        batch.close()


def test_batch_preflight_accounts_for_the_shared_cache_before_building(monkeypatch):
    cfg = SimpleNamespace(backend="openvino-genai")
    manager = SimpleNamespace(
        settings=SimpleNamespace(chat_batch_size=4),
        advisor=SimpleNamespace(
            estimate_model=lambda *_a, **_kw: {
                "kv_cache_gb": 0.5,
                "runtime_memory_gb": 2.0,
            }
        ),
    )
    monkeypatch.setattr(model_slots, "_snapshot", lambda _m: {"memory": {"available_gb": 4.5}})
    with pytest.raises(ChatBatchPreflightError) as exc:
        model_slots.batch_options(manager, cfg, "GPU", None)
    assert "Disable batching" in format_model_load_error(exc.value, device="GPU")
    assert model_slots.batch_options(manager, cfg, "NPU", None) == {}
    assert model_slots.batch_options(manager, cfg, "GPU", "draft") == {}
    monkeypatch.setattr(model_slots, "_snapshot", lambda _m: {"memory": {"available_gb": 6.0}})
    assert model_slots.batch_options(manager, cfg, "GPU", None) == {
        "batch_size": 4,
        "batch_cache_gib": 1,
    }
