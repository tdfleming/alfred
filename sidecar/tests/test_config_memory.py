"""Tests for config loading and SQLite memory persistence."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alfred.brain.memory import ActionLogEntry, MemoryFact, MemoryStore, SessionSummary
from alfred.config import Settings, load_settings


def test_load_settings_defaults_and_env_override(tmp_path: Path, monkeypatch) -> None:
    # Keep the developer's own ~/.alfred settings from overriding the defaults.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ALFRED_DATA_DIR", raising=False)
    monkeypatch.delenv("ALFRED_LLM_URL", raising=False)
    monkeypatch.delenv("ALFRED_SPLASH_URL", raising=False)
    monkeypatch.delenv("ALFRED_MODEL", raising=False)

    settings = load_settings()
    assert isinstance(settings, Settings)
    assert settings.llm.base_url == "http://127.0.0.1:8001/v1"
    assert settings.llm.model == "Qwen4-35B-A3B"
    assert settings.effort_mode == "auto"
    assert "Alfred" in settings.persona
    assert settings.voice.wake_word == "alfred"
    assert "alfrad" in settings.voice.aliases
    assert settings.voice.followup_seconds == 5.0
    assert settings.voice.barge_in_min_speech_ms == 200
    assert settings.voice.stt_model == "mlx-community/whisper-large-v3-turbo"
    assert settings.voice.tts_voice == "bm_george"
    assert settings.voice.tts_fallback_voice == "Daniel"
    assert settings.safety.confirm_timeout_seconds == 60
    assert "~/.ssh/*" in settings.safety.denied_path_patterns
    assert len(settings.safety.blocked_shell_patterns) > 0

    custom_dir = tmp_path / "custom-alfred"
    monkeypatch.setenv("ALFRED_DATA_DIR", str(custom_dir))
    monkeypatch.setenv("ALFRED_LLM_URL", "http://127.0.0.1:9009/v1")
    monkeypatch.setenv("ALFRED_MODEL", "Qwen-Test")

    overridden = load_settings()
    assert overridden.llm.base_url == "http://127.0.0.1:9009/v1"
    assert overridden.llm.model == "Qwen-Test"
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


def test_memory_store_session_titles_ordering_and_delete(tmp_path: Path) -> None:
    db_path = tmp_path / "sessions.db"
    store = MemoryStore(db_path)

    assert store.get_latest_session_id() is None
    assert store.list_sessions() == []
    assert store.get_session("missing") is None
    assert store.delete_session("missing") is False

    # Explicit title is preserved even after user messages are appended.
    explicit_id = store.create_session(title="Explicit title")
    store.append_message(explicit_id, "user", "This should not overwrite the title.")
    explicit = store.get_session(explicit_id)
    assert isinstance(explicit, SessionSummary)
    assert explicit.title == "Explicit title"
    assert explicit.message_count == 1

    # Untitled session auto-titles from its first user message (whitespace collapsed + truncated).
    auto_id = store.create_session()
    long_prompt = "   Refactor   the   session   switching   logic   so   that   it   truncates   cleanly   past sixty characters   "
    store.append_message(auto_id, "user", long_prompt)
    store.append_message(auto_id, "assistant", "Sure, let's look at memory.py.")
    store.append_message(auto_id, "user", "Second user message should not change title.")
    auto_session = store.get_session(auto_id)
    assert auto_session is not None
    assert auto_session.title is not None
    assert auto_session.title.endswith("…")
    assert len(auto_session.title) <= 60
    assert "  " not in auto_session.title
    assert auto_session.message_count == 3

    # Messages include stringified id alongside role, content, created_at.
    msgs = store.get_messages(auto_id)
    assert len(msgs) == 3
    for msg in msgs:
        assert set(msg.keys()) == {"id", "role", "content", "created_at"}
        assert msg["id"].isdigit()

    # Legacy untitled session inserted directly with title = NULL derives title from first user message.
    with sqlite3.connect(db_path) as conn, conn:
        conn.execute(
            "INSERT INTO sessions (id, title, created_at) VALUES (?, NULL, ?)",
            ("legacy-1", "2026-01-01T00:00:00Z"),
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            ("legacy-1", "user", "Legacy\n  prompt   here", "2026-01-01T00:00:01Z"),
        )
    legacy = store.get_session("legacy-1")
    assert legacy is not None
    assert legacy.title == "Legacy prompt here"
    assert legacy.message_count == 1

    # Ordering reflects most recent activity (appending to explicit_id bumps it to the top).
    store.append_message(explicit_id, "assistant", "Latest reply.")
    ordered = store.list_sessions()
    assert [s.id for s in ordered] == [explicit_id, auto_id, "legacy-1"]
    assert store.get_latest_session_id() == explicit_id

    # Delete cascades to messages and returns False when repeated.
    assert store.delete_session(auto_id) is True
    assert store.delete_session(auto_id) is False
    assert store.get_session(auto_id) is None
    assert store.get_messages(auto_id) == []
    with sqlite3.connect(db_path) as conn:
        remaining = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = ?", (auto_id,)
        ).fetchone()[0]
    assert remaining == 0
