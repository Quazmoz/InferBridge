"""Smoke tests for scripts/benchmark_devices.py.

These never require OpenVINO, real GPU/NPU hardware, internet, or model
downloads. When ``openvino_genai`` is absent (as on CI/macOS), the benchmark
must still import, parse device targets, print a result table, and exit 0 with
each device marked as a failure rather than crashing.
"""

import json
import sys
from pathlib import Path
from threading import current_thread
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import benchmark_devices as bench  # noqa: E402


def test_help_exits_zero_without_openvino():
    with pytest.raises(SystemExit) as exc:
        bench.main(["--help"])
    assert exc.value.code == 0


def test_split_device_targets_simple_and_composite():
    assert bench._split_device_targets("CPU;GPU") == ["CPU", "GPU"]
    # Semicolons keep composite priorities intact.
    assert bench._split_device_targets("CPU;AUTO:NPU,GPU,CPU") == ["CPU", "AUTO:NPU,GPU,CPU"]
    # Comma form still groups the priorities that belong to a composite target.
    assert bench._split_device_targets("CPU,AUTO:NPU,GPU,CPU") == ["CPU", "AUTO:NPU,GPU,CPU"]
    # Casing/spacing is normalized through the shared parser.
    assert bench._split_device_targets("cpu; auto:npu, gpu, cpu") == ["CPU", "AUTO:NPU,GPU,CPU"]


def test_split_device_targets_rejects_invalid():
    for raw in ("CPU;BOGUS", "AUTO:NPU,,CPU", "CPU;;GPU"):
        with pytest.raises(SystemExit):
            bench._split_device_targets(raw)


def test_combined_benchmark_uses_the_same_multi_migration_as_the_app(monkeypatch, tmp_path):
    def load(_path, device, **config):
        assert device == "AUTO:GPU,CPU"
        assert config["PERFORMANCE_HINT"] == "CUMULATIVE_THROUGHPUT"
        return device

    monkeypatch.setattr(bench, "_generate_once", lambda *_: bench.GenerationRun(0.1, 0.5, 24))
    result = bench._benchmark_device(
        ov_genai=SimpleNamespace(LLMPipeline=load),
        model_path=tmp_path,
        device="MULTI:GPU,CPU",
        prompt="test",
        runs=1,
        max_new_tokens=24,
        max_prompt_len=1024,
        cache_dir=None,
    )
    assert result.success, result.error


def test_parallel_compares_equal_batches_and_uses_the_npu_export(monkeypatch, tmp_path):
    npu_model = tmp_path / "npu"
    npu_model.mkdir()
    loaded = {}
    concurrent_devices = set()

    def load(path, device, **_config):
        loaded[device] = Path(path)
        return device

    def generate(device, _ov, _prompt, max_tokens):
        if current_thread().name.startswith("ThreadPoolExecutor"):
            concurrent_devices.add(device)
        return bench.GenerationRun(0.1, 0.5, max_tokens)

    monkeypatch.setitem(sys.modules, "openvino_genai", SimpleNamespace(LLMPipeline=load))
    monkeypatch.setattr(bench, "_generate_once", generate)
    out = tmp_path / "result.json"
    assert (
        bench.main(
            [
                str(tmp_path),
                "--parallel",
                "--npu-model",
                str(npu_model),
                "--max-new-tokens",
                "24",
                "--runs",
                "2",
                "--json",
                str(out),
            ]
        )
        == 0
    )
    results = json.loads(out.read_text(encoding="utf-8"))
    assert loaded == {"CPU": tmp_path, "GPU": tmp_path, "NPU": npu_model}
    assert concurrent_devices == {"CPU", "GPU", "NPU"}
    assert [row["device"] for row in results] == ["CPU", "GPU", "NPU", "CPU+GPU+NPU"]
    for row in results:
        assert row["output_tokens"] == 72
        assert row["tokens_per_s"] / row["requests_per_s"] == pytest.approx(24)
    assert results[-1]["worker_ttft_s"] == dict.fromkeys(loaded, 0.1)
    assert results[-1]["worker_latency_s"] == dict.fromkeys(loaded, 0.5)


@pytest.mark.parametrize("devices", ["CPU;AUTO:GPU,CPU", "CPU;CPU;GPU"])
def test_parallel_rejects_composite_or_duplicate_targets(tmp_path, devices):
    with pytest.raises(SystemExit) as exc:
        bench.main([str(tmp_path), "--parallel", "--devices", devices])
    assert exc.value.code == 2


def test_run_degrades_gracefully_without_hardware(tmp_path):
    """A full run against a catalog model id must not download or require hardware.

    With ``openvino_genai`` unavailable every device is reported as a failure and
    the process exits 0; if it happens to be installed **and** the model exists
    locally, the run may actually succeed — both outcomes are valid.
    """
    out = tmp_path / "bench.json"
    code = bench.main(
        [
            "tinyllama-1.1b-chat-fp16",
            "--devices",
            "CPU",
            "--json",
            str(out),
        ]
    )
    assert code == 0
    results = json.loads(out.read_text(encoding="utf-8"))
    assert len(results) == 1
    entry = results[0]
    assert entry["device"] == "CPU"
    # On machines with real OpenVINO + a local model, the run may succeed.
    # On CI or machines without hardware, it fails gracefully.
    if entry["success"]:
        assert entry.get("error") in (None, "")
    else:
        assert entry["error"]
