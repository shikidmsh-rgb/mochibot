import asyncio
import json

import pytest

from mochi import config, conversation, db
from mochi.ai_client import chat
from mochi.core_store import read_core, replace_core
from mochi.main_runtime import MainRuntimeEntry
from mochi.skills.base import SkillResult
from mochi.tool_execution import (
    outcome_for, read_tool_result, retained_result_for,
)
from mochi.transport import IncomingMessage
from tests.mock_llm import make_response, make_tool_call


def _record_execution(turn_id, tool_name, result, *, user_id=1):
    execution_id = db.start_tool_execution(
        turn_id=turn_id, tool_call_id=make_tool_call(tool_name, {})["id"], user_id=user_id,
        source="chat", skill_name="test", tool_name=tool_name,
        action="", arguments_json="{}",
    )
    outcome = outcome_for("test", tool_name, {}, result)
    db.finish_tool_execution(
        execution_id, status=outcome["status"], state_changed=outcome["state_changed"],
        result_summary=outcome["result_summary"],
        result_json=retained_result_for(tool_name, result),
    )
    return execution_id


def _receipt_facts(messages):
    for message in messages:
        if isinstance(message["content"], str):
            for line in message["content"].splitlines():
                if line.startswith("- [") and "] {" in line:
                    yield json.loads(line.split("] ", 1)[1])


@pytest.mark.asyncio
async def test_delivery_history_becomes_background_for_the_next_activation(mock_llm_factory, monkeypatch):
    monkeypatch.setattr(conversation, "_owners", {})
    monkeypatch.setattr(conversation, "_adapters", {})
    monkeypatch.setattr(conversation, "_closing", False)
    monkeypatch.setattr(config, "MAX_HISTORY_TURNS", 1)
    db.save_message(1, "user", "An older question.", turn_id="old")
    boundary = db.save_message(1, "assistant", "An older answer.", turn_id="old")
    db.save_message(1, "user", "A recent question.", turn_id="recent")
    db.save_message(1, "assistant", "A recent answer.", turn_id="recent")
    source_time = "2026-09-01T03:04:00+00:00"
    with db._connect() as conn:
        conn.execute(
            "UPDATE messages SET created_at=? WHERE turn_id=?",
            (source_time, "old"),
        )
    claim = db.get_conversation_summary_batch(1, 2, retained_turns=1)
    assert claim["next_through_message_id"] == boundary
    summary = "The earlier question was resolved."
    assert db.save_conversation_summary(claim, summary)
    context = db.get_conversation_context(1, 1)
    assert context["summary_source_time"] == source_time
    assert db.get_conversation_context(2, 1)["summary_source_time"] is None
    existing = db.get_recent_messages(1)

    write_id = _record_execution("recent", "edit_workspace", SkillResult(
        output="Saved the document.", state_changed=True,
    ))
    failed_id = _record_execution("recent", "activate_extension", SkillResult(
        output="Saved but activation failed.", success=False, state_changed=True,
    ))
    read_ids = [
        _record_execution("recent", "look_around", SkillResult(
            output=f"Observation {index}", history_foldable=True,
        ))
        for index in range(13)
    ]
    _record_execution("recent", "look_around", SkillResult(
        output="Another owner's observation.", history_foldable=True,
    ), user_id=2)

    response = make_response("A prepared reply.")
    response.reasoning_content = "OLD_REASONING"
    response.reasoning_source = "test-model"
    client = mock_llm_factory([response, make_response("[SKIP]")])
    monkeypatch.setattr(type(client), "reasoning_source", property(lambda _: "test-model"))
    finished = asyncio.Event()

    async def send():
        return None

    async def media(payload):
        return None, None

    async def respond(payload):
        result = await chat(IncomingMessage(
            user_id=1, channel_id=1, transport="fake", text=payload["text"],
            owner_authorized=True,
        ))
        pending = db.get_recent_messages(1)
        assert pending[:-1] == existing and pending[-1]["role"] == "user"
        await conversation.deliver("text", result.text, send)
        assert result.confirm_delivered()
        assert not result.confirm_delivered()
        result.confirm_delivered(final=True)
        finished.set()

    conversation.register("fake", conversation.Adapter(respond, media))
    try:
        assert conversation.receive(
            user_id=1, transport="fake", source_id="owner-message",
            text="An owner message.", payload={"text": "An owner message."},
        )
        await asyncio.wait_for(finished.wait(), 5)
    finally:
        await conversation.close()
    messages = client.call_log[0]["messages"]
    assert "search_personal_history" in {
        tool["function"]["name"] for tool in client.call_log[0]["tools"]
    }
    assert [item["role"] for item in messages] == [
        "system", "user", "user", "assistant", "system", "user", "user",
    ]
    assert summary in messages[1]["content"]
    assert source_time[:16].replace("T", " ") in messages[1]["content"]
    assert sum(summary in item["content"] for item in messages) == 1
    assert [item["content"] for item in messages[2:4]] == [
        row["content"] for row in context["recent"]
    ]
    assert messages[-1]["content"] == "An owner message."
    receipts = list(_receipt_facts(messages))
    assert {fact.get("receipt_id") for fact in receipts} >= {write_id, failed_id}
    failed_receipt = next(fact for fact in receipts if fact.get("receipt_id") == failed_id)
    assert failed_receipt["status"] == "failed" and failed_receipt["changed"] is True
    folded = next(fact for fact in receipts if "reads" in fact)
    assert [read["receipt_id"] for read in folded["reads"]] == read_ids
    restored = json.loads(read_tool_result(1, read_ids[0]).output)
    assert restored["content"] == "Observation 0"
    assert not read_tool_result(2, read_ids[0]).success
    delivered = db.get_recent_messages(1)
    assert delivered[:-2] == existing
    assert [row["role"] for row in delivered[-2:]] == ["user", "assistant"]
    entry = MainRuntimeEntry(
        kind="self_reminder", user_id=1, channel_id=1, transport="fake",
        intent="CURRENT_EVENT", scheduled_for="2099-01-01T23:00:00+00:00",
    )
    await chat(runtime_entry=entry)
    assert len(client.call_log) == 2
    messages = client.call_log[1]["messages"]
    assert [item["role"] for item in messages] == [
        "system", "user", "user", "system", "user", "user",
    ]
    assert entry.intent in messages[-1]["content"]
    assert entry.scheduled_for in messages[-1]["content"]
    assert entry.intent not in messages[0]["content"]
    assert summary in messages[1]["content"]
    assert sum(summary in item["content"] for item in messages) == 1
    assert next(fact for fact in _receipt_facts(messages) if "reads" in fact) == folded
    records = json.loads(messages[2]["content"].split(
        '<recent_completed_turns role="read_only_evidence">\n', 1,
    )[1].split("\n</recent_completed_turns>", 1)[0])
    assert records == [
        {"speaker": row["role"], "timestamp": row["created_at"], "content": row["content"]}
        for row in delivered[2:]
    ]
    assert "OLD_REASONING" not in json.dumps(messages)
    assert db.get_recent_messages(1) == delivered
    db.set_context_reset(1)
    cleared = db.get_conversation_context(1, 1)
    assert cleared["summary"] == "" and cleared["summary_source_time"] is None
    assert db.get_recent_messages(1) == delivered
    assert not read_tool_result(1, read_ids[0]).success


