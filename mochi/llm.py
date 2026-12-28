"""LLM provider abstraction — provider-agnostic.

Supports the OpenAI-compatible protocol for OpenAI/DeepSeek and Anthropic.

Usage:
    from mochi.llm import get_client_for_tier
    client = get_client_for_tier()         # main tier (default)
    client = get_client_for_tier("lite")   # optional low-cost tier
    response = client.chat(messages, tools=...)
"""

import json
import base64
import logging
import math
import re
import uuid
from abc import ABC, abstractmethod
from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, NotRequired, TypedDict
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from mochi.runtime_trace import register_secret, sdk_call
from mochi.native_payload import AnthropicTurn, NativeOptions, ResponsesTurn

log = logging.getLogger(__name__)

# Explicit timeout for OpenAI-compatible HTTP clients. SDK default is 600s read,
# which silently masks slow gateways. Read=120s is well above worst-case
# reasoning-model latency on slow third-party gateways but fails fast on hangs.
_HTTP_TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=10.0, pool=10.0)


def _client_with_timeout(client, timeout_seconds: float | None):
    if timeout_seconds is None:
        return client
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("Request timeout must be finite and positive")
    return client.with_options(timeout=timeout_seconds, max_retries=0)


MODEL_PROTOCOL_PROVIDERS = {
    "chat_completions": "openai",
    "responses": "openai",
    "messages": "anthropic",
    "gemini": "gemini",
}

VALID_AUTH_TYPES = frozenset({"api_key", "chatgpt_oauth"})


def _decode_data_image(block: dict) -> tuple[str, bytes]:
    """Decode one canonical OpenAI image_url block for native providers."""
    image_url = block.get("image_url", {})
    url = image_url.get("url", "") if isinstance(image_url, dict) else image_url
    if not isinstance(url, str) or not url.startswith("data:image/"):
        raise ValueError("Only base64 data URL images are supported")
    header, encoded = url.split(",", 1)
    if ";base64" not in header:
        raise ValueError("Image data URL must use base64 encoding")
    media_type = header[5:].split(";", 1)[0]
    return media_type, base64.b64decode(encoded, validate=True)


class ToolCallDict(TypedDict):
    """Typed structure for a single tool call in LLMResponse."""
    id: str
    name: str
    arguments: object
    argument_error: str | None
    extra_content: NotRequired[dict]


class FinishStatus(str, Enum):
    """Normalized terminal outcome across all LLM provider protocols."""

    COMPLETE = "complete"
    TOOL_CALLS = "tool_calls"
    TRUNCATED = "truncated"
    BLOCKED = "blocked"
    INCOMPLETE = "incomplete"
    UNKNOWN = "unknown"


_GEMINI_BLOCKED_FINISH_REASONS = frozenset({
    "SAFETY",
    "RECITATION",
    "BLOCKLIST",
    "PROHIBITED_CONTENT",
    "SPII",
    "IMAGE_SAFETY",
    "IMAGE_PROHIBITED_CONTENT",
    "IMAGE_RECITATION",
    "LANGUAGE",
})
_GEMINI_INCOMPLETE_FINISH_REASONS = frozenset({
    "",
    "FINISH_REASON_UNSPECIFIED",
    "MALFORMED_FUNCTION_CALL",
    "UNEXPECTED_TOOL_CALL",
    "TOO_MANY_TOOL_CALLS",
    "NO_IMAGE",
    "IMAGE_OTHER",
    "OTHER",
})


def _openai_finish_status(raw_reason: str, *, has_tool_calls: bool) -> FinishStatus:
    if raw_reason == "stop":
        return FinishStatus.COMPLETE
    if raw_reason == "tool_calls":
        return FinishStatus.TOOL_CALLS if has_tool_calls else FinishStatus.INCOMPLETE
    if raw_reason == "length":
        return FinishStatus.TRUNCATED
    if raw_reason == "content_filter":
        return FinishStatus.BLOCKED
    if raw_reason == "":
        return FinishStatus.INCOMPLETE
    return FinishStatus.UNKNOWN


def _responses_finish_status(
    status: str,
    incomplete_reason: str | None,
    *,
    has_tool_calls: bool,
    items_complete: bool,
) -> FinishStatus:
    if status == "completed" and items_complete:
        return FinishStatus.TOOL_CALLS if has_tool_calls else FinishStatus.COMPLETE
    if incomplete_reason == "max_output_tokens":
        return FinishStatus.TRUNCATED
    if incomplete_reason == "content_filter":
        return FinishStatus.BLOCKED
    if status in {"incomplete", ""}:
        return FinishStatus.INCOMPLETE
    return FinishStatus.UNKNOWN


def _anthropic_finish_status(raw_reason: str, *, has_tool_calls: bool) -> FinishStatus:
    if raw_reason in {"end_turn", "stop_sequence"}:
        return FinishStatus.COMPLETE
    if raw_reason == "tool_use":
        return FinishStatus.TOOL_CALLS if has_tool_calls else FinishStatus.INCOMPLETE
    if raw_reason == "max_tokens":
        return FinishStatus.TRUNCATED
    if raw_reason == "refusal":
        return FinishStatus.BLOCKED
    if raw_reason in {"", "pause_turn"}:
        return FinishStatus.INCOMPLETE
    return FinishStatus.UNKNOWN


def _gemini_finish_status(
    raw_reason: str,
    *,
    has_tool_calls: bool,
    has_partial_call: bool,
    blocked_prompt: bool = False,
) -> FinishStatus:
    if blocked_prompt:
        return FinishStatus.BLOCKED
    if has_partial_call:
        return FinishStatus.INCOMPLETE
    if raw_reason == "STOP":
        return FinishStatus.TOOL_CALLS if has_tool_calls else FinishStatus.COMPLETE
    if raw_reason == "TOOL_CALLS":
        return FinishStatus.TOOL_CALLS if has_tool_calls else FinishStatus.INCOMPLETE
    if raw_reason == "MAX_TOKENS":
        return FinishStatus.TRUNCATED
    if raw_reason in _GEMINI_BLOCKED_FINISH_REASONS:
        return FinishStatus.BLOCKED
    if raw_reason in _GEMINI_INCOMPLETE_FINISH_REASONS:
        return FinishStatus.INCOMPLETE
    return FinishStatus.UNKNOWN


def _infer_finish_status(
    raw_reason: str,
    *,
    has_tool_calls: bool,
    tool_calls_complete: bool,
) -> FinishStatus:
    """Fallback normalization for direct LLMResponse construction (e.g. mocks)."""
    reason = raw_reason or ""
    if reason in {"stop", "end_turn", "completed", "stop_sequence", "STOP"}:
        if has_tool_calls:
            return FinishStatus.TOOL_CALLS if tool_calls_complete else FinishStatus.INCOMPLETE
        return FinishStatus.COMPLETE
    if reason in {"tool_calls", "tool_use", "TOOL_CALLS"}:
        return (
            FinishStatus.TOOL_CALLS
            if has_tool_calls and tool_calls_complete
            else FinishStatus.INCOMPLETE
        )
    if reason in {"length", "max_tokens", "max_output_tokens", "MAX_TOKENS"}:
        return FinishStatus.TRUNCATED
    if reason in {"content_filter", "refusal"} or reason in _GEMINI_BLOCKED_FINISH_REASONS:
        return FinishStatus.BLOCKED
    if reason in {"", "incomplete", "error", "failed", "cancelled", "pause_turn"} or reason in _GEMINI_INCOMPLETE_FINISH_REASONS:
        return FinishStatus.INCOMPLETE
    return FinishStatus.UNKNOWN


