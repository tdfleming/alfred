"""Tests for SQLite kv_state/coding_jobs, RexClient/RexToolProvider, and CodingJobManager."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import time
from pathlib import Path

import pytest

from alfred.brain.agent import Agent
from alfred.brain.memory import MemoryStore
from alfred.config import Settings
from alfred.tools.coding import (
    CodingJobManager,
    CodingToolProvider,
    build_cli_command,
    parse_cli_json_output,
    resolve_project_path,
)
from alfred.tools.registry import ToolRegistry
from alfred.tools.rex import (
    DEFAULT_REX_HELPER_PATH,
    RexClient,
    RexError,
    RexToolProvider,
    build_tool_env,
    resolve_rex_binary,
)
from alfred.tools.safety import AuditLogger, ConfirmationManager, SafetyGuard


def _make_executable(path: Path, script: str) -> Path:
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_settings(tmp_path: Path, **coding_overrides: object) -> Settings:
    data_dir = tmp_path / "data"
    projects_root = tmp_path / "Projects"
    projects_root.mkdir(parents=True, exist_ok=True)
    coding = {
        "projects_root": str(projects_root),
        "default_agent": "agy",
        "inline_wait_seconds": 2.0,
        "job_timeout_seconds": 30.0,
        **coding_overrides,
    }
    return Settings(data_dir=str(data_dir), coding=coding)  # type: ignore[arg-type]


def test_memory_kv_state_and_coding_jobs_crud(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "alfred.db")

    assert store.get_kv("active_project") is None
    store.set_kv("active_project", "/tmp/demo")
    assert store.get_kv("active_project") == "/tmp/demo"
    store.set_kv("active_project", None)
    assert store.get_kv("active_project") is None

    job1 = store.create_coding_job(
        agent="agy",
        mode="plan",
        project_path=str(tmp_path),
        prompt="Explain auth flow",
        status="running",
    )
    job2 = store.create_coding_job(
        agent="claude",
        mode="edit",
        project_path=str(tmp_path),
        prompt="Fix bug",
        status="completed",
    )

    fetched = store.get_coding_job(job1.id)
    assert fetched is not None
    assert fetched.status == "running"

    updated = store.update_coding_job(
        job1.id,
        status="completed",
        output="All good",
        cli_session_id="sess-123",
        exit_code=0,
    )
    assert updated is not None
    assert updated.cli_session_id == "sess-123"
    assert updated.output == "All good"

    # Re-create an orphaned running job to test startup cleanup
    orphan = store.create_coding_job(
        agent="agy",
        mode="edit",
        project_path=str(tmp_path),
        prompt="Interrupted",
        status="running",
    )
    assert store.mark_orphaned_coding_jobs_failed() == 1
    orphan_after = store.get_coding_job(orphan.id)
    assert orphan_after is not None
    assert orphan_after.status == "failed"
    assert "restarted" in orphan_after.error.lower()

    listed = store.list_coding_jobs(limit=10)
    assert {j.id for j in listed} == {job1.id, job2.id, orphan.id}


def test_agent_system_prompt_includes_active_project(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = MemoryStore(settings.db_path)
    agent = Agent(client=None, memory=store, settings=settings)  # type: ignore[arg-type]

    assert "Active coding project:" not in agent.build_system_prompt()
    store.set_kv("active_project", "/Users/tony/Projects/Alfred")
    prompt = agent.build_system_prompt()
    assert "Active coding project: /Users/tony/Projects/Alfred" in prompt


def test_build_tool_env_prepends_rex_dir(tmp_path: Path) -> None:
    rex_bin = str(DEFAULT_REX_HELPER_PATH)
    env = build_tool_env(rex_bin)
    parts = env["PATH"].split(os.pathsep)
    assert parts[0] == str(DEFAULT_REX_HELPER_PATH.parent)
    assert str(Path("~/.local/bin").expanduser()) in parts[:3]
    assert "/opt/homebrew/bin" in parts[:3]


def test_resolve_rex_binary_configured_and_missing(tmp_path: Path) -> None:
    fake = _make_executable(tmp_path / "rex", "#!/bin/sh\necho ok\n")
    assert resolve_rex_binary(str(fake)) == str(fake)
    assert resolve_rex_binary(str(tmp_path / "does-not-exist")) is None


def test_parse_cli_json_output_variants() -> None:
    ans, sid = parse_cli_json_output(
        json.dumps({"result": "Fixed it", "session_id": "abc-123"})
    )
    assert ans == "Fixed it"
    assert sid == "abc-123"

    ndjson = "\n".join(
        [
            json.dumps({"type": "init", "conversation_id": "conv-9"}),
            json.dumps({"type": "result", "response": "Done planning."}),
        ]
    )
    ans2, sid2 = parse_cli_json_output(ndjson)
    assert ans2 == "Done planning."
    assert sid2 == "conv-9"

    ans3, sid3 = parse_cli_json_output("plain text response")
    assert ans3 == "plain text response"
    assert sid3 is None


def test_build_cli_command_flags() -> None:
    agy_plan = build_cli_command(
        "agy", "/bin/agy", "inspect repo", mode="plan", resume_session_id="c1"
    )
    assert agy_plan == [
        "/bin/agy",
        "--output-format",
        "json",
        "--mode",
        "plan",
        "--sandbox",
        "--resume",
        "c1",
        "--print",
        "inspect repo",
    ]
    claude_edit = build_cli_command(
        "claude", "/bin/claude", "fix tests", mode="edit", resume_session_id="s1"
    )
    assert claude_edit == [
        "/bin/claude",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "acceptEdits",
        "--resume",
        "s1",
        "-p",
        "fix tests",
    ]
    # Only the saved test command may run, and a prompt is never read as an option.
    argv = build_cli_command("claude", "c", "--help me", mode="edit", test_command="pnpm test")
    assert argv[-4:] == ["--allowedTools", "Bash(pnpm test)", "-p", " --help me"]
    assert "--allowedTools" not in build_cli_command("claude", "c", "x", mode="plan", test_command="t")
    assert "--allowedTools" not in build_cli_command("claude", "c", "x", mode="edit", test_command="a (b)")
    assert build_cli_command("agy", "a", "x", mode="edit") == ["a", "acp"]


@pytest.mark.asyncio
async def test_rex_client_and_tools_with_fake_cli(tmp_path: Path) -> None:
    log_file = tmp_path / "rex_calls.jsonl"
    fake_rex = _make_executable(
        tmp_path / "rex",
        f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
with open({str(log_file)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps(args) + "\\n")

if args[:2] == ["ls", "--json"]:
    print(json.dumps({{"sessions": [{{"session_id": "session:1", "label": "demo"}}]}}))
elif args[:2] == ["session", "inspect"]:
    print(json.dumps({{
        "session_id": args[2],
        "active_window_id": "win:1",
        "windows": [{{"window_id": "win:1", "label": "Main", "focused_block_id": "block:1"}}]
    }}))
elif args[0] == "capture":
    print("line1\\nAPI_KEY=sk-proj-1234567890abcdefghijklmnop\\nline3")
elif args[0] in ("new", "window", "split"):
    print(json.dumps({{
        "session_id": "session:2",
        "window_id": "win:2",
        "block_ids": ["block:2"]
    }}))
elif args[:2] == ["do", "session.select"]:
    print("ok")
elif args[0] in ("send", "send-key"):
    print("ok")
else:
    sys.stderr.write("unexpected: " + repr(args))
    sys.exit(1)
""",
    )
    settings = _make_settings(tmp_path, rex_binary=str(fake_rex))
    guard = SafetyGuard(settings)
    client = RexClient(settings, guard)
    memory = MemoryStore(settings.db_path)
    audit = AuditLogger(settings.actions_log_path, memory, guard)
    confirm_mgr = ConfirmationManager(timeout_seconds=5.0)
    registry = ToolRegistry(guard, confirm_mgr, audit)
    registry.register_provider(RexToolProvider(client, guard))

    listed = json.loads(await registry.execute("rex_list_sessions", {}))
    assert listed["sessions"][0]["session_id"] == "session:1"
    assert listed["sessions"][0]["windows"][0]["focused_block_id"] == "block:1"

    captured = json.loads(
        await registry.execute("rex_capture_pane", {"block_id": "block:1", "tail_lines": 5})
    )
    assert "sk-proj-" not in captured["output"]
    assert "[REDACTED]" in captured["output"]

    # Running a command needs approval, and the prompt must show the command.
    asked: list[str] = []

    def _answer(approved: bool):
        def _on_request(req) -> None:
            asked.append(req.summary)
            confirm_mgr.resolve(req.request_id, approved, "test")

        return _on_request

    confirm_mgr.on_request = _answer(False)
    for command in (["python3", "-c", "print(1)"], "python3 -c 'print(1)'"):
        refused = json.loads(await registry.execute("rex_open_tab", {"command": command}))
        assert refused["status"] == "denied"
        assert "python3 -c 'print(1)'" in asked[-1]
    assert memory.list_actions(limit=1)[0].safety_tier == "confirm"

    # Opening a plain tab does not prompt.
    asked.clear()
    plain = json.loads(await registry.execute("rex_open_tab", {"cwd": str(tmp_path)}))
    assert plain["session_id"] == "session:2"
    assert asked == []

    confirm_mgr.on_request = _answer(True)
    opened = json.loads(
        await registry.execute(
            "rex_open_tab", {"cwd": str(tmp_path), "label": "Work", "command": ["echo", "hi"]}
        )
    )
    assert opened["session_id"] == "session:2"
    assert opened["block_id"] == "block:2"
    assert opened["focused_app"] is True

    blocked = json.loads(
        await registry.execute(
            "rex_send_input", {"block_id": "block:1", "text": "sudo rm -rf /tmp/x"}
        )
    )
    assert blocked["status"] == "blocked"

    # Non-blocked rex_send_input requires confirmation; resolve False to confirm gating.
    confirm_mgr.on_request = lambda req: confirm_mgr.resolve(req.request_id, False, "test")
    denied = json.loads(
        await registry.execute(
            "rex_send_input", {"block_id": "block:1", "text": "ls", "key": "enter"}
        )
    )
    assert denied["status"] == "denied"

    confirm_mgr.on_request = lambda req: confirm_mgr.resolve(req.request_id, True, "test")
    sent = json.loads(
        await registry.execute(
            "rex_send_input", {"block_id": "block:1", "text": "ls", "key": "enter"}
        )
    )
    assert sent["ok"] is True


