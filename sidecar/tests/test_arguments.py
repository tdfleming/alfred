"""Tests for checking tool arguments written by the model."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from alfred.brain.memory import MemoryStore
from alfred.cli import build_tool_registry
from alfred.config import Settings
from alfred.tools import ConfirmationManager
from alfred.tools.arguments import check_arguments

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "count": {"type": "integer"},
        "ratio": {"type": "number"},
        "force": {"type": "boolean"},
        "mode": {"type": "string", "enum": ["Fast", "slow"]},
        "tags": {"type": "array", "items": {"type": "string"}},
        "where": {
            "type": "object",
            "properties": {"x": {"type": "integer"}},
            "required": ["x"],
        },
        "either": {"type": ["string", "null"]},
        "anything": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
    },
    "required": ["path"],
}


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ({"count": "5"}, {"count": 5}),
        ({"count": 5.0}, {"count": 5}),
        ({"count": "5.0"}, {"count": 5}),
        ({"ratio": 2}, {"ratio": 2}),
        ({"ratio": "0.5"}, {"ratio": 0.5}),
        ({"force": "True"}, {"force": True}),
        ({"mode": "fast"}, {"mode": "Fast"}),
        ({"tags": '["a", "b"]'}, {"tags": ["a", "b"]}),
        ({"tags": ["a", 1]}, {"tags": ["a", "1"]}),
        ({"where": '{"x": "3"}'}, {"where": {"x": 3}}),
        ({"where": {"x": 1, "extra": 2}}, {"where": {"x": 1, "extra": 2}}),
        ({"count": None}, {}),
        ({"either": None}, {"either": None}),
        ({"anything": [1]}, {"anything": [1]}),
        # Text that looks like another type stays text.
        ({"path": "123"}, {"path": "123"}),
        ({"path": "true"}, {"path": "true"}),
    ],
)
def test_harmless_mistakes_are_corrected(given: dict[str, Any], expected: dict[str, Any]) -> None:
    assert check_arguments(_SCHEMA, {"path": "a", **given}) == ({"path": "a", **expected}, [])


@pytest.mark.parametrize(
    ("given", "problem"),
    [
        ({}, "'path' is required"),
        ({"path": None}, "'path' must be string"),
        ({"path": "a", "count": "many"}, "'count' must be integer"),
        ({"path": "a", "count": 1.5}, "'count' must be integer"),
        ({"path": "a", "count": True}, "'count' must be integer"),
        ({"path": "a", "force": 1}, "'force' must be boolean"),
        ({"path": "a", "mode": "medium"}, "'mode' must be one of: Fast, slow"),
        ({"path": "a", "where": {}}, "'where.x' is required"),
        ({"path": "a", "tags": [{}]}, "'tags[0]' must be string"),
        ({"path": "a", "file": "b"}, "'file' is not an argument"),
    ],
)
def test_unclear_mistakes_are_reported(given: dict[str, Any], problem: str) -> None:
    _args, problems = check_arguments(_SCHEMA, given)
    assert len(problems) == 1
    assert problems[0].startswith(problem)


def test_unknown_arguments_follow_the_schema_for_outside_tools() -> None:
    assert check_arguments({"properties": {}}, {"a": 1}, allow_unknown=True) == ({"a": 1}, [])
    closed = {"properties": {}, "additionalProperties": False}
    assert check_arguments(closed, {"a": 1}, allow_unknown=True)[1]


async def test_a_call_that_cannot_work_never_asks_for_approval(tmp_path: Path) -> None:
    settings = Settings(data_dir=str(tmp_path / "data"))
    asked: list[dict[str, Any]] = []
    mgr = ConfirmationManager(timeout_seconds=5.0)

    def _deny(req: Any) -> None:
        asked.append(req.args_redacted)
        mgr.resolve(req.request_id, False, "test")

    mgr.on_request = _deny
    registry, _ = build_tool_registry(settings, MemoryStore(settings.db_path), confirm_mgr=mgr)

    async def run(name: str, args: dict[str, Any]) -> dict[str, Any]:
        return json.loads(await registry.execute(name, args))

    # Ignoring the misnamed folder would have run this in the wrong place.
    result = await run("run_shell", {"command": "ls", "working_dir": "/tmp"})
    assert result["status"] == "invalid_arguments"
    assert "cwd" in result["error"]
    assert (await run("write_file", {"path": "/tmp/x"}))["status"] == "invalid_arguments"
    assert asked == []
    assert "invalid_arguments" in settings.actions_log_path.read_text(encoding="utf-8")

    # Corrected values are what the user is asked to approve.
    await run("run_shell", {"command": "ls", "timeout": "5"})
    assert asked == [{"command": "ls", "timeout": 5}]
    assert "write_file" in (await run("write_files", {}))["error"]