@dataclass
class LLMResponse:
    """Unified response from any LLM provider."""
    content: str = ""
    reasoning_content: str = ""
    tool_calls: list[ToolCallDict] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    model: str = ""
    finish_reason: str = ""
    finish_status: FinishStatus | None = None
    tool_calls_complete: bool = False
    # None = SDK didn't report (legacy SDK / non-reasoning model / non-OpenAI
    # provider). 0 = model explicitly reported zero. The distinction matters
    # for cost telemetry — see plan P1-2.
    reasoning_tokens: int | None = None
    cached_prompt_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_source: str = ""
    response_items: list[dict] = field(default_factory=list)
    usage_span_id: str | None = None

    def __post_init__(self) -> None:
        if self.finish_status is None:
            self.finish_status = _infer_finish_status(
                self.finish_reason,
                has_tool_calls=bool(self.tool_calls),
                tool_calls_complete=self.tool_calls_complete,
            )

    @property
    def is_complete(self) -> bool:
        return self.finish_status == FinishStatus.COMPLETE

    @property
    def is_truncated(self) -> bool:
        return self.finish_status == FinishStatus.TRUNCATED


@dataclass(frozen=True)
class ResponsesCacheContext:
    """Snapshot of the converted stable prefix for one Main owner turn."""

    input_prefix: list[dict]
    key: str
    identity: str = ""

    @classmethod
    def from_messages(
        cls, messages: list[dict], *, key: str, identity: str = "",
    ) -> "ResponsesCacheContext":
        return cls(input_prefix=deepcopy(_responses_input(messages)), key=key, identity=identity)


class LLMProvider(ABC):
    """Abstract base class for LLM providers."""

    native_options = NativeOptions(False, False, False)

    def start_main_turn(
        self, messages: list[dict], tools: list[dict], *, identity: str,
        key: str, resident_names: list[str], deferred_catalog: list[dict],
    ) -> ResponsesTurn | AnthropicTurn | None:
        options = self.native_options
        if self.provider_name() == "openai" and (
            options.explicit_cache
            or options.responses_additional_tools
            or getattr(self, "_auth_type", "api_key") == "chatgpt_oauth"
        ):
            return ResponsesTurn(
                messages, tools, identity=identity, key=key,
                options=options, resident_names=resident_names,
            )
        if self.provider_name() == "anthropic" and (
            options.explicit_cache or options.anthropic_deferred_tools
        ):
            return AnthropicTurn(
                messages, tools, identity=identity, options=options,
                deferred_catalog=deferred_catalog,
            )
        return None

    @property
    def supports_thinking_control(self) -> bool:
        return False

    @property
    def supports_explicit_cache(self) -> bool:
        return False

    @property
    def reasoning_source(self) -> str:
        """Identity of the provider/model allowed to replay stored reasoning."""
        return ""

    @abstractmethod
    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             temperature: float | None = None, max_tokens: int = 2048,
             json_mode: bool = False, *, thinking: bool | None = None,
             main_turn: ResponsesTurn | AnthropicTurn | None = None,
             timeout_seconds: float | None = None,
             allow_tools: bool = True) -> LLMResponse:
        """Send a chat completion request.

        json_mode=True asks the provider to return strict JSON. Each provider
        maps this to its native capability (response_format / response_mime_type).
        Anthropic has no native JSON mode — caller must rely on prompting plus
        the framework-layer markdown fence strip.
        thinking is a per-request override only for providers advertising
        supports_thinking_control. None preserves the provider's default.
        main_turn owns native payload state for one Main invocation, never Lite.
        timeout_seconds bounds each network operation without SDK retries, using
        a request-local client; callers own any overall async waiting deadline.
        """
        ...

    @abstractmethod
    def provider_name(self) -> str:
        ...


# Anchored fence matcher. The ^...$ anchors are an INVARIANT: they prevent
# matching fences that appear inside JSON string values (e.g. {"x": "```json"}).
# Do not relax to a non-anchored search — see TestStripJsonFence + case 20.
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)

# Reasoning-model wrappers some models emit around (or instead of) JSON.
# Paired non-greedy match: a TRUNCATED tag (no closing) WILL NOT match,
# which is intentional — better to leave content alone than risk eating
# real JSON because the closing tag is missing.
_REASONING_XML_RE = re.compile(
    r"<(thinking|analysis|reasoning|scratchpad)>.*?</\1>",
    re.DOTALL | re.IGNORECASE,
)

# Trailing comma before } or ] — a common LLM JSON defect.
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


def _try_extract(s: str) -> str | None:
    """Find the first complete JSON object/array in s using stdlib raw_decode.

    Returns the JSON substring on success, None if no parseable JSON found.
    O(n²) worst case — do not call on >100KB inputs (LLM JSON < 10KB in
    practice). One trailing-comma fixup retry per candidate position.
    """
    decoder = json.JSONDecoder()
    for i, ch in enumerate(s):
        if ch not in "{[":
            continue
        try:
            _, end = decoder.raw_decode(s[i:])
            return s[i:i + end]
        except json.JSONDecodeError:
            chunk = s[i:]
            fixed = _TRAILING_COMMA_RE.sub(r"\1", chunk)
            if fixed != chunk:
                try:
                    _, end = decoder.raw_decode(fixed)
                    return fixed[:end]
                except json.JSONDecodeError:
                    pass
            continue
    return None


def extract_json(content: str) -> str:
    """Extract the first complete JSON object/array from a string.

    Handles four real-world failure modes from reasoning-era LLMs:
      1. Markdown fence wrap: ```json\\n{...}\\n```
      2. Reasoning XML wrap: <thinking>...</thinking>{...}
      3. Prose before/after: "Sure, here you go: {...}"
      4. Trailing commas: {"a": 1,}

    Strategy — fence strip → FAST PATH (raw_decode on stripped content) →
    SLOW PATH (strip reasoning XML, retry). The fast path runs FIRST so
    that legitimate JSON containing XML-shaped string values (e.g.
    {"comment": "<analysis>..."}) is never corrupted.

    NEVER raises. On total failure returns the (best-effort stripped)
    content so the caller's json.loads gives a clear error including
    the raw input.
    """
    if not content:
        return ""
    s = content.strip()

    fence_match = _FENCE_RE.match(s)
    if fence_match:
        s = fence_match.group(1).strip()

    result = _try_extract(s)
    if result is not None:
        return result

    stripped = _REASONING_XML_RE.sub("", s).strip()
    if stripped != s:
        result = _try_extract(stripped)
        if result is not None:
            return result
        s = stripped

    return s


def _parse_openai_tool_calls(choice) -> list[ToolCallDict]:
    """Extract tool calls from an OpenAI-style chat completion choice."""
    tool_calls: list[ToolCallDict] = []
    if choice.message.tool_calls:
        for tc in choice.message.tool_calls:
            try:
                parsed_args = json.loads(tc.function.arguments)
            except (json.JSONDecodeError, TypeError):
                log.warning("Malformed tool_call arguments for %s",
                            tc.function.name)
                parsed_args = None
                argument_error = "arguments were not valid JSON"
            else:
                if isinstance(parsed_args, dict):
                    argument_error = None
                else:
                    parsed_args = None
                    argument_error = "arguments were not an object"
            entry: ToolCallDict = {
                "id": tc.id,
                "name": tc.function.name,
                "arguments": parsed_args,
                "argument_error": argument_error,
            }
            extra_content = getattr(tc, "extra_content", None)
            if extra_content is None:
                model_extra = getattr(tc, "model_extra", None)
                if isinstance(model_extra, dict):
                    extra_content = model_extra.get("extra_content")
            if isinstance(extra_content, dict) and extra_content:
                entry["extra_content"] = deepcopy(extra_content)
            tool_calls.append(entry)
    return tool_calls


