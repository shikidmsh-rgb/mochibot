"""Tests for native Gemini REST API (v1beta generateContent) and OpenAI extra_content passthrough."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import httpx
import pytest

from mochi import config
from mochi.admin import admin_db
from mochi.execution_diagnostics import model_facts
from mochi.llm import (
    GeminiProvider,
    _make_client,
    _parse_openai_tool_calls,
)
from mochi.token_accounting import usage_units


def _mock_transport(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_gemini_request_multimodal_tools_thinking_and_fallback(monkeypatch):
    captured: list[tuple[str, dict, dict]] = []
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        body = json.loads(request.content.decode("utf-8"))
        captured.append((str(request.url), dict(request.headers), body))
        if call_count == 1:
            return httpx.Response(
                400,
                json={"error": {"message": "Invalid JSON payload: Unknown name \"thinkingLevel\""}},
            )
        return httpx.Response(
            200,
            json={
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [
                            {"thought": True, "text": "internal thought"},
                            {"text": '{"ok": true}'},
                        ],
                    },
                    "finishReason": "STOP",
                }],
                "usageMetadata": {
                    "promptTokenCount": 120,
                    "candidatesTokenCount": 15,
                    "thoughtsTokenCount": 30,
                    "cachedContentTokenCount": 80,
                    "totalTokenCount": 165,
                },
            },
        )

    GeminiProvider._thinking_level_unsupported.clear()
    provider = _make_client(
        "gemini", "AIza-test-key", "models/gemini-2.5-flash", "",
        api_protocol="gemini",
    )
    assert isinstance(provider, GeminiProvider)
    assert provider.supports_thinking_control is True
    provider._client = _mock_transport(handler)

    img_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
    resp = provider.chat(
        messages=[
            {"role": "system", "content": "Be concise."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "What is this?"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img_b64}"}},
                ],
            },
        ],
        tools=[{
            "type": "function",
            "function": {
                "name": "lookup_note",
                "description": "Look up a note",
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
        }],
        temperature=0.0,
        max_tokens=512,
        json_mode=True,
        thinking=False,
    )

    assert len(captured) == 2
    url1, headers1, body1 = captured[0]
    assert url1 == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    assert headers1["x-goog-api-key"] == "AIza-test-key"
    assert body1["systemInstruction"] == {"parts": [{"text": "Be concise."}]}
    assert body1["contents"] == [{
        "role": "user",
        "parts": [
            {"text": "What is this?"},
            {"inlineData": {"mimeType": "image/png", "data": img_b64}},
        ],
    }]
    assert body1["tools"][0]["functionDeclarations"][0]["parametersJsonSchema"]["additionalProperties"] is False
    assert body1["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "MINIMAL"}
    assert "temperature" not in body1["generationConfig"]
    assert body1["generationConfig"]["responseMimeType"] == "application/json"

    # Retry falls back to thinkingBudget=0 when thinking=False
    assert captured[1][2]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}

    assert resp.content == '{"ok": true}'
    assert resp.reasoning_content == "internal thought"
    assert resp.prompt_tokens == 120
    assert resp.reasoning_tokens == 30
    assert resp.completion_tokens == 45
    assert resp.cached_prompt_tokens == 80
    assert resp.total_tokens == 165

    # MINIMAL rejected on Gemini 4 Neon -> retries once with LOW and caches capability
    neon_bodies: list[dict] = []

    def neon_handler(request: httpx.Request) -> httpx.Response:
        b = json.loads(request.content.decode("utf-8"))
        neon_bodies.append(b)
        if b["generationConfig"]["thinkingConfig"].get("thinkingLevel") == "MINIMAL":
            return httpx.Response(
                400,
                json={"error": {"message": "Thinking level MINIMAL is not supported for this model."}},
            )
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": "pong"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2, "totalTokenCount": 7},
            },
        )

    GeminiProvider._minimal_level_unsupported.clear()
    neon = GeminiProvider(api_key="AIza-neon", model="gemini-4-neon")
    neon._client = _mock_transport(neon_handler)
    r_neon = neon.chat([{"role": "user", "content": "ping"}], thinking=False)
    assert r_neon.content == "pong"
    assert [b["generationConfig"]["thinkingConfig"] for b in neon_bodies] == [
        {"thinkingLevel": "MINIMAL"},
        {"thinkingLevel": "LOW"},
    ]
    # Second call directly uses LOW without hitting 400
    neon.chat([{"role": "user", "content": "ping2"}], thinking=False)
    assert neon_bodies[2]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "LOW"}


def test_gemini_multiturn_thought_signature_and_parallel_tools(monkeypatch):
    monkeypatch.setattr(config, "REASONING_EFFORT", "high")
    requests_seen: list[dict] = []

    raw_round1_parts = [
        {"thought": True, "text": "plan both lookups", "thoughtSignature": "sig-thought-1"},
        {
            "functionCall": {"id": "fc_1", "name": "get_weather", "args": {"city": "Tokyo"}},
            "thoughtSignature": "sig-call-1",
        },
        {
            "functionCall": {"id": "fc_2", "name": "get_time", "args": {"tz": "Asia/Tokyo"}},
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        requests_seen.append(body)
        if len(requests_seen) == 1:
            return httpx.Response(200, json={
                "candidates": [{
                    "content": {"role": "model", "parts": raw_round1_parts},
                    "finishReason": "STOP",
                }],
                "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 20, "totalTokenCount": 70},
            })
        return httpx.Response(200, json={
            "candidates": [{
                "content": {"role": "model", "parts": [{"text": "Tokyo is sunny and 10:00."}]},
                "finishReason": "STOP",
            }],
            "usageMetadata": {"promptTokenCount": 90, "candidatesTokenCount": 12, "totalTokenCount": 102},
        })

    GeminiProvider._thinking_level_unsupported.clear()
    provider = GeminiProvider(api_key="AIza-key", model="gemini-4-neon")
    provider._client = _mock_transport(handler)

    messages: list[dict] = [{"role": "user", "content": "Weather and time in Tokyo?"}]
    r1 = provider.chat(messages)
    assert requests_seen[0]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "HIGH"}
    assert r1.tool_calls_complete is True
    assert [tc["id"] for tc in r1.tool_calls] == ["fc_1", "fc_2"]
    assert r1.response_items == raw_round1_parts

    # Replay exactly as ai_client does
    messages.append({
        "role": "assistant",
        "content": r1.content,
        "response_items": r1.response_items,
        "tool_calls": [
            {"id": tc["id"], "type": "function", "function": {"name": tc["name"], "arguments": json.dumps(tc["arguments"])}}
            for tc in r1.tool_calls
        ],
    })
    messages.append({"role": "tool", "tool_call_id": "fc_1", "content": '{"temp": 22}'})
    messages.append({"role": "tool", "tool_call_id": "fc_2", "content": "10:00 JST"})

    r2 = provider.chat(messages)
    assert r2.content == "Tokyo is sunny and 10:00."

    contents = requests_seen[1]["contents"]
    assert len(contents) == 3
    assert contents[1] == {"role": "model", "parts": raw_round1_parts}
    assert contents[2] == {
        "role": "user",
        "parts": [
            {"functionResponse": {"id": "fc_1", "name": "get_weather", "response": {"temp": 22}}},
            {"functionResponse": {"id": "fc_2", "name": "get_time", "response": {"result": "10:00 JST"}}},
        ],
    }

    # Historical tool_calls without response_items or signature receive official sentinel
    hist = GeminiProvider._convert_messages([
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "old_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "old_1", "content": "ok"},
    ])
    assert hist[1]["parts"][0]["thoughtSignature"] == "skip_thought_signature_validator"


def test_gemini_rejects_openai_compat_url_and_admin_registry_works(monkeypatch):
    with pytest.raises(ValueError, match="/openai"):
        GeminiProvider(
            api_key="k",
            model="gemini-4-neon",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        )

    assert admin_db._is_supported_model(
        "gemini", "https://generativelanguage.googleapis.com/v1beta", "gemini",
    )
    assert not admin_db._is_supported_model(
        "gemini", "https://generativelanguage.googleapis.com/v1beta/openai/", "gemini",
    )

    admin_db.upsert_model(
        name="my-neon",
        provider="gemini",
        api_protocol="gemini",
        model="gemini-4-neon",
        api_key="AIza-secret",
        base_url="https://generativelanguage.googleapis.com/v1beta",
    )
    saved = admin_db.get_model("my-neon")
    assert saved is not None
    assert saved["provider"] == "gemini"
    assert saved["api_protocol"] == "gemini"
    listed = {m["name"]: m for m in admin_db.list_models()}
    assert listed["my-neon"]["supported"] is True
    admin_db.set_tier_assignment("main", "my-neon")


def test_openai_tool_call_extra_content_passthrough():
    tc = SimpleNamespace(
        id="call_abc",
        function=SimpleNamespace(name="search", arguments='{"q":"neon"}'),
        model_extra={"extra_content": {"google": {"thought_signature": "sig-xyz"}}},
    )
    choice = SimpleNamespace(message=SimpleNamespace(tool_calls=[tc]))
    parsed = _parse_openai_tool_calls(choice)
    assert len(parsed) == 1
    assert parsed[0]["extra_content"] == {"google": {"thought_signature": "sig-xyz"}}


def test_gemini_token_accounting_and_execution_diagnostics():
    units = usage_units(
        {
            "promptTokenCount": 200,
            "candidatesTokenCount": 40,
            "thoughtsTokenCount": 60,
            "cachedContentTokenCount": 150,
            "totalTokenCount": 300,
        },
        "generateContent",
    )
    assert units == {
        "input": 50,
        "output": 100,
        "cache_read": 150,
        "cache_write": 0,
        "input_total": 200,
        "reasoning": 60,
    }

    facts = model_facts(
        protocol="generateContent",
        endpoint="https://generativelanguage.googleapis.com/v1beta",
        request={"generationConfig": {"maxOutputTokens": 1024}},
        response={
            "candidates": [{"finishReason": "STOP"}],
            "usageMetadata": {"candidatesTokenCount": 42},
        },
        operation_id="op1",
    )
    assert facts["outcome"] == "completed"
    assert facts["limit_checked"] is True
    assert facts["over_limit"] is False
