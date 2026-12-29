import asyncio
import json

import pytest
from fastapi.responses import StreamingResponse

from app.anthropic_api import (
    MessagesRequest,
    stream_response,
    to_chat_request,
    to_message_response,
)
from app.openai_api import (
    ChatCompletionMessage,
    ChatCompletionResponse,
    ChatCompletionResponseChoice,
    ToolCall,
    UsageInfo,
)


def test_messages_translate_system_tool_use_and_tool_result():
    request = MessagesRequest(
        model="chat",
        max_tokens=32,
        system=[{"type": "text", "text": "Be concise."}],
        messages=[
            {"role": "user", "content": [{"type": "text", "text": "Lookup this."}]},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "lookup",
                        "input": {"query": "this"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "Found it."}
                ],
            },
        ],
        tools=[{"name": "lookup", "input_schema": {"type": "object"}}],
        tool_choice={"type": "tool", "name": "lookup"},
    )

    translated = to_chat_request(request)

    assert [message.role for message in translated.messages] == [
        "system",
        "user",
        "assistant",
        "tool",
    ]
    assert translated.messages[2].tool_calls[0]["function"]["name"] == "lookup"
    assert translated.messages[3].tool_call_id == "toolu_1"
    assert translated.tool_choice == {"type": "function", "function": {"name": "lookup"}}


def test_messages_reject_malformed_role_and_image_source():
    malformed = (
        {
            "model": "chat",
            "max_tokens": 8,
            "messages": [{"role": [], "content": "hello"}],
        },
        {
            "model": "chat",
            "max_tokens": 8,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": [], "data": "AA=="},
                        }
                    ],
                }
            ],
        },
    )
    for payload in malformed:
        with pytest.raises(ValueError):
            to_chat_request(MessagesRequest(**payload))


def test_non_stream_response_maps_tool_input_and_usage():
    response = ChatCompletionResponse(
        id="chatcmpl-test",
        model="chat",
        created=1,
        choices=[
            ChatCompletionResponseChoice(
                index=0,
                message=ChatCompletionMessage(
                    role="assistant",
                    content="Searching.",
                    tool_calls=[
                        ToolCall(
                            id="call_1",
                            function={"name": "lookup", "arguments": '{"query":"x"}'},
                        )
                    ],
                ),
                finish_reason="tool_calls",
            )
        ],
        usage=UsageInfo(prompt_tokens=7, completion_tokens=3, total_tokens=10),
    )

    message = to_message_response(response)

    assert message["type"] == "message"
    assert message["content"] == [
        {"type": "text", "text": "Searching."},
        {"type": "tool_use", "id": "call_1", "name": "lookup", "input": {"query": "x"}},
    ]
    assert message["stop_reason"] == "tool_use"
    assert message["usage"] == {"input_tokens": 7, "output_tokens": 3}


def test_stream_emits_anthropic_tool_events_in_protocol_order():
    async def source():
        yield (
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"toolu_1",'
            b'"function":{"name":"lookup","arguments":"{\\"query\\":\\"x\\"}"}}]},'
            b'"finish_reason":null}]}\n\n'
        )
        yield b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n\n'
        yield b'data: {"choices":[],"usage":{"completion_tokens":2}}\n\n'
        yield b"data: [DONE]\n\n"

    converted = stream_response(
        StreamingResponse(source(), media_type="text/event-stream"), "chat", 5
    )

    async def collect():
        return [part async for part in converted.body_iterator]

    body = "".join(asyncio.run(collect()))
    events = [line[7:] for line in body.splitlines() if line.startswith("event: ")]
    assert events == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    payloads = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    assert payloads[1]["content_block"]["input"] == {}
    assert payloads[2]["delta"]["partial_json"] == '{"query":"x"}'
    assert payloads[4]["delta"]["stop_reason"] == "tool_use"