@pytest.mark.asyncio
async def test_only_authorized_complete_tool_calls_reach_execution(mock_llm_factory):
    replace_core("Keep this Core.")
    memory_id = db.save_memory_item(1, "Keep this memory.")
    malformed = make_tool_call("update_core", None, "malformed")
    malformed["argument_error"] = "invalid JSON"
    incomplete = make_response(tool_calls=[
        make_tool_call("update_core", {"content": "Must not run"}, "incomplete"),
    ])
    incomplete.tool_calls_complete = False
    client = mock_llm_factory([
        make_response(tool_calls=[
            make_tool_call("request_tools", {"skills": ["view_core_memory"]}, "load"),
            make_tool_call("request_tools", {"query": "view_core_memory"}, "load_again"),
            make_tool_call("view_core_memory", {}, "too_early"),
        ]),
        make_response(tool_calls=[
            make_tool_call("view_core_memory", {}, "allowed"),
            make_tool_call("delete_memory", {"memory_id": memory_id}, "unavailable"),
            make_tool_call("update_core", {"content": 123}, "invalid"),
            malformed,
        ]),
        incomplete,
        make_response("Finished."),
    ])
    result = await chat(IncomingMessage(
        user_id=1, channel_id=1, transport="fake", text="Read your Core.",
        owner_authorized=True,
    ))
    rejected = [item for item in result.tool_audit if item["status"] == "rejected"]
    assert len(rejected) == 5
    assert all(not item["state_changed"] for item in rejected)
    assert len(client.call_log) == 4
    results = {
        item["tool_call_id"]: json.loads(item["content"])
        for item in client.call_log[-1]["messages"] if item["role"] == "tool"
    }
    assert results["load"]["loaded"] == [
        {"skill": "memory", "tools": ["view_core_memory"]},
    ]
    assert "loaded" not in results["load_again"]
    assert results["load_again"]["already_loaded"] == [
        {"skill": "memory", "tools": ["view_core_memory"]},
    ]
    assert sum(
        tool["function"]["name"] == "view_core_memory"
        for tool in client.call_log[1]["tools"]
    ) == 1
    assert results["allowed"]["ok"]
    for call_id, code in {
        "too_early": "tool_not_available_this_turn",
        "unavailable": "tool_not_available_this_turn",
        "invalid": "invalid_tool_arguments",
        "malformed": "malformed_tool_arguments",
        "incomplete": "incomplete_tool_call",
    }.items():
        assert results[call_id]["code"] == code
        assert not results[call_id]["started"] and not results[call_id]["changed"]
    executions = db.get_recent_tool_executions(1, state_changes_only=False, include_failures=True)
    assert [row["tool_name"] for row in executions] == ["view_core_memory"]
    assert read_core() == "Keep this Core."
    with db._connect() as conn:
        assert conn.execute("SELECT id FROM memory_items").fetchone()[0] == memory_id


