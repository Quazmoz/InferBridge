"""User-facing error formatting.

The legacy IPEX project surfaced cryptic stack traces for common, recoverable
problems (enterprise TLS, missing runtime, bad device). These helpers turn those
into short, actionable messages for the UI and logs.
"""

from __future__ import annotations

import errno
import os
import re
import ssl
import sys

from runtime import device_check

_SECRET_RE = re.compile(
    r"(hf_[A-Za-z0-9_=-]{8,}|Bearer\s+[A-Za-z0-9._~+/=-]+|token\s*[:=]\s*[A-Za-z0-9._~+/=-]+)",
    re.IGNORECASE,
)
_CONVERSION_FAILURE_WRAPPER_RE = re.compile(
    r"^(?:(?:RuntimeError|Exception):\s*)?(?:Conversion failed:\s*)+",
    re.IGNORECASE,
)


def _redact_secrets(text: str) -> str:
    return _SECRET_RE.sub("[redacted]", str(text or ""))


def _format_conversion_failure_detail(detail: str) -> str:
    """Return one conversion prefix around the underlying actionable detail."""

    clean = str(detail or "").strip()
    while clean:
        unwrapped = _CONVERSION_FAILURE_WRAPPER_RE.sub("", clean, count=1).strip()
        if unwrapped == clean:
            break
        clean = unwrapped
    return f"Conversion failed: {clean}" if clean else "Conversion failed."


def _exception_chain_text(exc: BaseException) -> str:
    """Return bounded text from an exception and its cause/context chain."""

    parts: list[str] = []
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        parts.append(f"{type(current).__name__}: {current}")
        current = current.__cause__ or current.__context__
    return "\n".join(parts)[:4000]


def _exception_chain_has_errno(exc: BaseException, values: set[int]) -> bool:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "errno", None) in values:
            return True
        current = current.__cause__ or current.__context__
    return False


def is_openvino_tokenizer_runtime_error(exc: BaseException) -> bool:
    """Detect package-level OpenVINO tokenizer native-library failures.

    These failures are independent of CPU/GPU/NPU selection. Retrying on another
    device cannot repair a missing, incompatible, or unresolved tokenizer DLL.
    """

    text = _exception_chain_text(exc).lower()
    tokenizer_marker = (
        "openvino_tokenizers" in text
        or "openvino tokenizer runtime" in text
        or "openvino tokenizer extension" in text
    )
    if not tokenizer_marker:
        return False
    return any(
        marker in text
        for marker in (
            "cannot load library",
            "cannot add extension",
            "entry point to the extension library",
            "winerror 126",
            "error 126",
            ": 126",
            "native runtime",
            "package-level error",
        )
    )


def format_openvino_tokenizer_runtime_error() -> str:
    """Return an actionable message for a broken tokenizer native runtime."""

    if getattr(sys, "frozen", False):
        return (
            "InferBridge could not load the bundled OpenVINO tokenizer runtime. Reinstall the "
            "latest InferBridge build over the current installation; downloaded models, settings, "
            "and logs are preserved. Changing devices or falling back to CPU will not fix this "
            "package-level error."
        )
    return (
        "OpenVINO could not load the tokenizer native runtime. Reinstall matching versions of "
        "openvino, openvino-genai, and openvino-tokenizers, then retry. Changing devices will not "
        "fix this dependency-level error."
    )


