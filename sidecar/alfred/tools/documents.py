"""Searching the user's own documents, in the folders they choose.

Spotlight finds the files, so Alfred keeps no copy of their text. He reads the matches to find the
right passages.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import sys
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from alfred.brain.search import rank_passages
from alfred.config import Settings
from alfred.tools.approvals import PRIVATE_AND_UNTRUSTED, display_path
from alfred.tools.registry import Tool
from alfred.tools.safety import SafetyGuard, SafetyTier

# Types that need converting. Anything else is read as plain text, if it is text.
DOCUMENT_TYPES = frozenset({".pdf", ".docx", ".doc", ".rtf", ".odt"})
MAX_DOCUMENT_BYTES = 20_000_000
MAX_FILES_READ = 40
MAX_RESULTS = 8
MAX_RESULT_CHARS = 6_000
EXTRACT_SECONDS = 20.0
_SPOTLIGHT_SECONDS = 10.0
_MAX_PASSAGE_CHARS = 900
# So that one long document can't fill every result.
_MAX_PER_FILE = 3
_READERS = 4
_EXTRACTOR = Path(__file__).with_name("extract.py")
# Folders that programs fill, not people.
_PROGRAM_FOLDERS = frozenset({"node_modules", "__pycache__", "site-packages", "DerivedData", "Pods"})
# Set by macOS on files whose contents are only in iCloud. Reading one would download it.
_ONLY_IN_ICLOUD = 0x40000000


class SpotlightError(Exception):
    """Spotlight could not be used."""


@dataclass
class Document:
    """A file's text. PDF blocks are pages that start with [Page N]; others are paragraphs."""

    path: Path
    blocks: list[str] = field(default_factory=list)
    problem: str = ""


_PROBLEMS = {
    "locked": "This file needs a password.",
    "damaged": "This file is damaged.",
    "unsupported": "This is not a type of file Alfred can read.",
}


def _to_document(path: Path, result: dict[str, Any] | None) -> Document:
    if result is None:
        return Document(path, problem="This file took too long to read.")
    if error := result.get("error"):
        return Document(path, problem=_PROBLEMS.get(error, "This file could not be read."))
    if "pages" in result:
        blocks = [f"[Page {n}]\n{text}" for n, text in enumerate(result["pages"], start=1) if text]
        problem = "" if blocks else "This PDF has no text, so it may be a scan."
    else:
        blocks = [block for block in re.split(r"\n\s*\n", result["text"].strip()) if block.strip()]
        problem = "" if blocks else "This file is empty."
    return Document(path, blocks, problem)


async def _read_group(paths: list[Path], deadline: float) -> dict[str, dict[str, Any]]:
    """Read files in one separate process, going on without a file that crashes it."""
    done: dict[str, dict[str, Any]] = {}
    waiting = [str(path) for path in paths]
    while waiting and (left := deadline - time.monotonic()) > 0:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(_EXTRACTOR), "files", "",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={},
            limit=64_000_000,
            start_new_session=True,
        )
        assert process.stdin is not None and process.stdout is not None
        try:
            async with asyncio.timeout(left):
                process.stdin.write(json.dumps(waiting).encode())
                process.stdin.close()
                while line := await process.stdout.readline():
                    result = json.loads(line)
                    done[result["path"]] = result
                await process.wait()
        except (TimeoutError, ValueError, OSError):
            pass
        finally:
            if process.returncode is None:
                # The whole group, as it may have started a converter.
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
        unread = [path for path in waiting if path not in done]
        if unread:
            # Files are read in order, so the first one missing is what stopped the process.
            done[unread[0]] = {"error": "failed"}
        waiting = unread[1:]
    return done


async def extract_documents(paths: list[Path]) -> list[Document]:
    """Return the text of each file, in order. Takes at most about 20 seconds in all."""
    deadline = time.monotonic() + EXTRACT_SECONDS
    groups = [group for start in range(_READERS) if (group := paths[start::_READERS])]
    results: dict[str, dict[str, Any]] = {}
    for found in await asyncio.gather(*(_read_group(group, deadline) for group in groups)):
        results.update(found)
    return [_to_document(path, results.get(str(path))) for path in paths]


def _chosen_folder(path: Path, settings: Settings) -> Path | None:
    """Return the chosen folder a file is really in, after following links."""
    resolved = path.resolve()
    for folder in settings.files.search_folders:
        if resolved.is_relative_to(folder):
            return Path(folder)
    return None


