# InferBridge

**Your hardware. Your models. Your local AI API.**

InferBridge is an open-source local AI workstation and inference server powered by **OpenVINO GenAI**. Chat with local language and vision models, explore Intel CPU/GPU/NPU acceleration, manage models and context windows, and connect applications through an OpenAI-compatible API.

[![Latest GitHub stable release](https://img.shields.io/github/v/release/Quazmoz/InferBridge?label=GitHub%20stable)](https://github.com/Quazmoz/InferBridge/releases/latest)
[![MIT license](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Windows x64](https://img.shields.io/badge/Windows-x64-0078D4)](docs/WINDOWS.md)
[![Linux x86_64 development](https://img.shields.io/badge/Linux-x86__64%20dev-FCC624)](docs/LINUX.md)
[![OpenVINO GenAI](https://img.shields.io/badge/Inference-OpenVINO%20GenAI-0068B5)](docs/DEVICE_SUPPORT.md)

**[Windows stable download](https://github.com/Quazmoz/InferBridge/releases/latest) · [Windows preview builds](https://github.com/Quazmoz/InferBridge/releases) · [Linux development downloads](#linux-development-downloads) · [Quickstart](QUICKSTART.md) · [API reference](docs/API_CONTRACT.md)**

> This README describes the `dev` branch. The published stable Windows binaries are browser-first; the native Windows screenshots show the newer development experience. Check [download and release status](#download-and-release-status) before selecting a build.

![InferBridge native Windows chat with model and device controls and live inference statistics](screenshots/native_chat.png)

## Why InferBridge?

- **Local inference:** run compatible models on your machine without a cloud inference account or per-token cloud charges. Model downloads, licenses and optional integrations have their own requirements.
- **Intel hardware control:** discover CPU, GPU and NPU targets, compare measurements and distinguish requested devices from actual engine-reported execution.
- **Complete model workflow:** find, import, download, convert, validate, load, unload and recover models without assembling runtime tools yourself.
- **One engine, multiple clients:** a native WinUI 3 Windows application, a local browser UI and a shared FastAPI server for scripts, coding assistants and home-lab workflows.
- **Local AI building blocks:** chat, vision, embeddings and reranking, with independent resident model slots for generation, embeddings and reranking on `dev`.

No Docker, Electron, WebView2-based primary UI or Node frontend build is required. OpenVINO GenAI remains the inference runtime; InferBridge is independent and is not an Intel product or endorsement.

## Contents

- [Download and release status](#download-and-release-status)
- [Get started](#get-started)
- [Hardware and platform support](#hardware-and-platform-support)
- [Capabilities](#capabilities)
- [Connect your applications](#connect-your-applications)
- [Architecture](#architecture)
- [Security and local data](#security-and-local-data)
- [Documentation](#documentation)
- [Development and verification](#development-and-verification)
- [Contributing and support](#contributing-and-support)

<a name="project-and-release-status"></a>
<a name="installation-options"></a>

## Download and release status

Release snapshot (December 10, 2026): the source version is `1.1.1-dev.1` ([version metadata](app/version.py)); GitHub's latest stable release is `v1.0.0`. Check [Releases](https://github.com/Quazmoz/InferBridge/releases) for newer downloads.

| Channel | Availability | Experience |
| --- | --- | --- |
| **Stable Windows x64** | [GitHub v1.0.0](https://github.com/Quazmoz/InferBridge/releases/tag/v1.0.0) | Browser-first installer and portable ZIP. |
| **Windows preview** | [v1.1.1-dev.1](https://github.com/Quazmoz/InferBridge/releases/tag/v1.1.1-dev.1) / [v1.1.1-beta.1](https://github.com/Quazmoz/InferBridge/releases/tag/v1.1.1-beta.1) | Native-first evaluation builds; not stable releases. |
| **Microsoft Store** | [Product 9PJ0NSD01070](https://apps.microsoft.com/detail/9PJ0NSD01070) | Intended native-first distribution; publication and certification are not confirmed. |
| **Linux x86_64** | [Development workflow artifacts](https://github.com/Quazmoz/InferBridge/actions/workflows/linux-distribution.yml) | Browser UI, private runtime, portable tarball and distribution packages. Choose a successful `dev` run. |
| **Source** | [Current development tree](https://github.com/Quazmoz/InferBridge/tree/dev) | Latest implementation; not equivalent to any previously published or qualified binary. |

<a name="windows-installer"></a>
<a name="portable-zip"></a>

### Windows installer and portable ZIP

For the published stable **1.0.0** release:

- [Download Windows x64 installer (.exe)](https://github.com/Quazmoz/InferBridge/releases/download/v1.0.0/InferBridge-1.0.0-windows-x64-installer.exe)
- [Download Windows x64 portable ZIP](https://github.com/Quazmoz/InferBridge/releases/download/v1.0.0/InferBridge-1.0.0-windows-x64-portable.zip)
- [SHA-256 checksums](https://github.com/Quazmoz/InferBridge/releases/download/v1.0.0/InferBridge-1.0.0-checksums.txt)

The installer is per-user and normally installs to `%LOCALAPPDATA%\Programs\InferBridge`. For portable use, extract the **entire** ZIP to a writable directory. Open `InferBridge.exe` in 1.0.0; it starts the browser experience. Native-first builds launch the WinUI client from the Start Menu or `native\InferBridge.Native.exe`; their root executable also forwards an argument-free launch to the native client.

GitHub Windows downloads are currently unsigned. Windows may report an unknown publisher or display SmartScreen warnings. Compare your download against the corresponding release's checksum file before running it:

```powershell
Get-FileHash .\InferBridge-1.0.0-windows-x64-installer.exe -Algorithm SHA256
```

A matching checksum checks integrity; it is not a publisher signature. See [installer](docs/INSTALLER.md), [portable package](docs/PORTABLE.md) and [code signing](docs/CODE_SIGNING.md).

### Microsoft Store

The 1.1.0 source baseline introduced native-first packaging, but it is not the latest published stable GitHub binary. Store certification on October 30, 2026 failed on launch and age-rating requirements. A subsequent development MSIX passed installed smoke testing and Windows App Certification Kit (WACK) on Windows Server 2022 ([run 43574626614](https://github.com/Quazmoz/InferBridge/actions/runs/43574626614)); two optional findings remained. This is not Store approval or Windows 11 hardware certification.

See [Store packaging and certification](docs/MICROSOFT_STORE.md) for the fix, evidence and outstanding candidate checks. When published, the Store edition uses Store-managed updates.

<a name="linux-x86_64-development-download"></a>
<a name="experimental-linux"></a>

### Linux development downloads

Download the `InferBridge-linux-x86_64-development` artifact from a successful [Linux distribution workflow](https://github.com/Quazmoz/InferBridge/actions/workflows/linux-distribution.yml) run on `dev` (GitHub sign-in required; artifacts expire). Unzip it, verify the included SHA-256 checksums and choose the appropriate package. The packages bundle a private Python runtime and OpenVINO dependencies. Artifact retention is seven days; do not assume the most recent run succeeded or that an older artifact is still available.

| Format | Installation |
| --- | --- |
| `.deb` | Ubuntu / Debian: `sudo apt install ./<package>.deb` |
| `.rpm` | Fedora: `sudo dnf install ./<package>.rpm` |
| Portable `.tar.gz` | Extract and run `./InferBridge`; no administrator rights needed for the application itself. |

Replace `<package>` with the downloaded filename. In the extracted artifact directory, verify the checksum file before installing or extracting the selected archive:

```bash
sha256sum -c InferBridge-*-linux-SHA256SUMS.txt
```

Launch installed packages with `inferbridge`. The portable launcher supports `./InferBridge install` for per-user menu entries. Stop the installed application with `inferbridge stop` or the Quit menu entry. Required host libraries and driver setup are in the [Linux guide](docs/LINUX.md).

<a name="download-install-choose-a-model-and-chat"></a>

## Get started

### First launch

1. Open InferBridge and review the hardware scan in System Doctor or the onboarding wizard.
2. Start with a small catalog model on **CPU** to establish a working baseline, then try a detected GPU or NPU.
3. Review the model license, download size, free disk space and compatibility warnings. Model weights are downloaded separately.
4. Allow preparation to download, convert if needed, validate, compile and load the model. First preparation can take considerable time and temporary storage.
5. Send a prompt in Chat. Use Benchmark Lab to compare device/model configurations and Local API to connect external clients.

See the [first-run guide](docs/FIRST_RUN.md). Gated models require accepted Hugging Face terms and an appropriate access token.

### Starter models

These IDs are present in the development catalog. Start with a small model; a catalog entry is not a guarantee of hardware compatibility.

| Model ID | Role | Starting point |
| --- | --- | --- |
| `tinyllama-1.1b-chat-fp16` | Chat | Small FP16 validation model; CPU for an initial baseline. |
| `tinyllama-1.1b-chat-int4` | Chat | Compact INT4 alternative; check NPU artifact compatibility before targeting NPU. |
| `bge-small-en-v1.5` | Embeddings | CPU baseline for English semantic search. |
| `bge-reranker-base` | Reranking | CPU baseline for ranking retrieved text. |

See the [catalog](models.json), [model library](docs/MODEL_LIBRARY.md) and [reranker guide](docs/RERANK.md). Load the embedding or reranker role separately from the chat model; one resident model per role does not imply all three fit in memory or can share the NPU.

<a name="source-setup-on-windows"></a>

### Run from source

These instructions target `dev`. For stable 1.0.0 use the [release tag](https://github.com/Quazmoz/InferBridge/tree/v1.0.0) and its matching instructions. Source setup starts the browser UI/server; the native client has its own [build instructions](windows-native/README.md).

**Windows (PowerShell)** — Windows 11 x64, Git and Python 3.11–3.14:

```powershell
git clone --branch dev https://github.com/Quazmoz/InferBridge.git
cd InferBridge
.\setup.bat
.\start_server.bat --mock
```

**Linux (Bash)** — install Git, Python and distribution prerequisites ([Ubuntu](docs/UBUNTU.md) / [Fedora](docs/FEDORA.md)):

```bash
git clone --branch dev https://github.com/Quazmoz/InferBridge.git
cd InferBridge
chmod +x setup.sh start_server.sh setup/*.sh setup/linux/*.sh
./setup.sh --minimal
./start_server.sh --mock
```

Open `http://127.0.0.1:8000` (or the URL printed by the server). Mock mode exercises API and UI behavior without real model inference; it is not a hardware benchmark. Stop the mock server before starting the real server.

Discover devices and run a small real model on Windows:

```powershell
.\start_server.bat --check-devices
.\start_server.bat --model tinyllama-1.1b-chat-fp16 --device CPU --auto-convert
```

For real Linux inference, install conversion dependencies if needed:

```bash
./setup.sh
./start_server.sh --check-devices
./setup/linux/convert_model.sh --id tinyllama-1.1b-chat-fp16
./start_server.sh --model tinyllama-1.1b-chat-fp16 --device CPU
```

See [Quickstart](QUICKSTART.md) for complete setup, gated access and troubleshooting.

## Hardware and platform support

| Platform / target | Status on the development tree |
| --- | --- |
| Windows 11 x64 / Intel CPU | Primary platform; useful baseline for isolating model and driver issues. |
| Windows / Intel GPU | Supported when exposed by OpenVINO and compatible with the model and driver. |
| Windows / Intel NPU | Primary acceleration target on compatible Intel systems; model, quantization, context and driver constraints apply. |
| Linux x86_64 / CPU | Package/source qualification and bounded real CPU inference in CI; Ubuntu 22.04/24.04, Debian 12 and Fedora 44 tested. |
| Linux / Intel GPU or NPU | Driver- and permission-dependent; no retained physical GPU/NPU certification. |
| macOS, ARM64, NVIDIA CUDA, AMD GPU backends | Not supported real-inference distribution targets. Mock development is separate. |

Linux binaries require glibc 2.35 or newer; Alpine/musl is unsupported. Linux CPU inference does not require an Intel processor (the CI CPU probe ran on AMD EPYC). RAM and disk needs depend on the model, precision, context size and conversion workflow; use the hardware advisor rather than assuming a universal minimum.

<a name="device-behavior"></a>

### Choose a device

| Device expression | Behavior |
| --- | --- |
| `CPU` | Direct CPU execution. |
| `GPU` / `GPU.0` | Direct OpenVINO-visible GPU execution. |
| `NPU` | Direct NPU execution; no silent CPU fallback on failure. |
| `AUTO` / `AUTO:GPU,CPU` | Select a compatible device; plain AUTO excludes NPU. |
| `AUTO:NPU,GPU,CPU` | Experimental for chat; unsupported for vision. Direct NPU is needed for the optimized GenAI LLM NPU pipeline. |
| `HETERO:GPU,CPU` | Experimental layer distribution. HETERO with NPU is unsupported. |
| `AUTO:GPU,CPU` with cumulative throughput | Experimental model replication, not a guarantee of faster single-chat inference. Legacy MULTI choices migrate to cumulative AUTO. |

**Using CPU, GPU and NPU together.** With a chat model loaded, open **More devices** (web UI, next to the device picker) or **More devices…** (Windows app, chat slot on Model library) and tick extra devices. InferBridge loads a full copy of the chat model on each one and sends every request to the copy expected to finish it first. What to expect:

- **More requests per minute, not a faster single reply.** One reply always runs on one device. The gain appears when several chats, apps or agents send requests at once. On a Core Ultra 7 265U, NPU + GPU + CPU served 3.3× the requests per second of NPU alone.
- **Each copy costs about the model's memory again.** Three devices ≈ 3× the model in RAM. On Core Ultra PCs the GPU and NPU share system RAM, so small models fit easily but 7–8B models on three devices can exhaust a 16 GB laptop. Copies that do not fit are refused, and both UIs show the memory each device needs.
- Only one engine can use the NPU, copies are for text chat models only, and they last until the model is unloaded or the server restarts.

Details: [Device replicas](docs/DEVICE_SUPPORT.md#device-replicas-use-cpu-gpu-and-npu-together).

**Chat batching (optional).** To serve several chats with one CPU or GPU copy, set
`OV_LLM_CHAT_BATCH_SIZE` to `2`–`8` before starting the server. It is off by default:
it can finish more requests per minute, but does not speed up a single reply. It
allocates extra RAM for a shared cache, not another model copy. **More devices** in
both apps shows the number of chats each copy can handle at once.

Discover actual targets using System Doctor, `--check-devices` or `GET /v1/devices`. Use the device-combination builder or `GET /v1/devices/modes` for backend-specific capability checks. Device discovery, compilation and measured execution are distinct evidence levels.

### Context, memory and quantization

The per-model context editor on `dev` supports presets and custom values within validated model/runtime bounds, memory estimates and trial warnings above conservative recommendations. Explicit FP16, INT8 and INT4 KV-cache settings are available for direct CPU/GPU targets; NPU and combined targets use automatic KV-cache precision. Larger NPU contexts may require expensive recompilation and more memory. Model-weight quantization is separate from KV-cache precision. The context editor has a hard cap of 262,144 tokens and also respects known model architecture limits; neither is a promise that the hardware can run at that size. Older or unverified INT4 artifacts may be rejected on direct NPU loads; use the documented recovery/reconversion flow or choose a compatible CPU/GPU target.

Start with recommended settings; increase context incrementally and benchmark on your hardware. Never advertise a context window to an agent that the loaded model cannot actually serve.

Read [Device support](docs/DEVICE_SUPPORT.md), [Context and memory](docs/CONTEXT_AND_MEMORY.md), [Quantization](docs/QUANTIZATION.md) and [Compatibility matrix](docs/COMPATIBILITY_MATRIX.md).

<a name="implemented-capabilities"></a>

## Capabilities

This describes the current source tree, not a promise that every feature exists in older downloads or every model/backend pairing works.

| Area | What InferBridge provides |
| --- | --- |
| Chat and vision | Streaming, system prompts, generation settings, safe Markdown, copyable code, cancellation, conversation management and capability-gated image inputs. |
| Model library | Curated and custom Hugging Face models, verified evidence, model roles, import, conversion and gated access. |
| Model lifecycle | Transactional preparation, progress, cancellation, recovery, validated artifacts, serialized operations and rollback-safe replacement. |
| Context manager | Tokenizer-backed prompt preflight where available, omitted-turn visibility, output budgets and per-model context configuration. |
| Local RAG components | Embeddings and Cohere/Jina-style reranking; independent resident chat, embedding and reranker slots with memory/conflict preflight. |
| Benchmark Lab | Local measurements of time to first token, generation throughput and device/model comparisons. |
| System Doctor and storage | Runtime/device discovery, hardware advice, operations monitoring, diagnostics, model/cache inventory and confirmed cleanup. |
| Local API | Live endpoint and loaded-model discovery, self-test, client setup guides and supported native one-click integrations. |
| Desktop operation | Windows tray, native WinUI, browser UI, health probes, authenticated LAN settings and controlled shutdown. |
| Shared PCs | Pair other InferBridge PCs, route work by learned expected finish time, and pin HTTPS certificates for encrypted peer traffic ([details](docs/MULTI_NODE.md)). |

<a name="visual-preview"></a>
<a name="video-walkthrough"></a>

### Screenshots and walkthrough

Native Windows UI (development builds):

| Model library | System Doctor |
| --- | --- |
| ![Native model library](screenshots/native_models.png) | ![Native system diagnostics](screenshots/native_doctor.png) |

![Native Local API connection hub](screenshots/native_api.png)

<details>
<summary>Browser UI — Windows stable, Linux and source-server experience</summary>

![Browser chat](screenshots/chat_preview.png)
![Browser System Doctor](screenshots/system_doctor.png)
![Browser settings](screenshots/settings_preview.png)
![First-run onboarding](screenshots/empty_state.png)
![Light theme](screenshots/light_theme.png)
![Responsive browser layout](screenshots/responsive_preview.png)

</details>

[![Video walkthrough: Run Local LLMs on Intel NPU with OpenVINO](https://img.youtube.com/vi/rya6rJhkQrw/0.jpg)](https://www.youtube.com/watch?v=rya6rJhkQrw)

[Watch: Run Local LLMs on Intel NPU with OpenVINO](https://www.youtube.com/watch?v=rya6rJhkQrw) — an earlier walkthrough of the workflow that became InferBridge, not a demonstration of the latest native UI.

## Connect your applications

InferBridge implements a practical subset of the OpenAI API plus local management endpoints. It is not a complete substitute for every OpenAI service or model capability. Function-tool compatibility and structured output are model/runtime dependent; tool execution belongs to the client, and accepting a schema does not guarantee strict conformance. Validate generated arguments and outputs before use.

Open **Local API** in the native app or **Generation Settings → Local API** in the browser. Copy the active Base URL (including `/v1`), exact loaded model ID and API-key settings. A typical local Base URL is `http://127.0.0.1:8000/v1`, but packaged builds may select another port.

### First API request

Start InferBridge and load a generation model. This PowerShell example targets the source-server default and the TinyLlama model from the quickstart:

```powershell
$base = "http://127.0.0.1:8000/v1"
$headers = @{}
if ($env:INFERBRIDGE_API_KEY) {
    $headers["Authorization"] = "Bearer $env:INFERBRIDGE_API_KEY"
}

Invoke-RestMethod -Uri "$base/models" -Headers $headers

$body = @{
    model = "tinyllama-1.1b-chat-fp16"
    messages = @(@{ role = "user"; content = "Explain local AI in one sentence." })
    max_tokens = 64
    stream = $false
} | ConvertTo-Json -Depth 5

$response = Invoke-RestMethod -Method Post -Uri "$base/chat/completions" -Headers $headers -ContentType "application/json" -Body $body
$response.choices[0].message.content
```

Use the actual endpoint and loaded model ID from Local API. If authentication is enabled, set `INFERBRIDGE_API_KEY` in your client session to the configured key (this example's client variable, not a server setting).

### Python OpenAI SDK

In your client environment, install the OpenAI SDK with `python -m pip install openai`.

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url=os.getenv("INFERBRIDGE_BASE_URL", "http://127.0.0.1:8000/v1"),
    api_key=os.getenv("INFERBRIDGE_API_KEY", "not-required"),
    timeout=120.0,
    max_retries=0,
)

stream = client.chat.completions.create(
    model=os.getenv("INFERBRIDGE_MODEL", "tinyllama-1.1b-chat-fp16"),
    messages=[{"role": "user", "content": "Explain local AI in one sentence."}],
    max_tokens=64,
    stream=True,
)

for chunk in stream:
    if chunk.choices:
        print(chunk.choices[0].delta.content or "", end="", flush=True)
print()
```

The non-empty `not-required` value is only a placeholder for an unauthenticated loopback server. Use the actual configured key for protected endpoints. Never commit credentials.

<a name="api-overview"></a>

### Integrations and API surface

| Client / workflow | Getting connected |
| --- | --- |
| Open WebUI / n8n | [External client integrations](docs/INTEGRATIONS.md) and [Open WebUI setup](OPENWEBUI.md). |
| Continue / GitHub Copilot CLI | [Connect a tool](docs/CONNECTION_HUB.md#connect-a-tool) offers native one-click configuration for supported editions. |
| VS Code Copilot Chat / Copilot app / Cline / Zoo Code | Guided custom-provider setup via [Local Connection Hub](docs/CONNECTION_HUB.md). |
| Hermes Agent | [Hermes guide](docs/HERMES.md); API transport alone does not satisfy agent context and tool-calling requirements. |
| RAG and custom applications | [Embeddings and slots](docs/API_CONTRACT.md), [reranking](docs/RERANK.md) and the SDK example above. |

Compatibility depends on the selected model, API features, context budget, client version and authentication. A connection self-test does not establish successful agentic coding or external client end-to-end validation.

| Method | Endpoint | Purpose |
| --- | --- | --- |
| GET | `/health`, `/health/live`, `/health/ready` | Runtime, liveness and readiness |
| GET | `/v1/models` | OpenAI-style model discovery |
| POST | `/v1/chat/completions` | Streaming or non-streaming chat |
| POST | `/v1/messages` | Anthropic-compatible Messages API subset |
| POST | `/v1/responses` | Responses API subset |
| GET | `/metrics` | Authenticated Prometheus request metrics |
| POST | `/v1/embeddings` | Embedding generation |
| POST | `/v1/rerank` | Local reranking (Cohere/Jina-style extension) |
| GET | `/v1/models/slots` | Resident models and memory preflight |
| GET / POST | `/v1/models/replicas` | Chat-model copies on other devices for concurrent requests |
| GET / POST | `/v1/cluster/*` | Shared PCs: pairing, discovery and remote models (local UI) |
| POST | `/v1/chat/context-budget` | Prompt and output budget preflight |
| GET / POST | `/v1/models/context` | Per-model context configuration |
| GET | `/v1/devices`, `/v1/devices/modes` | Hardware and device-mode discovery |
| POST | `/v1/models/load`, `/v1/models/unload` | Model lifecycle |
| POST | `/v1/benchmarks/run` | Hardware benchmark |

Full schemas, management routes, supported parameters, authentication and error behavior are in the [API contract](docs/API_CONTRACT.md).

## Architecture

```mermaid
flowchart LR
    Native["Windows native UI (C# / WinUI 3)"] --> API["Local FastAPI engine"]
    Browser["Browser UI (Windows / Linux)"] --> API
    Clients["External API clients"] --> API
    API --> Lifecycle["Model lifecycle and context"]
    API --> Runtime["OpenVINO GenAI"]
    Lifecycle --> Runtime
    Lifecycle --> Data["Local models, caches and settings"]
    Runtime --> CPU["CPU"]
    Runtime --> GPU["Intel GPU"]
    Runtime --> NPU["Intel NPU"]
```

The native and browser UIs share the Python engine. Model state, credentials, inference and lifecycle operations remain backend-owned. The native client communicates over verified loopback HTTP; it does not embed the browser or implement a second inference engine.

| Directory | Responsibility |
| --- | --- |
| [`app/`](app/) | FastAPI, model orchestration, device support, diagnostics and desktop controller |
| [`runtime/`](runtime/) | OpenVINO inference and mock runtime implementations |
| [`web/`](web/) | Browser UI assets composed with backend UI modules |
| [`windows-native/`](windows-native/) | C# / WinUI 3 app and native contract tests |
| [`setup/`](setup/) / [`packaging/`](packaging/) / [`scripts/`](scripts/) | Setup, distribution, release and verification tooling |
| [`tests/`](tests/) / [`browser_tests/`](browser_tests/) | Python, API and browser regression coverage |

See [Desktop architecture](docs/DESKTOP_ARCHITECTURE.md), [native parity](docs/NATIVE_FEATURE_PARITY.md) and [browser architecture](docs/BROWSER_UI_ARCHITECTURE.md) for implementation details and intentional differences.

<a name="security-and-privacy"></a>

## Security and local data

- The server binds to `127.0.0.1` by default. Deliberate LAN access requires authentication; restrict it with the host firewall and use a trusted private network. Do not expose InferBridge directly to the public internet. See [LAN access](docs/LAN_ACCESS.md).
- API authentication, explicit CORS origins, request-size limits and configurable rate limits provide local safeguards. API keys are not returned by connection metadata.
- Hugging Face credentials use Windows DPAPI on Windows; remote model code is disabled by default unless explicitly approved for a reviewed model. Review model licenses and provenance.
- Browser history stays in the browser; native saved conversation history is opt-in and local to the native client. There is no automatic history sync.
- Diagnostic exports are designed to exclude prompts, chat history, model weights and secrets. Review reports before sharing. See [Diagnostics](docs/DIAGNOSTICS.md).
- Model deletion and storage cleanup use managed paths and lifecycle checks; do not manually remove data during active operations.

<a name="data-paths-and-compatibility"></a>

### Data locations

| Distribution | Default mutable data |
| --- | --- |
| Windows installer | `%LOCALAPPDATA%\InferBridge` |
| Windows portable ZIP | `<portable directory>\data` |
| Microsoft Store package | `%USERPROFILE%\InferBridgeStoreData` |
| Linux | `$XDG_DATA_HOME/InferBridge` when absolute, otherwise `~/.local/share/InferBridge` |

Models, Hugging Face and compiled caches, logs, settings and benchmarks are separated. Normal upgrades preserve mutable data; consult the platform-specific uninstall guide before deleting it. Releases from v0.7.0 recognize legacy `OpenVINOWindowsLLM` paths without silently moving large model files. Legacy `OV_LLM_*` settings, `ov-llm` commands and the Python package name `openvino-windows-llm` remain supported.

### Fixed port for the installed Windows desktop application

For a source server, use launcher flags or `OV_LLM_*` environment variables (for example `OV_LLM_HOST=127.0.0.1`, `OV_LLM_PORT=8000`, `OV_LLM_DEVICE=CPU`; see [.env.example](.env.example)). For the packaged Windows tray/engine, fully quit the existing tray process before setting a fixed port:

```powershell
$env:OV_LLM_PORT = "8123"
& (Join-Path $env:LOCALAPPDATA "Programs\InferBridge\InferBridge.exe") --no-browser
```

The packaged engine honors `--port` over `OV_LLM_PORT`. Explicitly pinned ports fail if occupied; the default prefers 8000 and can fall back to another local port. A running instance retains its port. Setting `.env` beside the executable is not a substitute for configuring the launcher environment. Persistent user environment settings take effect in newly launched processes.

See [.env.example](.env.example), [Data paths](docs/DATA_PATHS.md), [Storage manager](docs/STORAGE_MANAGER.md) and [Upgrade and rollback](docs/UPGRADE_ROLLBACK.md).

## Documentation

| Topic | Guides |
| --- | --- |
| Installation and onboarding | [Quickstart](QUICKSTART.md) · [First run](docs/FIRST_RUN.md) · [Windows](docs/WINDOWS.md) · [Installer](docs/INSTALLER.md) · [Portable](docs/PORTABLE.md) · [Linux](docs/LINUX.md) · [Ubuntu](docs/UBUNTU.md) · [Fedora](docs/FEDORA.md) |
| Models and performance | [Model library](docs/MODEL_LIBRARY.md) · [Hardware advisor](docs/HARDWARE_ADVISOR.md) · [Device support](docs/DEVICE_SUPPORT.md) · [Benchmark Lab](docs/BENCHMARK_LAB.md) · [Context budget](docs/CONTEXT_BUDGET.md) · [Context and memory](docs/CONTEXT_AND_MEMORY.md) · [Quantization](docs/QUANTIZATION.md) · [Cancellation](docs/model-cancellation.md) · [Recovery](docs/MODEL_RECOVERY.md) |
| API and integrations | [API contract](docs/API_CONTRACT.md) · [Desktop API](docs/DESKTOP_API.md) · [Connection Hub](docs/CONNECTION_HUB.md) · [Integrations](docs/INTEGRATIONS.md) · [Open WebUI](OPENWEBUI.md) · [Agent tooling](docs/AGENT_TOOLING.md) · [Hermes](docs/HERMES.md) · [Vision](docs/VISION.md) · [Reranking](docs/RERANK.md) · [LAN access](docs/LAN_ACCESS.md) · [Shared PCs](docs/MULTI_NODE.md) |
| Architecture and UX | [Desktop architecture](docs/DESKTOP_ARCHITECTURE.md) · [Browser architecture](docs/BROWSER_UI_ARCHITECTURE.md) · [Native client](windows-native/README.md) · [Native design](docs/NATIVE_UI_DESIGN.md) · [Native parity](docs/NATIVE_FEATURE_PARITY.md) · [Tray](docs/TRAY.md) |
| Operations and troubleshooting | [Data paths](docs/DATA_PATHS.md) · [Storage manager](docs/STORAGE_MANAGER.md) · [Runtime health](docs/RUNTIME_HEALTH_CENTER.md) · [Diagnostics](docs/DIAGNOSTICS.md) · [Troubleshooting](docs/TROUBLESHOOTING_DESKTOP.md) · [Known issues](docs/KNOWN_ISSUES.md) |
| Qualification and releases | [Compatibility matrix](docs/COMPATIBILITY_MATRIX.md) · [Windows certification](docs/WINDOWS_CERTIFICATION.md) · [Linux qualification](docs/LINUX.md#qualification) · [Packaging](docs/PACKAGING_RELEASE.md) · [Release process](docs/RELEASE_PROCESS.md) · [Store](docs/MICROSOFT_STORE.md) · [Signing](docs/CODE_SIGNING.md) · [Versioning](docs/VERSIONING.md) · [Updates](docs/UPDATE_POLICY.md) · [Rollback](docs/UPGRADE_ROLLBACK.md) · [Third-party licenses](docs/THIRD_PARTY_LICENSES.md) |
| Release history and migration | [All release notes](docs/releases/) · [1.0.0 stable binaries](docs/releases/1.0.0.md) · [1.1.0 source baseline](docs/releases/1.1.0.md) · [1.1.1-dev.1 preview](docs/releases/1.1.1-dev.1.md) · [Rename migration](docs/INFERBRIDGE_MIGRATION.md) · [Identity inventory](docs/INFERBRIDGE_IDENTITY_INVENTORY.md) |

<a name="development-and-testing"></a>

## Development and verification

Use `dev` for development, `beta` for candidates and `main` for stable promotion. See [AGENTS.md](AGENTS.md) and [CONTRIBUTING.md](CONTRIBUTING.md); a development commit is not permission to publish a release.

With the project environment activated:

```bash
python -m pip install -e ".[dev]"
python scripts/check_injected_javascript.py
ruff check .
ruff format --check .
python -m pytest
```

For external mock API validation, run the server in one terminal:

```bash
python -m app.server --mock --host 127.0.0.1 --port 8123 --model tinyllama-1.1b-chat-fp16
```

Run the validator in a second terminal:

```bash
python scripts/validate_api_contract.py --base-url http://127.0.0.1:8123 --profile full --expect-mock --include-embeddings --include-rerank --exercise-slots --run-benchmark --exercise-lifecycle
```

<a name="build-and-validate-a-windows-distribution"></a>

### Build a Windows development package

On Windows, with the .NET 10 SDK and the pinned packaging prerequisites from the [native build guide](windows-native/README.md) and [release process](docs/RELEASE_PROCESS.md):

```powershell
.\scripts\build_dev_package.ps1
```

The development builder runs an installed-mode packaged mock smoke test by default, then publishes the native WinUI client. Its default output is `build\dev-package\dist\InferBridge`; launch `native\InferBridge.Native.exe` from that directory. The output is unsigned and is not a release artifact. For full candidate packaging, follow the release process and use the version-derived channel; the legacy `build_windows_distribution.ps1` wrapper selects the stable channel and is not appropriate for `1.1.1-dev.1`.

For real Windows hardware validation:

```powershell
.\scripts\validate_windows.ps1
```

Use the [native build guide](windows-native/README.md) for WinUI and contract tests, and [release process](docs/RELEASE_PROCESS.md) for release-pinned dependencies, Azure build provenance, checksums, package qualification and signing gates.

### What has actually been verified?

| Evidence | What it establishes | What it does not establish |
| --- | --- | --- |
| Mock API, UI and lifecycle tests | Software contracts without physical accelerators | Real inference correctness or speed |
| [Linux qualification](docs/LINUX.md#qualification) | Package/source checks and bounded real CPU generation using a tiny random-weight model | Answer quality, physical Intel GPU/NPU or graphical desktop qualification |
| [Retained Windows reports](docs/COMPATIBILITY_MATRIX.md) | Historical real-device results for specific versions, models and drivers | Current release or universal compatibility |
| [Installed Store evaluation](docs/MICROSOFT_STORE.md) | A particular development MSIX launched and passed overall WACK | Partner Center approval, Windows 11 certification or production signing |

The retained 0.6.1 physical hardware evidence was collected on an Intel Core Ultra 9 185H laptop with Windows 11 build 26200 and OpenVINO 2026.2.1. New versions require new evidence. Check [current GitHub Actions results](https://github.com/Quazmoz/InferBridge/actions?query=branch%3Adev) for the actual commit under test rather than assuming prior green runs qualify the latest tree.

<a name="contributing"></a>

## Contributing and support

Bug reports, hardware results, documentation corrections and reproducible benchmarks are welcome. For a useful [issue](https://github.com/Quazmoz/InferBridge/issues), include InferBridge version/build channel, OS, CPU/GPU/NPU, driver/runtime versions, requested device, model ID/precision, reproduction steps and a sanitized System Doctor report. Do not attach credentials, private prompts or unreviewed logs.

- [Contribution guidelines](CONTRIBUTING.md) and [repository workflow](AGENTS.md)
- [Benchmark contribution guidance](docs/benchmarks/README.md)
- [Known issues](docs/KNOWN_ISSUES.md) and [desktop troubleshooting](docs/TROUBLESHOOTING_DESKTOP.md)

## Code signing policy

Free code signing provided by [SignPath.io](https://about.signpath.io), certificate by [SignPath Foundation](https://signpath.org). Committers, reviewers, and approvers: [Quazmoz](https://github.com/Quazmoz). This program will not transfer any information to other networked systems unless specifically requested by the user or the person installing or operating it. No SignPath signing integration is currently active in the Azure pipeline. Full policy: [docs/CODE_SIGNING.md](docs/CODE_SIGNING.md#code-signing-policy).

## License

InferBridge is released under the [MIT License](LICENSE). OpenVINO, bundled dependencies and downloaded models have their own licenses; review [third-party licenses](docs/THIRD_PARTY_LICENSES.md) and the model license before redistribution or commercial use.