def is_tls_certificate_error(exc: BaseException) -> bool:
    """True if anywhere in the exception chain is a TLS cert-verification failure."""
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        text = f"{type(current).__name__}: {current}"
        if (
            isinstance(current, ssl.SSLCertVerificationError)
            or "SSLCertVerificationError" in text
            or "CERTIFICATE_VERIFY_FAILED" in text
            or "unable to get local issuer certificate" in text
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


NPU_DRIVER_DOWNLOAD_URL = (
    "https://github.com/intel/linux-npu-driver/releases"
    if sys.platform.startswith("linux")
    else "https://www.intel.com/content/www/us/en/download/794734/intel-npu-driver-windows.html"
)
NPU_COMPILE_REJECTED = "npu_compile_rejected"
NPU_PROFILE_UNVERIFIED = "npu_profile_unverified"
KV_CACHE_PRECISION_REJECTED = "kv_cache_precision_rejected"


def is_npu_compile_rejection(exc: BaseException, *, device: str | None) -> bool:
    """True for an Intel NPU graph-compilation rejection on a direct NPU load.

    Level Zero's invalid-argument code identifies the rejection, not which layer
    (IR, driver, firmware or runtime) caused it. NPUW's "Failed to compile. No more
    devices are left" is the same class of failure seen with older drivers.
    """
    if str(device or "").strip().upper().split(".", 1)[0] != "NPU":
        return False
    chain = _exception_chain_text(exc).lower()
    level_zero = "ze_result_error_invalid_argument" in chain and any(
        marker in chain for marker in ("pfncreate2", "ze_graph_ext_wrappers", "compilation failed")
    )
    npuw = "failed to compile" in chain and "no more devices are left" in chain
    return level_zero or npuw


COMBINED_DEVICE_FAILED = "combined_device_failed"


def _is_combined_device(device: str | None) -> bool:
    text = str(device or "").strip().upper()
    return text == "AUTO" or text.split(":", 1)[0] in {"AUTO", "MULTI", "HETERO"}


def _is_unverified_npu_profile(exc: BaseException) -> bool:
    return (
        "not converted with a verified npu-compatible int4 profile"
        in _exception_chain_text(exc).lower()
    )


def model_load_error_code(exc: BaseException, *, device: str | None) -> str | None:
    """A stable code for load failures that have one-click recovery actions."""
    if _is_unverified_npu_profile(exc):
        return NPU_PROFILE_UNVERIFIED
    if is_npu_compile_rejection(exc, device=device):
        return NPU_COMPILE_REJECTED
    if format_kv_cache_precision_error(exc) is not None:
        return KV_CACHE_PRECISION_REJECTED
    if _is_combined_device(device):
        return COMBINED_DEVICE_FAILED
    return None


def _combined_fallback_actions(
    device: str | None, available_devices: list[str] | tuple[str, ...]
) -> list[dict[str, object]]:
    """Offer the best single member of a failed combined device; never switch silently."""
    from app.device_modes import best_single_device

    single = best_single_device(str(device or ""), list(available_devices) or None)
    if single == "GPU":
        return [{"id": "load_gpu", "label": "Load on GPU instead", "device": "GPU"}]
    if single == "CPU":
        return [{"id": "load_cpu", "label": "Load on CPU instead", "device": "CPU"}]
    return []


def load_recovery_actions(
    code: str | None,
    *,
    weight_format: str,
    has_source_model: bool,
    available_devices: list[str] | tuple[str, ...],
    device: str | None = None,
) -> list[dict[str, object]]:
    """One-click next steps the UI can offer for a classified load failure."""
    if code == COMBINED_DEVICE_FAILED:
        return _combined_fallback_actions(device, available_devices)
    if code not in {NPU_COMPILE_REJECTED, NPU_PROFILE_UNVERIFIED}:
        return []
    actions: list[dict[str, object]] = []
    if code == NPU_COMPILE_REJECTED:
        actions.append(
            {
                "id": "update_npu_driver",
                "label": "Update Intel NPU driver",
                "url": NPU_DRIVER_DOWNLOAD_URL,
            }
        )
    available = {str(item).upper().split(".", 1)[0] for item in available_devices}
    if "GPU" in available:
        actions.append({"id": "load_gpu", "label": "Load on GPU instead", "device": "GPU"})
    elif code == NPU_PROFILE_UNVERIFIED and "CPU" in available:
        actions.append({"id": "load_cpu", "label": "Load on CPU instead", "device": "CPU"})
    if str(weight_format).lower() == "int4" and has_source_model:
        actions.append(
            {
                "id": "reconvert_npu",
                "label": "Reconvert for NPU (channel-wise INT4)",
                "convert": {
                    "device": "NPU",
                    "weight_format": "int4",
                    "group_size": -1,
                    "ratio": 1.0,
                    "sym": True,
                },
            }
        )
    return actions


def format_kv_cache_precision_error(exc: BaseException, *, loading: bool = False) -> str | None:
    """Friendly message when OpenVINO rejects a KV_CACHE_PRECISION value, else None.

    Older OpenVINO builds or devices may not accept every precision (GPU INT4 KV
    arrived in OpenVINO 2026.2). The previous engine stays loaded in that case.
    """
    chain = _exception_chain_text(exc).lower()
    if "kv_cache_precision" not in chain and "kv cache precision" not in chain:
        return None
    retry = (
        "load again."
        if loading
        else "apply again; the previous engine and saved settings were kept."
    )
    return (
        "This OpenVINO runtime or device rejected the selected KV cache precision. "
        f"Set KV cache precision to Auto (or FP16) in the context editor, then {retry} "
        "INT4 (u4) KV cache on GPU needs OpenVINO 2026.2 or later."
    )


class ChatBatchPreflightError(ValueError):
    """An actionable batch preflight failure built only from trusted values."""


def format_model_load_error(exc: BaseException, *, device: str | None = None) -> str:
    """Return a concise, actionable message for a failed model load."""
    if isinstance(exc, ChatBatchPreflightError):
        return str(exc)
    if is_openvino_tokenizer_runtime_error(exc):
        return format_openvino_tokenizer_runtime_error()
    kv_message = format_kv_cache_precision_error(exc, loading=True)
    if kv_message is not None:
        return kv_message
    # Never return the native stack trace: it can contain local model paths.
    chain = _exception_chain_text(exc).lower()
    if is_npu_compile_rejection(exc, device=device):
        return (
            "Intel NPU compilation rejected this model (OpenVINO Level Zero: "
            "ZE_RESULT_ERROR_INVALID_ARGUMENT). The NPU was selected, but the model was not "
            "loaded. This usually means the Intel NPU driver is too old for this model or "
            "the model's INT4 layout does not suit this NPU. Try, in order: update the "
            f"Intel NPU driver ({NPU_DRIVER_DOWNLOAD_URL}) and retry; load the model on "
            "GPU instead; or reconvert it for NPU with channel-wise INT4 (group size -1). "
            "InferBridge has not switched devices. Share a reviewed diagnostics export "
            "(it includes the NPU driver version) if the failure persists."
        )
    if is_tls_certificate_error(exc):
        return (
            "HTTPS download failed while contacting huggingface.co. Python could not verify the "
            "TLS certificate. On Windows, install python-certifi-win32, or set REQUESTS_CA_BUNDLE / "
            "SSL_CERT_FILE to your organization's CA bundle, then retry."
        )
    # Raw exception text comes from native libraries and model files and may
    # contain absolute paths, prompts or arbitrary credentials. Fail closed.
    if "no converted openvino model found" in chain:
        return (
            "No complete converted OpenVINO model files were found. Use the Model Library "
            "to convert or repair this model before loading it."
        )
    if _is_unverified_npu_profile(exc):
        return (
            "This INT4 model has no verified NPU-compatible conversion profile. "
            "InferBridge blocked the load before NPU compilation. Reconvert for NPU "
            "with symmetric INT4, ratio 1.0 and channel-wise group size -1, or load "
            "on an available GPU or CPU instead. InferBridge has not switched devices."
        )
    return (
        "Model loading failed. Check that the requested device is available and the converted "
        "model files are complete. Review System Doctor and export diagnostics locally if "
        "the problem persists. No automatic device fallback occurred."
    )


def format_model_convert_error(exc: BaseException) -> str:
    """Return a concise, actionable message for a failed model conversion."""
    if is_openvino_tokenizer_runtime_error(exc):
        return format_openvino_tokenizer_runtime_error()

    text = _redact_secrets(str(exc))
    chain_text = _redact_secrets(_exception_chain_text(exc))
    lowered = text.lower()
    lowered_chain = chain_text.lower()

    if "not in the authorized list" in lowered or "403 client error" in lowered:
        model_url = None
        for word in text.split():
            clean_word = word.strip("()[].,'\"")
            if "huggingface.co/" in clean_word:
                model_url = clean_word
                break
        visit_hint = (
            f" Open {model_url} and complete the publisher approval step."
            if model_url
            else " Open the model page on huggingface.co and complete the publisher approval step."
        )
        return (
            "Your Hugging Face token is valid, but this account is not approved for the model."
            f"{visit_hint} Then use Settings > Hugging Face access to check access again."
        )

    if any(
        keyword in lowered
        for keyword in (
            "gatedrepoerror",
            "gated",
            "restricted",
            "unauthorized",
            "401 client error",
            "repositorynotfounderror",
        )
    ):
        return (
            "Hugging Face access is required for this model. Open Settings > Hugging Face access "
            "to add or replace a token, complete any publisher approval on the model page, and "
            "check access again. HF_TOKEN remains available only as an advanced environment fallback."
        )

    if is_tls_certificate_error(exc):
        bundle = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE")
        hint = f" Active CA bundle: {bundle}." if bundle else ""
        return (
            "HTTPS download failed while contacting huggingface.co. Python could not verify the "
            "TLS certificate. On Windows, install python-certifi-win32, or set REQUESTS_CA_BUNDLE / "
            "SSL_CERT_FILE to your organization's CA bundle, then retry." + hint
        )

    if _exception_chain_has_errno(exc, {errno.ENOSPC}) or any(
        marker in lowered_chain
        for marker in (
            "no space left on device",
            "disk full",
            "not enough space",
            "winerror 112",
        )
    ):
        return (
            "There is not enough free disk space to finish downloading and converting this model. "
            "Free space on the drive containing InferBridge model data, then retry. Cached download "
            "files and any previously working model are preserved when possible."
        )

    if "already preparing this model" in lowered_chain:
        return (
            "Another InferBridge process is already preparing this model. Wait for it to finish, "
            "or close the other InferBridge instance before retrying."
        )

    if (
        isinstance(exc, PermissionError)
        or _exception_chain_has_errno(
            exc,
            {errno.EACCES, errno.EBUSY, errno.EPERM},
        )
        or any(
            marker in lowered_chain
            for marker in (
                "access is denied",
                "permission denied",
                "sharing violation",
                "being used by another process",
                "winerror 5",
                "winerror 32",
                "winerror 33",
            )
        )
    ):
        return (
            "InferBridge could not update the model files because Windows is using or blocking them. "
            "Close other InferBridge instances and File Explorer windows on the model folder, allow "
            "any antivirus scan to finish, then retry. Any previously working model is preserved."
        )

    # Clean up long Optimum/subprocess tracebacks to focus on the root error.
    if "Traceback (most recent call last):" in text or "optimum-cli" in text:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if lines:
            for line in reversed(lines):
                if (
                    any(err in line.lower() for err in ("error", "exception", "failed", "oserror"))
                    and ":" in line
                ):
                    return _format_conversion_failure_detail(line)
            return _format_conversion_failure_detail(lines[-1])

    if _CONVERSION_FAILURE_WRAPPER_RE.match(text):
        return _format_conversion_failure_detail(text)
    return text


def format_missing_openvino() -> str:
    """Message shown when an OpenVINO-backed action is attempted without OpenVINO."""
    return (
        "OpenVINO GenAI is not installed in this environment, so models cannot be loaded for real "
        "inference. Install it with `pip install -r requirements.txt` on Windows, or set OV_LLM_MOCK=1 "
        "to run the built-in mock engine for UI/API testing."
    )


def format_model_not_converted(
    model_name: str,
    model_dir: str,
    source_model: str,
    weight_format: str = "fp16",
) -> str:
    """Message shown when a model's OpenVINO IR directory is missing."""
    resolved_weight_format = (weight_format or "fp16").strip() or "fp16"
    convert_hint = (
        f"optimum-cli export openvino --model {source_model} --weight-format {resolved_weight_format} "
        f'"{model_dir}"'
        if source_model
        else f'place a converted OpenVINO IR model in "{model_dir}"'
    )
    return (
        f"No converted OpenVINO model found for '{model_name}' at {model_dir}. "
        f"Convert it first:\n  {convert_hint}"
    )


def format_device_error(device: str, available: list[str]) -> str:
    """Message shown when the requested device is unavailable to OpenVINO."""
    avail = ", ".join(available) if available else "none detected"
    examples = ", ".join(device_check.supported_device_examples())
    extra = ""
    if device == "NPU":
        extra = (
            " Confirm the Intel NPU driver is installed and current, then retry. "
            "If the NPU still fails, fall back to --device CPU."
        )
    elif device == "GPU":
        extra = (
            " Confirm the Intel GPU driver is installed, then retry, or fall back to --device CPU."
        )
    return (
        f"OpenVINO device '{device}' is not available. Detected devices: {avail}. "
        f"Supported examples: {examples}.{extra}"
    )