def _openai_response(choice, usage, model: str, tool_calls: list[ToolCallDict]) -> LLMResponse:
    """Build LLMResponse from OpenAI-style completion."""
    reasoning: int | None = None
    cached: int | None = None
    cache_write: int | None = None
    if usage:
        comp_details = getattr(usage, "completion_tokens_details", None)
        if comp_details is not None:
            r = getattr(comp_details, "reasoning_tokens", None)
            reasoning = int(r) if r is not None else None
        prompt_details = getattr(usage, "prompt_tokens_details", None)
        if prompt_details is not None:
            c = getattr(prompt_details, "cached_tokens", None)
            cached = int(c) if c is not None else None
            w = getattr(prompt_details, "cache_write_tokens", None)
            cache_write = int(w) if w is not None else None
        if cached is None:
            c = getattr(usage, "prompt_cache_hit_tokens", None)
            cached = int(c) if c is not None else None
    raw_finish = choice.finish_reason or ""
    finish_status = _openai_finish_status(raw_finish, has_tool_calls=bool(tool_calls))
    return LLMResponse(
        content=choice.message.content or "",
        reasoning_content=getattr(choice.message, "reasoning_content", "") or "",
        tool_calls=tool_calls,
        prompt_tokens=usage.prompt_tokens if usage else 0,
        completion_tokens=usage.completion_tokens if usage else 0,
        total_tokens=usage.total_tokens if usage else 0,
        model=model,
        finish_reason=raw_finish,
        finish_status=finish_status,
        tool_calls_complete=finish_status == FinishStatus.TOOL_CALLS,
        reasoning_tokens=reasoning,
        cached_prompt_tokens=cached,
        cache_write_tokens=cache_write,
    )


def _responses_input(messages: list[dict]) -> list[dict]:
    """Translate the current conversation and its tool round into Responses items."""
    items: list[dict] = []
    for message in messages:
        role = message["role"]
        if role == "tool":
            items.append({
                "type": "function_call_output",
                "call_id": message["tool_call_id"],
                "output": message["content"],
            })
        elif role == "assistant" and "response_items" in message:
            items.extend(message["response_items"])
        else:
            if role == "assistant" and message.get("reasoning_content"):
                items.extend(json.loads(message["reasoning_content"]))
            content = message["content"]
            if isinstance(content, list):
                content = [
                    (
                        {"type": "input_text", "text": block["text"]}
                        if block["type"] == "text"
                        else {
                            "type": "input_image",
                            "image_url": block["image_url"]["url"],
                            "detail": block["image_url"].get("detail", "auto"),
                        }
                    )
                    for block in content
                ]
            items.append({"role": role, "content": content})
    return items


def _with_stable_cache_boundary(
    items: list[dict], context: ResponsesCacheContext,
) -> list[dict]:
    prefix = context.input_prefix
    if not prefix or items[:len(prefix)] != prefix:
        raise ValueError("Explicit cache prefix does not match the request input")

    # Replayed provider output can share nested objects with stored history.
    request_items = deepcopy(items)
    if context.identity:
        first = request_items[0]
        text = first.get("content")
        if first.get("role") != "system" or not isinstance(text, str) or not text.startswith(context.identity):
            raise ValueError("Explicit cache identity does not match the request")
        first["content"] = [{
            "type": "input_text", "text": context.identity,
            "prompt_cache_breakpoint": {"mode": "explicit"},
        }]
        if remaining := text[len(context.identity):]:
            first["content"].append({"type": "input_text", "text": remaining})
    for index in range(len(prefix) - 1, -1, -1):
        item = request_items[index]
        if item.get("type") == "function_call_output":
            field_name = "output"
        elif item.get("role") in {"system", "developer", "user"}:
            field_name = "content"
        else:
            continue
        content = item.get(field_name)
        if isinstance(content, str):
            content = [{"type": "input_text", "text": content}]
            item[field_name] = content
        if isinstance(content, list):
            for block in reversed(content):
                if block.get("type") == "input_text":
                    block["prompt_cache_breakpoint"] = {"mode": "explicit"}
                    return request_items
    raise ValueError("Explicit cache prefix has no supported input_text boundary")


def _responses_tools(tools: list[dict]) -> list[dict]:
    return [
        {
            "type": "function",
            **tool["function"],
            "strict": False,
        }
        for tool in tools
    ]


def _responses_result(resp, model: str, source: str) -> LLMResponse:
    if resp.status not in ("completed", "incomplete"):
        raise ValueError(f"Responses API returned status {resp.status!r}")

    content: list[str] = []
    tool_calls: list[ToolCallDict] = []
    reasoning_items: list[dict] = []
    response_items: list[dict] = []
    calls_complete = resp.status == "completed"
    for item in resp.output:
        response_items.append(item.model_dump(exclude_none=True))
        if item.type == "reasoning" and item.encrypted_content:
            reasoning_items.append(response_items[-1])
        elif item.type == "message":
            if item.status != "completed":
                calls_complete = False
            if getattr(item, "phase", None) in (None, "final_answer"):
                content.extend(
                    block.text for block in item.content
                    if block.type == "output_text"
                )
        elif item.type == "function_call":
            try:
                arguments = json.loads(item.arguments)
            except (json.JSONDecodeError, TypeError):
                log.warning("Malformed tool_call arguments for %s", item.name)
                arguments = None
                argument_error = "arguments were not valid JSON"
            else:
                if isinstance(arguments, dict):
                    argument_error = None
                else:
                    arguments = None
                    argument_error = "arguments were not an object"
            tool_calls.append({
                "id": item.call_id,
                "name": item.name,
                "arguments": arguments,
                "argument_error": argument_error,
            })
            if getattr(item, "status", None) not in (None, "completed"):
                calls_complete = False

    usage = resp.usage
    input_details = getattr(usage, "input_tokens_details", None)
    output_details = getattr(usage, "output_tokens_details", None)
    incomplete_details = getattr(resp, "incomplete_details", None)
    incomplete_reason = (
        incomplete_details.get("reason")
        if isinstance(incomplete_details, dict)
        else getattr(incomplete_details, "reason", None)
    )
    finish_status = _responses_finish_status(
        resp.status or "",
        incomplete_reason,
        has_tool_calls=bool(tool_calls),
        items_complete=calls_complete,
    )
    return LLMResponse(
        content="".join(content),
        reasoning_content=json.dumps(reasoning_items) if reasoning_items else "",
        reasoning_source=source,
        response_items=response_items,
        tool_calls=tool_calls,
        tool_calls_complete=finish_status == FinishStatus.TOOL_CALLS,
        prompt_tokens=usage.input_tokens if usage else 0,
        completion_tokens=usage.output_tokens if usage else 0,
        total_tokens=usage.total_tokens if usage else 0,
        model=model,
        finish_reason=resp.status or "",
        finish_status=finish_status,
        reasoning_tokens=getattr(output_details, "reasoning_tokens", None),
        cached_prompt_tokens=getattr(input_details, "cached_tokens", None),
        cache_write_tokens=getattr(input_details, "cache_write_tokens", None),
    )


