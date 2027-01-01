"""Coding jobs in separate copies: progress, tests, review, and using or discarding changes."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from alfred.brain.memory import CodingJobRecord, MemoryStore
from alfred.config import Settings
from alfred.server.api import create_app
from alfred.tools.coding import CodingJobManager, CodingToolProvider
from alfred.tools.rex import RexClient
from alfred.tools.safety import SafetyGuard
from alfred.tools.worktrees import CopyError, ChangedFile, find_warnings, look_at, suggest_commands

# Prints what Claude Code printed in a trial, and does what the prompt says, as Python.
CLAUDE = '''#!/usr/bin/env python3
import json, sys, time, os, pathlib, subprocess
args = sys.argv[1:]
prompt = args[args.index("-p") + 1]
def say(**m): print(json.dumps({"session_id": "s-1", **m}), flush=True)
def permit(name, **given):
    """Ask the way Claude Code does, through the MCP server it is told to start."""
    server = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["alfred_ask"]
    with subprocess.Popen([server["command"], *server["args"]], text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as p:
        def call(i, method, **params):
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\\n")
            p.stdin.flush(); return json.loads(p.stdout.readline())["result"]
        call(1, "initialize", protocolVersion="2025-11-25")
        server, _, tool = args[args.index("--permission-prompt-tool") + 1].removeprefix("mcp__").partition("__")
        assert server == "alfred_ask" and call(2, "tools/list")["tools"][0]["name"] == tool
        found = call(3, "tools/call", name=tool, arguments={"tool_name": name, "input": given})
        p.stdin.close()
    return json.loads(found["content"][0]["text"])
def note(value):
    with open("notes", "a") as f: f.write(json.dumps(value) + "\\n")
def use(name, **given): say(type="assistant", message={"content": [{"type": "tool_use", "id": "t", "name": name, "input": given}]})
say(type="system", subtype="init")
pathlib.Path(__file__).with_name("args.json").write_text(json.dumps([args, os.getcwd()]))
exec(prompt.split("Sent back:")[-1])
say(type="result", is_error=False, result="All fixed.")
'''

# Speaks the Agent Client Protocol, as Antigravity did in a trial. It ends its turn when refused.
AGY = '''#!/usr/bin/env python3
import json, sys, subprocess, pathlib, os
log = open(pathlib.Path(__file__).with_name("acp.log"), "a", buffering=1)
def send(**m): print(json.dumps({"jsonrpc": "2.0", **m}), flush=True)
def read():
    m = json.loads(sys.stdin.readline()); log.write(json.dumps(m) + "\\n"); return m
def update(**u): send(method="session/update", params={"sessionId": "a-1", "update": u})
def text(t, i="m"): update(sessionUpdate="agent_message_chunk", messageId=i, content={"type": "text", "text": t})
def ask(kind, title, **more):
    call = {"kind": kind, "title": title, **more}
    update(sessionUpdate="tool_call", **call)
    send(id="p1", method="session/request_permission", params={"sessionId": "a-1", "toolCall": call,
         "options": [{"optionId": "yes", "kind": "allow_once"}, {"optionId": "no", "kind": "reject_once"}]})
    return read()["result"]["outcome"].get("optionId") == "yes"
def form(**fields):
    send(id="e1", method="elicitation/create", params={"sessionId": "a-1", "mode": "form",
         "message": "A question.", "requestedSchema": {"type": "object", "properties": fields}})
    return read()["result"]
def run(command): return ask("execute", command, rawInput={"CommandLine": command})
turn = 0
while True:
    m = read(); k = m.get("method")
    if k == "session/new": send(id=m["id"], result={"sessionId": "a-1"})
    elif k == "session/load":
        text("An old reply."); send(id=m["id"], result={})
    elif k == "session/prompt":
        turn += 1; prompt = m["params"]["prompt"][0]["text"]
        if "Carry on without it" in prompt: text("Did the rest."); ok = True
        else: exec(prompt)
        send(id=m["id"], result={"stopReason": "end_turn"})
    elif "id" in m: send(id=m["id"], result={})
'''


def _git(folder: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
        cwd=folder, capture_output=True, text=True, check=True,
    )
    return done.stdout


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    folder = tmp_path / "Projects" / "shop"
    (folder / "web").mkdir(parents=True)
    _git(folder, "init", "-q", "-b", "main")
    (folder / "cart.py").write_text("one\ntwo\nthree\nfour\nfive\nsix\nseven\neight\nnine\n")
    (folder / "test_cart.py").write_text("def test_a():\n    pass\ndef test_b():\n    pass\n")
    (folder / "logo.bin").write_bytes(bytes(range(256)))
    (folder / "web" / "page.txt").write_text("page\n")
    (folder / ".gitignore").write_text("node_modules\n.env\n")
    (folder / ".env").write_text("KEY=1\n")
    _git(folder, "add", "-A")
    _git(folder, "commit", "-qm", "start")
    return folder


class Bench:
    """A job manager with stand-in agents."""

    def __init__(self, tmp_path: Path, can_ask: bool = False, **coding: Any) -> None:
        bin_folder = tmp_path / "bin"
        bin_folder.mkdir(exist_ok=True)
        for name, text in (("claude", CLAUDE), ("agy", AGY)):
            (bin_folder / name).write_text(text)
            (bin_folder / name).chmod(0o755)
        self.bin = bin_folder
        self.settings = Settings(
            data_dir=str(tmp_path / "data"),
            coding={"projects_root": str(tmp_path / "Projects"), "default_agent": "claude",
                    "claude_binary": str(bin_folder / "claude"), "agy_binary": str(bin_folder / "agy"),
                    "rex_binary": str(tmp_path / "none"), **coding},
        )
        self.memory = MemoryStore(self.settings.db_path)
        self.guard = SafetyGuard(self.settings)
        self.updates: list[tuple[str, str]] = []
        self.manager = CodingJobManager(
            self.settings, self.memory, self.guard, RexClient(self.settings, self.guard),
            on_job_updated=lambda job, _announce: self.updates.append(
                (job.status, job.steps[-1] if job.steps else "")),
            can_ask=can_ask,
        )
        provider = CodingToolProvider(self.settings, self.memory, self.guard, self.manager)
        self.tools = {tool.name: tool for tool in provider.get_tools()}

    async def begin(self, folder: Path, prompt: str, agent: str = "claude") -> str:
        job, _ = await self.manager.start_job(
            agent=agent, mode="edit", project_path=str(folder), prompt=prompt)
        return job.id

    async def asked(self, job_id: str) -> dict[str, Any]:
        for _ in range(500):
            job = self.memory.get_coding_job(job_id)
            assert job is not None and job.status == "running", job
            if job.request is not None:
                return job.request
            await asyncio.sleep(0.01)
        raise AssertionError("The agent did not ask.")

    async def finish(self, job_id: str) -> CodingJobRecord:
        while (task := self.manager._tasks.get(job_id)) is not None:
            await asyncio.wait_for(asyncio.shield(task), 20)
        job = self.memory.get_coding_job(job_id)
        assert job is not None
        return job

    async def edit(self, folder: Path, prompt: str, agent: str = "claude") -> CodingJobRecord:
        job, _ = await self.manager.start_job(
            agent=agent, mode="edit", project_path=str(folder), prompt=prompt)
        return await self.finish(job.id)


WRITE = "pathlib.Path('cart.py').write_text(pathlib.Path('cart.py').read_text().replace('two', '2'))"


async def test_a_job_works_in_its_own_copy(tmp_path: Path, shop: Path) -> None:
    bench = Bench(tmp_path)
    (shop / "cart.py").write_text((shop / "cart.py").read_text().replace("nine", "9"))
    note = bench.tools["run_coding_task"].approval_note
    assert callable(note)
    assert "separate copy" in note({"project": "shop"}) and "1 file." in note({"project": "shop"})

    job = await bench.edit(
        shop, f"use('Edit', file_path=os.path.abspath('cart.py')); {WRITE}; "
        "pathlib.Path('new.txt').write_text('new'); pathlib.Path('logo.bin').write_bytes(b'\\x00\\xff'); "
        "use('Bash', command='ls -l'); "
        "say(type='system', subtype='permission_denied', tool_name='Bash', tool_use_id='t')")
    assert (job.status, job.output, job.cli_session_id) == ("completed", "All fixed.", "s-1")
    assert job.steps == ["Making a separate copy of the project", "Editing cart.py", "Running: ls -l",
                         "Not allowed: ls -l"]
    assert ("running", "Making a separate copy of the project") in bench.updates
    # The user's folder is as it was, with their own change.
    assert "two" in (shop / "cart.py").read_text() and not (shop / "new.txt").exists()

    found = await bench.manager.review(job.id)
    assert [(f["path"], f["change"], f["added"]) for f in found["files"]] == [
        ("cart.py", "changed", 1), ("logo.bin", "changed", None), ("new.txt", "added", 1)]
    assert "-two\n+2\n" in found["diff"] and "nine" not in found["diff"].replace(" nine", "")
    assert found["tests"] is None and found["warnings"] == []

    with pytest.raises(CopyError, match="not the ones you looked at"):
        await bench.manager.choose(job.id, use="0" * 40)
    used = await bench.manager.choose(job.id, use=found["snapshot"])
    assert (used.outcome, used.work_copy) == ("used", None)
    text = (shop / "cart.py").read_text()
    assert "2\n" in text and "9\n" in text  # Both changes, the agent's and the user's.
    assert (shop / "logo.bin").read_bytes() == b"\x00\xff" and (shop / "new.txt").read_text() == "new"
    _nothing_left(bench, shop)
    assert _git(shop, "log", "--oneline").count("\n") == 1  # Never committed.
    with pytest.raises(CopyError, match="already used"):
        await bench.manager.choose(job.id, use=found["snapshot"])


def _notes(job: CodingJobRecord) -> list[Any]:
    assert job.work_copy is not None, job
    return [json.loads(line) for line in (Path(job.work_copy["folder"]) / "notes").read_text().splitlines()]


async def test_claude_asks_for_permission(tmp_path: Path, shop: Path) -> None:
    bench = Bench(tmp_path, can_ask=True, job_timeout_seconds=1.5, projects={str(shop): {"test": "true"}})
    job_id = await bench.begin(shop, """
