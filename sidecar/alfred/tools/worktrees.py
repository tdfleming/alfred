"""Separate copies of a git project, so that a coding agent never works in the user's own folder."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel

BRANCH_PREFIX = "alfred/"
MAX_DIFF_CHARS = 400_000
_GIT_SECONDS = 120.0
# An agent can change files in the repository, so git must not run programs that they name.
_SAFE = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false")
_TEST_FILE_RE = re.compile(r"(?:^|/)(?:tests?|__tests__|specs?)/|(?:^|/)test_[^/]*$|[._-](?:test|spec)\.[^/]*$")
_TEST_LINE_RE = re.compile(
    r"^\s*(?:(?:async\s+)?def\s+test_|(?:it|test|describe)(?:\.\w+)*\s*\(|#\[(?:\w+::)?test\]|func\s+Test|@Test\b)"
)
# Files that programs run by themselves, often without asking.
_RUNS_ITSELF_RE = re.compile(
    r"(?:^|/)(?:\.github/workflows/|\.gitlab-ci|\.circleci/|\.husky/|\.githooks/|\.pre-commit-config|"
    r"\.vscode/(?:tasks|settings)|\.envrc$|\.claude/|\.gemini/|\.mcp\.json$|\.gitattributes$|"
    r"package\.json$|conftest\.py$|setup\.py$|build\.rs$|Makefile$|Dockerfile$)"
)


class CopyError(Exception):
    """A copy can't be made or used, for a reason the user can act on."""


class WorkCopy(BaseModel):
    """A git worktree that one job works in."""

    repo: str
    folder: str
    # Kept from when the copy was made, because the agent could change the copy's own pointer.
    git_dir: str
    branch: str
    base: str
    # The project's place in the repository, if it isn't the top folder.
    inside: str = ""

    @property
    def work_folder(self) -> str:
        return str(Path(self.folder) / self.inside)


class Project(BaseModel):
    """What git says about a project folder."""

    repo: str
    base: str
    inside: str
    uncommitted: int


class ChangedFile(BaseModel):
    """One file a job changed. Line counts are None for a file that isn't text."""

    path: str
    change: str
    added: int | None
    removed: int | None


