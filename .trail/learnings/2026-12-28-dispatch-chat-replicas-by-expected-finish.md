---
title: Dispatch chat replicas by expected finish time, not first free device
date: 2026-12-28
branch: dev
scope: repo
status: active
src: agent
touches:
  - app/device_replicas.py
  - app/engine_handoff_safety.py
---

## Decided

Device replicas (copies of the chat model on CPU/GPU/NPU) are leased by expected finish time: in-flight remainder + queued work + one generation, using tokens/s learned from real generations (benchmark speeds only seed unmeasured devices). A request waits on every engine whose service time alone beats the best expected finish and takes the first to free.

## Tried and ruled out

Plain "first free lock wins" dispatch regressed real hardware: GPU + NPU replica gave 0.198 req/s vs 0.291 on GPU alone (Core Ultra 7 265U), because slow devices took work the GPU would finish sooner and shared power/bandwidth slowed the GPU. Splitting one generation across devices is also out: cumulative AUTO rejects GenAI's stateful pipeline and HETERO:GPU,CPU was no faster.

## Watch out

Throughput benchmarks with lock-step rounds (wait for all N, then send N more) hide replica gains behind the slowest device; use closed-loop workers. Hardware numbers drift with laptop thermals, so interleave or repeat configs before concluding. The NPU replica needs an NPU-compatible INT4 export whose `.ovllm-load-profile.json` model_id/source_model match the catalog entry.
