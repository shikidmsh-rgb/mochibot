import pytest

from mochi import db
from mochi.admin import admin_crypto
from mochi.skills.base import SkillContext
from mochi.skills.skill_management.handler import SkillManagementSkill
from mochi.tool_execution import model_result_for, serialized_arguments


@pytest.mark.asyncio
async def test_secret_settings_require_authority_and_never_fall_back_to_plaintext(monkeypatch):
    secret = "isolated-test-secret"
    args = {"action": "set", "id": "skills.web_search.config.BAIDU_API_KEY", "value": secret}
    context = SkillContext(
        trigger="tool_call", actor="main", user_id=1, source="chat",
        owner_authorized=False, tool_name="manage_settings", args=args,
    )
    skill = SkillManagementSkill()
    assert not (await skill.execute(context)).success
    assert db.get_skill_config("web_search") == {}
    context.owner_authorized = True
    saved = await skill.execute(context)
    assert saved.success and saved.state_changed
    ciphertext = db.get_skill_config("web_search")["BAIDU_API_KEY"]
    assert ciphertext != secret and admin_crypto.decrypt_api_key(ciphertext) == secret
    with pytest.raises(admin_crypto.CryptoError):
        admin_crypto.decrypt_api_key(ciphertext[:-1])
    assert secret not in model_result_for(saved)
    assert secret not in serialized_arguments("manage_settings", args)
    monkeypatch.setattr(admin_crypto, "encrypt_api_key", lambda value: value)
    context.args = {**args, "value": "replacement-secret"}
    rejected = await skill.execute(context)
    assert not rejected.success and rejected.error_code == "secret_encryption_failed"
    assert db.get_skill_config("web_search")["BAIDU_API_KEY"] == ciphertext

    def _fail_encrypt(_value):
        raise admin_crypto.CryptoError("simulated encryption failure")

    monkeypatch.setattr(admin_crypto, "encrypt_api_key", _fail_encrypt)
    rejected_err = await skill.execute(context)
    assert not rejected_err.success and rejected_err.error_code == "secret_encryption_failed"
    assert db.get_skill_config("web_search")["BAIDU_API_KEY"] == ciphertext


def test_sleep_schedule_settings_and_admin_preferences(monkeypatch):
    from fastapi.testclient import TestClient

    from mochi import config
    from mochi.admin.admin_db import get_system_config
    from mochi.admin.admin_server import app
    from mochi.settings import SettingsError, normalize_runtime_values

    # Cross-midnight window (01:00-08:00 rest) and midnight (0/24) are valid.
    assert normalize_runtime_values({
        "sleep_after_hour": "1",
        "wake_earliest_hour": "8",
        "fallback_wake_hour": "10",
    }) == {"sleep_after_hour": 1, "wake_earliest_hour": 8, "fallback_wake_hour": 10}
    assert normalize_runtime_values({
        "sleep_after_hour": "0",
        "wake_earliest_hour": "7",
        "fallback_wake_hour": "9",
    })["sleep_after_hour"] == 0
    assert normalize_runtime_values({
        "sleep_after_hour": "24",
        "wake_earliest_hour": "6",
        "fallback_wake_hour": "10",
    })["sleep_after_hour"] == 24

    # Equal start/end or fallback inside rest window must be rejected.
    with pytest.raises(SettingsError):
        normalize_runtime_values({"sleep_after_hour": "8", "wake_earliest_hour": "8"})
    with pytest.raises(SettingsError):
        normalize_runtime_values({
            "sleep_after_hour": "1",
            "wake_earliest_hour": "8",
            "fallback_wake_hour": "4",
        })

    # Admin preferences exposes sleep schedule and aligns fallback_wake_hour when needed.
    monkeypatch.setattr(config, "ADMIN_TOKEN", "pref-test-token")
    client = TestClient(app)
    headers = {"Authorization": "Bearer pref-test-token"}
    initial = client.get("/api/preferences", headers=headers)
    assert initial.status_code == 200
    body = initial.json()
    assert "SLEEP_AFTER_HOUR" in body and "WAKE_EARLIEST_HOUR" in body

    saved = client.put(
        "/api/preferences",
        headers=headers,
        json={"SLEEP_AFTER_HOUR": 1, "WAKE_EARLIEST_HOUR": 8},
    )
    assert saved.status_code == 200
    assert get_system_config("SLEEP_AFTER_HOUR") == 1
    assert get_system_config("WAKE_EARLIEST_HOUR") == 8
    assert get_system_config("FALLBACK_WAKE_HOUR") == 10

    # Shifting wake past default fallback (10) auto-aligns fallback to new wake hour (11).
    shifted = client.put(
        "/api/preferences",
        headers=headers,
        json={"SLEEP_AFTER_HOUR": 2, "WAKE_EARLIEST_HOUR": 11},
    )
    assert shifted.status_code == 200
    assert get_system_config("FALLBACK_WAKE_HOUR") == 11

    invalid = client.put(
        "/api/preferences",
        headers=headers,
        json={"SLEEP_AFTER_HOUR": 8, "WAKE_EARLIEST_HOUR": 8},
    )
    assert invalid.status_code == 400
