"""Anthropic Messages API compatibility for the supported chat subset."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.openai_api import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    FunctionDefinition,
    ToolDefinition,
)


class AnthropicTool(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=16_384)
    input_schema: dict[str, Any]


class MessagesRequest(BaseModel):
    model: str = Field(min_length=1, max_length=256)
    messages: list[dict[str, Any]] = Field(min_length=1, max_length=4096)
    max_tokens: int = Field(ge=1)
    system: str | list[dict[str, Any]] | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=1.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    stop_sequences: list[str] | None = Field(default=None, max_length=16)
    stream: bool = False
    tools: list[AnthropicTool] | None = Field(default=None, max_length=128)
    tool_choice: dict[str, Any] | None = None


def _image_part(block: dict[str, Any]) -> dict[str, Any]:
    source = block.get("source")
    if not isinstance(source, dict) or source.get("type") != "base64":
        raise ValueError("Only base64 image sources are supported.")
    media_type, data = source.get("media_type"), source.get("data")
    if (
        not isinstance(media_type, str)
        or media_type not in {"image/jpeg", "image/png", "image/webp"}
        or not isinstance(data, str)
    ):
        raise ValueError("The image source must contain supported base64 image data.")
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{media_type};base64,{data}"},
    }


def _collapse_content(parts: list[dict[str, Any]]) -> str | list[dict[str, Any]]:
    if all(part.get("type") == "text" for part in parts):
        return "".join(str(part.get("text") or "") for part in parts)
    return parts


def _text_only(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces: list[str] = []
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                raise ValueError("Tool results and system prompts support text blocks only.")
            text = block.get("text")
            if not isinstance(text, str):
                raise ValueError("Text blocks must contain a string.")
            pieces.append(text)
        return "".join(pieces)
    raise ValueError("Message content must be a string or a list of content blocks.")


def to_chat_request(request: MessagesRequest) -> ChatCompletionRequest:
    messages: list[ChatMessage] = []
    if request.system is not None:
        system = _text_only(request.system) if isinstance(request.system, list) else request.system
        if system:
            messages.append(ChatMessage(role="system", content=system))

    for message in request.messages:
        role = message.get("role")
        content = message.get("content", "")
        if not isinstance(role, str) or role not in {"user", "assistant"}:
            raise ValueError("Messages roles must be 'user' or 'assistant'.")
        if isinstance(content, str):
            messages.append(ChatMessage(role=role, content=content))
            continue
        if not isinstance(content, list):
            raise ValueError("Message content must be a string or a list of content blocks.")

        if role == "assistant":
            parts: list[dict[str, Any]] = []
            tool_calls: list[dict[str, Any]] = []
            for block in content:
                if not isinstance(block, dict):
                    raise ValueError("Content blocks must be objects.")
                block_type = block.get("type")
                if block_type == "text":
                    text = block.get("text")
                    if not isinstance(text, str):
                        raise ValueError("Text blocks must contain a string.")
                    parts.append({"type": "text", "text": text})
                elif block_type == "image":
                    parts.append(_image_part(block))
                elif block_type == "tool_use":
                    name, call_id, arguments = (
                        block.get("name"),
                        block.get("id"),
                        block.get("input"),
                    )
                    if (
                        not isinstance(name, str)
                        or not name
                        or not isinstance(call_id, str)
                        or not call_id
                        or not isinstance(arguments, dict)
                    ):
                        raise ValueError("Tool-use blocks require an id, name, and object input.")
                    tool_calls.append(
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(arguments, separators=(",", ":")),
                            },
                        }
                    )
                else:
                    raise ValueError(f"Unsupported assistant content block: {block_type!r}.")
            messages.append(
                ChatMessage(
                    role=role,
                    content=_collapse_content(parts) or None,
                    tool_calls=tool_calls or None,
                )
            )
            continue

        emitted = len(messages)
        parts = []
        for block in content:
            if not isinstance(block, dict):
                raise ValueError("Content blocks must be objects.")
            block_type = block.get("type")
            if block_type == "text":
                text = block.get("text")
                if not isinstance(text, str):
                    raise ValueError("Text blocks must contain a string.")
                parts.append({"type": "text", "text": text})
            elif block_type == "image":
                parts.append(_image_part(block))
            elif block_type == "tool_result":
                if parts:
                    messages.append(ChatMessage(role="user", content=_collapse_content(parts)))
                    parts = []
                call_id = block.get("tool_use_id")
                if not isinstance(call_id, str) or not call_id:
                    raise ValueError("Tool-result blocks require a tool_use_id.")
                messages.append(
                    ChatMessage(
                        role="tool",
                        tool_call_id=call_id,
                        content=_text_only(block.get("content", "")),
                    )
                )
            else:
                raise ValueError(f"Unsupported user content block: {block_type!r}.")
        if parts:
            messages.append(ChatMessage(role="user", content=_collapse_content(parts)))
        if len(messages) == emitted:
            messages.append(ChatMessage(role="user", content=""))

    tools = [
        ToolDefinition(
            function=FunctionDefinition(
                name=tool.name,
                description=tool.description,
                parameters=tool.input_schema,
            )
        )
        for tool in request.tools or []
    ]
    tool_choice: Any = None
    if request.tool_choice is not None:
        choice_type = request.tool_choice.get("type")
        if choice_type == "auto":
            tool_choice = "auto"
        elif choice_type == "any":
            tool_choice = "required"
        elif choice_type == "tool":
            name = request.tool_choice.get("name")
            if not isinstance(name, str) or name not in {tool.function.name for tool in tools}:
                raise ValueError("The selected tool_choice name must match a declared tool.")
            tool_choice = {"type": "function", "function": {"name": name}}
        else:
            raise ValueError("tool_choice type must be 'auto', 'any', or 'tool'.")
    if tool_choice == "required" and not tools:
        raise ValueError("tool_choice 'any' requires at least one tool.")

    return ChatCompletionRequest(
        model=request.model,
        messages=messages,
        max_tokens=request.max_tokens,
        temperature=request.temperature,
        top_p=request.top_p,
        stream=request.stream,
        stream_options={"include_usage": True} if request.stream else None,
        tools=tools or None,
        tool_choice=tool_choice,
        stop=request.stop_sequences,
    )


def _stop_reason(finish_reason: str | None) -> str:
    if finish_reason == "tool_calls":
        return "tool_use"
    if finish_reason == "length":
        return "max_tokens"
    return "end_turn"


def _tool_input(arguments: str) -> dict[str, Any]:
    try:
        value = json.loads(arguments)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=500, detail="Model returned invalid tool input.") from exc
    if not isinstance(value, dict):
        raise HTTPException(status_code=500, detail="Model returned invalid tool input.")
    return value


def to_message_response(response: ChatCompletionResponse) -> dict[str, Any]:
    if not response.choices:
        raise HTTPException(status_code=500, detail="Model returned an empty completion.")
    choice = response.choices[0]
    content: list[dict[str, Any]] = []
    if choice.message.content:
        content.append({"type": "text", "text": choice.message.content})
    for call in choice.message.tool_calls or []:
        content.append(
            {
                "type": "tool_use",
                "id": call.id,
                "name": call.function.name,
                "input": _tool_input(call.function.arguments),
            }
        )
    usage = response.usage
    return {
        "id": "msg_" + uuid.uuid4().hex,
        "type": "message",
        "role": "assistant",
        "model": response.model,
        "content": content,
        "stop_reason": _stop_reason(choice.finish_reason),
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage.prompt_tokens if usage else 0,
            "output_tokens": usage.completion_tokens if usage else 0,
        },
    }


def _event(name: str, payload: dict[str, Any]) -> str:
    return f"event: {name}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"


def _data_from_event(raw: str) -> str | None:
    values = [line[5:].lstrip() for line in raw.splitlines() if line.startswith("data:")]
    return "\n".join(values) if values else None


async def _message_events(
    source: AsyncIterator[bytes | str], model: str, input_tokens: int
) -> AsyncIterator[str]:
    message_id = "msg_" + uuid.uuid4().hex
    yield _event(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": input_tokens, "output_tokens": 0},
            },
        },
    )

    pending = ""
    next_content_index = 0
    text_index: int | None = None
    finish_reason = "stop"
    output_tokens = 0
    saw_usage = False
    stream_done = False

    def consume(raw: str) -> list[str]:
        nonlocal \
            next_content_index, \
            text_index, \
            finish_reason, \
            output_tokens, \
            saw_usage, \
            stream_done
        data = _data_from_event(raw)
        if data is None:
            return []
        if data == "[DONE]":
            stream_done = True
            return []
        try:
            chunk = json.loads(data)
        except ValueError as exc:
            raise RuntimeError("The chat stream returned invalid event data.") from exc
        if not isinstance(chunk, dict):
            raise RuntimeError("The chat stream returned an invalid event.")

        events: list[str] = []
        usage = chunk.get("usage")
        if isinstance(usage, dict):
            output_tokens = int(usage.get("completion_tokens", 0) or 0)
            saw_usage = True
        choices = chunk.get("choices")
        if not isinstance(choices, list):
            raise RuntimeError("The chat stream returned invalid choices.")
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            if not isinstance(delta, dict):
                continue
            text = delta.get("content")
            if isinstance(text, str) and text:
                if text_index is None:
                    text_index = next_content_index
                    next_content_index += 1
                    events.append(
                        _event(
                            "content_block_start",
                            {
                                "type": "content_block_start",
                                "index": text_index,
                                "content_block": {"type": "text", "text": ""},
                            },
                        )
                    )
                events.append(
                    _event(
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": text_index,
                            "delta": {"type": "text_delta", "text": text},
                        },
                    )
                )
            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                if not isinstance(function, dict):
                    continue
                name = function.get("name")
                call_id = call.get("id")
                arguments = function.get("arguments", "{}")
                if (
                    not isinstance(name, str)
                    or not name
                    or not isinstance(call_id, str)
                    or not call_id
                ):
                    raise RuntimeError("The chat stream returned an incomplete tool call.")
                if not isinstance(arguments, str):
                    raise RuntimeError("The chat stream returned invalid tool arguments.")
                index = next_content_index
                next_content_index += 1
                events.append(
                    _event(
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": index,
                            "content_block": {
                                "type": "tool_use",
                                "id": call_id,
                                "name": name,
                                "input": {},
                            },
                        },
                    )
                )
                if arguments:
                    events.append(
                        _event(
                            "content_block_delta",
                            {
                                "type": "content_block_delta",
                                "index": index,
                                "delta": {"type": "input_json_delta", "partial_json": arguments},
                            },
                        )
                    )
                events.append(
                    _event(
                        "content_block_stop",
                        {"type": "content_block_stop", "index": index},
                    )
                )
            if choice.get("finish_reason"):
                finish_reason = str(choice["finish_reason"])
        return events

    async for chunk in source:
        pending += chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
        pending = pending.replace("\r\n", "\n")
        while "\n\n" in pending:
            raw, pending = pending.split("\n\n", 1)
            for event in consume(raw):
                yield event
    if pending.strip():
        for event in consume(pending):
            yield event
    if not stream_done or not saw_usage:
        raise RuntimeError("The chat stream ended before its final usage event.")
    if text_index is not None:
        yield _event(
            "content_block_stop",
            {"type": "content_block_stop", "index": text_index},
        )
    yield _event(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": _stop_reason(finish_reason), "stop_sequence": None},
            "usage": {"output_tokens": output_tokens},
        },
    )
    yield _event("message_stop", {"type": "message_stop"})


def stream_response(
    response: StreamingResponse, model: str, input_tokens: int
) -> StreamingResponse:
    return StreamingResponse(
        _message_events(response.body_iterator, model, input_tokens),
        status_code=response.status_code,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        background=response.background,
    )