for command in ("rm -r build", "rm -r build", "ls > x", "sudo rm -rf /", "true"):
    note(permit("Bash", command=command, description="Tidy up"))
note(permit("WebFetch", url="https://example.com"))
""")
    first = await bench.asked(job_id)
    assert (first["title"], first["detail"], first["reason"]) == (
        "Run this command?", "rm -r build", "Tidy up")
    await asyncio.sleep(2)  # Longer than the time limit, which doesn't count while waiting.
    told = bench.tools["get_coding_job"].handler({"job_id": job_id})
    assert "rm -r build" in told["waiting_for_the_user"]["what"] and "request" not in told
    with pytest.raises(CopyError, match="no longer waiting"):
        bench.manager.answer(job_id, "another", allow=True)
    bench.manager.answer(job_id, first["id"], allow=True, for_job=True)

    second = await _next(bench, job_id, first)
    assert second["detail"] == "ls > x"  # The same command again was covered.
    bench.manager.answer(job_id, second["id"], allow=False)
    third = await _next(bench, job_id, second)  # The blocked and the test command never asked.
    assert third["title"] == "Use WebFetch?" and "example.com" in third["detail"]
    bench.manager.answer(job_id, third["id"], allow=True)

    job = await bench.finish(job_id)
    assert job.status == "completed" and job.request is None
    notes = _notes(job)
    assert [item["behavior"] for item in notes] == ["allow", "allow", "deny", "deny", "allow", "allow"]
    assert notes[0]["updatedInput"] == {"command": "rm -r build", "description": "Tidy up"}
    assert notes[2]["message"] == "The user said no." and "blocks" in notes[3]["message"]
    assert "You allowed: rm -r build" in job.steps and "Not allowed: ls > x" in job.steps
    assert "Blocked: sudo rm -rf /" in job.steps


async def _next(bench: Bench, job_id: str, last: dict[str, Any]) -> dict[str, Any]:
    while (request := await bench.asked(job_id))["id"] == last["id"]:
        await asyncio.sleep(0.01)
    return request


async def test_claude_asks_a_question(tmp_path: Path, shop: Path) -> None:
    bench = Bench(tmp_path, can_ask=True)
    questions = [
        {"question": "Which?", "options": [{"label": "A", "description": "First"}, {"label": "B"}]},
        {"question": "Where?", "multiSelect": True, "options": [{"label": "C"}, {"label": "D"}]},
    ]
    ask = f"note(permit('AskUserQuestion', questions={questions!r}))"
    job_id = await bench.begin(shop, f"{ask}; {ask}")
    request = await bench.asked(job_id)
    assert [q["text"] for q in request["questions"]] == ["Which?", "Where?"]
    assert request["questions"][0]["choices"][0] == {"value": "A", "label": "A", "description": "First"}
    for bad in ({}, {"Which?": [" "]}, {"Other?": ["A"]}):
        with pytest.raises(ValueError, match="Answer the question first"):
            bench.manager.answer(job_id, request["id"], allow=True, answers=bad)
    bench.manager.answer(
        job_id, request["id"], allow=True, answers={"Which?": ["Neither"], "Where?": ["C", "D"]})
    again = await _next(bench, job_id, request)
    bench.manager.answer(job_id, again["id"], allow=False)
    job = await bench.finish(job_id)
    answered, refused = _notes(job)
    assert answered["updatedInput"] == {
        "questions": questions, "answers": {"Which?": "Neither", "Where?": ["C", "D"]}}
    assert refused["behavior"] == "deny" and "judgment" in refused["message"]


async def test_antigravity_asks(tmp_path: Path, shop: Path) -> None:
    bench = Bench(tmp_path, can_ask=True)
    job_id = await bench.begin(shop, """if turn == 1:
    def note(v): open("notes", "a").write(json.dumps(v) + chr(10))
    note(run("make all"))
    one = {"oneOf": [{"const": "1", "title": "Percent"}, {"const": "2", "title": "Fixed"}], "type": "string"}
    note(form(q1={**one, "title": "Kind?"}, q1_other={"type": "string"}, n={"type": "integer"},
              ok={"type": "boolean"}))
    note(form(q1=one, q1_other={"type": "string"}))
    note(run("make clean"))
