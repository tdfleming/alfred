"""Tests for saved user settings, the settings API, and applying changes live."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from alfred.brain.client import LLMClient
from alfred.config import Settings, load_settings
from alfred.server import create_app
from alfred.server.settings_routes import check_model_server
from alfred.tools.safety import SafetyGuard
from alfred.user_settings import SETTING_SPECS, SettingsError, SettingsStore, get_value
from alfred.voice.wake import WakeWordMatcher

_HEADERS = {"Authorization": "Bearer test-token"}


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    monkeypatch.setenv("ALFRED_DATA_DIR", str(path))
    monkeypatch.delenv("ALFRED_LLM_URL", raising=False)
    monkeypatch.delenv("ALFRED_SPLASH_URL", raising=False)
    monkeypatch.delenv("ALFRED_MODEL", raising=False)
    return path


def _saved(data_dir: Path) -> dict[str, Any]:
    return json.loads((data_dir / "settings.json").read_text())


def test_every_setting_exists_and_its_default_is_valid(data_dir: Path) -> None:
    settings = load_settings()
    for key, spec in SETTING_SPECS.items():
        spec.validate(get_value(settings, key))


def test_changes_persist_and_only_differences_are_saved(data_dir: Path) -> None:
    store = SettingsStore(load_settings())
    changed = store.update(
        {"effort_mode": "high", "voice.tts_speed": 1, "coding.default_agent": "claude"}
    )
    assert changed == {"effort_mode", "coding.default_agent"}
    assert _saved(data_dir) == {"effort_mode": "high", "coding.default_agent": "claude"}
    assert stat.S_IMODE((data_dir / "settings.json").stat().st_mode) == 0o600

    reloaded = SettingsStore(load_settings())
    assert reloaded.settings.effort_mode == "high"
    entry = reloaded.describe()["settings"]["effort_mode"]
    assert (entry["value"], entry["default"], entry["source"]) == ("high", "auto", "user")

    reloaded.update({"effort_mode": None})
    assert reloaded.settings.effort_mode == "auto"
    assert "effort_mode" not in _saved(data_dir)


def test_one_invalid_change_rejects_the_whole_update(data_dir: Path) -> None:
    store = SettingsStore(load_settings())
    with pytest.raises(SettingsError) as caught:
        store.update({"effort_mode": "high", "voice.tts_speed": 9, "data_dir": "/tmp"})
    assert set(caught.value.errors) == {"voice.tts_speed", "data_dir"}
    assert store.settings.effort_mode == "auto"
    assert not (data_dir / "settings.json").exists()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("llm.base_url", "https://api.example.com/v1"),
        ("llm.base_url", "http://127.0.0.1.example.com/v1"),
        ("llm.base_url", "http://127.0.0.1@example.com/v1"),
        ("llm.base_url", "http://user:pw@localhost:8001/v1"),
        ("llm.base_url", "file:///etc/passwd"),
        ("llm.base_url", "http://localhost:99999/v1"),
        ("persona", "   "),
        ("voice.tts_speed", True),
        ("voice.tts_speed", float("nan")),
        ("voice.wake_word", "!!"),
        ("voice.aliases", "alfie"),
        ("safety.confirm_timeout_seconds", 0),
        ("coding.default_agent", "other"),
    ],
)
def test_unsafe_or_malformed_values_are_rejected(data_dir: Path, key: str, value: Any) -> None:
    with pytest.raises(SettingsError):
        SettingsStore(load_settings()).update({key: value})


def test_environment_variables_win_and_cannot_be_changed(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (data_dir / "settings.json").write_text(json.dumps({"llm.model": "Saved"}))
    monkeypatch.setenv("ALFRED_MODEL", "FromEnv")
    store = SettingsStore(load_settings())
    entry = store.describe()["settings"]["llm.model"]
    assert (entry["value"], entry["source"]) == ("FromEnv", "environment")
    assert entry["default"] == "Qwen4-35B-A3B"
    with pytest.raises(SettingsError):
        store.update({"llm.model": "Other"})


def test_invalid_and_unknown_entries_are_reported_and_kept(data_dir: Path) -> None:
    original = {"voice.tts_speed": 50, "future.setting": 1, "effort_mode": "low"}
    (data_dir / "settings.json").write_text(json.dumps(original))
    store = SettingsStore(load_settings())
    assert store.settings.effort_mode == "low"
    assert store.settings.voice.tts_speed == 1.0
    assert set(store.describe()["problems"]) == {"voice.tts_speed", "future.setting"}

    store.update({"voice.tts_speed": 1.2})
    assert _saved(data_dir) == {**original, "voice.tts_speed": 1.2}
    assert set(store.describe()["problems"]) == {"future.setting"}


@pytest.mark.parametrize("content", ["{not json", "[]", "\xff"])
def test_corrupt_file_is_set_aside(data_dir: Path, content: str) -> None:
    (data_dir / "settings.json").write_bytes(content.encode("latin-1"))
    store = SettingsStore(load_settings())
    assert store.settings.effort_mode == "auto"
    assert (data_dir / "settings.json.invalid").read_bytes() == content.encode("latin-1")
    assert "settings.json" in store.describe()["problems"]


def test_unreadable_file_is_never_overwritten(data_dir: Path) -> None:
    path = data_dir / "settings.json"
    path.write_text(json.dumps({"effort_mode": "low"}))
    path.chmod(0o000)
    try:
        store = SettingsStore(load_settings())
        with pytest.raises(OSError):
            store.update({"effort_mode": "high"})
        assert store.settings.effort_mode == "auto"
    finally:
        path.chmod(0o600)
    assert _saved(data_dir) == {"effort_mode": "low"}


def test_voice_json_is_read_then_migrated_once(data_dir: Path) -> None:
    legacy = data_dir / "voice.json"
    legacy.write_text(json.dumps({"tts_voice": "bm_daniel", "tts_speed": 1.1}))

    # Loading alone, as the CLI and tests do, must not move the user's files.
    settings = load_settings()
    assert settings.voice.tts_voice == "bm_daniel"
    assert legacy.exists() and not (data_dir / "settings.json").exists()

    store = SettingsStore(settings)
    assert store.describe()["settings"]["voice.tts_voice"]["default"] == "bm_george"
    assert _saved(data_dir) == {"voice.tts_voice": "bm_daniel", "voice.tts_speed": 1.1}
    assert not legacy.exists() and (data_dir / "voice.json.migrated").exists()

    store.update({"voice.tts_voice": None})
    assert load_settings().voice.tts_voice == "bm_george"


def test_safety_lists_can_grow_but_not_shrink(data_dir: Path) -> None:
    store = SettingsStore(load_settings())
    key = "safety.blocked_shell_patterns"
    built_in = list(store.settings.safety.blocked_shell_patterns)
    with pytest.raises(SettingsError):
        store.update({key: ["only-mine"]})
    with pytest.raises(SettingsError):
        store.update({key: [*built_in, "("]})

    store.update({key: [*built_in, r"\bshutdown\b"]})
    assert _saved(data_dir) == {key: [r"\bshutdown\b"]}
    assert load_settings().safety.blocked_shell_patterns == [*built_in, r"\bshutdown\b"]


def test_file_tools_cannot_reach_settings_or_database(data_dir: Path) -> None:
    guard = SafetyGuard(load_settings())
    for name in ("settings.json", "alfred.db", "alfred.db-wal"):
        assert guard.check_path_access(data_dir / name)[0] is False
    assert guard.check_path_access(data_dir / "notes" / "todo.md")[0] is True


class _FakeTTS:
    engine = "kokoro"
    voice = "bm_george"
    speed = 1.0

    def set_voice(self, voice: str, speed: float | None = None) -> None:
        self.voice, self.speed = voice, speed or self.speed


class _FakePipeline:
    enabled = False

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.tts = _FakeTTS()
        self.wake_matcher = WakeWordMatcher()

    def reload_wake_words(self) -> None:
        self.wake_matcher = WakeWordMatcher(
            self.settings.voice.wake_word, self.settings.voice.aliases
        )


def test_settings_api_requires_auth_and_applies_changes_live(data_dir: Path) -> None:
    settings = load_settings()
    client = LLMClient(settings)
    pipeline = _FakePipeline(settings)
    app = create_app(
        settings, "test-token", start_voice=False, client=client, voice_pipeline=pipeline
    )
    # Not entered as a context manager: the fake pipeline has no lifecycle to start or stop.
    http = TestClient(app)
    assert http.get("/api/settings").status_code == 401
    assert http.patch("/api/settings", json={"settings": {}}).status_code == 401

    blocked = [*settings.safety.blocked_shell_patterns, r"\bshutdown\b"]
    response = http.patch(
        "/api/settings",
        headers=_HEADERS,
        json={
            "settings": {
                "effort_mode": "low",
                "safety.confirm_timeout_seconds": 90,
                "safety.blocked_shell_patterns": blocked,
                "voice.tts_voice": "bm_daniel",
                "voice.wake_word": "jeeves",
                "voice.stt_model": "other/model",
                "llm.base_url": "http://localhost:9001/v1",
                "llm.model": "New",
            }
        },
    )
    assert response.status_code == 200
    assert response.json()["restart_required"] == ["voice.stt_model"]
    assert app.state.agent.effort_mode == "low"
    assert app.state.confirm_mgr.timeout_seconds == 90.0
    assert app.state.agent.registry.safety_guard.check_shell_command("shutdown -h now")[0] is False
    assert pipeline.tts.voice == "bm_daniel"
    assert pipeline.wake_matcher.match("jeeves what time is it").matched
    assert (client.base_url, client.model) == ("http://localhost:9001/v1", "New")
    assert str(client._client.base_url).startswith("http://localhost:9001/v1")

    bad = http.patch(
        "/api/settings", headers=_HEADERS, json={"settings": {"voice.tts_speed": 9}}
    )
    assert bad.status_code == 422
    assert "voice.tts_speed" in bad.json()["detail"]


def test_model_change_waits_for_the_active_turn(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = load_settings()
    client = LLMClient(settings)
    app = create_app(settings, "test-token", start_voice=False, client=client)
    http = TestClient(app)
    active = object()
    app.state.runtime.register_chat_task(active)
    http.patch("/api/settings", headers=_HEADERS, json={"settings": {"llm.model": "New"}})
    assert client.model == "Qwen4-35B-A3B"

    app.state.runtime.unregister_chat_task(active)

    async def _stream(*_args: Any, **_kwargs: Any) -> Any:
        from alfred.brain.client import ChatChunk

        assert client.model == "New"
        yield ChatChunk(delta_text="Done.", finish_reason="stop")

    monkeypatch.setattr(client, "stream_chat", _stream)
    reply = http.post("/api/chat", headers=_HEADERS, json={"message": "hi"}).json()["reply"]
    assert reply == "Done."


def test_effort_endpoint_survives_restart_and_notifies_windows(data_dir: Path) -> None:
    app = create_app(load_settings(), "test-token", start_voice=False)
    with TestClient(app) as http, http.websocket_connect("/ws?token=test-token") as ws:
        http.post("/api/config/effort", headers=_HEADERS, json={"mode": "xhigh"})
        while (event := ws.receive_json())["type"] != "settings_updated":
            pass
        assert event["payload"] == {"changed": ["effort_mode"]}
        preflight = http.options(
            "/api/settings",
            headers={"Origin": "tauri://localhost", "Access-Control-Request-Method": "PATCH"},
        )
        assert preflight.status_code == 200
    assert load_settings().effort_mode == "xhigh"


@pytest.mark.parametrize(
    ("response", "ok", "message"),
    [
        (httpx.Response(200, json={"data": [{"id": "Qwen"}]}), True, "available"),
        (httpx.Response(200, json={"data": [{"id": "Other"}]}), False, "Available: Other"),
        (httpx.Response(200, text="<html>"), False, "not a compatible"),
        (httpx.Response(200, json=[]), False, "not a compatible"),
        (httpx.Response(500), False, "500"),
        (httpx.ConnectError("refused"), False, "No model server"),
    ],
)
async def test_model_check_explains_the_result(response: Any, ok: bool, message: str) -> None:
    def _handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://127.0.0.1:8001/v1/models"
        if isinstance(response, Exception):
            raise response
        return response

    result = await check_model_server(
        "http://127.0.0.1:8001/v1/", "Qwen", transport=httpx.MockTransport(_handle)
    )
    assert result["ok"] is ok
    assert message in result["message"]


def test_model_check_only_contacts_this_mac(data_dir: Path) -> None:
    http = TestClient(create_app(load_settings(), "test-token", start_voice=False))
    body = {"base_url": "https://example.com/v1", "model": "x"}
    assert http.post("/api/settings/test-model", json=body).status_code == 401
    response = http.post("/api/settings/test-model", headers=_HEADERS, json=body)
    assert response.status_code == 422
    assert "llm.base_url" in response.json()["detail"]


def test_settings_saved_under_the_old_name_still_apply(data_dir: Path) -> None:
    path = data_dir / "settings.json"
    path.write_text(json.dumps({"splash.model": "Mine", "splash.base_url": "http://localhost:1/v1"}))
    store = SettingsStore(load_settings())
    assert (store.settings.llm.model, store.describe()["problems"]) == ("Mine", {})
    store.update({"llm.model": "Newer"})
    assert _saved(data_dir) == {"llm.model": "Newer", "llm.base_url": "http://localhost:1/v1"}

    path.write_text(json.dumps({"llm.model": "New", "splash.model": "Old"}))
    assert load_settings().llm.model == "New"


def test_old_config_section_and_variable_still_work(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = data_dir / "config.yaml"
    config.write_text("splash: {model: Mine, timeout_seconds: 5}\nllm: {timeout_seconds: 9}")
    settings = load_settings(config)
    assert (settings.llm.model, settings.llm.timeout_seconds) == ("Mine", 9)

    monkeypatch.setenv("ALFRED_SPLASH_URL", "http://localhost:1/v1")
    settings = load_settings(config)
    assert settings.llm.base_url == "http://localhost:1/v1"
    assert "llm.base_url" in settings.environment_keys
    monkeypatch.setenv("ALFRED_LLM_URL", "http://localhost:2/v1")
    assert load_settings(config).llm.base_url == "http://localhost:2/v1"
