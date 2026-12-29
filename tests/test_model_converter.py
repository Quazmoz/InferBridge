import io
import json
import subprocess
import sys

import pytest

from runtime import model_converter as mc
from runtime.model_artifacts import validate_openvino_model_dir
from runtime.progress_protocol import ProgressEventEmitter, decode_progress_event


def _write_ready_model(path, payload=b"weights"):
    path.mkdir(parents=True, exist_ok=True)
    (path / "openvino_model.xml").write_text(
        "<net name='model' version='11'></net>",
        encoding="utf-8",
    )
    (path / "openvino_model.bin").write_bytes(payload)
    (path / "config.json").write_text("{}", encoding="utf-8")


def test_build_export_command_basic():
    cmd = mc.build_export_command("org/model", "out/dir", "int4")
    assert cmd[0] == "optimum-cli"
    assert cmd[1:3] == ["export", "openvino"]
    assert "--model" in cmd and cmd[cmd.index("--model") + 1] == "org/model"
    assert "--weight-format" in cmd and cmd[cmd.index("--weight-format") + 1] == "int4"
    assert "--trust-remote-code" not in cmd
    assert cmd[-1] == "out/dir"


def test_build_export_command_with_task_and_explicit_trust():
    cmd = mc.build_export_command(
        "org/model", "out", "int8", trust_remote_code=True, task="text-generation"
    )
    assert "--task" in cmd and cmd[cmd.index("--task") + 1] == "text-generation"
    assert "--trust-remote-code" in cmd
    assert "int8" in cmd


