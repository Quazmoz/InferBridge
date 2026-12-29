import base64
import io
import sys
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import BASE_DIR, Settings
from app.model_registry import ModelConfig
from app.server import create_app
from runtime.openvino_engine import (
    MockEngine,
    MockImageGenerationEngine,
    OpenVINOImageGenerationEngine,
    create_engine,
)


def _settings() -> Settings:
    return Settings(
        models_file=BASE_DIR / "models.json",
        models_dir=BASE_DIR / "models" / "openvino",
        force_mock=True,
    )


def _add_model(client: TestClient, *, backend: str = "openvino-image-generation") -> None:
    manager = client.app.state.manager
    manager.catalog["image-test"] = ModelConfig(
        id="image-test",
        name="Image test",
        description="",
        backend=backend,
        model_path="",
        source_model="",
        weight_format="fp16",
        recommended_device="CPU",
        max_context_len=512,
        max_output_tokens=0,
    )
    manager.engines["image-test"] = (
        MockImageGenerationEngine("image-test")
        if backend == "openvino-image-generation"
        else MockEngine("image-test")
    )
    manager.devices["image-test"] = "MOCK"


def test_image_generation_returns_bounded_base64_pngs() -> None:
    with TestClient(create_app(_settings())) as client:
        _add_model(client)
        response = client.post(
            "/v1/images/generations",
            json={
                "model": "image-test",
                "prompt": "A blue square",
                "width": 640,
                "height": 512,
                "n": 2,
                "seed": 17,
            },
        )

    assert response.status_code == 200
    images = response.json()["data"]
    assert len(images) == 2
    png = base64.b64decode(images[0]["b64_json"], validate=True)
    with Image.open(io.BytesIO(png)) as image:
        assert image.format == "PNG"
        assert image.size == (640, 512)


def test_image_generation_rejects_wrong_role_and_invalid_dimensions() -> None:
    with TestClient(create_app(_settings())) as client:
        _add_model(client, backend="openvino-genai")
        wrong_role = client.post(
            "/v1/images/generations",
            json={"model": "image-test", "prompt": "A blue square"},
        )
        invalid_dimensions = client.post(
            "/v1/images/generations",
            json={"model": "image-test", "prompt": "A blue square", "width": 333},
        )

    assert wrong_role.status_code == 400
    assert invalid_dimensions.status_code == 422


def test_image_generation_rejects_oversized_png_output(monkeypatch) -> None:
    monkeypatch.setattr("app.image_api.MAX_IMAGE_BYTES", 8)
    with TestClient(create_app(_settings())) as client:
        _add_model(client)
        response = client.post(
            "/v1/images/generations",
            json={"model": "image-test", "prompt": "A blue square"},
        )

    assert response.status_code == 502


def test_mock_factory_selects_image_generation_engine() -> None:
    engine = create_engine(
        model_id="image-test",
        model_path="",
        device="CPU",
        force_mock=True,
        backend="openvino-image-generation",
    )

    assert isinstance(engine, MockImageGenerationEngine)


def test_openvino_image_engine_passes_generation_options_and_serializes_png(monkeypatch) -> None:
    calls = {}

    class FakePipeline:
        def __init__(self, model_path, device):
            calls["model"] = (model_path, device)

        def generate(self, prompt, **options):
            calls["generate"] = (prompt, options)
            return SimpleNamespace(data=np.zeros((1, 64, 64, 3), dtype=np.uint8))

    monkeypatch.setitem(
        sys.modules,
        "openvino_genai",
        SimpleNamespace(Text2ImagePipeline=FakePipeline),
    )
    engine = OpenVINOImageGenerationEngine("image-test", "models/image-test", "CPU")
    images = engine.generate_png(
        "A blue square",
        width=64,
        height=64,
        num_images=1,
        num_inference_steps=5,
        guidance_scale=4.5,
        seed=17,
        negative_prompt="blur",
    )

    assert calls["generate"] == (
        "A blue square",
        {
            "width": 64,
            "height": 64,
            "num_images_per_prompt": 1,
            "num_inference_steps": 5,
            "guidance_scale": 4.5,
            "rng_seed": 17,
            "negative_prompt": "blur",
        },
    )
    with Image.open(io.BytesIO(images[0])) as image:
        assert image.size == (64, 64)
        assert image.format == "PNG"

    engine.close()
    with pytest.raises(RuntimeError, match="closed"):
        engine.generate_png(
            "A blue square",
            width=64,
            height=64,
            num_images=1,
            num_inference_steps=5,
            guidance_scale=4.5,
        )