def is_searchable(path: Path, settings: Settings) -> bool:
    """Return whether a file is in a chosen folder, and not hidden or part of a program."""
    folder = _chosen_folder(path, settings)
    if folder is None:
        return False
    parts = path.resolve().relative_to(folder).parts
    return not any(part.startswith(".") or part in _PROGRAM_FOLDERS for part in parts)


async def _run_mdfind(*args: str) -> bytes:
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/mdfind", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(_SPOTLIGHT_SECONDS):
            output, _ = await process.communicate()
    except TimeoutError as exc:
        raise SpotlightError("Spotlight did not respond in time.") from exc
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    return output


def spotlight_query(text: str, *, any_word: bool) -> str:
    """Build a Spotlight query for words in a file's text or name.

    Only letters, digits and underscores are kept, so nothing in the text can be query syntax.
    """
    tests = []
    for word in dict.fromkeys(re.findall(r"\w+", text.casefold())[:20]):
        # Spotlight matches the start of a word, so dropping an "s" finds both forms.
        stem = word[:-1] if len(word) > 3 and word.endswith("s") else word
        tests.append(f'(kMDItemTextContent == "{stem}*"cd || kMDItemFSName == "*{stem}*"cd)')
    return (" || " if any_word else " && ").join(tests)


async def _find_files(query: str, folders: list[str]) -> list[Path]:
    outputs = await asyncio.gather(
        *(_run_mdfind("-0", "-onlyin", folder, query) for folder in folders)
    )
    names = (name for output in outputs for name in output.split(b"\0") if name)
    return [Path(name.decode("utf-8", errors="surrogateescape")) for name in dict.fromkeys(names)]


async def folder_problem(folder: str) -> str:
    """Return why a chosen folder can't be searched, or ""."""
    path = Path(folder)
    try:
        if not path.is_dir():
            return "This folder can't be found."
        has_files = any(not child.name.startswith(".") for child in path.iterdir())
    except PermissionError:
        return "macOS has not given Alfred access to this folder."
    except OSError:
        return "This folder can't be read."
    try:
        count = await _run_mdfind("-count", "-onlyin", folder, 'kMDItemContentTypeTree == "public.item"')
    except SpotlightError as exc:
        return str(exc)
    if has_files and count.strip() in (b"", b"0"):
        return "Spotlight has not indexed this folder, so Alfred can't search it."
    return ""


def redact_document(document: Document, guard: SafetyGuard) -> Document:
    """Remove secrets before a document is split up, as part of a key doesn't look like one."""
    if document.path.suffix.lower() == ".pdf":
        blocks = [guard.redact_text(page) for page in document.blocks]
    else:
        blocks = guard.redact_text("\n\n".join(document.blocks)).split("\n\n")
    return Document(document.path, blocks, document.problem)


@dataclass(frozen=True)
class _Passage:
    path: Path
    text: str
    page: int | None


def _passages(document: Document) -> list[_Passage]:
    """Split a document into pieces short enough to return, keeping track of pages."""
    passages: list[_Passage] = []
    pending = ""

    def add(text: str, page: int | None) -> None:
        for start in range(0, len(text), _MAX_PASSAGE_CHARS):
            if piece := text[start : start + _MAX_PASSAGE_CHARS].strip():
                passages.append(_Passage(document.path, piece, page))

    for block in document.blocks:
        if document.path.suffix.lower() == ".pdf":
            header, _, text = block.partition("\n")
            add(text, int(header.removeprefix("[Page ").removesuffix("]")))
        elif len(pending) + len(block) < _MAX_PASSAGE_CHARS:
            pending = f"{pending}\n\n{block}" if pending else block
        else:
            add(pending, None)
            pending = block
    add(pending, None)
    return passages