@pytest.mark.asyncio
async def test_coding_dispatcher_inline_background_cancel_and_rex_handoff(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "Projects" / "DemoApp"
    proj.mkdir(parents=True)
    record_file = tmp_path / "agent_invocations.jsonl"
    rex_log = tmp_path / "rex_handoff.jsonl"

    fake_rex = _make_executable(
        tmp_path / "rex_dir" / "rex"
        if (tmp_path / "rex_dir").mkdir(exist_ok=True) or True
        else tmp_path / "rex",
        f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
with open({str(rex_log)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps(args) + "\\n")
if args[0] in ("new", "window", "split"):
    print(json.dumps({{"session_id": "session:99", "window_id": "win:99", "block_ids": ["block:99"]}}))
else:
    print("ok")
""",
    )

    fake_agent = _make_executable(
        tmp_path / "fake_claude",
        f"""#!/usr/bin/env python3
import json, os, sys, time
args = sys.argv[1:]
with open({str(record_file)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"args": args, "path": os.environ.get("PATH", ""), "cwd": os.getcwd()}}) + "\\n")
joined = " ".join(args)
if "SLOW_TASK" in joined:
    time.sleep(10)
print(json.dumps({{"result": "Answer with secret hbk_secret1234567890abcd", "session_id": "cli-sess-42"}}))
""",
    )

    settings = _make_settings(
        tmp_path,
        default_agent="claude",
        claude_binary=str(fake_agent),
        agy_binary=str(fake_agent),
        rex_binary=str(fake_rex),
        inline_wait_seconds=0.3,
        job_timeout_seconds=15.0,
    )
    guard = SafetyGuard(settings)
    memory = MemoryStore(settings.db_path)
    rex_client = RexClient(settings, guard)
    events: list[tuple[str, bool]] = []

    async def _on_update(job, announce: bool) -> None:
        events.append((job.status, announce))

    mgr = CodingJobManager(settings, memory, guard, rex_client, on_job_updated=_on_update)
    await mgr.start()

    # Short name case-insensitive resolution
    resolved, err = resolve_project_path(
        "demoapp", settings=settings, memory=memory, safety_guard=guard
    )
    assert err == ""
    assert resolved == str(proj.resolve())

    audit = AuditLogger(settings.actions_log_path, memory, guard)
    confirm_mgr = ConfirmationManager(timeout_seconds=5.0)
    confirm_mgr.on_request = lambda req: confirm_mgr.resolve(req.request_id, True, "test")
    registry = ToolRegistry(guard, confirm_mgr, audit)
    registry.register_provider(CodingToolProvider(settings, memory, guard, mgr))

    set_res = json.loads(await registry.execute("set_active_project", {"project": "demoapp"}))
    assert set_res["active_project"] == str(proj.resolve())

    for name in ("active", "Active Project", "current", "."):
        assert resolve_project_path(
            name, settings=settings, memory=memory, safety_guard=guard
        ) == (str(proj.resolve()), "")

    # Leaving the project out must not quietly use the active one.
    for name in ("ask_coding_agent", "run_coding_task"):
        refused = json.loads(await registry.execute(name, {"prompt": "Explain layout"}))
        assert refused["status"] == "invalid_arguments" and "project" in refused["error"]
        # The approval card names the folder that will really be used.
        describe = registry.tools[name].summary_builder
        assert describe is not None
        assert describe({"project": "DEMOAPP"}).endswith(f" in {proj.resolve()}")
    assert not record_file.exists()

    # Fast inline plan query (also checks secret redaction and PATH injection)
    ask_res = json.loads(
        await registry.execute(
            "ask_coding_agent", {"prompt": "Explain layout", "project": "demoapp"}
        )
    )
    assert ask_res["status"] == "completed"
    assert ask_res["backgrounded"] is False
    assert ask_res["cli_session_id"] == "cli-sess-42"
    assert "hbk_secret" not in ask_res["output"]
    assert "[REDACTED]" in ask_res["output"]

    invocations = [
        json.loads(line) for line in record_file.read_text(encoding="utf-8").splitlines()
    ]
    assert invocations[0]["path"].startswith(str(fake_rex.parent))
    assert "--permission-mode" in invocations[0]["args"]
    assert "plan" in invocations[0]["args"]

    # Slow edit job goes background immediately and can be cancelled
    run_res = json.loads(
        await registry.execute("run_coding_task", {"prompt": "SLOW_TASK refactor", "project": str(proj)})
    )
    assert run_res["status"] == "running"
    assert run_res["backgrounded"] is True

    cancelled = json.loads(
        await registry.execute("cancel_coding_job", {"job_id": run_res["id"]})
    )
    assert cancelled["status"] == "cancelled"

    # Rex handoff with --resume from completed job
    handoff = json.loads(
        await registry.execute("open_coding_session", {"job_id": ask_res["id"]})
    )
    assert handoff["session_id"] == "session:99"
    assert handoff["block_id"] == "block:99"
    rex_calls = [json.loads(line) for line in rex_log.read_text(encoding="utf-8").splitlines()]
    assert any("--resume" in call and "cli-sess-42" in call for call in rex_calls)

    updated_job = memory.get_coding_job(ask_res["id"])
    assert updated_job is not None
    assert updated_job.rex_session_id == "session:99"
    assert updated_job.rex_block_id == "block:99"

    await mgr.aclose()


@pytest.mark.asyncio
async def test_rex_client_handles_missing_binary(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, rex_binary=str(tmp_path / "missing_rex"))
    guard = SafetyGuard(settings)
    client = RexClient(settings, guard)
    with pytest.raises(RexError, match="not found"):
        await client.list_sessions()


def _process_running(pid: int) -> bool:
    """Return True if pid exists and is not a zombie awaiting reaping."""
    out = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout.strip()
    return bool(out) and not out.startswith("Z")


async def test_cancel_all_kills_stubborn_job_tree_within_stop_timeout(tmp_path: Path) -> None:
    pid_file = tmp_path / "pids"
    # The leader exits on SIGTERM; its child ignores SIGTERM and holds the pipes open.
    agent = _make_executable(
        tmp_path / "claude",
        f"""#!/bin/sh
(trap '' TERM; while :; do sleep 0.2; done) &
echo "$$ $!" > {pid_file}.tmp && mv {pid_file}.tmp {pid_file}
wait
""",
    )
    settings = _make_settings(tmp_path, default_agent="claude", claude_binary=str(agent))
    guard = SafetyGuard(settings)
    memory = MemoryStore(settings.db_path)
    events: list[tuple[str, bool]] = []
    mgr = CodingJobManager(
        settings,
        memory,
        guard,
        RexClient(settings, guard),
        on_job_updated=lambda job, announce: events.append((job.status, announce)),
    )
    assert await mgr.cancel_all() == 0

    job, _ = await mgr.start_job(
        agent=None, mode="edit", project_path=str(tmp_path), prompt="go"
    )
    for _ in range(100):
        if pid_file.exists():
            break
        await asyncio.sleep(0.05)
    pids = [int(p) for p in pid_file.read_text().split()]
    assert all(_process_running(p) for p in pids)

    started = time.monotonic()
    assert await mgr.cancel_all() == 1
    assert time.monotonic() - started < 2.0  # desktop shell's /api/stop timeout

    stopped = memory.get_coding_job(job.id)
    assert stopped is not None and stopped.status == "cancelled"
    assert events[-1] == ("cancelled", False)  # no spoken announcement after a stop
    assert not any(_process_running(p) for p in pids)
    await mgr.aclose()
