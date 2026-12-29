---
title: Batch concurrent chat on one GPU before loading extra replicas
date: 2026-12-29
branch: dev
scope: repo
status: active
src: agent
touches:
  - runtime/chat_batching.py
  - app/engine_capacity.py
  - app/device_replicas.py
  - docs/DEVICE_SUPPORT.md
---

## Decided

Ship CPU/GPU chat batching as an opt-in server setting. On the Core Ultra 7
265U, a single batched GPU reached 1.62–1.82 requests/s at eight closed-loop
clients versus 0.45–0.57 without batching, using about 1 GiB more memory.
The eight-slot GPU alone was the best measured choice; one client did not
consistently benefit. Preserve one slot on NPU and exclusive drain-before-close
for every engine.

## Tried and ruled out

`LLMPipeline` with `scheduler_config` compiles, but concurrent `generate()`
calls fail in GenAI 2026.2.1. `ContinuousBatchingPipeline.add_request()` and
`step()` on one owner thread admit overlapping requests and stop requests
individually. Extra replicas did not improve on batched GPU alone. A same-size
CPU draft reduced first-token time but slowed the whole reply. The NPU draft
failed with automatic GPU cache compression; FP16 worked but was much slower
and used more memory. Do not expose cross-device drafting on this evidence.

## Watch out

Compare identical token budgets and closed-loop clients, including the final
drain, and report the spread. Windows working set and shared GPU memory can
overlap; do not add them. The 1.7B draft-test target and converted embedding and
reranking downloads did not complete, so the smaller-draft and mixed-role
measurements still need local artifacts. Do not infer advisor recommendations
for those workloads.