class DocumentToolProvider:
    """Provides search over the folders the user chose."""

    def __init__(self, settings: Settings, guard: SafetyGuard) -> None:
        self.settings = settings
        self.guard = guard

    def get_tools(self) -> list[Tool]:
        return [
            Tool(
                name="search_files",
                description=(
                    "Search the user's own documents for words in their text or name. Returns the "
                    "best passages with file, page and date. Use read_file to read more of one. "
                    "Your answer must name the file it came from, with the page number when there is one: "
                    "(Lease.pdf, page 4)."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "A few key words. Matches words, not meaning.",
                        },
                        "folder": {
                            "type": "string",
                            "description": "Search only in folders with this name.",
                        },
                    },
                    "required": ["query"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._search,
                data_labels=PRIVATE_AND_UNTRUSTED,
                # Passages from private documents aren't copied into the saved chat.
                keep_result=False,
                available=lambda: bool(self.settings.files.search_folders),
                sources=lambda result: [
                    {
                        "title": item["file"],
                        "path": item["path"],
                        "name": Path(item["file"]).stem,
                        **({"page": str(item["page"])} if "page" in item else {}),
                    }
                    for item in result["results"]
                ],
                summary_builder=lambda args: f"Search documents for '{args.get('query', '')}'",
            ),
        ]

    def _readable(self, paths: list[Path], folder: str) -> tuple[dict[Path, float], list[str]]:
        """Return the files Alfred may read and when they changed, and the names of any in iCloud."""
        readable: dict[Path, float] = {}
        in_icloud: list[str] = []
        wanted = folder.strip().casefold()
        for path in paths:
            try:
                if not is_searchable(path, self.settings) or not path.is_file():
                    continue
                if wanted and not any(wanted in part.casefold() for part in path.parent.parts):
                    continue
                if not self.guard.check_path_access(path)[0]:
                    continue
                info = path.stat()
            except OSError:
                continue
            if getattr(info, "st_flags", 0) & _ONLY_IN_ICLOUD:
                in_icloud.append(path.name)
            elif info.st_size <= MAX_DOCUMENT_BYTES:
                readable[path] = info.st_mtime
        return readable, in_icloud

    async def _search(self, args: dict[str, Any]) -> dict[str, Any]:
        text, folder = str(args["query"]), str(args.get("folder") or "")
        folders = self.settings.files.search_folders
        if not folders:
            return {"error": "No folders are chosen. They can be added in Settings, under Folders."}
        if not spotlight_query(text, any_word=True):
            return {"error": "The query must contain a word."}
        try:
            for any_word in (False, True):
                found = await _find_files(spotlight_query(text, any_word=any_word), folders)
                changed, in_icloud = self._readable(found, folder)
                if changed or in_icloud:
                    break
        except SpotlightError as exc:
            return {"error": str(exc)}

        words = re.findall(r"\w+", text.casefold())

        def first_to_read(path: Path) -> tuple[int, float]:
            named = sum(word in path.stem.casefold() for word in words)
            return (-named, -changed[path])

        files = sorted(changed, key=first_to_read)
        documents = await extract_documents(files[:MAX_FILES_READ])

        def rank() -> tuple[list[_Passage], list[int]]:
            passages = [
                passage
                for document in documents
                for passage in _passages(redact_document(document, self.guard))
            ]
            return passages, rank_passages([(item.path.stem, item.text) for item in passages], text)

        passages, order = await asyncio.to_thread(rank)

        results: list[dict[str, Any]] = []
        per_file: dict[Path, int] = {}
        used = 0
        for number in order:
            item = passages[number]
            if per_file.get(item.path, 0) == _MAX_PER_FILE:
                continue
            if len(results) == MAX_RESULTS or used + len(item.text) > MAX_RESULT_CHARS:
                break
            per_file[item.path] = per_file.get(item.path, 0) + 1
            used += len(item.text)
            modified = datetime.fromtimestamp(changed[item.path])
            results.append(
                {
                    "file": item.path.name,
                    "path": str(item.path),
                    "folder": display_path(item.path.parent),
                    "modified": modified.strftime("%Y-%m-%d"),
                    **({"page": item.page} if item.page is not None else {}),
                    "text": item.text,
                }
            )

        notes = []
        if not results:
            notes.append("Nothing was found. Different words may help.")
        if len(files) > MAX_FILES_READ:
            notes.append(f"{len(files) - MAX_FILES_READ} more files matched but were not read.")
        if unread := [item.path.name for item in documents if item.problem][:5]:
            notes.append(f"Matched but could not be read: {', '.join(unread)}.")
        if in_icloud:
            notes.append(f"Only in iCloud, so not read: {', '.join(in_icloud[:5])}.")
        return {"results": results, **({"note": " ".join(notes)} if notes else {})}