class _OpenAICompatChat:
    """Mixin: negotiate max_tokens vs max_completion_tokens.

    Known endpoint contracts take precedence over cached guesses. Otherwise,
    the first call tries the modern token parameter, and precise protocol 400s
    can negotiate the alternate parameter or empty reasoning placeholders.

    Learned capabilities are also persisted in a class-level cache keyed by
    endpoint and model, so a fresh equivalent provider instance can skip the
    probe-and-retry round-trip.
    """

    # Class-level cache: endpoint + model → negotiated protocol quirks.
    # Survives provider instance recreation (hot-swap, pool reload).
    # Best-effort only: losing a concurrent cache update causes another safe probe.
    _model_caps: dict[str, dict[str, bool]] = {}

    # Per-instance capability flags (set after first successful call)
    # None = unknown, True = supported, False = not supported
    _use_max_completion_tokens: bool | None = None
    _requires_reasoning_placeholders: bool = False

    def _init_caps_from_cache(self, model: str, base_url: str = "") -> None:
        """Seed instance flags from class-level cache if available."""
        if base_url:
            parsed = urlsplit(base_url.rstrip("/"))
            endpoint = urlunsplit((
                parsed.scheme.lower(),
                parsed.netloc.lower(),
                parsed.path,
                parsed.query,
                parsed.fragment,
            ))
        else:
            endpoint = "openai-default"
        self._caps_cache_key = f"{endpoint}::{model}"
        cached = self._model_caps.get(self._caps_cache_key)
        if cached:
            self._use_max_completion_tokens = cached.get("use_max_completion_tokens")
            self._requires_reasoning_placeholders = cached.get(
                "requires_reasoning_placeholders", False,
            )
            log.debug(
                "Model %s: restored max_completion_tokens=%s, "
                "reasoning_placeholders=%s from cache",
                model, self._use_max_completion_tokens,
                self._requires_reasoning_placeholders,
            )
        if base_url and urlsplit(base_url).hostname == "api.deepseek.com":
            # DeepSeek silently ignores max_completion_tokens rather than rejecting it.
            self._use_max_completion_tokens = False

    def _save_caps_to_cache(self, model: str) -> None:
        """Persist resolved capability flags to the class-level cache."""
        cache_key = getattr(self, "_caps_cache_key", model)
        cached = dict(self._model_caps.get(cache_key, {}))
        if self._use_max_completion_tokens is not None:
            cached["use_max_completion_tokens"] = self._use_max_completion_tokens
        if self._requires_reasoning_placeholders:
            cached["requires_reasoning_placeholders"] = True
        if cached:
            self._model_caps[cache_key] = cached

    @staticmethod
    def _with_reasoning_placeholders(messages: list[dict]) -> list[dict]:
        """Fill unavailable history fields without replacing returned reasoning."""
        return [
            (
                {**message, "reasoning_content": ""}
                if message.get("role") == "assistant"
                and "reasoning_content" not in message
                else message
            )
            for message in messages
        ]

    def _do_chat(self, client, model: str, messages: list[dict],
                 tools: list[dict] | None, temperature: float | None,
                 max_tokens: int, json_mode: bool = False,
                 *, thinking: bool | None = None, receipt: dict | None = None,
                 allow_tools: bool = True) -> Any:
        """Call chat.completions.create with auto-negotiation."""
        from openai import BadRequestError

        request_messages = (
            self._with_reasoning_placeholders(messages)
            if self._requires_reasoning_placeholders
            else messages
        )
        kwargs: dict = {"model": model, "messages": request_messages}
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto" if allow_tools else "none"

        # --- max tokens parameter ---
        if self._use_max_completion_tokens is None:
            # Unknown — try new param first
            kwargs["max_completion_tokens"] = max_tokens
        elif self._use_max_completion_tokens:
            kwargs["max_completion_tokens"] = max_tokens
        else:
            kwargs["max_tokens"] = max_tokens

        if temperature is not None:
            kwargs["temperature"] = temperature

        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        if thinking is not None:
            kwargs["extra_body"] = {"thinking": {"type": "enabled" if thinking else "disabled"}}

        for attempt in range(3):
            try:
                resp = sdk_call(
                    client.chat.completions.create,
                    protocol="chat.completions.create", provider="openai",
                    endpoint=str(getattr(client, "base_url", getattr(self, "_base_url", ""))),
                    client_timeout=getattr(client, "timeout", None),
                    receipt=receipt,
                    **kwargs,
                )
                if self._use_max_completion_tokens is None:
                    self._use_max_completion_tokens = True
                    log.debug("Model %s: using max_completion_tokens", model)
                self._save_caps_to_cache(model)
                return resp
            except BadRequestError as exc:
                err_msg = str(exc).lower()
                changed = False

                if "max_tokens" in err_msg and "max_completion_tokens" in err_msg:
                    if "max_completion_tokens" in kwargs:
                        self._use_max_completion_tokens = False
                        kwargs.pop("max_completion_tokens", None)
                        kwargs["max_tokens"] = max_tokens
                        log.info("Model %s: falling back to max_tokens", model)
                        changed = True
                    elif "max_tokens" in kwargs:
                        self._use_max_completion_tokens = True
                        kwargs.pop("max_tokens", None)
                        kwargs["max_completion_tokens"] = max_tokens
                        log.info(
                            "Model %s: falling back to max_completion_tokens",
                            model,
                        )
                        changed = True

                if (
                    "reasoning_content" in err_msg
                    and "must be passed back" in err_msg
                    and not self._requires_reasoning_placeholders
                ):
                    normalized = self._with_reasoning_placeholders(messages)
                    if normalized != messages:
                        self._requires_reasoning_placeholders = True
                        kwargs["messages"] = normalized
                        log.info(
                            "Model %s: adding empty reasoning placeholders to "
                            "assistant history",
                            model,
                        )
                        changed = True

                if not changed or attempt == 2:
                    raise

        raise RuntimeError("OpenAI-compatible capability negotiation exhausted")


