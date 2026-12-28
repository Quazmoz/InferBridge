---
title: The automatic advisor benchmark skips busy models instead of queueing
author: Quinn
date: 2026-12-28
branch: dev
id: l-7c3e19b2
scope: repo
status: active
src: agent
touches:
  - app/hardware_advisor/auto_benchmark.py
  - app/server.py
  - tests/test_model_unload_route.py
---

## Decided

The post-load advisor benchmark only runs on an idle model. It checks the model lock, then takes it uncontended through `current_engine_lease` with no await between, re-checks before streaming and before counting, and otherwise skips until a later load. It never calls tokenizer methods outside the model lock.

An idle model can still be held by the benchmark's own short run (about 1-2 s after a first load). `/v1/models/unload` waits for that `advisor-benchmark-<id>` task (bounded, 15 s) instead of returning 409. It does not cancel it, because cancelling a stream on NPU rebuilds the pipeline under the lock (`_recover_cancelled_npu_engine`).

## Tried and ruled out

"Unload returns busy right after the answer" was not a generation-cleanup race. Generation releases the lock before the client sees the end of the reply (9/9 immediate unloads returned 200 on CPU with Qwen3 0.6B INT4, 8K context, u8 KV cache, and a 4.8K-token prompt). The busy result only occurred on the first load of a model/device: the old benchmark waited up to 30 s and then queued on the lock behind the user's request. It took the model as soon as the reply finished, and its unlocked `count_tokens` then ran after Eject.

## Watch out

A 409 "is busy" while a user request holds the lock is intentional; native Eject retries it. Mock mode never schedules the benchmark (`force_mock`), so call `_run_auto_benchmark` directly to test it.
