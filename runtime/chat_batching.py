"""One owner thread drives a GenAI continuous batching pipeline."""

from __future__ import annotations

import itertools
import queue
import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from runtime.openvino_engine import StreamHandle


class ChatBatch:
    def __init__(self, genai: Any, pipe: Any) -> None:
        self._genai = genai
        self._pipe = pipe
        self.tokenizer = pipe.get_tokenizer()
        self._pending: queue.Queue[tuple[StreamHandle, str, Any] | None] = queue.Queue()
        self._admission = threading.Lock()
        self._failure: Exception | None = None
        self._closed = False
        self._worker = threading.Thread(target=self._run, name="chat-batch", daemon=True)
        self._worker.start()

    def submit(self, stream: StreamHandle, prompt: str, config: Any) -> None:
        with self._admission:
            if self._failure is not None:
                raise RuntimeError(
                    "The chat batch failed. Reload the model to retry."
                ) from self._failure
            if self._closed:
                raise RuntimeError("The chat batch is closed.")
            self._pending.put((stream, prompt, config))

    def close(self) -> None:
        with self._admission:
            self._closed = True
            self._pending.put(None)
        self._worker.join(timeout=30)
        if self._worker.is_alive():
            raise RuntimeError("The chat batch did not stop within 30 seconds.")

    def _run(self) -> None:
        genai = self._genai
        pipe = self._pipe
        active: dict[int, tuple[StreamHandle, Any, Any]] = {}
        ids = itertools.count()
        try:
            closing = False
            while not closing or active:
                while not closing:
                    try:
                        pending = self._pending.get(block=not active)
                    except queue.Empty:
                        break
                    if pending is None:
                        closing = True
                        break
                    stream, prompt, config = pending
                    if stream.should_stop():
                        stream.finish()
                        continue
                    try:
                        request_id = next(ids)

                        def push(piece: str, out: StreamHandle = stream):
                            return (
                                genai.StreamingStatus.RUNNING
                                if out.push(piece)
                                else genai.StreamingStatus.STOP
                            )

                        decoder = genai.TextStreamer(self.tokenizer, push)
                        tokens = self.tokenizer.encode(prompt, add_special_tokens=False).input_ids
                        handle = pipe.add_request(request_id, tokens, config)
                        active[request_id] = stream, handle, decoder
                    except Exception as exc:  # noqa: BLE001 - surface to the specific consumer
                        stream.finish(exc)
                if not active:
                    continue
                for stream, handle, _ in active.values():
                    if closing:
                        stream.request_stop()
                    if stream.should_stop():
                        handle.stop()
                pipe.step()
                for request_id, (stream, handle, decoder) in list(active.items()):
                    while handle.can_read():
                        for part in handle.read().values():
                            if part.generated_ids and not stream.should_stop():
                                decoder.write(part.generated_ids)
                    status = handle.get_status()
                    if status == genai.GenerationStatus.RUNNING:
                        continue
                    if not stream.should_stop():
                        decoder.end()
                    stream.finish(
                        RuntimeError("The chat batch ran out of cache for this request.")
                        if status == genai.GenerationStatus.IGNORED
                        else None
                    )
                    del active[request_id]
        except Exception as exc:  # noqa: BLE001 - fail all consumers instead of leaving them queued
            with self._admission:
                self._failure = exc
            for stream, _, _ in active.values():
                stream.finish(exc)
            while not self._pending.empty():
                request = self._pending.get_nowait()
                if request is not None:
                    request[0].finish(exc)