class OpenAIProvider(_OpenAICompatChat, LLMProvider):
    """OpenAI-compatible API provider for OpenAI and DeepSeek."""

    def __init__(
        self, api_key: str, model: str, base_url: str = "", *,
        api_protocol: str, auth_type: str = "api_key",
    ):
        from openai import OpenAI
        if auth_type not in VALID_AUTH_TYPES:
            raise ValueError(f"Unsupported auth_type: {auth_type!r}")
        self._auth_type = auth_type
        self._model = model
        self._api_protocol = api_protocol
        self.native_options = NativeOptions.from_dict(
            None, api_protocol=api_protocol, auth_type=auth_type,
        )
        self._use_max_completion_tokens = None
        self._requires_reasoning_placeholders = False
        if auth_type == "chatgpt_oauth":
            from mochi.chatgpt_oauth import ChatGPTOAuthAuth, OPENAI_API_BASE_URL
            self._base_url = OPENAI_API_BASE_URL
            self._init_caps_from_cache(model, self._base_url)
            self._client = OpenAI(
                api_key="oauth-managed",
                base_url=self._base_url,
                max_retries=0,
                timeout=_HTTP_TIMEOUT,
                http_client=httpx.Client(
                    auth=ChatGPTOAuthAuth(),
                    timeout=_HTTP_TIMEOUT,
                ),
            )
        else:
            register_secret(api_key)
            self._base_url = base_url
            self._init_caps_from_cache(model, base_url)
            kwargs: dict = {
                "api_key": api_key,
                "max_retries": 0,
                "timeout": _HTTP_TIMEOUT,
            }
            if base_url:
                kwargs["base_url"] = base_url
            self._client = OpenAI(**kwargs)

    def provider_name(self) -> str:
        return "openai"

    @property
    def supports_thinking_control(self) -> bool:
        return (
            self._api_protocol == "chat_completions"
            and urlsplit(self._base_url).hostname == "api.deepseek.com"
        )

    @property
    def supports_explicit_cache(self) -> bool:
        return self._api_protocol == "responses"

    @property
    def reasoning_source(self) -> str:
        return (
            f"{self._caps_cache_key}::responses"
            if self._api_protocol == "responses"
            else self._caps_cache_key
        )

    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             temperature: float | None = None, max_tokens: int = 2048,
             json_mode: bool = False, *, thinking: bool | None = None,
             main_turn: ResponsesTurn | AnthropicTurn | None = None,
             timeout_seconds: float | None = None,
             allow_tools: bool = True) -> LLMResponse:
        if thinking is not None and not self.supports_thinking_control:
            raise ValueError("This provider does not support per-request thinking control")
        if main_turn is not None and (
            not isinstance(main_turn, ResponsesTurn) or not self.supports_explicit_cache
        ):
            raise ValueError("This provider does not support the native Responses payload")
        client = _client_with_timeout(self._client, timeout_seconds)
        receipt: dict = {}
        if self._api_protocol == "responses":
            kwargs: dict = {
                "model": self._model,
                "input": _responses_input(messages),
                "max_output_tokens": max_tokens,
                "store": False,
                "include": ["reasoning.encrypted_content"],
            }
            if main_turn is not None:
                kwargs.pop("input")
                kwargs.update(main_turn.request(messages, tools, allow_tools=allow_tools))
            from mochi import config
            if config.REASONING_EFFORT:
                kwargs["reasoning"] = {"effort": config.REASONING_EFFORT}
            if tools and main_turn is None:
                kwargs["tools"] = _responses_tools(tools)
                if not allow_tools:
                    kwargs["tool_choice"] = "none"
            if temperature is not None and self._auth_type != "chatgpt_oauth":
                kwargs["temperature"] = temperature
            if json_mode:
                kwargs["text"] = {"format": {"type": "json_object"}}
            if self._auth_type == "chatgpt_oauth":
                scope = (
                    main_turn.cache.key
                    if main_turn is not None and main_turn.cache.key
                    else f"mochibot-oauth:{self._model}"
                )
                oauth_sid = str(uuid.uuid5(uuid.NAMESPACE_URL, scope))
                kwargs.setdefault("prompt_cache_key", oauth_sid)
                headers = dict(kwargs.get("extra_headers") or {})
                headers.setdefault("session_id", oauth_sid)
                kwargs["extra_headers"] = headers
                kwargs["stream"] = True

                def _create_streamed(**call_kwargs):
                    final_response = None
                    with client.responses.create(**call_kwargs) as stream:
                        for event in stream:
                            etype = getattr(event, "type", "")
                            if etype in (
                                "response.completed",
                                "response.incomplete",
                                "response.failed",
                            ):
                                final_response = event.response
                            elif etype == "error":
                                err = getattr(event, "error", event)
                                raise RuntimeError(f"Responses stream error: {err}")
                    if final_response is None:
                        raise RuntimeError("Responses stream ended without a terminal response")
                    return final_response

                resp = sdk_call(
                    _create_streamed,
                    protocol="responses.create", provider="openai",
                    endpoint=str(getattr(client, "base_url", self._base_url)),
                    client_timeout=getattr(client, "timeout", None),
                    receipt=receipt,
                    **kwargs,
                )
            else:
                resp = sdk_call(
                    client.responses.create,
                    protocol="responses.create", provider="openai",
                    endpoint=str(getattr(client, "base_url", self._base_url)),
                    client_timeout=getattr(client, "timeout", None),
                    receipt=receipt,
                    **kwargs,
                )
            result = _responses_result(resp, self._model, self.reasoning_source)
            result.usage_span_id = receipt.get("span_id")
            if json_mode and result.content:
                result.content = extract_json(result.content)
            return result
        resp = self._do_chat(client, self._model, messages, tools,
                             temperature, max_tokens, json_mode=json_mode,
                             thinking=thinking, receipt=receipt,
                             allow_tools=allow_tools)
        choice = resp.choices[0]
        response = _openai_response(choice, resp.usage, self._model,
                                    _parse_openai_tool_calls(choice))
        response.usage_span_id = receipt.get("span_id")
        if isinstance(getattr(choice.message, "reasoning_content", None), str):
            response.reasoning_source = self.reasoning_source
        if json_mode and response.content:
            response.content = extract_json(response.content)
        return response