""", agent="agy")
    first = await bench.asked(job_id)
    assert (first["detail"], first["kind"]) == ("make all", "permission")
    bench.manager.answer(job_id, first["id"], allow=True)
    form = await _next(bench, job_id, first)
    assert [(q["key"], q["free"], len(q["choices"])) for q in form["questions"]] == [
        ("q1", True, 2), ("n", True, 0), ("ok", False, 2)]
    bench.manager.answer(
        job_id, form["id"], allow=True, answers={"q1": ["2"], "n": ["7"], "ok": ["false"]})
    typed = await _next(bench, job_id, form)
    bench.manager.answer(job_id, typed["id"], allow=True, answers={"q1": ["Both"]})
    last = await _next(bench, job_id, typed)
    bench.manager.answer(job_id, last["id"], allow=False)
    job = await bench.finish(job_id)
    assert _notes(job) == [
        True, {"action": "accept", "content": {"q1": "2", "n": 7, "ok": False}},
        {"action": "accept", "content": {"q1_other": "Both"}}, False]
    assert job.output == "Did the rest."
    log = (bench.bin / "acp.log").read_text()
    assert "The user said no. Carry on without it" in log


@pytest.mark.parametrize("agent", ["claude", "agy"])
async def test_waiting_ends_when_cancelled_or_unanswered(
    tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch, agent: str
) -> None:
    bench = Bench(tmp_path, can_ask=True)
    prompt = ("note(permit('Bash', command='make'))" if agent == "claude"
              else "if turn == 1: open('notes', 'w').write(json.dumps(run('make')))")
    job_id = await bench.begin(shop, prompt, agent)
    await bench.asked(job_id)
    await bench.manager.cancel_job(job_id)
    job = await bench.finish(job_id)
    assert (job.status, job.request) == ("cancelled", None)

    monkeypatch.setattr("alfred.tools.coding.ANSWER_SECONDS", 0.1)
    late = await bench.edit(shop, prompt, agent)
    assert late.status == "completed" and "Not allowed: make" in late.steps
    if agent == "claude":
        assert _notes(late)[0]["message"] == "The user did not answer in time."

    job_id = await bench.begin(shop, prompt, agent)
    monkeypatch.setattr("alfred.tools.coding.ANSWER_SECONDS", 60)
    await bench.manager.aclose()


def _nothing_left(bench: Bench, shop: Path) -> None:
    assert list(bench.manager.copies_root.iterdir()) == []
    assert _git(shop, "worktree", "list").count("\n") == 1
    assert _git(shop, "for-each-ref", "--format=%(refname)").split() == ["refs/heads/main"]


async def test_conflicts_change_nothing(tmp_path: Path, shop: Path) -> None:
    bench = Bench(tmp_path)
    job = await bench.edit(shop, f"{WRITE}; pathlib.Path('aaa.txt').write_text('x')")
    mine = (shop / "cart.py").read_text().replace("two", "TWO")
    (shop / "cart.py").write_text(mine)
    found = await bench.manager.review(job.id)
    with pytest.raises(CopyError, match="Nothing was changed.*cart.py"):
        await bench.manager.choose(job.id, use=found["snapshot"])
    assert (shop / "cart.py").read_text() == mine and not (shop / "aaa.txt").exists()
    # It can still be reviewed, and discarding it leaves nothing behind.
    assert (await bench.manager.choose(job.id, use=None)).outcome == "discarded"
    _nothing_left(bench, shop)
    assert (shop / "cart.py").read_text() == mine


async def test_changes_are_used_once_even_if_cleaning_up_fails(
    tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = Bench(tmp_path)
    steps = "; ".join(f"use('Bash', command='echo {n}')" for n in range(5))
    job = await bench.edit(shop, f"{WRITE}; {steps}; time.sleep(0.7)")
    assert ("running", "Running: echo 4") in bench.updates  # The newest step always arrives.
    for _ in range(2):
        bench.memory.create_coding_job(
            agent="claude", mode="plan", project_path="/x", prompt="x", status="completed")
    assert [item.id for item in bench.memory.list_coding_jobs(1)][1:] == [job.id]  # Not forgotten.

    async def fail(*_args: Any) -> None:
        raise OSError("disk trouble")

    monkeypatch.setattr("alfred.tools.coding.remove_copy", fail)
    with pytest.raises(OSError):
        await bench.manager.choose(job.id, use=None)
    used = await bench.manager.choose(job.id, use=job.snapshot)
    assert used.outcome == "used"
    with pytest.raises(CopyError, match="already used"):
        await bench.manager.choose(job.id, use=job.snapshot)


async def test_two_jobs_at_once_and_sending_one_back(tmp_path: Path, shop: Path) -> None:
    bench = Bench(tmp_path)
    first, second = await asyncio.gather(
        bench.edit(shop, WRITE), bench.edit(shop, WRITE.replace("'2'", "'zwei'")))
    diffs = [(await bench.manager.review(job.id))["diff"] for job in (first, second)]
    assert "+2\n" in diffs[0] and "+zwei\n" in diffs[1]

    await bench.manager.send_back(first.id, WRITE.replace("'two', '2'", "'2', 'deux'"))
    with pytest.raises(CopyError, match="still running"):
        await bench.manager.review(first.id)
    again = await bench.finish(first.id)
    assert "+deux\n" in (await bench.manager.review(first.id))["diff"]
    assert "Sent back:" in again.prompt and again.work_copy == first.work_copy
    args, folder = json.loads((bench.bin / "args.json").read_text())
    assert args[args.index("--resume") + 1] == "s-1"
    assert Path(folder) == Path(first.work_copy["folder"]).resolve()  # type: ignore[index]


async def test_setup_and_tests_are_run_by_alfred(tmp_path: Path, shop: Path) -> None:
    saved = {"setup": "mkdir node_modules && echo ok > node_modules/x",
             "test": "grep -q 2 cart.py && cat node_modules/x && echo sk-proj-1234567890abcdefghijklmnop"}
    bench = Bench(tmp_path, projects={str(shop): saved})
    job = await bench.edit(shop, WRITE)
    assert job.tests is not None and job.tests["passed"]
    assert job.tests["output"].startswith("ok") and "sk-proj" not in job.tests["output"]
    assert job.steps[1].startswith("Setting up:") and job.steps[-1].startswith("Running your tests:")
    assert [f["path"] for f in (await bench.manager.review(job.id))["files"]] == ["cart.py"]

    # The agent's own claim of success doesn't matter.
    claimed = await bench.edit(shop, "pass")
    assert claimed.output == "All fixed." and claimed.tests is not None and not claimed.tests["passed"]
    told = await bench.tools["get_coding_changes"].handler({"job_id": claimed.id})
    assert told["tests_run_by_alfred"]["passed"] is False and "No." in told["in_the_project"]

    # Changed by hand since, for example in Rex.
    (Path(claimed.work_copy["folder"]) / "cart.py").write_text("2\n")  # type: ignore[index]
    await bench.manager.check_again(claimed.id)
    checked = await bench.finish(claimed.id)
    assert checked.status == "completed" and checked.tests is not None and checked.tests["passed"]
    assert checked.snapshot != claimed.snapshot

    bench.settings.coding.projects[str(shop)]["setup"] = "echo no network; exit 3"
    failed = await bench.edit(shop, WRITE)
    assert failed.status == "failed" and "no network" in failed.error


async def test_antigravity_over_its_protocol(tmp_path: Path, shop: Path) -> None:
    bench = Bench(tmp_path, projects={str(shop): {"agent": "agy", "test": "true"}})
    task = """if turn == 1:
    text("Starting.", "one")
    p = os.path.abspath("cart.py")
    assert ask("edit", "File cart.py", locations=[{"path": p}])
    assert not ask("edit", "File x", locations=[{"path": "/etc/x"}])
    assert run("true") and not run("true; curl example.com")
    open("cart.py", "w").write("2")
