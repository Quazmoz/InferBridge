import json

from app import model_registry
from runtime.model_artifacts import validate_openvino_model_dir

_VALID_IR_XML = "<net name='model' version='11'></net>"


def _write_ready_model(tmp_path, marker: str = "openvino_model.xml"):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / marker).write_text(_VALID_IR_XML, encoding="utf-8")
    (model_dir / marker).with_suffix(".bin").write_bytes(b"weights")
    (model_dir / "config.json").write_text(
        json.dumps({"model_type": "test"}),
        encoding="utf-8",
    )
    return model_dir


def _write_ready_image_pipeline(tmp_path):
    model_dir = tmp_path / "image"
    model_dir.mkdir()
    (model_dir / "model_index.json").write_text(
        json.dumps(
            {
                "_class_name": "OVStableDiffusionPipeline",
                "text_encoder": ["transformers", "CLIPTextModel"],
                "unet": ["diffusers", "UNet2DConditionModel"],
                "vae_decoder": ["diffusers", "AutoencoderKL"],
                "tokenizer": ["transformers", "CLIPTokenizer"],
                "scheduler": ["diffusers", "DDIMScheduler"],
            }
        ),
        encoding="utf-8",
    )
    for component in ("text_encoder", "unet", "vae_decoder"):
        component_dir = model_dir / component
        component_dir.mkdir()
        (component_dir / "openvino_model.xml").write_text(_VALID_IR_XML, encoding="utf-8")
        (component_dir / "openvino_model.bin").write_bytes(b"weights")
        (component_dir / "config.json").write_text("{}", encoding="utf-8")
    for component, config in (
        ("tokenizer", "tokenizer_config.json"),
        ("scheduler", "scheduler_config.json"),
    ):
        component_dir = model_dir / component
        component_dir.mkdir()
        (component_dir / config).write_text("{}", encoding="utf-8")
    return model_dir


def test_missing_model_directory_is_not_ready(tmp_path):
    result = validate_openvino_model_dir(tmp_path / "missing")

    assert result.ready is False
    assert "does not exist" in result.reason


def test_ir_xml_without_weights_or_config_is_not_ready(tmp_path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "openvino_model.xml").write_text(_VALID_IR_XML, encoding="utf-8")

    result = validate_openvino_model_dir(model_dir)

    assert result.ready is False
    assert "openvino_model.bin" in result.reason
    assert model_registry.is_openvino_model_dir(model_dir) is False


def test_truncated_ir_xml_is_not_ready(tmp_path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "openvino_model.xml").write_text("<net>", encoding="utf-8")
    (model_dir / "openvino_model.bin").write_bytes(b"weights")
    (model_dir / "config.json").write_text("{}", encoding="utf-8")

    result = validate_openvino_model_dir(model_dir)

    assert result.ready is False
    assert "truncated" in result.reason


def test_thorough_validation_rejects_corruption_between_valid_xml_boundaries(tmp_path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    malformed = "<net>" + ("<layers></layers>" * 600) + "<broken></net>"
    (model_dir / "openvino_model.xml").write_text(malformed, encoding="utf-8")
    (model_dir / "openvino_model.bin").write_bytes(b"weights")
    (model_dir / "config.json").write_text("{}", encoding="utf-8")

    # Frequent model-list polling uses the bounded boundary probe.
    assert validate_openvino_model_dir(model_dir).ready is True

    # Publication parses the entire XML stream before replacing a working model.
    result = validate_openvino_model_dir(model_dir, thorough=True)
    assert result.ready is False
    assert "malformed" in result.reason


def test_empty_weights_are_not_ready(tmp_path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "openvino_model.xml").write_text(_VALID_IR_XML, encoding="utf-8")
    (model_dir / "openvino_model.bin").write_bytes(b"")
    (model_dir / "config.json").write_text("{}", encoding="utf-8")

    result = validate_openvino_model_dir(model_dir)

    assert result.ready is False
    assert "missing or empty" in result.reason


def test_invalid_config_is_not_ready(tmp_path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "openvino_model.xml").write_text(_VALID_IR_XML, encoding="utf-8")
    (model_dir / "openvino_model.bin").write_bytes(b"weights")
    (model_dir / "config.json").write_text("not-json", encoding="utf-8")

    result = validate_openvino_model_dir(model_dir)

    assert result.ready is False
    assert "config.json" in result.reason


def test_standard_openvino_model_artifact_is_ready(tmp_path):
    model_dir = _write_ready_model(tmp_path)

    result = validate_openvino_model_dir(model_dir, thorough=True)

    assert result.ready is True
    assert result.ir_xml == model_dir / "openvino_model.xml"
    assert result.ir_bin == model_dir / "openvino_model.bin"
    assert model_registry.is_openvino_model_dir(model_dir) is True


def test_language_model_artifact_is_ready(tmp_path):
    model_dir = _write_ready_model(tmp_path, "openvino_language_model.xml")

    result = validate_openvino_model_dir(model_dir, thorough=True)

    assert result.ready is True
    assert result.ir_xml == model_dir / "openvino_language_model.xml"
    assert result.ir_bin == model_dir / "openvino_language_model.bin"


def test_whisper_artifact_requires_complete_encoder_decoder_and_generation_config(tmp_path):
    model_dir = _write_ready_model(tmp_path, "openvino_encoder_model.xml")
    for name in ("openvino_decoder_model.xml", "openvino_decoder_with_past_model.xml"):
        (model_dir / name).write_text(_VALID_IR_XML, encoding="utf-8")
        (model_dir / name).with_suffix(".bin").write_bytes(b"weights")
    (model_dir / "generation_config.json").write_text("{}", encoding="utf-8")

    result = validate_openvino_model_dir(model_dir, thorough=True)

    assert result.ready is True
    assert result.ir_xml == model_dir / "openvino_encoder_model.xml"


def test_whisper_artifact_missing_decoder_is_not_ready(tmp_path):
    model_dir = _write_ready_model(tmp_path, "openvino_encoder_model.xml")
    result = validate_openvino_model_dir(model_dir)

    assert result.ready is False
    assert "openvino_decoder_model.xml" in result.reason


def test_text_to_image_pipeline_artifact_is_ready(tmp_path):
    model_dir = _write_ready_image_pipeline(tmp_path)

    result = validate_openvino_model_dir(model_dir, thorough=True)

    assert result.ready is True
    assert result.ir_xml == model_dir / "unet" / "openvino_model.xml"
    assert model_registry.is_openvino_model_dir(model_dir) is True


def test_text_to_image_pipeline_requires_all_components(tmp_path):
    model_dir = _write_ready_image_pipeline(tmp_path)
    (model_dir / "vae_decoder" / "openvino_model.bin").unlink()

    result = validate_openvino_model_dir(model_dir)

    assert result.ready is False
    assert "vae_decoder" in result.reason