class AnthropicProvider(LLMProvider):
    """Anthropic Claude API provider."""

    def __init__(self, api_key: str, model: str, base_url: str = ""):
        import anthropic
        register_secret(api_key)
        self._model = model
        self.native_options = NativeOptions.from_dict(None, api_protocol="messages")
        kwargs = {"base_url": base_url} if base_url else {}
        self._client = anthropic.Anthropic(
            api_key=api_key, max_retries=0, timeout=_HTTP_TIMEOUT, **kwargs,
        )

    def provider_name(self) -> str:
        return "anthropic"

    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             temperature: float | None = None, max_tokens: int = 2048,
             json_mode: bool = False, *, thinking: bool | None = None,
             main_turn: ResponsesTurn | AnthropicTurn | None = None,
             timeout_seconds: float | None = None,
             allow_tools: bool = True) -> LLMResponse:
        if thinking is not None:
            raise ValueError("This provider does not support per-request thinking control")
        if main_turn is not None and not isinstance(main_turn, AnthropicTurn):
            raise ValueError("This provider requires an Anthropic native payload")
        client = _client_with_timeout(self._client, timeout_seconds)
        # Anthropic has no native JSON mode. Caller must rely on prompting.
        # Framework-layer strip below is the safety net (gated on json_mode).
        # Separate system message from conversation
        system_msg = ""
        conversation = []
        for m in messages:
            if m["role"] == "system":
                system_msg += m["content"] + "\n"
            else:
                conversation.append(m)

        # Convert OpenAI-format tool messages to Anthropic format
        conversation = self._convert_messages(conversation)

        kwargs = dict(
            model=self._model,
            messages=conversation,
            max_tokens=max_tokens,
        )
        if temperature is not None:
            kwargs["temperature"] = temperature
        if main_turn is not None:
            kwargs.update(main_turn.request(messages, tools, allow_tools=allow_tools))
        elif system_msg.strip():
            from mochi.runtime_trace import joined_system_token_source
            system_text = system_msg.strip()
            joined_system_token_source(messages, system_text)
            system_block: dict[str, Any] = {
                "type": "text",
                "text": system_text,
            }
            if self.native_options.explicit_cache:
                system_block["cache_control"] = {"type": "ephemeral"}
            kwargs["system"] = [system_block]
        if tools and main_turn is None:
            # Convert OpenAI tool format to Anthropic format
            kwargs["tools"] = self._convert_tools(tools)
            if not allow_tools:
                kwargs["tool_choice"] = {"type": "none"}

        receipt: dict = {}
        resp = sdk_call(
            client.messages.create,
            protocol="messages.create", provider="anthropic",
            endpoint=str(getattr(client, "base_url", "https://api.anthropic.com")),
            client_timeout=getattr(client, "timeout", None),
            receipt=receipt,
            **kwargs,
        )

        content = ""
        tool_calls = []
        for block in resp.content:
            if block.type == "text":
                content += block.text
            elif block.type == "tool_use":
                arguments = block.input
                argument_error = None
                if not isinstance(arguments, dict):
                    arguments = None
                    argument_error = "arguments were not an object"
                tool_calls.append({
                    "id": block.id,
                    "name": block.name,
                    "arguments": arguments,
                    "argument_error": argument_error,
                })
            elif block.type in ("thinking", "redacted_thinking"):
                # Internal reasoning — NEVER leak into user-facing content.
                continue

        if json_mode and content:
            content = extract_json(content)

        usage = resp.usage
        cached: int | None = None
        cache_write: int | None = None
        if usage:
            cache_read = getattr(usage, "cache_read_input_tokens", None)
            cache_create = getattr(usage, "cache_creation_input_tokens", None)
            cached = int(cache_read) if cache_read is not None else None
            cache_write = int(cache_create) if cache_create is not None else None

        raw_stop = resp.stop_reason or ""
        finish_status = _anthropic_finish_status(raw_stop, has_tool_calls=bool(tool_calls))
        return LLMResponse(
            content=content,
            response_items=[block.model_dump(exclude_none=True) for block in resp.content],
            tool_calls=tool_calls,
            prompt_tokens=usage.input_tokens if usage else 0,
            completion_tokens=usage.output_tokens if usage else 0,
            total_tokens=(usage.input_tokens + usage.output_tokens) if usage else 0,
            model=self._model,
            finish_reason=raw_stop,
            finish_status=finish_status,
            tool_calls_complete=finish_status == FinishStatus.TOOL_CALLS,
            # Anthropic doesn't separately report thinking-token usage; it's
            # bundled into output_tokens. Leave None to preserve the P1-2
            # semantic (None = not reported by SDK).
            reasoning_tokens=None,
            cached_prompt_tokens=cached,
            cache_write_tokens=cache_write,
            usage_span_id=receipt.get("span_id"),
        )

    @staticmethod
    def _convert_tools(openai_tools: list[dict]) -> list[dict]:
        """Convert OpenAI tool format to Anthropic tool format."""
        anthropic_tools = []
        for t in openai_tools:
            func = t.get("function", {})
            anthropic_tools.append({
                "name": func.get("name", ""),
                "description": func.get("description", ""),
                "input_schema": func.get("parameters", {}),
            })
        return anthropic_tools

    @staticmethod
    def _convert_messages(messages: list[dict]) -> list[dict]:
        """Convert OpenAI-format tool messages to Anthropic format.

        OpenAI uses:
          - assistant msg with "tool_calls" list
          - separate "tool" role messages with tool_call_id
        Anthropic uses:
          - assistant msg with content blocks: [{"type":"tool_use","id":...,"name":...,"input":...}]
          - user msg with content blocks: [{"type":"tool_result","tool_use_id":...,"content":"..."}]
        """
        converted = []
        i = 0
        while i < len(messages):
            m = messages[i]

            if m["role"] == "assistant" and "response_items" in m:
                converted.append({"role": "assistant", "content": deepcopy(m["response_items"])})
                i += 1
            elif m["role"] == "assistant" and "tool_calls" in m:
                # Convert assistant tool_calls to content blocks
                content_blocks = []
                if m.get("content"):
                    content_blocks.append({"type": "text", "text": m["content"]})
                for tc in m["tool_calls"]:
                    func = tc.get("function", {})
                    args = func.get("arguments", "{}")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except json.JSONDecodeError as exc:
                            raise ValueError(
                                "Cannot convert malformed tool arguments "
                                "to Anthropic format"
                            ) from exc
                    if not isinstance(args, dict):
                        raise ValueError(
                            "Anthropic tool arguments must be an object"
                        )
                    content_blocks.append({
                        "type": "tool_use",
                        "id": tc["id"],
                        "name": func.get("name", ""),
                        "input": args,
                    })
                converted.append({"role": "assistant", "content": content_blocks})
                i += 1

            elif m["role"] == "tool":
                # Collect consecutive tool results into one user message
                result_blocks = []
                while i < len(messages) and messages[i]["role"] == "tool":
                    result_blocks.append({
                        "type": "tool_result",
                        "tool_use_id": messages[i].get("tool_call_id", ""),
                        "content": messages[i].get("content", ""),
                    })
                    i += 1
                converted.append({"role": "user", "content": result_blocks})

            else:
                if m["role"] == "user" and isinstance(m.get("content"), list):
                    blocks = []
                    for block in m["content"]:
                        if block.get("type") == "text":
                            blocks.append({"type": "text", "text": block.get("text", "")})
                        elif block.get("type") == "image_url":
                            media_type, data = _decode_data_image(block)
                            blocks.append({
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": media_type,
                                    "data": base64.b64encode(data).decode("ascii"),
                                },
                            })
                    converted.append({**m, "content": blocks})
                else:
                    converted.append(deepcopy(m))
                i += 1

        return converted


