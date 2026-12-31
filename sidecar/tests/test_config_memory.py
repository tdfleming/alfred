"""Tests for config loading and SQLite memory persistence."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alfred.brain.memory import ActionLogEntry, MemoryFact, MemoryStore
from alfred.config import Settings, load_settings


def test_load_settings_defaults_and_env_override(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALFRED_DATA_DIR", raising=False)
    monkeypatch.delenv("ALFRED_SPLASH_URL", raising=False)
    monkeypatch.delenv("ALFRED_MODEL", raising=False)

    settings = load_settings()
    assert isinstance(settings, Settings)
    assert settings.splash.base_url == "http://127.0.0.1:8001/v1"
    assert settings.splash.model == "Qwen4-35B-A3B"
    assert settings.effort_mode == "auto"
    assert "Alfred" in settings.persona
    assert settings.voice.wake_word == "alfred"
    assert "alfrad" in settings.voice.aliases
    assert settings.voice.followup_seconds == 8.0
    assert settings.voice.barge_in_min_speech_ms == 200
    assert settings.voice.stt_model == "mlx-community/whisper-large-v3-turbo"
    assert settings.voice.tts_voice == "bm_george"
    assert settings.voice.tts_fallback_voice == "Daniel"
    assert settings.safety.confirm_timeout_seconds == 60
    assert "~/.ssh/*" in settings.safety.denied_path_patterns
    assert len(settings.safety.blocked_shell_patterns) > 0

    custom_dir = tmp_path / "custom-alfred"
    monkeypatch.setenv("ALFRED_DATA_DIR", str(custom_dir))
    monkeypatch.setenv("ALFRED_SPLASH_URL", "http://127.0.0.1:9009/v1")
    monkeypatch.setenv("ALFRED_MODEL", "Qwen-Test")

    overridden = load_settings()
    assert overridden.splash.base_url == "http://127.0.0.1:9009/v1"
    assert overridden.splash.model == "Qwen-Test"
    assert overridden.db_path == custom_dir.resolve() / "alfred.db"
    assert overridden.actions_log_path == custom_dir.resolve() / "actions.log"
    assert overridden.notes_dir == custom_dir.resolve() / "notes"


def test_memory_store_persists_facts_sessions_and_actions(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "alfred.db"
    store = MemoryStore(db_path)

    with sqlite3.connect(db_path) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(journal_mode).lower() == "wal"

    fact = store.add_memory("User prefers uv and pnpm.")
    assert isinstance(fact, MemoryFact)
    assert fact.content == "User prefers uv and pnpm."
    assert fact.created_at

    session_id = store.create_session(title="Morning briefing")
    store.append_message(session_id, "user", "What is on my schedule?")
    store.append_message(session_id, "assistant", "You have a design review at 10am.")

    logged = store.record_action(
        ActionLogEntry(
            id=None,
            timestamp="2026-12-30T18:00:00Z",
            tool_name="set_volume",
            safety_tier="safe",
            decision="auto_allowed",
            status="ok",
            duration_ms=42,
            args_redacted={"level": 50},
            summary="Set system volume to 50%",
        )
    )
    assert logged.id is not None

    reopened = MemoryStore(db_path)
    memories = reopened.list_memories()
    assert len(memories) == 1
    assert memories[0].id == fact.id
    assert memories[0].content == "User prefers uv and pnpm."

    messages = reopened.get_messages(session_id)
    assert [(m["role"], m["content"]) for m in messages] == [
        ("user", "What is on my schedule?"),
        ("assistant", "You have a design review at 10am."),
    ]

    actions = reopened.list_actions()
    assert len(actions) == 1
    assert actions[0].tool_name == "set_volume"
    assert actions[0].safety_tier == "safe"
    assert actions[0].decision == "auto_allowed"
    assert actions[0].status == "ok"
    assert actions[0].duration_ms == 42
    assert actions[0].args_redacted == {"level": 50}
    assert actions[0].summary == "Set system volume to 50%"

    assert reopened.delete_memory(fact.id) is True
    assert reopened.delete_memory(fact.id) is False
    assert reopened.list_memories() == []
