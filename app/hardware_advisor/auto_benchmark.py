"""Short post-load benchmark execution for the hardware advisor."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from app import chat_format
from app.engine_handoff_safety import count_tokens_with_current_engine, current_engine_lease
from app.model_roles import is_generation_backend
from runtime.openvino_engine import GenParams

from .common import AUTOMATIC_PROMPT, utc_now


class AutoBenchmarkRunnerMixin:
    def schedule_auto_benchmark(
        self,
        manager: Any,
        model_id: str,
        *,
        load_time_ms: float | None = None,
    ) -> None:
        if self.force_mock or model_id not in manager.engines:
            return
        cfg = manager.catalog.get(model_id)
        if cfg is None or not is_generation_backend(getattr(cfg, "backend", "")):
            return
        device = manager.devices.get(model_id) or getattr(
            manager.engines[model_id], "device", "CPU"
        )
        if self._recent_auto_benchmark_exists(model_id, device):
            return
        task = asyncio.create_task(
            self._run_auto_benchmark(manager, model_id, device, load_time_ms=load_time_ms),
            name=f"advisor-benchmark-{model_id}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def wait_for_auto_benchmark(self, model_id: str, *, timeout: float) -> None:
        """Let an in-flight post-load benchmark finish instead of refusing an Eject.

        It is at most a few dozen tokens; cancelling it instead would force an NPU
        pipeline rebuild under the model lock, which is slower than waiting.
        """
        name = f"advisor-benchmark-{model_id}"
        tasks = [task for task in self._tasks if task.get_name() == name and not task.done()]
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)

    async def _run_auto_benchmark(
        self,
        manager: Any,
        model_id: str,
        device: str,
        *,
        load_time_ms: float | None,
    ) -> None:
        # This is opportunistic evidence: it must never queue behind (or hold the model
        # lock right after) a user request, or an Eject issued as soon as the user's
        # reply finishes is refused as busy. Every lock use below is an "idle?" check
        # followed by an uncontended acquire with no intervening await, so the
        # benchmark either runs on an idle model or is skipped until the next load.
        await asyncio.sleep(1.0)

        def busy() -> bool:
            return manager.get_lock(model_id).locked()

        engine = manager.engines.get(model_id)
        cfg = manager.catalog.get(model_id)
        if engine is None or cfg is None or busy():
            return
        try:
            async with current_engine_lease(manager, engine) as active_engine:
                prompt, prompt_tokens = await asyncio.to_thread(
                    chat_format.build_prompt_within_budget,
                    [{"role": "user", "content": AUTOMATIC_PROMPT}],
                    active_engine.apply_chat_template,
                    active_engine.count_tokens,
                    cfg.max_prompt_len,
                )
            if busy():
                return
            params = GenParams(
                max_new_tokens=min(24, max(cfg.max_context_len - prompt_tokens - 8, 1)),
                temperature=0.0,
                top_p=1.0,
                do_sample=False,
            )
            started = time.perf_counter()
            first_token_at: float | None = None
            chunks: list[str] = []
            stream = manager.stream(engine, prompt, params)
            try:
                async for piece in stream:
                    if first_token_at is None and piece:
                        first_token_at = time.perf_counter()
                    chunks.append(piece)
            finally:
                await stream.aclose()
            latency_s = max(time.perf_counter() - started, 0.000001)
            text = "".join(chunks)
            if busy():
                return
            completion_tokens = await count_tokens_with_current_engine(manager, engine, text)
            tps = completion_tokens / latency_s
            ttft_s = first_token_at - started if first_token_at is not None else None
            decode_tps = None
            if completion_tokens >= 2 and ttft_s is not None and latency_s > ttft_s:
                decode_tps = (completion_tokens - 1) / (latency_s - ttft_s)
            display_tps = decode_tps if decode_tps is not None else tps

            run_id = f"auto-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
            actual_device = getattr(engine, "actual_device", None) or getattr(
                engine, "device", device
            )
            result = {
                "run_id": run_id,
                "model_id": model_id,
                "source_model": cfg.source_model,
                "backend": cfg.backend,
                "weight_format": cfg.weight_format,
                "requested_device": device,
                "actual_device": actual_device,
                "load_time_ms": round(load_time_ms, 3) if load_time_ms is not None else None,
                "time_to_first_token_ms": round(ttft_s * 1000, 3) if ttft_s is not None else None,
                "total_latency_ms": round(latency_s * 1000, 3),
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "tokens_sec": round(tps, 3),
                "decode_tokens_sec": round(decode_tps, 3) if decode_tps is not None else None,
                "prefill_tokens_sec": None,
                "success": True,
                "error": None,
                "timestamp": utc_now(),
                "runs": 1,
                "warmup_runs": 0,
                "score": None,
                "synthetic": False,
            }
            run = {
                "run_id": run_id,
                "benchmark_schema_version": 2,
                "methodology_version": 1,
                "created_at": utc_now(),
                "finished_at": utc_now(),
                "prompt": AUTOMATIC_PROMPT,
                "models": [model_id],
                "devices": [device],
                "preset": "automatic-short",
                "max_tokens": 24,
                "runs_per_combo": 1,
                "warmup_runs": 0,
                "mock": False,
                "synthetic": False,
                "automatic": True,
                "hardware_fingerprint": self.hardware_snapshot().get("fingerprint"),
                "results": [result],
                "recommendation": {
                    "model_id": model_id,
                    "requested_device": device,
                    "actual_device": actual_device,
                    "score": None,
                    "summary": (f"Automatic short benchmark completed for {model_id} on {device}."),
                    "rationale": [
                        f"{display_tps:.2f} tokens/sec",
                        f"{result['time_to_first_token_ms']:.1f} ms first-token latency"
                        if result["time_to_first_token_ms"] is not None
                        else "First-token latency was unavailable.",
                    ],
                    "caveat": (
                        "This short benchmark is local evidence, not a general "
                        "performance guarantee."
                    ),
                },
                "caveat": (
                    "Automatic short benchmark; run Benchmark Lab for comparative evidence."
                ),
            }
            await asyncio.to_thread(self._append_run, run)
            manager.emit_event(
                "info",
                f"Hardware advisor benchmarked {cfg.name} on {device} ({display_tps:.1f} t/s)",
            )
            self._snapshot_at = 0.0
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - background evidence must never break model loading
            manager.emit_event(
                "warning",
                f"Automatic advisor benchmark skipped for {cfg.name}: {exc}",
            )

    async def shutdown(self) -> None:
        while self._tasks:
            tasks = list(self._tasks)
            self._tasks.difference_update(tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
