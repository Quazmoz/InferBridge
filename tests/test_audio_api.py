import io
import struct
import wave

import pytest
from fastapi.testclient import TestClient

from app.config import BASE_DIR, Settings
from app.model_registry import ModelConfig
from app.server import create_app
from runtime.openvino_engine import MockEngine, MockWhisperEngine


def _wav(samples: bytes, *, channels: int = 1, rate: int = 16000, width: int = 2) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as target:
        target.setnchannels(channels)
        target.setsampwidth(width)
        target.setframerate(rate)
        target.writeframes(samples)
    return output.getvalue()


def _settings() -> Settings:
    return Settings(
        models_file=BASE_DIR / "models.json",
        models_dir=BASE_DIR / "models" / "openvino",
        force_mock=True,
    )


def _add_whisper_model(client: TestClient) -> None:
    manager = client.app.state.manager
    manager.catalog["whisper-test"] = ModelConfig(
        id="whisper-test",
        name="Whisper test",
        description="",
        backend="openvino-whisper",
        model_path="",
        source_model="",
        weight_format="fp16",
        recommended_device="CPU",
        max_context_len=128,
        max_output_tokens=0,
    )
    manager.engines["whisper-test"] = MockWhisperEngine("whisper-test")
    manager.devices["whisper-test"] = "MOCK"


def test_decode_wav_normalizes_pcm_and_downmixes_stereo():
    from app.audio_api import decode_wav

    mono, duration = decode_wav(_wav(struct.pack("<hh", -32768, 16384)))
    assert mono == [-1.0, 0.5]
    assert duration == pytest.approx(2 / 16000)

    stereo, _ = decode_wav(_wav(struct.pack("<hhhh", 32767, -32768, 0, 16384), channels=2))
    assert stereo == pytest.approx([-1 / 65536, 0.25])


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (_wav(struct.pack("<h", 1), rate=44100), "16 kHz"),
        (b"not a wav", "valid PCM WAV"),
    ],
)
def test_decode_wav_rejects_unsupported_or_malformed_input(payload, message):
    from app.audio_api import decode_wav

    with pytest.raises(ValueError, match=message):
        decode_wav(payload)


def test_audio_transcription_formats_and_wrong_model_kind():
    app = create_app(_settings())
    with TestClient(app) as client:
        _add_whisper_model(client)
        body = _wav(struct.pack("<h", 0) * 16000)
        response = client.post(
            "/v1/audio/transcriptions",
            data={"model": "whisper-test", "response_format": "json"},
            files={"file": ("sample.wav", body, "audio/wav")},
        )
        assert response.status_code == 200
        assert response.json() == {"text": "Mock transcription for 1.0 seconds of audio."}

        text = client.post(
            "/v1/audio/transcriptions",
            data={"model": "whisper-test", "response_format": "text"},
            files={"file": ("sample.wav", body, "audio/wav")},
        )
        assert text.status_code == 200
        assert text.text.startswith("Mock transcription")

        verbose = client.post(
            "/v1/audio/transcriptions",
            data={"model": "whisper-test", "response_format": "verbose_json"},
            files={"file": ("sample.wav", body, "audio/wav")},
        )
        assert verbose.status_code == 200
        assert verbose.json()["segments"] == [
            {
                "id": 0,
                "start": 0.0,
                "end": 1.0,
                "text": "Mock transcription for 1.0 seconds of audio.",
            }
        ]

        manager = client.app.state.manager
        manager.catalog["chat-test"] = ModelConfig(
            id="chat-test",
            name="Chat test",
            description="",
            backend="openvino-genai",
            model_path="",
            source_model="",
            weight_format="fp16",
            recommended_device="CPU",
            max_context_len=128,
            max_output_tokens=0,
        )
        manager.engines["chat-test"] = MockEngine("chat-test")
        wrong_model = client.post(
            "/v1/audio/transcriptions",
            data={"model": "chat-test"},
            files={"file": ("sample.wav", body, "audio/wav")},
        )
        assert wrong_model.status_code == 400


def test_audio_transcription_rejects_bad_wav_and_unsupported_response_format():
    app = create_app(_settings())
    with TestClient(app) as client:
        _add_whisper_model(client)
        malformed = client.post(
            "/v1/audio/transcriptions",
            data={"model": "whisper-test"},
            files={"file": ("sample.wav", b"nope", "audio/wav")},
        )
        assert malformed.status_code == 400

        unsupported = client.post(
            "/v1/audio/transcriptions",
            data={"model": "whisper-test", "response_format": "xml"},
            files={"file": ("sample.wav", _wav(struct.pack("<h", 1)), "audio/wav")},
        )
        assert unsupported.status_code == 400