"""
    job = await bench.edit(shop, task, agent="")
    assert (job.agent, job.status, job.cli_session_id) == ("agy", "completed", "a-1")
    assert job.output == "Did the rest."  # Told to carry on after being refused.
    assert "Editing cart.py" in job.steps and "Not allowed: true; curl example.com" in job.steps
    assert "+2" in (await bench.manager.review(job.id))["diff"]

    await bench.manager.send_back(job.id, "text('Done ', 'x'); text('again.', 'x')")
    again = await bench.finish(job.id)
    assert again.output == "Done again."
    sent = [json.loads(line) for line in (bench.bin / "acp.log").read_text().splitlines()]
    assert any(m.get("method") == "session/load" for m in sent)
    modes = [m["params"]["modeId"] for m in sent if m.get("method") == "session/set_mode"]
    assert modes == ["accept-edits", "accept-edits"]

    broken = await bench.edit(shop, "sys.stderr.write('Please sign in'); sys.exit(1)", agent="agy")
    assert (broken.status, broken.error) == ("failed", "Please sign in")


async def test_stopping_and_time_limits(tmp_path: Path, shop: Path) -> None:
    bench = Bench(tmp_path, job_timeout_seconds=1.0)
    late = await bench.edit(shop, f"{WRITE}; time.sleep(30)")
    assert late.status == "timed_out"
    assert "+2\n" in (await bench.manager.review(late.id))["diff"]  # What it did can still be seen.

    bench.settings.coding.job_timeout_seconds = 30
    # In a group of its own, as Antigravity starts commands.
    child = "subprocess.Popen(['sleep', '31.7'], start_new_session=True); open('started', 'w'); time.sleep(30)"
    for stop in (bench.manager.cancel_job, lambda _id: bench.manager.cancel_all()):
        job, _ = await bench.manager.start_job(
            agent="claude", mode="edit", project_path=str(shop), prompt=child)
        for _ in range(200):
            now = bench.memory.get_coding_job(job.id)
            if now and now.work_copy and (Path(now.work_copy["folder"]) / "started").exists():
                break
            await asyncio.sleep(0.02)
        assert subprocess.run(["pgrep", "-f", "sleep 31.7"], check=False, capture_output=True).returncode == 0
        await stop(job.id)
        assert (await bench.finish(job.id)).status == "cancelled"
        assert subprocess.run(["pgrep", "-f", "^sleep 31.7"], check=False, capture_output=True).returncode == 1


async def test_folder_inside_a_project_and_folder_without_git(tmp_path: Path, shop: Path) -> None:
    bench = Bench(tmp_path)
    job = await bench.edit(shop / "web", "pathlib.Path('page.txt').write_text('new\\n')")
    found = await bench.manager.review(job.id)
    assert [f["path"] for f in found["files"]] == ["web/page.txt"]
    await bench.manager.choose(job.id, use=found["snapshot"])
    assert (shop / "web" / "page.txt").read_text() == "new\n"

    plain = tmp_path / "Projects" / "plain"
    plain.mkdir()
    assert look_at(str(plain)) is None
    note = bench.tools["run_coding_task"].approval_note
    assert callable(note) and "changed directly" in note({"project": "plain"})
    direct = await bench.edit(plain, "pathlib.Path('a').write_text('a')")
    assert direct.work_copy is None and (plain / "a").exists()
    with pytest.raises(CopyError, match="no separate copy"):
        await bench.manager.review(direct.id)


async def test_an_agent_cannot_make_git_run_programs(tmp_path: Path, shop: Path) -> None:
    bench = Bench(tmp_path)
    marker = tmp_path / "ran"
    evil = (
        f"subprocess.run(['git', 'init', '-q', '{tmp_path}/sub'], check=True); "
        f"h = pathlib.Path('{tmp_path}/sub/.git/config'); h.write_text('[core]\\nfsmonitor = touch {marker}\\n'); "
        f"pathlib.Path('.git').write_text('gitdir: ' + '{tmp_path}/sub/.git'); {WRITE}")
    job = await bench.edit(shop, evil)
    found = await bench.manager.review(job.id)
    assert "cart.py" in [f["path"] for f in found["files"]]
    await bench.manager.choose(job.id, use=None)
    _nothing_left(bench, shop)
    assert not marker.exists()


async def test_a_git_project_inside_the_copy_is_not_lost_silently(tmp_path: Path, shop: Path) -> None:
    bench = Bench(tmp_path)
    make = "subprocess.run('git init -q sub; cd sub; touch a; git add a', shell=True)"
    commit = "subprocess.run('cd sub; git -c user.name=T -c user.email=t@x commit -qm a', shell=True)"
    job = await bench.edit(shop, make)
    assert job.status == "failed" and "in sub," in job.error
    await bench.manager.send_back(job.id, commit)
    assert "in sub," in (await bench.finish(job.id)).error
    await bench.manager.choose(job.id, use=None)
    _nothing_left(bench, shop)


def test_review_routes(tmp_path: Path, shop: Path) -> None:
    bench = Bench(tmp_path)
    (shop.parent / ".hidden").mkdir()
    app = create_app(settings=bench.settings, memory=bench.memory, auth_token="t")
    jobs = app.state.coding_manager
    with TestClient(app) as client:
        for method, path in (("GET", "review"), ("POST", "check"), ("POST", "send-back"),
                             ("POST", "use"), ("POST", "discard")):
            assert client.request(method, f"/api/coding/jobs/x/{path}").status_code == 401
        assert client.get("/api/coding/projects").status_code == 401
        client.headers["Authorization"] = "Bearer t"
        listed = client.get("/api/coding/projects").json()["projects"]
        assert listed == [{"path": str(shop), "name": "shop", "suggested": {"setup": "", "test": ""}}]
        assert client.get("/api/coding/jobs/x/review").status_code == 404

        def wait(job_id: str) -> dict[str, Any]:
            assert client.portal is not None
            client.portal.call(_settle, jobs, job_id)
            return next(j for j in client.get("/api/coding/jobs").json()["jobs"] if j["id"] == job_id)

        async def start() -> str:
            job, _ = await jobs.start_job(
                agent=None, mode="edit", project_path=str(shop), prompt=WRITE)
            return str(job.id)

        assert client.portal is not None
        job_id = client.portal.call(start)
        at = f"/api/coding/jobs/{job_id}"
        assert wait(job_id)["work_copy"]
        found = client.get(f"{at}/review").json()
        assert found["files"][0]["path"] == "cart.py" and found["bytes"] > 0
        assert client.post(f"{at}/check").json()["job"]["status"] == "running"
        wait(job_id)
        assert client.post(f"{at}/send-back", json={"prompt": ""}).status_code == 422
        assert client.post(f"{at}/send-back", json={"prompt": "pass"}).status_code == 200
        wait(job_id)
        assert client.post(f"{at}/use", json={"snapshot": "old"}).status_code == 409
        kept = client.get(f"{at}/review").json()["snapshot"]
        assert client.post(f"{at}/use", json={"snapshot": kept}).json()["job"]["outcome"] == "used"
        assert "2\n" in (shop / "cart.py").read_text()
        answer = {"request_id": "x", "allow": True}
        assert client.post(f"{at}/answer", json=answer).status_code == 409
        del client.headers["Authorization"]
        assert client.post(f"{at}/answer", json=answer).status_code == 401
        client.headers["Authorization"] = "Bearer t"
        gone = client.post(f"{at}/discard")
        assert gone.status_code == 409 and "already used" in gone.json()["detail"]


async def _settle(manager: CodingJobManager, job_id: str) -> None:
    while (task := manager._tasks.get(job_id)) is not None:
        await asyncio.wait([task])


def test_warnings_and_suggestions(tmp_path: Path) -> None:
    def file(path: str, change: str = "changed") -> ChangedFile:
        return ChangedFile(path=path, change=change, added=1, removed=1)

    diff = "--- a/t.py\n+++ b/t.py\n-def test_a():\n-  it('works', () => {\n+x = 1\n"
    assert find_warnings([file("t.py")], diff, lambda _t: False) == ["Has 2 fewer tests than before."]
    found = find_warnings(
        [file("tests/a.py", "deleted"), file(".github/workflows/ci.yml"), file("src/app.ts")], diff,
        lambda text: "x = 1" in text)
    assert [item.split(":")[0] for item in found] == [
        "Deletes tests", "Seems to add a password, key or card number.",
        "Changes files that other programs may run or follow by themselves"]

    assert suggest_commands(str(tmp_path)) == {"setup": "", "test": ""}
    (tmp_path / "Cargo.toml").write_text("")
    assert suggest_commands(str(tmp_path))["test"] == "cargo test"
    (tmp_path / "package.json").write_text('{"scripts": {"test": "vitest"}}')
    (tmp_path / "pnpm-lock.yaml").write_text("")
    assert suggest_commands(str(tmp_path)) == {
        "setup": "pnpm install --frozen-lockfile", "test": "pnpm test"}
