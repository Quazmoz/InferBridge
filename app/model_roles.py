"""Model roles: which resident slot a catalog backend occupies.

InferBridge keeps at most one resident model per role so memory stays predictable:
one chat model, one embedding model, one reranker, one speech-to-text model and one
image-generation model.
The role is derived from the catalog ``backend`` and is never chosen by the client.
"""

from __future__ import annotations

ROLE_CHAT = "chat"
ROLE_EMBEDDING = "embedding"
ROLE_RERANK = "rerank"
ROLE_AUDIO = "audio"
ROLE_IMAGE = "image"
ROLES = (ROLE_CHAT, ROLE_EMBEDDING, ROLE_RERANK, ROLE_AUDIO, ROLE_IMAGE)

RERANK_BACKEND = "openvino-rerank"
WHISPER_BACKEND = "openvino-whisper"
IMAGE_GENERATION_BACKEND = "openvino-image-generation"
SUPPORTED_BACKENDS = (
    "openvino-genai",
    "openvino-embeddings",
    "openvino-vlm",
    RERANK_BACKEND,
    WHISPER_BACKEND,
    IMAGE_GENERATION_BACKEND,
)
# Shared by every Pydantic schema that accepts a catalog backend.
BACKEND_PATTERN = r"^(openvino-genai|openvino-embeddings|openvino-vlm|openvino-rerank|openvino-whisper|openvino-image-generation)$"

ROLE_LABELS = {
    ROLE_CHAT: "Chat",
    ROLE_EMBEDDING: "Embeddings",
    ROLE_RERANK: "Reranker",
    ROLE_AUDIO: "Speech-to-text",
    ROLE_IMAGE: "Image generation",
}


def role_for_backend(backend: object) -> str:
    """Return the slot role for a catalog or engine backend string (mock included)."""

    value = str(backend or "").lower()
    if "rerank" in value:
        return ROLE_RERANK
    if "embedding" in value:
        return ROLE_EMBEDDING
    if "whisper" in value:
        return ROLE_AUDIO
    if "image-generation" in value:
        return ROLE_IMAGE
    return ROLE_CHAT


def is_generation_backend(backend: object) -> bool:
    """True for text-generation and vision backends (the chat slot)."""

    return role_for_backend(backend) == ROLE_CHAT


def uses_output_budget(backend: object) -> bool:
    """Non-chat models do not use the catalog's generated-token budget."""

    return not is_generation_backend(backend)


def kind_phrase(backend: object) -> str:
    """Human phrase for a non-chat model in error copy ("an embedding model")."""

    role = role_for_backend(backend)
    if role == ROLE_RERANK:
        return "a reranker model"
    if role == ROLE_AUDIO:
        return "a speech-to-text model"
    if role == ROLE_IMAGE:
        return "an image generation model"
    return "an embedding model"
