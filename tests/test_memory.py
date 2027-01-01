import json
from types import SimpleNamespace

from mochi import ai_client, config, db, memory_extraction as extraction, model_pool
from mochi.llm import LLMResponse
from tests.mock_llm import MockLLMProvider


def test_memory_retries_incomplete_input_and_keeps_corrections_searchable(monkeypatch):
    owner_id = 0  # The default WeChat owner is a valid memory scope.
    monkeypatch.setattr(extraction, "EXTRACTION_BATCH_SIZE", 2)
    monkeypatch.setattr(extraction, "OWNER_USER_ID", owner_id)
    monkeypatch.setattr(config, "MEMORY_AUTO_RECALL", True)
    monkeypatch.setattr(config, "MEMORY_AUTO_RECALL_COOLDOWN", 0)
    monkeypatch.setattr(config, "MEMORY_AUTO_RECALL_MAX_TOKENS", 600)
    pool = SimpleNamespace(
        embed_batch=lambda texts: [None] * len(texts),
    )
    monkeypatch.setattr(extraction, "get_pool", lambda: pool)
    monkeypatch.setattr(model_pool, "get_pool", lambda: pool)
    evidence = db.save_message(owner_id, "user", "I like jasmine tea.", turn_id="one")
    db.save_message(owner_id, "assistant", "Noted.", turn_id="one")
    db.save_message(owner_id, "user", "Yes.", turn_id="two")
    boundary = db.save_message(owner_id, "assistant", "Understood.", turn_id="two")
    candidate = json.dumps([{
        "content": "Likes jasmine tea", "importance": 2, "evidence_message_ids": [evidence],
    }])
    client = MockLLMProvider([
        LLMResponse(content=candidate, finish_reason="length"),
        LLMResponse(content=candidate, finish_reason="stop"),
    ])
    monkeypatch.setattr(extraction, "get_client_for_tier", lambda _tier: client)
    assert extraction.drain_memory_extraction(owner_id) == 0
    assert db.get_memory_extraction_status(owner_id, 2)["last_processed_message_id"] == 0
    with db._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memory_items").fetchone()[0] == 0
    assert extraction.drain_memory_extraction(owner_id) == 1
    assert db.get_memory_extraction_status(owner_id, 2)["last_processed_message_id"] == boundary
    item = db.recall_memory(owner_id, query="jasmine", bump_access=False)[0]
    assert db.update_memory_item(item["id"], owner_id, content="Prefers coffee now", importance=2)
    assert db.recall_memory(owner_id, query="jasmine", bump_access=False) == []
    assert db.recall_memory(owner_id, query="coffee", bump_access=False)[0]["id"] == item["id"]
    # A single shared English word cannot establish a multi-term or identifier match.
    assert db.recall_memory(owner_id, query="coffee grinder", bump_access=False) == []
    assert db.recall_memory(owner_id, query="coffee_diag_nohit_20270101", bump_access=False) == []
    recalled = ai_client._retrieve_memories_for_turn("coffee", owner_id)
    assert [memory["memory_id"] for memory in recalled] == [item["id"]]
    assert db.recall_memory(2, query="coffee", bump_access=False) == []
    assert ai_client._retrieve_memories_for_turn("coffee", 2) == []
    assert db.delete_memory_items([item["id"]], deleted_by="test") == 1
    assert db.recall_memory(owner_id, query="coffee", bump_access=False) == []
    trashed = db.list_memory_trash(owner_id)[0]
    restored = db.restore_memory_from_trash(trashed["id"], owner_id)
    assert db.recall_memory(owner_id, query="coffee", bump_access=False)[0]["id"] == restored


def test_core_atomic_local_edits_for_main_and_dream():
    import asyncio
    from mochi.core_store import (
        CoreConflictError, CoreError, edit_core_exact, edit_dream_core_exact,
        read_core, replace_core,
    )
    from mochi.skills.base import SkillContext
    from mochi.skills.memory.handler import MemorySkill

    replace_core("# About\nLikes oolong tea.\nLives in Suzhou.")
    initial = read_core()

    # Skill schema exposes edits alongside content.
    skill = MemorySkill()
    update_schema = next(
        t["function"]["parameters"]
        for t in skill.get_tools()
        if t["function"]["name"] == "update_core"
    )
    assert "edits" in update_schema["properties"]
    assert update_schema["properties"]["edits"]["items"]["required"] == ["old_text", "new_text"]

    # Reject missing or duplicate old_text atomically without mutating Core.
    try:
        edit_core_exact(
            expected_content=initial,
            edits=[
                {"old_text": "oolong tea", "new_text": "matcha"},
                {"old_text": "not present", "new_text": "nope"},
            ],
        )
        assert False, "expected CoreError"
    except CoreError:
        pass
    assert read_core() == initial

    # Reject both content and edits or neither via MemorySkill.
    for bad_args in (
        {"_expected_content": initial},
        {"_expected_content": initial, "content": "x", "edits": [{"old_text": "a", "new_text": "b"}]},
    ):
        res = asyncio.run(skill.execute(SkillContext(
            trigger="tool_call", actor="main", user_id=1, source="chat",
            owner_authorized=True, tool_name="update_core", args=bad_args,
        )))
        assert not res.success

    # Apply ordered local edits via MemorySkill.
    ok = asyncio.run(skill.execute(SkillContext(
        trigger="tool_call", actor="main", user_id=1, source="chat",
        owner_authorized=True, tool_name="update_core",
        args={
            "_expected_content": initial,
            "edits": [
                {"old_text": "oolong tea", "new_text": "jasmine tea"},
                {"old_text": "Suzhou", "new_text": "Shanghai"},
            ],
        },
    )))
    assert ok.success and ok.state_changed
    updated = read_core()
    assert updated == "# About\nLikes jasmine tea.\nLives in Shanghai."

    # Stale expected_content triggers CoreConflictError.
    try:
        edit_core_exact(
            expected_content=initial,
            edits=[{"old_text": "jasmine tea", "new_text": "coffee"}],
        )
        assert False, "expected CoreConflictError"
    except CoreConflictError:
        pass

    # Dream atomic local edit commits once and replays idempotently.
    outcome = edit_dream_core_exact(
        user_id=1, period_key="2026-12-13", expected_content=updated,
        edits=[{"old_text": "Shanghai", "new_text": "Suzhou"}],
    )
    assert outcome == "committed"
    assert read_core() == "# About\nLikes jasmine tea.\nLives in Suzhou."
    replay = edit_dream_core_exact(
        user_id=1, period_key="2026-12-13", expected_content=updated,
        edits=[{"old_text": "Shanghai", "new_text": "Suzhou"}],
    )
    assert replay == "replayed"