@pytest.mark.asyncio
async def test_free_time_preloads_workspace_and_telegram_image_paths(monkeypatch, mock_llm_factory):
    from types import SimpleNamespace
    from telegram.error import BadRequest, NetworkError

    from mochi.main_runtime import MainRuntimeEntry
    from mochi.skills.base import SkillContext
    from mochi.skills.image_generation.handler import ImageGenerationSkill
    from mochi.transport import DeliveryError, ImageAttachment
    from mochi.transport import telegram as tg_mod

    # 1. Free Time preloads browse_workspace & edit_workspace; ordinary chat does not.
    client = mock_llm_factory([
        make_response("Quietly browsing."),
        make_response("Hi!"),
    ])
    await chat(
        runtime_entry=MainRuntimeEntry(kind="free_time", user_id=1, channel_id=1, transport="telegram"),
    )
    ft_tools = {t["function"]["name"] for t in client.call_log[0]["tools"]}
    assert {"browse_workspace", "edit_workspace"} <= ft_tools

    await chat(IncomingMessage(
        user_id=1, channel_id=1, transport="telegram", text="hi", owner_authorized=True,
    ))
    chat_tools = {t["function"]["name"] for t in client.call_log[1]["tools"]}
    assert not ({"browse_workspace", "edit_workspace"} & chat_tools)

    # 2. Telegram image generation skill & send_image_checked work end-to-end.
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\x0bIDATx\x9cc``\x00\x00\x00\x02\x00\x01"
        b"\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    generated = ImageAttachment.from_bytes(png_bytes)
    monkeypatch.setattr("mochi.skills.image_generation.handler.generate_image", lambda prompt: _async_return(generated))
    img_res = await ImageGenerationSkill().execute(SkillContext(
        trigger="tool_call", actor="main", user_id=1, source="chat",
        transport="telegram", owner_authorized=True,
        tool_name="generate_and_send_image", args={"prompt": "a cat"},
    ))
    assert img_res.success and img_res.image is generated

    sent_photos = []

    class FakeBot:
        async def send_photo(self, *, chat_id, photo):
            sent_photos.append((chat_id, photo.name, photo.read()))

    transport = tg_mod.TelegramTransport()
    transport._app = SimpleNamespace(bot=FakeBot())
    await transport.send_image_checked(42, generated)
    assert sent_photos == [(42, "generated.png", png_bytes)]

    class RejectingBot:
        async def send_photo(self, *, chat_id, photo):
            raise BadRequest("bad photo")

    transport._app = SimpleNamespace(bot=RejectingBot())
    with pytest.raises(DeliveryError) as exc_info:
        await transport.send_image_checked(42, generated)
    assert exc_info.value.outcome == "delivery_rejected"

    # 3. Telegram photo download retries transient NetworkError, never retries BadRequest.
    monkeypatch.setattr(tg_mod, "TG_PHOTO_DOWNLOAD_ATTEMPTS", 3)
    monkeypatch.setattr(tg_mod, "TG_PHOTO_RETRY_DELAY_S", 0.0)
    calls = []

    class FlakyFile:
        async def download_as_bytearray(self, *, read_timeout=None):
            return bytearray(png_bytes)

    class FlakyBot:
        async def get_file(self, file_id, *, read_timeout=None):
            calls.append(file_id)
            if len(calls) == 1:
                raise NetworkError("transient disconnect")
            return FlakyFile()

    data = await tg_mod._download_telegram_photo(FlakyBot(), "file-1")
    assert data == png_bytes and len(calls) == 2

    bad_calls = []

    class BadFileBot:
        async def get_file(self, file_id, *, read_timeout=None):
            bad_calls.append(file_id)
            raise BadRequest("file_id invalid")

    with pytest.raises(BadRequest):
        await tg_mod._download_telegram_photo(BadFileBot(), "bad-file")
    assert len(bad_calls) == 1


async def _async_return(value):
    return value
