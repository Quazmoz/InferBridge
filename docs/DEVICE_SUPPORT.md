# Device Support Notes

InferBridge supports Windows and Linux (x86_64: Ubuntu 22.04/24.04, Debian 12 and Fedora are
tested). Intel GPU and NPU execution on Linux has not yet been verified on physical hardware.

## Target Matrix

| Platform | CPU | GPU | NPU |
|---|---|---|---|
| Windows | Supported | Supported if OpenVINO sees it | Primary target with compatible Intel hardware/drivers |
| Ubuntu / Debian | Supported (CI-verified) | Driver-dependent; not yet hardware-verified | Driver-dependent; not yet hardware-verified |
| Fedora | Supported (CI-verified) | Driver-dependent; not yet hardware-verified | Driver-dependent; not yet hardware-verified |

## Device Discovery

Linux configuration defaults to **CPU**, retaining explicit device selections and
checking them against OpenVINO's inventory before loading. Windows retains its NPU
default. A CPU default is not a claim that every host or model is supported. See
the [Linux qualification table](LINUX.md#qualification) for what CI verifies, and
[Intel GPU and NPU setup](LINUX.md#intel-gpu-and-npu-setup) for drivers. On Linux,
`inferbridge doctor` checks drivers, device permissions and groups and prints fix commands.

Device visibility is ultimately determined by:

```bash
python -m app.server --check-devices
```

On Windows, you can use:

```powershell
.\start_server.bat --check-devices
```

On Linux, you can use:

```bash
inferbridge doctor               # installed app: drivers, permissions, fix commands
./start_server.sh --check-devices  # source checkout
```

If OpenVINO does not list a device, the app cannot use it. `lspci`, Device Manager, or other system tools can provide useful hints, but OpenVINO discovery is the source of truth for this server.

## Device Modes

The server passes device strings to OpenVINO GenAI. Accepted forms:

```text
CPU   GPU   GPU.0   NPU
AUTO                 AUTO:GPU,CPU        AUTO:NPU,GPU,CPU
AUTO:-CPU            AUTO:-GPU           (exclusions only; AUTO's default candidates minus these)
HETERO:GPU,CPU       MULTI:GPU,CPU  (deprecated, migrated to AUTO cumulative)
```

`AUTO:-<device>` (API and Benchmark Lab advanced expressions) excludes devices from AUTO's default candidates. It cannot be mixed with a priority list (`AUTO:GPU,-CPU` is refused) and only AUTO accepts it. Like plain AUTO it never uses the NPU, and excluding every candidate (for example `AUTO:-GPU,-CPU`) is classified unsupported.

### Combined device modes (experimental)

`app/device_modes.py` classifies every combined string per backend before a compile starts and `GET /v1/devices/modes` reports the result. An unsupported combination, an unavailable member or a hint that does not fit the mode is refused with `400` and a plain explanation; `allow_resource_risk: true` loads an *unsupported* combination anyway, at your own risk.

| Mode | Chat LLM | Vision (VLM) | Embedding / rerank | Notes |
|---|---|---|---|---|
| `AUTO`, `AUTO:GPU,CPU` | Supported | Supported | Supported | Picks the first listed device that compiles; one device at a time. Chat gets `PERFORMANCE_HINT=LATENCY` (override with `performance_hint`). |
| `AUTO:NPU,GPU,CPU` | Experimental | Unsupported | Supported | GenAI's NPU pipeline only runs for a direct `NPU` target (see facts). |
| `AUTO:…` + `performance_hint: CUMULATIVE_THROUGHPUT` (and old `MULTI:…`) | Unsupported with mixed CPU+GPU or NPU; experimental otherwise | Experimental, unsupported with NPU | Experimental | Copies the model to every member when supported. The AUTO plugin rejects stateful chat models in the mixed CPU+GPU pipeline. |
| `HETERO:GPU,CPU` | Experimental | Experimental | Experimental | Splits layers across devices. Chat may add `model_distribution: "pipeline_parallel"` for a model that does not fit GPU memory. |
| `HETERO:` with `NPU` | Unsupported | Unsupported | Unsupported | Not verified. |

#### Combine devices (builder)

The browser (**Combine** beside the Chat device picker) and the native app (**Combine devices…** under the Chat and Model library device pickers) build a combined target without typing an expression:

1. Tick the detected devices to use (two or three of CPU, GPU, NPU) and put them in order with **Move up / Move down**. AUTO tries the first device first; HETERO gives the first device the layers it supports.
2. Choose a mode: **AUTO priority**, **AUTO cumulative throughput** (`performance_hint: CUMULATIVE_THROUGHPUT`), **HETERO** or **HETERO pipeline-parallel** (`model_distribution: pipeline_parallel`). Every mode carries an Experimental badge and the engine's explanation.
3. **Use this target** adds it to the device picker; **Load** (or **Load / switch**) sends the device with its option.

Both clients ask `GET /v1/devices/modes?members=GPU,CPU` (two or three distinct members, `400` otherwise), which returns `builder.options[]` with `id`, `label`, `summary`, `device`, `performance_hint`, `model_distribution`, `experimental` and a `{support, reason}` verdict per backend kind. Modes the engine marks unsupported for the selected model stay visible but disabled with that reason; the clients never decide support themselves. Without `members` the report includes `builder_members` (detected devices) and a default builder for GPU,CPU.

KV cache precision stays **Auto only** for every combined mode (it is sent only to one direct CPU or GPU). The NPU coexistence rule for resident slots uses the resolved members: plain `AUTO` never counts as an NPU load, every expression that names `NPU` does, and an engine that reports its execution devices is judged by where it actually runs.

#### GPU memory suggestion

When the hardware advisor estimates that a chat model needs more memory than the GPU reports, but no more than the GPU plus free RAM, its evaluation carries `device_suggestion: {"device": "HETERO:GPU,CPU", "model_distribution": "pipeline_parallel", "experimental": true, "reason": …}` and an `info` warning (`gpu-memory-split`). The browser and native device summaries show "Suggested: HETERO:GPU,CPU pipeline-parallel (experimental)" and the Combine builder repeats it. It is never selected for you: choose HETERO pipeline-parallel in the builder to use it. No suggestion is made when the GPU does not report its memory.

When a combined mode fails to load, the model card offers **Load on GPU instead** (or **Load on CPU instead**) for the best single member, the error says InferBridge did not switch devices on its own, and the model's `device_fallback` field records the requested device and the offer for diagnostics.

#### Verified facts (2026-11-03)

Checked against the OpenVINO 2026 documentation, the OpenVINO / OpenVINO GenAI `releases/2026/2` sources, and the OpenVINO 2025.4.1 wheel (the newest one installable in the Linux/arm64 build sandbox; 2026.2.1 was not available there). Not yet re-run on Windows with 2026.2.1.

1. **MULTI is deprecated, not removed.** The docs list Multi-Device Execution under *Legacy features* ("new solution: Automatic Device Selection", its behaviour "covered by the CUMULATIVE_THROUGHPUT option"). The `releases/2026/2` build still registers `MULTI` as a device of the AUTO plugin, and on 2025.4.1 `Core().get_versions("MULTI")` reports `openvino_auto_plugin` and `MULTI:CPU` compiles. InferBridge migrates `MULTI:<list>` to `AUTO:<list>` with `PERFORMANCE_HINT=CUMULATIVE_THROUGHPUT` and logs a one-time notice. Sources: <https://docs.openvino.ai/2026/documentation/legacy-features.html>, <https://github.com/openvinotoolkit/openvino/blob/releases/2026/2/src/plugins/auto/CMakeLists.txt>.
2. **Plain AUTO never selects the NPU.** "NPU is currently excluded from the default priority list. To use it for inference, you need to specify it explicitly." Source: <https://docs.openvino.ai/2026/openvino-workflow/running-inference/inference-devices-and-modes/auto-device-selection.html>.
3. **AUTO's CPU startup acceleration does not help LLMs.** "For the models with stateful operations, CPU acceleration feature will also be disabled during model compilation." GenAI LLMs are stateful, so `ENABLE_STARTUP_FALLBACK` is not sent and first tokens do not arrive early on CPU while the GPU compiles. Same source.
4. **HETERO pipeline parallelism exists as a preview.** `MODEL_DISTRIBUTION_POLICY=PIPELINE_PARALLEL` is HETERO's only supported policy and splits a model that does not fit on the first device; the docs recommend at most one of iGPU or CPU, at the end of the list. Source: <https://docs.openvino.ai/2026/openvino-workflow/running-inference/inference-devices-and-modes/hetero-execution.html>.
5. **GenAI and combined devices.** `LLMPipeline` builds its static NPU pipeline only when the device is exactly `"NPU"` (`utils::is_npu_requested`); other strings use the paged-attention backend, which asserts "execution device is expected to be single CPU / single GPU / multi GPUs" and otherwise falls back to the stateful SDPA backend. `VLMPipeline` enables its NPU code path whenever the device string contains `NPU`. So NPU members cannot share a chat model with other devices, and HETERO:GPU,CPU or cumulative CPU+GPU runs chat on the slower stateful backend. Sources: `src/cpp/src/llm/pipeline.cpp`, `src/cpp/src/utils.cpp`, `src/cpp/src/continuous_batching/pipeline_impl.cpp`, `src/cpp/src/visual_language/pipeline.cpp` at <https://github.com/openvinotoolkit/openvino.genai/tree/releases/2026/2>.
6. **Where AUTO landed is not reported by GenAI.** `CompiledModel.get_property(ov::execution_devices)` works on a compiled model (verified on 2025.4.1), and GenAI reads it internally, but the Python `LLMPipeline` binding exposes no compiled model or `get_property` (`src/python/py_llm_pipeline.cpp`). InferBridge reports `execution_devices: null` today and fills it automatically if a future binding exposes the property; mock mode simulates it.

7. **AUTO exclusions.** The 2026 AUTO guide documents `AUTO:-CPU` ("Excluding Devices from Device Candidate List"). In the `releases/2026/2` auto plugin, an exclusion-only list starts from every available device, drops the excluded ones and skips the plugin's block list (`NPU` and non-Intel GPUs), so exclusions never add the NPU. Sources: the AUTO guide above, <https://github.com/openvinotoolkit/openvino/blob/releases/2026/2/src/plugins/auto/src/plugin.cpp> and `plugin_config.cpp` (`device_block_list`).

See the [Core Ultra example](#core-ultra-example) for measured combined-mode results. Use Benchmark Lab's **Compare combined modes** preset to measure your own model.

## Several Resident Models and the NPU

InferBridge keeps one chat, one embedding and one reranker model loaded at the same time (see [API contract](API_CONTRACT.md#resident-model-slots-local-extension)). Device rules for that:

- **One engine on the Intel NPU.** A load whose resolved device can use the NPU (`NPU`, `AUTO:NPU,GPU,CPU`, `HETERO:NPU,...`) is refused with `409` while another resident model already runs on a device that names the NPU. NPU contexts from two pipelines are not verified to coexist, so load the second model on CPU or GPU, or unload the other model first. `allow_resource_risk: true` overrides the refusal at your own risk.
- **Plain `AUTO` never uses the NPU.** OpenVINO excludes the NPU from AUTO's default list, so plain `AUTO` does not count as an NPU load. `AUTO:NPU,…`, `HETERO:NPU,…` and old `MULTI:NPU,…` do.
- **Embedding and reranker models default to CPU.** The native app loads them on CPU unless you pick a GPU, and never sends an NPU device for them. They are small, and on CPU they leave the NPU or GPU to the chat model.
- **Memory is estimated, not measured.** The preflight compares the hardware advisor's estimate for the new model with free RAM (keeping the larger of 2 GB or 15% in reserve before warning). GPU memory is only compared when the GPU reports its size. Watch memory after loading several models on a tight PC.
- None of these combinations has been exercised on Intel NPU hardware yet.

For mixed workloads, put chat on the fastest measured compatible device, then
place embedding and reranking on other devices if that improves total throughput.
Independent requests to different model IDs can overlap. Requests to the same
loaded chat model run one at a time on its device unless you add
[device replicas](#device-replicas-use-cpu-gpu-and-npu-together).
On integrated systems the processors can contend for memory bandwidth and power,
so adding CPU or GPU work can also hurt chat latency.

## Chat batching: one CPU or GPU copy, several requests

Batching helps when several chats, apps or agents send requests at once. Instead of
waiting for one reply to finish before starting the next, a CPU or GPU copy can
generate tokens for several replies together. It does not split a reply across
devices or make a single reply faster. The NPU still serves one request at a time.

- Start the server with `OV_LLM_CHAT_BATCH_SIZE=8` (PowerShell:
  `$env:OV_LLM_CHAT_BATCH_SIZE = '8'`) and load a text chat model on GPU. Use `1`
  or unset the setting to return to normal. Settings apply to newly started servers.
- **More devices** in both apps shows the capacity. Plain CPU or GPU copies can
  batch; vision, NPU, combined-device targets and loads with a draft model do not.
- Each batched copy uses extra RAM for one shared attention cache. Its size is
  based on the model and its context limit, and the server checks that it fits
  before loading. On the 0.6B model it uses a 1 GiB cache. The capacity is a
  maximum, not a guarantee that every chat can use its full context at once.
- Start with GPU alone. Adding a replica loads another copy of the weights;
  check throughput and memory before adding devices. An active request still
  blocks unload, even when the copy has room for more chats.

## Device replicas: use CPU, GPU and NPU together

One generation cannot be split across devices efficiently (mixed CPU+GPU
cumulative AUTO rejects GenAI's stateful pipeline, and HETERO layer splitting
was no faster in tests). Instead, InferBridge can load **extra copies of the
resident chat model** on other devices and send each request to the copy
**expected to finish it first**.

**In short**

| Question | Answer |
| --- | --- |
| Is one chat reply faster? | **No.** A reply always runs on one device. Replicas help when several requests arrive at once (several chats, users, agents or tools). |
| How much faster overall? | Up to the sum of the devices' speeds. On a Core Ultra 7 265U, NPU + GPU + CPU finished 3.3× more requests per second than NPU alone (see [results](#core-ultra-example)). |
| Does it take more memory? | **Yes, roughly one model's memory per copy.** Three devices ≈ 3× the model's weights plus each copy's KV cache. |
| Which models? | Text chat models only (not vision, embedding or reranker models). |
| How long do copies last? | Until the model is unloaded or the server restarts. They are rebuilt automatically after a device switch or context change. |

**Memory.** Each copy compiles its own weights and KV cache, so memory grows
with every device you add. On Intel Core Ultra PCs the GPU and NPU have no
separate VRAM: they share system RAM with the CPU, so every copy comes out of
the same pool. For example, a 0.6B INT4 model (≈0.5 GB) is fine on three
devices; a 7–8B INT4 model (≈4–5 GB each) on three devices needs 12–15 GB
free and may make a 16 GB laptop swap. Before building a copy, InferBridge
compares its memory estimate with free RAM and refuses the copy when it does
not fit. Both UIs show the estimate next to each device. Most of the gain
usually comes from the two fastest devices (NPU + GPU on the example PC), so
skip the CPU copy when memory is tight.

**Where to turn it on**

- **Web UI:** with a chat model loaded, open **More devices** next to the
  device picker, tick devices, select **Apply**. Each device shows its state
  (ready, answering, loading, could not load), requests served, measured
  tokens/s, and memory needed. The **Resident models** strip then shows the
  copies, for example `NPU · also on GPU (ready)`.
- **Windows app:** on **Model library**, the resident chat slot has
  **More devices…**. The dialog shows the same information, and the chat slot
  pill lists the copies the same way.
- **API:**

```powershell
# Chat model already loaded on, for example, the NPU
curl -X POST http://127.0.0.1:8000/v1/models/replicas -H "Content-Type: application/json" `
  -d '{"model": "qwen3-0.6b-int4", "devices": ["GPU", "CPU"]}'
curl "http://127.0.0.1:8000/v1/models/replicas?model=qwen3-0.6b-int4"
```

**How requests are routed**

- Copies build in the background. Requests keep flowing to the loaded engine
  meanwhile; a copy whose `state` is `ready` starts taking work immediately.
- Each request goes to the engine expected to finish it first: in-flight
  remainder plus queued work plus one generation, using speeds learned from
  real generations on each device (seeded from your latest benchmark). A
  request waits for a busy fast device rather than starting on a much slower
  free one, and spills to the slower device once the fast queue is long enough.
  Measured speeds include contention, so the split adapts when devices slow
  each other down. A lone request goes to the device measured fastest.
- On integrated systems the devices share memory bandwidth and power, so each
  device runs a little slower while others are busy; total throughput still
  rises.

**Rules and limits**

- Device switches, context changes and NPU stream recovery rebuild the copies
  for the new primary; unloading closes them, and is refused with `409` while
  a copy is still generating.
- The same converted model is used on every device. To include the NPU, use
  an NPU-compatible INT4 export (symmetric, ratio 1.0, group size 128 or -1);
  such exports also run on CPU and GPU.
- Only one engine may use the NPU. Copies are refused on the primary's own
  device, on an NPU already in use, and when the memory estimate exceeds
  free RAM. Refusals appear as `state: "error"` with a `message`.
- At most four extra copies, each on a single device (`CPU`, `GPU`, `GPU.1`,
  `NPU`); combined targets such as `AUTO:` or `HETERO:` are not accepted.

**When not to use it:** one person chatting at a time, a model that barely
fits in memory, or a PC on battery where extra devices cost power for little
benefit.

## Hardware Benchmarking

Use the benchmark feature to measure a converted catalog model on your own machine before choosing a default device:

```powershell
python -m app.server --benchmark --benchmark-model tinyllama-1.1b-chat-fp16 --benchmark-devices CPU,GPU,NPU,AUTO
```

Composite device strings contain commas, so use semicolons when listing several targets:

```powershell
python -m app.server --benchmark --benchmark-model tinyllama-1.1b-chat-fp16 --benchmark-devices "CPU;GPU;NPU;AUTO;AUTO:NPU,GPU,CPU"
```

You can also run the standalone module:

```powershell
python -m runtime.benchmark_runner --benchmark-model tinyllama-1.1b-chat-fp16 --benchmark-devices "CPU;AUTO:NPU,GPU,CPU"
```

The API and web UI expose the same runner:

```text
POST   /v1/benchmarks/run
GET    /v1/benchmarks
GET    /v1/benchmarks/latest
DELETE /v1/benchmarks
```

Results are saved under `benchmark/results/benchmarks.json` by default and that directory is gitignored. Set `OV_LLM_BENCHMARK_RESULTS` to move the JSON file.

The recommendation score prefers successful runs, lower first-token latency, higher tokens/sec, lower total latency, and reasonable load time. Treat it as a practical local hint, not a hardware guarantee. `AUTO`, `MULTI`, and `HETERO` are routing modes; they are not guaranteed to beat a direct `CPU`, `GPU`, or `NPU` target for every model or prompt.

Use the [concurrent-request benchmark](BENCHMARK_LAB.md#compare-concurrent-requests)
to compare separate pipelines on direct devices against the same number of
requests on a single device. It does not change the app's load policy.

### Core Ultra example

On a Windows 11 Core Ultra 7 265U (Intel Graphics and Intel AI Boost,
OpenVINO and GenAI 2026.2.1), three warm 24-token requests on separate
CPU, GPU and NPU pipelines completed at **1.08 requests/s**, compared with
**0.35** in series on the NPU, **0.59** on the CPU and **0.80** on the GPU
(three measured batches per configuration). The NPU used a separate
compatible Qwen3 0.6B INT4 export. In a two-request test, CPU+GPU
delivered **0.95 requests/s** versus **0.99** on GPU alone. A one-batch
pilot also showed that all three were slightly slower than CPU alone that
time. These are short standalone tests, not evidence that pooling makes
an individual chat faster or improves power efficiency.

In a separate two-run single-request probe, direct GPU achieved **20.39 tok/s**
and `HETERO:GPU,CPU` achieved **21.23 tok/s**, but HETERO took **23.4 s** to
load versus **5.1 s** for the GPU. `AUTO:GPU,CPU` achieved **15.96 tok/s**.
Mixed CPU+GPU cumulative AUTO failed to compile: the AUTO plugin rejects
the stateful pipeline used by GenAI on that configuration. The small HETERO
throughput difference is not a reason to switch by default.

Through the app server with [device replicas](#device-replicas-use-cpu-gpu-and-npu-together)
(same machine, the NPU-compatible Qwen3 0.6B INT4 export on every device,
3 concurrent clients each sending 3 chats of 96 tokens, one warm-up):

| Chat model setup | Requests/s | Mean latency |
|---|---|---|
| NPU only | 0.113 | 23.8 s |
| NPU + GPU replica | 0.319 | 8.9 s |
| NPU + GPU + CPU replicas | 0.374 | 7.3 s |
| GPU only | 0.272 | 9.7 s |
| GPU + NPU replica | 0.277 | 10.0 s |
| GPU + NPU + CPU replicas | 0.374 | 7.4 s |

All three devices delivered 3.3× the NPU-only throughput and 1.4× the GPU-only
throughput. With a GPU primary, the dispatcher learned that the NPU was slower
than waiting for the GPU under contention and sent most overflow to the CPU.
This is one short run on a 15 W laptop; thermal state changes the numbers.

### Phase 1: continuous batching on the Core Ultra 7 265U

Same Qwen3 0.6B INT4 export and GenAI 2026.2.1, through the app's streaming
HTTP API. Each client sent its next chat as soon as the previous one finished.
Tests used 64 output tokens, one warm-up, and two runs per cell (ascending then
descending worker count). Clients started new requests for eight seconds, then
finished all outstanding requests; throughput includes that drain time. Compare
rows in this table directly. The older baseline above used 96 tokens and three
clients, so its numbers are context, not the denominator for these speedups.

| Chat setup | 1 client req/s | 2 clients req/s | 4 clients req/s | 8 clients req/s | Mean latency at 8 (s) | At 8: working set / shared GPU memory (MiB) |
|---|---:|---:|---:|---:|---:|---:|
| GPU, no batching | 0.46–0.63 | 0.46–0.66 | 0.48–0.65 | 0.45–0.57 | 14.0–17.7 | 951 / 571 |
| GPU + NPU, no batching | 0.45–0.48 | 0.34–0.35 | 0.22–0.53 | 0.27–0.36 | 18.1–28.5 | 3,111 / 2,452 |
| GPU + NPU + CPU, no batching | 0.36–0.43 | 0.30–0.39 | 0.35–0.41 | 0.28–0.35 | 20.4–20.5 | 3,718 / 2,452 |
| **GPU batched** | 0.48–0.62 | 0.78–1.02 | 1.00–1.24 | **1.62–1.82** | **4.4–4.9** | 1,982 / 1,599 |
| GPU batched + NPU | 0.41–0.48 | 0.60–0.73 | 0.95–1.10 | 1.41–1.82 | 4.4–5.7 | 3,434 / 2,827 |
| GPU batched + NPU + CPU batched | 0.26–0.59 | 0.73–0.87 | 0.94–1.00 | 0.98–1.41 | 5.6–8.0 | 4,929 / 3,474 |

Memory uses the highest sampled value for each counter, not a lifetime peak.
Do not add the two columns together: Windows can account for shared allocations
in both. GPU batching cost about 1 GiB more than the same GPU engine without
batching. **For this model on this PC, start with batched GPU alone if serving
several clients.** At eight clients it was about 2.8–4.1× as fast as unbatched
GPU alone. The extra NPU copy took memory and served no requests in the matched
batched GPU + NPU run. Adding both replicas did not beat batched GPU alone.
One client saw no consistent win, so batching stays off by default.

With three clients sending three 96-token chats each, batched GPU delivered
**0.64–0.68 requests/s** at **4.43–4.65 s** mean latency in two runs
(1,956 MiB working set / 1,577 MiB shared GPU memory). That compares with
0.374 requests/s and 7.3 s for the earlier three-device replica baseline.
In a CPU-only comparison at four clients and 64 tokens, batching raised
throughput from **0.25–0.38** to **0.76–0.90 requests/s**, with sampled working
set rising from 1,004 to 1,131 MiB and shared GPU memory staying at 3 MiB.

### Phase 2: cross-device draft decoding

Draft decoding tries to finish **one reply** faster by having another model
guess tokens. It needs a smaller model with the same tokenizer and memory for
that model. The probe below tested device compatibility with the same Qwen3
0.6B weights on both sides: the matching 1.7B target download did not complete.
It is a GenAI-only probe, not a performance result for a larger target or an
app-server benchmark. Numbers are warm results at 96 output tokens.

| GPU target | Time to first token (ms) | Output tok/s | Working set (MiB) |
|---|---:|---:|---:|
| GPU alone, automatic GPU cache precision | 104–133 | 34.0–36.0 | 1,302 |
| CPU draft, automatic GPU cache precision | 64–97 | 22.3–31.6 | up to 2,144 |
| NPU draft, automatic GPU cache precision | Rejected GPU state access with cache compression | — | — |
| GPU alone, FP16 GPU cache | 45–66 | 50.2–52.5 | up to 1,458 |
| NPU draft, FP16 GPU cache | 187 | 7.7–8.0 | up to 4,554 |

On the repeat that captured acceptance counters, the CPU draft produced
70–71 accepted tokens out of 96–97 proposed per warm reply (72–74%). The NPU
draft accepted 61 of 126 (48%). A CPU draft sometimes showed text sooner but
finished the same-size reply more slowly; an NPU draft needed the explicit
FP16 cache and was much slower. Cross-device drafting is not exposed in the
app without a verified win with a smaller, matching draft.

### Phase 3: chat alongside embeddings and reranking

| Workload | Evidence | Placement decision |
|---|---|---|
| GPU chat + CPU embeddings + CPU reranking | Not measured: the converted embedding and reranking weight downloads did not complete. | Keep the existing device choices and advisor behavior. |

The built-in BGE embedding and reranker entries already recommend CPU in the
Model Library. For an API-only test, request CPU explicitly when loading those
slots and GPU for chat; omitting the device uses the server's configured
default. There is no measured claim here that serving all three workloads
together leaves chat throughput unchanged.

In mock mode, benchmark results validate the server/UI flow only. Rerun on Windows with OpenVINO and converted model files for a real hardware recommendation. Ubuntu and Fedora remain experimental; validate CPU first, then test GPU/NPU only after OpenVINO lists those devices.
