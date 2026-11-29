import json
from functools import partial

import httpx
import pytest

from pantheon.utils.adapters.gemini_adapter import GeminiAdapter

PNG_DATA = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jR8sAAAAASUVORK5CYII="
)


@pytest.mark.asyncio
async def test_parallel_tool_results_share_one_gemini_user_turn(monkeypatch):
    requests = []

    def respond(request):
        requests.append(json.loads(request.content)["contents"])
        return httpx.Response(200, text='data: {"candidates":[{"finishReason":"STOP"}]}\n\n')

    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))
    monkeypatch.setattr("pantheon.utils.adapters.gemini_adapter.httpx.AsyncClient", client)

    await GeminiAdapter().acompletion(
        model="gemini/gemini-3.5-flash",
        api_key="test-key",
        base_url="https://gemini.example",
        messages=[
            {"role": "user", "content": "Read the temperature and capture an image."},
            {
                "role": "assistant",
                "tool_calls": [
                    {"id": "call_1", "function": {"name": "temperature", "arguments": "{}"}},
                    {"id": "call_2", "function": {"name": "capture", "arguments": "{}"}},
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "name": "temperature",
                "content": '{"celsius": 18}',
            },
            {
                "role": "tool",
                "tool_call_id": "call_2",
                "name": "capture",
                "content": [
                    {"type": "text", "text": "Captured image"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG_DATA}"}},
                ],
            },
            {"role": "user", "content": "Check the temperature again."},
            {
                "role": "assistant",
                "tool_calls": [
                    {"id": "call_3", "function": {"name": "temperature", "arguments": "{}"}},
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_3",
                "name": "temperature",
                "content": '{"celsius": 24}',
            },
        ],
    )

    assert len(requests) == 1
    contents = requests[0]
    assert [entry["role"] for entry in contents] == ["user", "model", "user", "user", "model", "user"]
    assert contents[2]["parts"] == [
        {"functionResponse": {"name": "temperature", "response": {"celsius": 18}}},
        {"functionResponse": {"name": "capture", "response": {"result": "Captured image"}}},
        {"inline_data": {"mime_type": "image/png", "data": PNG_DATA}},
    ]
    assert contents[-1]["parts"] == [
        {"functionResponse": {"name": "temperature", "response": {"celsius": 24}}},
    ]