def _env(**extra: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return {**env, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", **extra}


async def _git(*args: str, cwd: str, data: bytes | None = None, **env: str) -> str:
    """Run git and return its output, or raise CopyError with what it said."""
    process = await asyncio.create_subprocess_exec(
        "git", *_SAFE, *args, cwd=cwd, env=_env(**env),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(_GIT_SECONDS):
            output, errors = await process.communicate(data)
    except TimeoutError as exc:
        raise CopyError("git took too long.") from exc
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode != 0:
        raise CopyError(errors.decode("utf-8", "replace").strip() or "git failed.")
    return output.decode("utf-8", "surrogateescape")


def look_at(folder: str) -> Project | None:
    """Return what git knows about a folder, or None if a copy of it can't be made."""

    def run(*args: str) -> str:
        done = subprocess.run(
            ["git", *_SAFE, *args], cwd=folder, env=_env(), capture_output=True, text=True,
            errors="replace", timeout=5, check=True,
        )
        return done.stdout

    try:
        top, inside = run("rev-parse", "--show-toplevel", "--show-prefix").split("\n")[:2]
        # Fails in a repository without commits, which has nothing to copy.
        base = run("rev-parse", "--verify", "HEAD^{commit}").strip()
        changed = run("status", "--porcelain", "-z").count("\0")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return Project(repo=top, base=base, inside=inside.rstrip("/"), uncommitted=changed)


async def make_copy(project: Project, job_id: str, root: Path) -> WorkCopy:
    """Check out the last commit in a new folder, on a new branch."""
    short = job_id.removeprefix("job_")
    folder = root / f"{Path(project.repo).name}-{short}"
    branch = f"{BRANCH_PREFIX}{short}"
    root.mkdir(parents=True, exist_ok=True)
    try:
        await _git("worktree", "add", "-q", "-b", branch, str(folder), project.base, cwd=project.repo)
        git_dir = (await _git("rev-parse", "--absolute-git-dir", cwd=str(folder))).strip()
    except CopyError as exc:
        raise CopyError(f"A separate copy could not be made: {exc}") from exc
    copy = WorkCopy(
        repo=project.repo, folder=str(folder), git_dir=git_dir, branch=branch, base=project.base,
        inside=project.inside,
    )
    Path(copy.work_folder).mkdir(parents=True, exist_ok=True)
    return copy


def _keep_ref(copy: WorkCopy) -> str:
    return f"refs/{BRANCH_PREFIX}{copy.branch.removeprefix(BRANCH_PREFIX)}"


def _nested(path: str) -> str:
    # Git would record only a pointer to it, so using the changes would lose its files.
    return (
        f"There is another git project inside the copy, in {path}, so the changes can't be read. "
        "Send the job back to have it removed."
    )


async def snapshot(copy: WorkCopy) -> str:
    """Record every file in the copy as it is now, and return the name of that record."""
    if not Path(copy.folder).is_dir():
        raise CopyError("The copy this job worked in is gone.")
    with tempfile.TemporaryDirectory(prefix="alfred-index-") as temporary:
        index = Path(temporary) / "index"
        where = ("--git-dir", copy.git_dir, "--work-tree", copy.folder)
        try:
            # It remembers which files are unchanged, so this is quick in a large project.
            shutil.copyfile(Path(copy.git_dir) / "index", index)
            await _git(*where, "add", "-A", cwd=copy.folder, GIT_INDEX_FILE=str(index))
        except (OSError, CopyError) as exc:
            if nested := re.search(r"'(.+?)/?' does not have a commit checked out", str(exc)):
                raise CopyError(_nested(nested[1])) from exc
            index.unlink(missing_ok=True)
            await _git(*where, "read-tree", copy.base, cwd=copy.folder, GIT_INDEX_FILE=str(index))
            await _git(*where, "add", "-A", cwd=copy.folder, GIT_INDEX_FILE=str(index))
        tree = (await _git(*where, "write-tree", cwd=copy.folder, GIT_INDEX_FILE=str(index))).strip()
    raw = await _git(*_compare(copy, tree, "--raw", "-z"), cwd=copy.repo)
    if nested := re.search(r":\d+ 160000 \S+ \S+ \w+\0([^\0]+)", raw):
        raise CopyError(_nested(nested[1]))
    # Without a name, git would delete it after a while.
    await _git("update-ref", _keep_ref(copy), tree, cwd=copy.repo)
    return tree


def _compare(copy: WorkCopy, tree: str, *options: str) -> tuple[str, ...]:
    # Not `git diff`, whose output depends on the user's own settings.
    return ("diff-tree", "-r", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color",
            *options, copy.base, tree)


async def changed_files(copy: WorkCopy, tree: str) -> list[ChangedFile]:
    """List the files that differ from the commit the copy was made from."""
    names = {"A": "added", "D": "deleted", "M": "changed", "T": "changed"}
    status = (await _git(*_compare(copy, tree, "--name-status", "-z"), cwd=copy.repo)).split("\0")
    kinds = {path: names.get(kind, "changed") for kind, path in zip(status[::2], status[1::2])}
    files = []
    for row in filter(None, (await _git(*_compare(copy, tree, "--numstat", "-z"), cwd=copy.repo)).split("\0")):
        added, removed, path = row.split("\t", 2)
        files.append(
            ChangedFile(
                path=path.encode("utf-8", "surrogateescape").decode("utf-8", "replace"),
                change=kinds.get(path, "changed"),
                added=None if added == "-" else int(added),
                removed=None if removed == "-" else int(removed),
            )
        )
    return files


async def read_diff(copy: WorkCopy, tree: str, path: str | None = None) -> str:
    """Return the changes as text, for reading."""
    only = ("--", f":(literal){path}") if path else ()
    text = await _git(*_compare(copy, tree, "-p"), *only, cwd=copy.repo)
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def find_warnings(files: list[ChangedFile], diff: str, has_secret: Callable[[str], bool]) -> list[str]:
    """Point out changes that are easy to miss and matter."""
    warnings = []
    gone = [item.path for item in files if item.change == "deleted" and _TEST_FILE_RE.search(item.path)]
    if gone:
        warnings.append(f"Deletes tests: {', '.join(gone[:5])}{' and more' if len(gone) > 5 else ''}.")
    lines = [line for line in diff.splitlines() if not line.startswith(("+++", "---"))]
    added = [line[1:] for line in lines if line.startswith("+")]
    fewer = sum(bool(_TEST_LINE_RE.match(line[1:])) for line in lines if line.startswith("-")) - sum(
        bool(_TEST_LINE_RE.match(line)) for line in added
    )
    if fewer > 0 and not gone:
        warnings.append(f"Has {fewer} fewer test{'s' if fewer != 1 else ''} than before.")
    if has_secret("\n".join(added)):
        warnings.append("Seems to add a password, key or card number.")
    runs = [item.path for item in files if _RUNS_ITSELF_RE.search(item.path)]
    if runs:
        warnings.append(
            f"Changes files that other programs may run or follow by themselves: {', '.join(runs[:5])}"
            f"{' and more' if len(runs) > 5 else ''}."
        )
    return warnings


async def put_in_project(copy: WorkCopy, tree: str) -> None:
    """Make the same changes in the user's own folder, uncommitted. Changes everything or nothing."""
    # Read as bytes throughout, since a file can have any encoding.
    patch = await _git(*_compare(copy, tree, "-p", "--binary", "--full-index"), cwd=copy.repo)
    if not patch:
        return
    data = patch.encode("utf-8", "surrogateescape")
    try:
        await _git("apply", "--whitespace=nowarn", "-", cwd=copy.repo, data=data)
    except CopyError as exc:
        found = re.findall(r"^error: (?:patch failed: )?(.+?)(?::\d+$|: )", str(exc), re.M)
        where = ", ".join(list(dict.fromkeys(found))[:5])
        raise CopyError(
            f"Nothing was changed, because these changes don't fit your project as it is now"
            f"{f': {where}' if where else ''}. Commit or undo your own changes there, or send the "
            "job back."
        ) from exc


async def remove_copy(copy: WorkCopy, root: Path) -> None:
    """Delete a copy with its branch."""
    folder = Path(copy.folder)
    if folder.parent != root or not copy.branch.startswith(BRANCH_PREFIX):
        raise CopyError("This copy was not made by Alfred.")
    if Path(copy.repo).is_dir():
        try:
            await _git("worktree", "remove", "--force", "--force", copy.folder, cwd=copy.repo)
        except CopyError:
            pass  # Deleted below instead.
    if folder.exists():
        await asyncio.to_thread(shutil.rmtree, folder)
    if Path(copy.repo).is_dir():
        for args in (
            ("worktree", "prune"),
            ("update-ref", "-d", _keep_ref(copy)),
            ("branch", "-q", "-D", copy.branch),
        ):
            try:
                await _git(*args, cwd=copy.repo)
            except CopyError:
                pass  # Already gone.


def folder_size(folder: str) -> int:
    """Return how many bytes a folder uses."""
    total = 0
    for parent, _, names in os.walk(folder):
        for name in names:
            try:
                total += os.lstat(os.path.join(parent, name)).st_blocks * 512
            except OSError:
                pass
    return total


def suggest_commands(folder: str) -> dict[str, str]:
    """Guess how a project is set up and tested. Nothing runs until the user saves it."""
    place = Path(folder)

    def read(name: str) -> str:
        try:
            with (place / name).open(encoding="utf-8", errors="replace") as file:
                return file.read(200_000)
        except OSError:
            return ""

    def has(name: str) -> bool:
        return (place / name).is_file()

    found: dict[str, Any] = {"setup": "", "test": ""}
    if re.search(r'"test"\s*:', read("package.json")):
        for lock, tool, setup in (
            ("pnpm-lock.yaml", "pnpm", "pnpm install --frozen-lockfile"),
            ("yarn.lock", "yarn", "yarn install --frozen-lockfile"),
            ("bun.lock", "bun run", "bun install --frozen-lockfile"),
            ("package-lock.json", "npm", "npm ci"),
        ):
            if has(lock):
                return {"setup": setup, "test": f"{tool} test"}
        return {"setup": "npm install", "test": "npm test"}
    if "pytest" in read("pyproject.toml"):
        return {"setup": "uv sync", "test": "uv run pytest"} if has("uv.lock") else {**found, "test": "python3 -m pytest"}
    if has("Cargo.toml"):
        found["test"] = "cargo test"
    elif has("go.mod"):
        found["test"] = "go test ./..."
    elif re.search(r"^test\s*:", read("Makefile"), re.M):
        found["test"] = "make test"
    return found
