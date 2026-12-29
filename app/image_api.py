"""Bounded text-to-image API for local OpenVINO GenAI pipelines."""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, model_validator

from app.model_roles import ROLE_IMAGE, role_for_backend

logger = logging.getLogger(__name__)

MAX_PROMPT_CHARS = 4_000
MAX_IMAGE_BYTES = 16 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class ImageGenerationRequest(BaseModel):
    model: str = Field(min_length=1, max_length=128)
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS)
    negative_prompt: str | None = Field(default=None, max_length=1_000)
    width: int = Field(default=512, ge=256, le=1_024)
    height: int = Field(default=512, ge=256, le=1_024)
    n: int = Field(default=1, ge=1, le=2)
    num_inference_steps: int = Field(default=20, ge=1, le=50)
    guidance_scale: float = Field(default=7.5, ge=0.0, le=20.0)
    seed: int | None = Field(default=None, ge=0, le=4_294_967_295)

    @model_validator(mode="after")
    def validate_dimensions(self) -> ImageGenerationRequest:
        if self.width % 64 or self.height % 64:
            raise ValueError("width and height must be multiples of 64.")
        return self


def install_image_api(
    app: FastAPI,
    *,
    manager: Any,
    dependencies: list[Any],
    resolve_engine: Callable[[str], Any],
    record_key_metrics: Callable[[int, int, float], None],
) -> None:
    """Register ``POST /v1/images/generations``."""

    from app.engine_handoff_safety import current_engine_lease

    @app.post("/v1/images/generations", dependencies=dependencies)
    async def create_image(body: ImageGenerationRequest):
        if not body.prompt.strip():
            raise HTTPException(status_code=400, detail="prompt must not be blank.")

        engine = resolve_engine(body.model)
        if role_for_backend(getattr(engine, "backend", "")) != ROLE_IMAGE:
            raise HTTPException(
                status_code=400,
                detail=f"Model '{body.model}' is not an image-generation model.",
            )

        options: dict[str, Any] = {
            "width": body.width,
            "height": body.height,
            "num_images": body.n,
            "num_inference_steps": body.num_inference_steps,
            "guidance_scale": body.guidance_scale,
            "seed": body.seed,
            "negative_prompt": body.negative_prompt,
        }
        started = time.perf_counter()
        try:
            async with manager._track_generation():
                async with current_engine_lease(manager, engine) as active_engine:
                    worker = asyncio.create_task(
                        asyncio.to_thread(active_engine.generate_png, body.prompt, **options)
                    )
                    images, cancellation = await manager._await_resilient_future(worker)
                    if cancellation is not None:
                        raise cancellation
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Image generation failed: %s", exc)
            raise HTTPException(
                status_code=500,
                detail="Image generation failed; see server logs for the request ID.",
            ) from exc

        if (
            not isinstance(images, list)
            or len(images) != body.n
            or any(
                not isinstance(image, bytes) or not image.startswith(PNG_SIGNATURE)
                for image in images
            )
            or sum(len(image) for image in images) > MAX_IMAGE_BYTES
        ):
            raise HTTPException(
                status_code=502,
                detail="The image engine returned invalid or oversized PNG output.",
            )

        latency = time.perf_counter() - started
        manager.record_request(engine.model_id, 0, 0, latency)
        record_key_metrics(0, 0, latency)
        return {
            "created": int(time.time()),
            "data": [{"b64_json": base64.b64encode(image).decode("ascii")} for image in images],
        }
