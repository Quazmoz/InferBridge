"""OpenAI-compatible speech transcription endpoint."""

from __future__ import annotations

import asyncio
import io
import logging
import re
import time
import wave
from typing import Any, Callable

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import PlainTextResponse

from app.model_roles import ROLE_AUDIO, role_for_backend

logger = logging.getLogger("ov-llm.audio-api")

MAX_AUDIO_BYTES = 25 * 1024 * 1024
MAX_AUDIO_SECONDS = 600
_RESPONSE_FORMATS = frozenset({"json", "text", "verbose_json", "srt", "vtt"})


def decode_wav(data: bytes) -> tuple[list[float], float]:
    """Decode bounded PCM WAV samples into Whisper's 16 kHz mono float input."""

    try:
        with wave.open(io.BytesIO(data), "rb") as source:
            channels = source.getnchannels()
            sample_width = source.getsampwidth()
            sample_rate = source.getframerate()
            frames = source.getnframes()
            if source.getcomptype() != "NONE":
                raise ValueError("Only uncompressed PCM WAV audio is supported.")
            if channels not in (1, 2):
                raise ValueError("WAV audio must be mono or stereo.")
            if sample_width not in (1, 2, 3, 4):
                raise ValueError("WAV audio must use 8-, 16-, 24-, or 32-bit PCM.")
            if sample_rate != 16000:
                raise ValueError("WAV audio must be sampled at 16 kHz.")
            duration = frames / sample_rate
            if frames < 1:
                raise ValueError("WAV audio is empty.")
            if duration > MAX_AUDIO_SECONDS:
                raise ValueError(f"WAV audio must be {MAX_AUDIO_SECONDS} seconds or shorter.")
            raw = source.readframes(frames)
    except (EOFError, wave.Error) as exc:
        raise ValueError("Upload a valid PCM WAV file.") from exc

    if len(raw) != frames * channels * sample_width:
        raise ValueError("WAV audio is truncated.")

    import numpy as np

    if sample_width == 1:
        samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128) / 128
    elif sample_width == 2:
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768
    elif sample_width == 3:
        packed = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        values = packed[:, 0] | (packed[:, 1] << 8) | (packed[:, 2] << 16)
        samples = ((values ^ 0x800000) - 0x800000).astype(np.float32) / 8388608
    else:
        samples = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648

    if channels == 2:
        samples = samples.reshape(-1, 2).mean(axis=1)
    return samples.tolist(), duration


def _result_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    texts = getattr(result, "texts", None)
    if texts is None:
        raise RuntimeError("Whisper returned an unsupported transcription result.")
    return "".join(str(text) for text in texts)


def _segments(result: Any, text: str, duration: float) -> list[dict[str, Any]]:
    chunks = getattr(result, "chunks", None) or []
    if not chunks and text:
        return [{"id": 0, "start": 0.0, "end": duration, "text": text}]
    return [
        {
            "id": index,
            "start": float(chunk.start_ts),
            "end": float(chunk.end_ts),
            "text": str(chunk.text),
        }
        for index, chunk in enumerate(chunks)
    ]


def _timestamp(seconds: float, separator: str) -> str:
    milliseconds = max(0, round(seconds * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    whole_seconds, milliseconds = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{whole_seconds:02}{separator}{milliseconds:03}"


def install_audio_api(
    app: FastAPI,
    *,
    manager: Any,
    dependencies: list[Any],
    resolve_engine: Callable[[str], Any],
    record_key_metrics: Callable[[int, int, float], None],
) -> None:
    """Register ``POST /v1/audio/transcriptions``."""

    from app.engine_handoff_safety import current_engine_lease

    @app.post("/v1/audio/transcriptions", dependencies=dependencies)
    async def create_transcription(
        file: UploadFile = File(...),
        model: str = Form(min_length=1, max_length=128),
        response_format: str = Form(default="json", max_length=32),
        language: str | None = Form(default=None, max_length=3),
        prompt: str | None = Form(default=None, max_length=1000),
        temperature: float = Form(default=0.0, ge=0.0, le=1.0),
    ):
        try:
            payload = await file.read(MAX_AUDIO_BYTES + 1)
        finally:
            await file.close()
        if len(payload) > MAX_AUDIO_BYTES:
            raise HTTPException(status_code=413, detail="Audio upload exceeds 25 MiB.")
        if response_format not in _RESPONSE_FORMATS:
            raise HTTPException(
                status_code=400,
                detail="response_format must be json, text, verbose_json, srt or vtt.",
            )
        if language is not None and not re.fullmatch(r"[A-Za-z]{2,3}", language):
            raise HTTPException(status_code=400, detail="language must be a two- or three-letter code.")

        try:
            samples, duration = await asyncio.to_thread(decode_wav, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        engine = resolve_engine(model)
        if role_for_backend(getattr(engine, "backend", "")) != ROLE_AUDIO:
            raise HTTPException(status_code=400, detail=f"Model '{model}' is not a Whisper model.")

        options: dict[str, Any] = {"temperature": temperature}
        if language:
            options["language"] = f"<|{language.lower()}|>"
        if prompt:
            options["initial_prompt"] = prompt
        if response_format in {"verbose_json", "srt", "vtt"}:
            options["return_timestamps"] = True

        started = time.perf_counter()
        try:
            async with manager._track_generation():
                async with current_engine_lease(manager, engine) as active_engine:
                    worker = asyncio.create_task(
                        asyncio.to_thread(active_engine.transcribe, samples, **options)
                    )
                    result, cancellation = await manager._await_resilient_future(worker)
                    if cancellation is not None:
                        raise cancellation
            text = _result_text(result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Audio transcription failed: %s", exc)
            raise HTTPException(
                status_code=500,
                detail="Audio transcription failed; see server logs for the request ID.",
            ) from exc

        latency = time.perf_counter() - started
        manager.record_request(engine.model_id, 0, 0, latency)
        record_key_metrics(0, 0, latency)
        if response_format == "text":
            return PlainTextResponse(text)
        if response_format == "srt":
            cues = _segments(result, text, duration)
            return PlainTextResponse(
                "\n\n".join(
                    f"{index}\n{_timestamp(item['start'], ',')} --> "
                    f"{_timestamp(item['end'], ',')}\n{item['text']}"
                    for index, item in enumerate(cues, start=1)
                ),
                media_type="application/x-subrip",
            )
        if response_format == "vtt":
            cues = _segments(result, text, duration)
            return PlainTextResponse(
                "WEBVTT\n\n"
                + "\n\n".join(
                    f"{_timestamp(item['start'], '.')} --> "
                    f"{_timestamp(item['end'], '.')}\n{item['text']}"
                    for item in cues
                ),
                media_type="text/vtt",
            )
        if response_format == "verbose_json":
            return {
                "task": "transcribe",
                "language": str(getattr(result, "language", None) or language or "und")
                .strip("<>|"),
                "duration": duration,
                "text": text,
                "segments": _segments(result, text, duration),
            }
        return {"text": text}