class GeminiAPIError(RuntimeError):
    """HTTP error raised by the native Gemini generateContent endpoint."""

    def __init__(self, status_code: int, message: str, *, body: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


_GEMINI_THINKING_LEVELS = frozenset({"minimal", "low", "medium", "high", "xhigh"})


class GeminiProvider(LLMProvider):
    """Native Google Gemini REST API (v1beta generateContent) provider."""

    DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
    _thinking_level_unsupported: set[str] = set()
    _minimal_level_unsupported: set[str] = set()

    def __init__(self, api_key: str, model: str, base_url: str = ""):
        register_secret(api_key)
        self._api_key = api_key
        self._model = model.strip()
        normalized = (base_url or self.DEFAULT_BASE_URL).strip().rstrip("/")
        path_lower = urlsplit(normalized).path.rstrip("/").lower()
        if path_lower.endswith("/openai") or ":generatecontent" in path_lower:
            raise ValueError(
                "Native Gemini protocol requires the API root URL (e.g. "
                "https://generativelanguage.googleapis.com/v1beta), not /openai "
                "or a :generateContent path"
            )
        self._base_url = normalized
        self._client = httpx.Client(timeout=_HTTP_TIMEOUT)

    def provider_name(self) -> str:
        return "gemini"

    @property
    def supports_thinking_control(self) -> bool:
        return True

    def _model_path(self) -> str:
        model_id = self._model.removeprefix("models/")
        return f"{self._base_url}/models/{quote(model_id, safe='')}:generateContent"

    @property
    def _caps_key(self) -> str:
        return f"{self._base_url}::{self._model}"

    def _post_generate_content(
        self, *, timeout_seconds: float | None = None, model: str = "", **body: Any,
    ) -> dict:
        del model  # Recorded in trace kwargs; model sits in the REST URL path.
        timeout = (
            httpx.Timeout(timeout_seconds)
            if timeout_seconds is not None
            else self._client.timeout
        )
        response = self._client.post(
            self._model_path(),
            headers={
                "x-goog-api-key": self._api_key,
                "Content-Type": "application/json",
            },
            json=body,
            timeout=timeout,
        )
        if response.status_code >= 400:
            try:
                err_body = response.json()
            except ValueError:
                err_body = response.text
            detail = (
                err_body.get("error", {}).get("message")
                if isinstance(err_body, dict) and isinstance(err_body.get("error"), dict)
                else str(err_body)[:500]
            )
            raise GeminiAPIError(
                response.status_code,
                f"Gemini API error {response.status_code}: {detail}",
                body=err_body,
            )
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Gemini API returned a non-object JSON payload")
        return payload

    def _thinking_config(self, thinking: bool | None) -> dict | None:
        from mochi import config

        use_budget_fallback = self._caps_key in self._thinking_level_unsupported
        if thinking is False:
            if use_budget_fallback:
                return {"thinkingBudget": 0}
            level = "LOW" if self._caps_key in self._minimal_level_unsupported else "MINIMAL"
            return {"thinkingLevel": level}
        effort = (getattr(config, "REASONING_EFFORT", "") or "").strip().lower()
        if effort in _GEMINI_THINKING_LEVELS and not use_budget_fallback:
            level = effort.upper()
            if level == "MINIMAL" and self._caps_key in self._minimal_level_unsupported:
                level = "LOW"
            return {"thinkingLevel": level}
        if thinking is True and not use_budget_fallback:
            return {"thinkingLevel": "MEDIUM"}
        return None

    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             temperature: float | None = None, max_tokens: int = 2048,
             json_mode: bool = False, *, thinking: bool | None = None,
             main_turn: ResponsesTurn | AnthropicTurn | None = None,
             timeout_seconds: float | None = None,
             allow_tools: bool = True) -> LLMResponse:
        if main_turn is not None:
            raise ValueError("This provider does not support OpenAI/Anthropic native payloads")
        if timeout_seconds is not None and (
            not math.isfinite(timeout_seconds) or timeout_seconds <= 0
        ):
            raise ValueError("Request timeout must be finite and positive")

        system_chunks: list[str] = []
        conversation: list[dict] = []
        for m in messages:
            if m["role"] == "system":
                content_val = m.get("content", "")
                if isinstance(content_val, str) and content_val:
                    system_chunks.append(content_val)
            else:
                conversation.append(m)

        payload: dict[str, Any] = {
            "contents": self._convert_messages(conversation),
        }
        if system_chunks:
            from mochi.runtime_trace import joined_system_token_source
            system_text = "\n".join(system_chunks).strip()
            if system_text:
                joined_system_token_source(messages, system_text)
                payload["systemInstruction"] = {"parts": [{"text": system_text}]}

        if tools:
            payload["tools"] = self._convert_tools(tools)
            if not allow_tools:
                payload["toolConfig"] = {"functionCallingConfig": {"mode": "NONE"}}

        gen_config: dict[str, Any] = {"maxOutputTokens": max_tokens}
        thinking_cfg = self._thinking_config(thinking)
        if thinking_cfg is not None:
            gen_config["thinkingConfig"] = thinking_cfg
        # Gemini 3/4 thinking models degrade with low temperature (0.0/0.1) used
        # by mechanical Lite callers; keep default temperature when thinking is controlled.
        if temperature is not None and not (thinking is False and temperature < 1.0):
            gen_config["temperature"] = temperature
        if json_mode:
            gen_config["responseMimeType"] = "application/json"
        payload["generationConfig"] = gen_config

        receipt: dict = {}
        effective_timeout = (
            httpx.Timeout(timeout_seconds)
            if timeout_seconds is not None
            else self._client.timeout
        )

        def _call(req_payload: dict) -> dict:
            return sdk_call(
                lambda **kw: self._post_generate_content(
                    timeout_seconds=timeout_seconds, **kw,
                ),
                protocol="generateContent",
                provider="gemini",
                endpoint=self._base_url,
                client_timeout=effective_timeout,
                receipt=receipt,
                model=self._model,
                **req_payload,
            )

        try:
            data = _call(payload)
        except GeminiAPIError as exc:
            err_lower = str(exc).lower()
            tc = payload.get("generationConfig", {}).get("thinkingConfig")
            if (
                exc.status_code == 400
                and isinstance(tc, dict)
                and str(tc.get("thinkingLevel", "")).upper() == "MINIMAL"
                and "minimal" in err_lower
                and "thinking" in err_lower
            ):
                self._minimal_level_unsupported.add(self._caps_key)
                retry_payload = deepcopy(payload)
                retry_payload["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "LOW"}
                log.info(
                    "Model %s does not accept thinkingLevel=MINIMAL; retrying with LOW",
                    self._model,
                )
                data = _call(retry_payload)
            elif (
                exc.status_code == 400
                and isinstance(tc, dict)
                and "thinkingLevel" in tc
                and (
                    "thinkinglevel" in err_lower
                    or "thinking_level" in err_lower
                    or "thinking level" in err_lower
                )
            ):
                self._thinking_level_unsupported.add(self._caps_key)
                retry_payload = deepcopy(payload)
                if thinking is False:
                    retry_payload["generationConfig"]["thinkingConfig"] = {"thinkingBudget": 0}
                else:
                    retry_payload["generationConfig"].pop("thinkingConfig", None)
                log.info(
                    "Model %s does not accept thinkingLevel; retrying with fallback",
                    self._model,
                )
                data = _call(retry_payload)
            else:
                raise

        return self._parse_response(
            data, json_mode=json_mode, usage_span_id=receipt.get("span_id"),
        )

    def _parse_response(
        self, data: dict, *, json_mode: bool, usage_span_id: str | None,
    ) -> LLMResponse:
        candidates = data.get("candidates") or []
        candidate = candidates[0] if isinstance(candidates, list) and candidates else {}
        if not isinstance(candidate, dict):
            candidate = {}
        content_obj = candidate.get("content")
        raw_parts = (
            content_obj.get("parts", [])
            if isinstance(content_obj, dict) and isinstance(content_obj.get("parts"), list)
            else []
        )

        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls: list[ToolCallDict] = []
        has_partial_call = False
        fc_index = 0
        for part in raw_parts:
            if not isinstance(part, dict):
                continue
            if part.get("thought") is True:
                if isinstance(part.get("text"), str):
                    reasoning_parts.append(part["text"])
                continue
            if isinstance(part.get("text"), str):
                text_parts.append(part["text"])
            fc = part.get("functionCall")
            if isinstance(fc, dict):
                raw_name = fc.get("name")
                fc_name = raw_name if isinstance(raw_name, str) else ""
                fc_id = fc.get("id") or f"gemini_call_{fc_index}_{uuid.uuid4().hex[:8]}"
                fc_index += 1
                if fc.get("willContinue") is True or bool(fc.get("partialArgs")):
                    has_partial_call = True
                if "args" not in fc:
                    # Gemini protobuf JSON omits empty Struct fields on no-arg tools.
                    args: object = {}
                    argument_error: str | None = None
                elif isinstance(fc["args"], dict):
                    args = fc["args"]
                    argument_error = None
                else:
                    args = None
                    argument_error = "arguments were not an object"
                tool_calls.append({
                    "id": str(fc_id),
                    "name": fc_name,
                    "arguments": args,
                    "argument_error": argument_error,
                })

        content = "".join(text_parts)
        if json_mode and content:
            content = extract_json(content)

        prompt_feedback = (
            data.get("promptFeedback")
            if isinstance(data.get("promptFeedback"), dict)
            else {}
        )
        block_reason = str(prompt_feedback.get("blockReason") or "")
        finish_reason = str(candidate.get("finishReason") or "")
        blocked_prompt = False
        if not finish_reason and not candidates and block_reason:
            finish_reason = block_reason
            blocked_prompt = True

        finish_status = _gemini_finish_status(
            finish_reason,
            has_tool_calls=bool(tool_calls),
            has_partial_call=has_partial_call,
            blocked_prompt=blocked_prompt,
        )
        # Gemini uses finishReason="STOP" even when returning functionCall parts,
        # but a missing/unknown/truncated finishReason must never execute tools.
        tool_calls_complete = finish_status == FinishStatus.TOOL_CALLS

        usage = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
        prompt_tokens = int(usage.get("promptTokenCount") or 0)
        candidates_tokens = int(usage.get("candidatesTokenCount") or 0)
        thoughts_raw = usage.get("thoughtsTokenCount")
        reasoning_tokens = int(thoughts_raw) if thoughts_raw is not None else None
        completion_tokens = candidates_tokens + (reasoning_tokens or 0)
        total_tokens = int(usage.get("totalTokenCount") or (prompt_tokens + completion_tokens))
        cached_raw = usage.get("cachedContentTokenCount")
        cached_prompt_tokens = int(cached_raw) if cached_raw is not None else None

        return LLMResponse(
            content=content,
            reasoning_content="".join(reasoning_parts),
            response_items=deepcopy(raw_parts),
            tool_calls=tool_calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            model=self._model,
            finish_reason=finish_reason,
            finish_status=finish_status,
            tool_calls_complete=tool_calls_complete,
            reasoning_tokens=reasoning_tokens,
            cached_prompt_tokens=cached_prompt_tokens,
            usage_span_id=usage_span_id,
        )

    @staticmethod
    def _convert_tools(openai_tools: list[dict]) -> list[dict]:
        """Convert OpenAI function tools to Gemini functionDeclarations."""
        declarations = []
        for t in openai_tools:
            func = t.get("function", {})
            decl: dict[str, Any] = {
                "name": func.get("name", ""),
                "description": func.get("description", ""),
            }
            params = func.get("parameters")
            if params is not None:
                decl["parametersJsonSchema"] = params
            declarations.append(decl)
        return [{"functionDeclarations": declarations}]

    @staticmethod
    def _convert_messages(messages: list[dict]) -> list[dict]:
        """Convert OpenAI-format conversation history to Gemini contents."""
        converted: list[dict] = []
        # call_id -> (func_name, has_provider_id)
        call_meta: dict[str, tuple[str, bool]] = {}

        def _append(role: str, parts: list[dict]) -> None:
            if not parts:
                return
            if converted and converted[-1]["role"] == role:
                converted[-1]["parts"].extend(parts)
            else:
                converted.append({"role": role, "parts": parts})

        i = 0
        while i < len(messages):
            m = messages[i]
            role = m["role"]

            if role == "assistant" and "response_items" in m and isinstance(m["response_items"], list):
                raw_parts = deepcopy(m["response_items"])
                fc_parts = [
                    p["functionCall"]
                    for p in raw_parts
                    if isinstance(p, dict) and isinstance(p.get("functionCall"), dict)
                ]
                tcs = m.get("tool_calls") or []
                for idx, fc in enumerate(fc_parts):
                    fc_name = str(fc.get("name", ""))
                    if fc.get("id"):
                        call_meta[str(fc["id"])] = (fc_name, True)
                    elif idx < len(tcs) and tcs[idx].get("id"):
                        call_meta[str(tcs[idx]["id"])] = (fc_name, False)
                    else:
                        call_meta[f"gemini_call_{idx}"] = (fc_name, False)
                _append("model", raw_parts)
                i += 1

            elif role == "assistant" and "tool_calls" in m:
                parts: list[dict] = []
                if m.get("content"):
                    parts.append({"text": str(m["content"])})
                for tc in m["tool_calls"]:
                    func = tc.get("function", {})
                    args = func.get("arguments", "{}")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except json.JSONDecodeError as exc:
                            raise ValueError(
                                "Cannot convert malformed tool arguments to Gemini format"
                            ) from exc
                    if not isinstance(args, dict):
                        raise ValueError("Gemini tool arguments must be an object")
                    call_id = str(tc.get("id", ""))
                    func_name = str(func.get("name", ""))
                    fc_obj: dict[str, Any] = {"name": func_name, "args": args}
                    if call_id:
                        fc_obj["id"] = call_id
                        call_meta[call_id] = (func_name, True)
                    part: dict[str, Any] = {"functionCall": fc_obj}
                    sig = (
                        ((tc.get("extra_content") or {}).get("google") or {})
                        .get("thought_signature")
                    )
                    part["thoughtSignature"] = (
                        sig if isinstance(sig, str) and sig else "skip_thought_signature_validator"
                    )
                    parts.append(part)
                _append("model", parts)
                i += 1

            elif role == "tool":
                response_parts: list[dict] = []
                while i < len(messages) and messages[i]["role"] == "tool":
                    tm = messages[i]
                    call_id = str(tm.get("tool_call_id", ""))
                    func_name, has_provider_id = call_meta.get(
                        call_id, (str(tm.get("name", "")) or "unknown", bool(call_id)),
                    )
                    raw_content = tm.get("content", "")
                    resp_obj: dict[str, Any]
                    if isinstance(raw_content, dict):
                        resp_obj = raw_content
                    elif isinstance(raw_content, str):
                        try:
                            parsed = json.loads(raw_content)
                        except (ValueError, TypeError):
                            resp_obj = {"result": raw_content}
                        else:
                            resp_obj = parsed if isinstance(parsed, dict) else {"result": parsed}
                    else:
                        resp_obj = {"result": raw_content}
                    fr: dict[str, Any] = {"name": func_name, "response": resp_obj}
                    if has_provider_id and call_id:
                        fr["id"] = call_id
                    response_parts.append({"functionResponse": fr})
                    i += 1
                _append("user", response_parts)

            else:
                gemini_role = "model" if role == "assistant" else "user"
                content = m.get("content", "")
                parts = []
                if isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") == "text":
                            parts.append({"text": block.get("text", "")})
                        elif block.get("type") == "image_url":
                            media_type, data = _decode_data_image(block)
                            parts.append({
                                "inlineData": {
                                    "mimeType": media_type,
                                    "data": base64.b64encode(data).decode("ascii"),
                                }
                            })
                elif isinstance(content, str) and content:
                    parts.append({"text": content})
                _append(gemini_role, parts)
                i += 1

        return converted


# ═══════════════════════════════════════════════════════════════════════════
# Factory
# ═══════════════════════════════════════════════════════════════════════════


def validate_native_options(
    provider: str, api_protocol: str, options: NativeOptions, *, auth_type: str = "api_key",
) -> None:
    if auth_type not in VALID_AUTH_TYPES:
        raise ValueError(f"Unsupported auth_type: {auth_type!r}")
    if not isinstance(api_protocol, str) or MODEL_PROTOCOL_PROVIDERS.get(api_protocol) != provider:
        raise ValueError("Select an API protocol matching the provider adapter")
    if auth_type == "chatgpt_oauth":
        if provider != "openai" or api_protocol != "responses":
            raise ValueError("ChatGPT 订阅认证仅支持 OpenAI Responses 接口")
        if options.explicit_cache or options.anthropic_deferred_tools:
            raise ValueError("ChatGPT 订阅模式不支持显式缓存边界或 Anthropic 扩展选项")
        return
    responses = api_protocol == "responses"
    if options.explicit_cache and api_protocol not in {"responses", "messages"}:
        raise ValueError("Explicit caching requires a Responses or native Anthropic model")
    if options.responses_additional_tools and not responses:
        raise ValueError("Additional tools require a Responses model")
    if options.anthropic_deferred_tools and api_protocol != "messages":
        raise ValueError("Deferred tools require a native Anthropic model")


def _make_client(
    provider: str, api_key: str, model: str, base_url: str,
    native_options: dict | None = None, *, api_protocol: str,
    auth_type: str = "api_key",
) -> LLMProvider:
    """Instantiate a fresh LLM provider."""
    model = model.strip()
    if not model:
        raise ValueError(
            "Model name is required. Configure it in the admin portal."
        )
    options = NativeOptions.from_dict(
        native_options, api_protocol=api_protocol, auth_type=auth_type,
    )
    validate_native_options(provider, api_protocol, options, auth_type=auth_type)
    if provider == "openai":
        client = OpenAIProvider(
            api_key=api_key, model=model, base_url=base_url,
            api_protocol=api_protocol, auth_type=auth_type,
        )
    elif provider == "anthropic":
        client = AnthropicProvider(api_key=api_key, model=model, base_url=base_url)
    elif provider == "gemini":
        client = GeminiProvider(api_key=api_key, model=model, base_url=base_url)
    else:
        raise ValueError(
            f"Unknown provider: {provider!r}. "
            "Supported: openai (including compatible APIs), anthropic, and gemini"
        )
    client.native_options = options
    return client


def get_client_for_tier(tier: str = "main") -> LLMProvider:
    """Get an LLM client via the model pool tier routing.

    Always delegates to ModelPool.get_tier(), which resolves DB tier
    assignments.
    """
    from mochi.model_pool import get_pool
    return get_pool().get_tier(tier)