def test_export_model_raises_when_cli_missing(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(mc.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="optimum-cli not found"):
        mc.export_model("org/model", tmp_path / "out")

    stdout = capsys.readouterr().out.splitlines()
    events = [decode_progress_event(line) for line in stdout]
    assert [event.phase for event in events if event is not None] == ["resolving", "error"]


def test_conversion_progress_survives_cp1252_stdout(monkeypatch):
    """Progress glyphs from tqdm/Transformers must not crash conversion on cp1252."""
    glyph_line = "Loading weights:  50%|█▏    | 1/272"

    legacy = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", newline="")
    with pytest.raises(UnicodeEncodeError):
        legacy.write(glyph_line)
        legacy.flush()

    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252", newline=""))
    mc._ensure_utf8_stdio()
    mc._ProgressLineEmitter().emit(glyph_line)
    sys.stdout.flush()
    assert "▏".encode() in raw.getvalue()


def test_export_model_runs_transactional_command_and_makes_parent(
    monkeypatch,
    tmp_path,
    capsys,
):
    captured = {}

    def fake_export_command(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["progress_emitter"] = kwargs.get("progress_emitter")

    monkeypatch.setattr(mc.shutil, "which", lambda name: "/usr/bin/optimum-cli")
    monkeypatch.setattr(mc, "_run_model_export_command", fake_export_command)

    out = tmp_path / "ir" / "model"
    result = mc.export_model("org/model", out, "int8")

    assert result == out
    assert out.parent.is_dir()
    assert "org/model" in captured["cmd"]
    assert "int8" in captured["cmd"]
    assert captured["progress_emitter"] is not None
    console = capsys.readouterr().out
    assert "Downloading model metadata and weights" in console
    assert "Saving OpenVINO IR" in console


def test_export_model_preserves_long_conversion_failure(monkeypatch, tmp_path, capsys):
    original = RuntimeError("failure detail " * 100)

    def fail_export(*_args, **_kwargs):
        raise original

    monkeypatch.setattr(mc.shutil, "which", lambda _name: "/usr/bin/optimum-cli")
    monkeypatch.setattr(mc, "_run_model_export_command", fail_export)

    with pytest.raises(RuntimeError) as captured:
        mc.export_model("org/model", tmp_path / "model")

    assert captured.value is original
    events = [decode_progress_event(line) for line in capsys.readouterr().out.splitlines()]
    assert events[-1] is not None
    assert events[-1].phase == "error"
    assert len(events[-1].message) == 500


def test_main_bounds_large_conversion_failure(monkeypatch, tmp_path, capsys):
    def fail_export(*_args, **_kwargs):
        raise RuntimeError("line one\n" + ("x" * 10000) + "\x00tail")

    monkeypatch.setattr(mc, "export_model", fail_export)

    assert mc.main(["--model", "org/model", "--output", str(tmp_path / "model")]) == 1
    error_lines = capsys.readouterr().err.splitlines()
    assert len(error_lines) == 1
    assert error_lines[0].startswith("Conversion failed: line one ")
    assert "\x00" not in error_lines[0]
    assert "tail" not in error_lines[0]
    assert len(error_lines[0]) <= mc._MAX_CONSOLE_LINE_CHARS


def test_main_names_empty_conversion_failure(monkeypatch, tmp_path, capsys):
    def fail_export(*_args, **_kwargs):
        raise RuntimeError()

    monkeypatch.setattr(mc, "export_model", fail_export)

    assert mc.main(["--model", "org/model", "--output", str(tmp_path / "model")]) == 1
    assert capsys.readouterr().err.strip() == "Conversion failed: RuntimeError"


def test_model_export_command_publishes_complete_staged_output(tmp_path):
    final = tmp_path / "model"
    script = (
        "from pathlib import Path; import sys; "
        "p=Path(sys.argv[1]); p.mkdir(parents=True); "
        "(p/'openvino_model.xml').write_text(\"<net name='model' version='11'></net>\"); "
        "(p/'openvino_model.bin').write_bytes(b'new'); "
        "(p/'config.json').write_text('{}')"
    )

    mc._run_model_export_command([sys.executable, "-c", script, str(final)])

    assert validate_openvino_model_dir(final).ready is True
    assert (final / "openvino_model.bin").read_bytes() == b"new"
    assert not (tmp_path / ".model.inferbridge-staging").exists()
    assert not (tmp_path / ".model.inferbridge-backup").exists()


def test_model_export_command_failure_preserves_previous_model(tmp_path):
    final = tmp_path / "model"
    _write_ready_model(final, b"old")
    script = (
        "from pathlib import Path; import sys; "
        "p=Path(sys.argv[1]); p.mkdir(parents=True); "
        "(p/'partial.bin').write_bytes(b'partial'); raise SystemExit(7)"
    )

    with pytest.raises(subprocess.CalledProcessError) as raised:
        mc._run_model_export_command([sys.executable, "-c", script, str(final)])

    assert raised.value.returncode == 7
    assert raised.value.cmd[-1] == str(final)
    assert validate_openvino_model_dir(final).ready is True
    assert (final / "openvino_model.bin").read_bytes() == b"old"
    assert not (tmp_path / ".model.inferbridge-staging").exists()
    assert not (tmp_path / ".model.inferbridge-backup").exists()


def test_export_model_stdout_is_jsonl_and_human_output_is_stderr(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(mc.shutil, "which", lambda name: "/usr/bin/optimum-cli")

    def fake_export_command(cmd, *, progress_emitter=None):
        assert progress_emitter is not None
        progress_emitter.emit("converting", "Converting model to OpenVINO IR…", percent=50)
        print("Optimum human diagnostic", file=mc.sys.stderr)

    monkeypatch.setattr(mc, "_run_model_export_command", fake_export_command)
    mc.export_model("org/model", tmp_path / "out", model_id="model-1")

    captured = capsys.readouterr()
    events = [decode_progress_event(line) for line in captured.out.splitlines()]
    assert events
    assert all(event is not None for event in events)
    assert [event.phase for event in events] == [
        "resolving",
        "downloading",
        "converting",
        "finalizing",
        "ready",
    ]
    assert all(event.model_id == "model-1" for event in events)
    assert "Optimum human diagnostic" in captured.err
    assert "Downloading model metadata and weights" in captured.err
    assert "Saving OpenVINO IR" in captured.err


def test_console_progress_splits_carriage_returns_and_strips_ansi():
    chunks = [
        b"\x1b[2Kmodel.safetensors: 10%|#         | 1.0MiB/10MiB\r",
        b"model.safetensors: 20%|##        | 2.0MiB/10MiB\r\n",
        b"Exporting OpenVINO model\nDone",
    ]

    assert list(mc._iter_console_lines(chunks)) == [
        "model.safetensors: 10%|#         | 1.0MiB/10MiB",
        "model.safetensors: 20%|##        | 2.0MiB/10MiB",
        "Exporting OpenVINO model",
        "Done",
    ]


def test_subprocess_console_output_is_bounded_without_line_separators(monkeypatch):
    """A third-party tool cannot overflow the parent's 64 KiB readline buffer."""

    human_stream = io.StringIO()
    monkeypatch.setattr(mc.sys, "stderr", human_stream)
    repeated_size = mc._MAX_CONSOLE_LINE_CHARS * 20
    sentinel = "TAIL-SENTINEL"

    mc._run_streaming_command(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                f"sys.stdout.write('x' * {repeated_size} + {sentinel!r}); "
                "sys.stdout.flush()"
            ),
        ]
    )

    lines = human_stream.getvalue().splitlines()
    assert lines
    assert max(len(line) for line in lines) <= mc._MAX_CONSOLE_LINE_CHARS
    # Repeated identical chunks may be intentionally throttled, but consuming the tail
    # proves the whole child stream was drained without hitting the parent's read limit.
    assert lines[-1].endswith(sentinel)
    assert mc._MAX_CONSOLE_LINE_CHARS < 65536


def test_console_line_writer_splits_in_process_terminal_redraws():
    """The packaged converter runs Optimum in-process, so tqdm redraws land here.

    The parent server reads the helper pipe with readline, which fails when carriage
    return redraws arrive without a newline, so each redraw must become its own line.
    """

    lines: list[str] = []
    writer = mc.ConsoleLineWriter(lines.append)

    written = writer.write("\x1b[2Kmodel.safetensors: 10%|# | 1.0MiB/10MiB\r")
    writer.write("model.safetensors: 60%|###### | 6.0MiB/10MiB\rExporting\n")
    writer.write("trailing without a separator")
    assert lines == [
        "model.safetensors: 10%|# | 1.0MiB/10MiB",
        "model.safetensors: 60%|###### | 6.0MiB/10MiB",
        "Exporting",
    ]
    assert written == len("\x1b[2Kmodel.safetensors: 10%|# | 1.0MiB/10MiB\r")

    writer.drain()
    assert lines[-1] == "trailing without a separator"
    writer.drain()
    assert len(lines) == 4


def test_console_line_writer_bounds_output_that_never_gets_a_separator():
    """Unseparated output must never grow past asyncio's readline limit.

    asyncio.StreamReader.readline raises once 64 KiB arrives without a separator, which
    would fail a healthy long download in the packaged application.
    """

    lines: list[str] = []
    writer = mc.ConsoleLineWriter(lines.append)

    for _ in range(64):
        writer.write("x" * 1024)

    assert lines, "buffered output must be flushed before the parent read limit"
    assert max(len(line) for line in lines) <= mc.ConsoleLineWriter._MAX_PENDING_CHARS
    assert mc.ConsoleLineWriter._MAX_PENDING_CHARS < 65536


def test_console_line_writer_reports_utf8_so_progress_glyphs_survive():
    writer = mc.ConsoleLineWriter(lambda _line: None)
    assert writer.encoding == "utf-8"
    assert writer.writable() is True
    # tqdm calls flush after every redraw and must not fail on a non-file stream.
    assert writer.flush() is None


def test_progress_emitter_labels_download_bars(capsys):
    emitter = mc._ProgressLineEmitter()
    emitter.emit("model.safetensors: 25%|##5       | 1.0MiB/4.0MiB [00:01<00:03, 1.0MiB/s]")

    output = capsys.readouterr().out
    assert output.startswith("Downloading model.safetensors: 25%")
    assert "1.0MiB/s" in output


def test_progress_emitter_produces_monotonic_structured_phases(capsys):
    protocol_stream = io.StringIO()
    human_stream = io.StringIO()
    protocol = ProgressEventEmitter(
        operation_id="producer-1",
        model_id="model-1",
        stream=protocol_stream,
    )
    emitter = mc._ProgressLineEmitter(protocol, human_stream=human_stream)

    emitter.emit("model.safetensors: 25%|##5| 1/4")
    emitter.emit("Quantizing weights: 10%|#| 1/10")
    emitter.emit("model.safetensors: 100%|##########| 4/4")

    events = [decode_progress_event(line) for line in protocol_stream.getvalue().splitlines()]
    assert [event.phase for event in events] == ["downloading", "converting", "converting"]
    assert [event.revision for event in events] == [1, 2, 3]
    assert "model.safetensors" in human_stream.getvalue()
    assert capsys.readouterr().out == ""


def test_resolve_from_catalog_reads_models_json(monkeypatch, tmp_path):
    catalog = {
        "m1": {
            "name": "M1",
            "model_path": "models/openvino/m1",
            "source_model": "org/m1",
            "weight_format": "int8",
            "trust_remote_code": True,
        }
    }
    catalog_file = tmp_path / "models.json"
    catalog_file.write_text(json.dumps(catalog), encoding="utf-8")
    monkeypatch.setenv("OV_LLM_MODELS_FILE", str(catalog_file))

    source, output_dir, weight_format = mc._resolve_from_catalog("m1")
    assert source == "org/m1"
    assert weight_format == "int8"
    assert output_dir.name == "m1"


def test_resolve_from_catalog_includes_safe_execution_policy(monkeypatch, tmp_path):
    catalog = {
        "vision": {
            "model_path": "models/openvino/vision",
            "source_model": "org/vision",
            "backend": "openvino-vlm",
            "trust_remote_code": True,
        }
    }
    catalog_file = tmp_path / "models.json"
    catalog_file.write_text(json.dumps(catalog), encoding="utf-8")
    monkeypatch.setenv("OV_LLM_MODELS_FILE", str(catalog_file))

    source, output_dir, weight_format, task, trusted = mc._resolve_from_catalog(
        "vision", include_task=True
    )
    assert source == "org/vision"
    assert output_dir.name == "vision"
    assert weight_format == "int4"
    assert task == "image-text-to-text"
    assert trusted is True


def test_resolve_from_catalog_selects_text_to_image_for_image_generation(monkeypatch, tmp_path):
    catalog = {
        "image": {
            "model_path": "models/openvino/image",
            "source_model": "org/image",
            "backend": "openvino-image-generation",
            "max_output_tokens": 0,
        }
    }
    catalog_file = tmp_path / "models.json"
    catalog_file.write_text(json.dumps(catalog), encoding="utf-8")
    monkeypatch.setenv("OV_LLM_MODELS_FILE", str(catalog_file))

    source, output_dir, _weight_format, task, _trusted = mc._resolve_from_catalog(
        "image", include_task=True
    )

    assert source == "org/image"
    assert output_dir.name == "image"
    assert task == "text-to-image"


def test_main_by_id_uses_catalog_weight_format(monkeypatch, tmp_path, capsys):
    catalog = {
        "m1-fp16": {
            "name": "M1 FP16",
            "model_path": "models/openvino/m1-fp16",
            "source_model": "org/m1",
            "weight_format": "fp16",
        }
    }
    catalog_file = tmp_path / "models.json"
    catalog_file.write_text(json.dumps(catalog), encoding="utf-8")
    monkeypatch.setenv("OV_LLM_MODELS_FILE", str(catalog_file))

    captured = {}

    def fake_export(source_model, output_dir, weight_format, **kwargs):
        captured["source_model"] = source_model
        captured["output_dir"] = output_dir
        captured["weight_format"] = weight_format
        captured["trust_remote_code"] = kwargs["trust_remote_code"]
        captured["model_id"] = kwargs["model_id"]
        return output_dir

    monkeypatch.setattr(mc, "export_model", fake_export)

    assert mc.main(["--id", "m1-fp16"]) == 0
    assert captured["source_model"] == "org/m1"
    assert captured["weight_format"] == "fp16"
    assert captured["output_dir"].name == "m1-fp16"
    assert captured["trust_remote_code"] is False
    assert captured["model_id"] == "m1-fp16"
    assert capsys.readouterr().out == ""


def test_main_by_id_allows_weight_format_override(monkeypatch, tmp_path):
    catalog = {
        "m1-fp16": {
            "model_path": "models/openvino/m1-fp16",
            "source_model": "org/m1",
            "weight_format": "fp16",
        }
    }
    catalog_file = tmp_path / "models.json"
    catalog_file.write_text(json.dumps(catalog), encoding="utf-8")
    monkeypatch.setenv("OV_LLM_MODELS_FILE", str(catalog_file))

    captured = {}
    monkeypatch.setattr(
        mc,
        "export_model",
        lambda source_model, output_dir, weight_format, **kwargs: (
            captured.setdefault("weight_format", weight_format) or output_dir
        ),
    )

    assert mc.main(["--id", "m1-fp16", "--weight-format", "int8"]) == 0
    assert captured["weight_format"] == "int8"


def test_main_catalog_trust_policy_can_be_explicitly_overridden(monkeypatch, tmp_path):
    catalog = {
        "trusted": {
            "model_path": "models/openvino/trusted",
            "source_model": "org/trusted",
            "trust_remote_code": True,
        }
    }
    catalog_file = tmp_path / "models.json"
    catalog_file.write_text(json.dumps(catalog), encoding="utf-8")
    monkeypatch.setenv("OV_LLM_MODELS_FILE", str(catalog_file))
    captured = {}

    def fake_export(source_model, output_dir, weight_format, **kwargs):
        captured["trust_remote_code"] = kwargs["trust_remote_code"]
        return output_dir

    monkeypatch.setattr(mc, "export_model", fake_export)
    assert mc.main(["--id", "trusted", "--no-trust-remote-code"]) == 0
    assert captured["trust_remote_code"] is False

    assert mc.main(["--id", "trusted", "--trust-remote-code"]) == 0
    assert captured["trust_remote_code"] is True


def test_resolve_from_catalog_unknown_id_exits(monkeypatch, tmp_path):
    catalog_file = tmp_path / "models.json"
    catalog_file.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("OV_LLM_MODELS_FILE", str(catalog_file))

    with pytest.raises(SystemExit):
        mc._resolve_from_catalog("does-not-exist")


def test_private_optimum_command_only_wraps_a_source_optimum_cli(monkeypatch):
    command = ["optimum-cli", "export", "openvino", "--model", "m", "out"]
    monkeypatch.setattr(mc.importlib.util, "find_spec", lambda name: object())
    wrapped = mc._private_optimum_command(command)
    assert wrapped[:2] == [sys.executable, "-c"]
    assert wrapped[3].endswith("openvino_privacy.py")
    assert wrapped[4:] == command[1:]
    assert mc._private_optimum_command([sys.executable, "-c", "pass"]) == [
        sys.executable,
        "-c",
        "pass",
    ]
    monkeypatch.setattr(mc.sys, "frozen", True, raising=False)
    assert mc._private_optimum_command(command) == command  # Frozen helper: in process.
    monkeypatch.delattr(mc.sys, "frozen")
    monkeypatch.setattr(mc.importlib.util, "find_spec", lambda name: None)
    assert mc._private_optimum_command(command) == command  # No Optimum here.


def test_source_optimum_cli_child_declines_openvino_telemetry(monkeypatch, tmp_path):
    """The conversion child reads a missing consent file as declined, before Optimum runs."""

    checker = tmp_path / "openvino_telemetry" / "utils"
    checker.mkdir(parents=True)
    (tmp_path / "openvino_telemetry" / "__init__.py").write_text("", encoding="utf-8")
    (checker / "__init__.py").write_text("", encoding="utf-8")
    (checker / "opt_in_checker.py").write_text(
        "from enum import Enum\n"
        "class ConsentCheckResult(Enum):\n"
        "    DECLINED = 0\n    ACCEPTED = 1\n    NO_FILE = 2\n"
        "class OptInChecker:\n"
        "    def check(self, enable_opt_in_dialog, disable_in_ci=False):\n"
        "        return ConsentCheckResult.NO_FILE\n",
        encoding="utf-8",
    )
    commands = tmp_path / "optimum" / "commands"
    commands.mkdir(parents=True)
    (tmp_path / "optimum" / "__init__.py").write_text("", encoding="utf-8")
    (commands / "__init__.py").write_text("", encoding="utf-8")
    (commands / "optimum_cli.py").write_text(
        "import sys\n"
        "from openvino_telemetry.utils.opt_in_checker import OptInChecker\n"
        "def main():\n"
        "    print('consent=' + OptInChecker().check(False).name + ' argv=' + ' '.join(sys.argv))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.delenv("OV_LLM_ALLOW_OPENVINO_TELEMETRY", raising=False)
    monkeypatch.setattr(mc.importlib.util, "find_spec", lambda name: object())
    human_stream = io.StringIO()
    monkeypatch.setattr(mc.sys, "stderr", human_stream)

    mc._run_streaming_command(["optimum-cli", "export", "openvino", "out"])

    assert "consent=DECLINED argv=optimum-cli export openvino out" in human_stream.getvalue()
