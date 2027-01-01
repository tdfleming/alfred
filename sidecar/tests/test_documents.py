"""Searching and reading documents in the folders the user chose."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from alfred.brain.agent import _choose_sources
from alfred.brain.memory import MemoryStore
from alfred.cli import build_tool_registry
from alfred.config import Settings
from alfred.server import folder_routes
from alfred.server.api import create_app
from alfred.tools import documents
from alfred.tools.documents import extract_documents, folder_problem, spotlight_query
from alfred.user_settings import SettingsError, SettingsStore
from tests.test_web import _pdf

KEY = "-----BEGIN PRIVATE KEY-----\n" + "\n\n".join(["QUJDREVGR0g" * 60] * 4)
KEY += "\n-----END PRIVATE KEY-----"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    chosen = (tmp_path / "Papers").resolve()
    chosen.mkdir()
    return chosen


@pytest.fixture
def settings(tmp_path: Path, folder: Path) -> Settings:
    loaded = Settings(data_dir=str(tmp_path / "data"))
    loaded.files.search_folders = [str(folder)]
    return loaded


class Spotlight:
    """Stands in for mdfind, which doesn't index temporary folders. Finds the files it is told."""

    def __init__(self) -> None:
        self.files: list[Path] = []
        self.only_any_word = False
        self.queries: list[str] = []

    async def __call__(self, *args: str) -> bytes:
        query = args[-1]
        self.queries.append(query)
        if "-count" in args:
            return str(len(self.files)).encode()
        if self.only_any_word and " && " in query:
            return b""
        return b"".join(os.fsencode(path) + b"\0" for path in self.files)


@pytest.fixture
def spotlight(monkeypatch: pytest.MonkeyPatch) -> Spotlight:
    stand_in = Spotlight()
    monkeypatch.setattr(documents, "_run_mdfind", stand_in)
    return stand_in


async def _use(settings: Settings, name: str, **args: Any) -> dict[str, Any]:
    registry, _ = build_tool_registry(settings, MemoryStore(settings.db_path))
    return await registry.tools[name].handler(args)


def _names(result: dict[str, Any]) -> list[str]:
    return [item["file"] for item in result["results"]]


async def test_finds_the_right_page_of_a_long_pdf(
    settings: Settings, folder: Path, spotlight: Spotlight
) -> None:
    pages = [f"Section {n}. Ordinary terms of the tenancy." for n in range(1, 51)]
    pages[36] = "The tenant must give sixty days notice before ending the lease."
    lease = folder / "Lease.pdf"
    lease.write_bytes(_pdf(*pages))
    spotlight.files = [lease]

    result = await _use(settings, "search_files", query="notice ending lease")
    best = result["results"][0]
    assert (best["file"], best["page"]) == ("Lease.pdf", 37)
    assert "sixty days" in best["text"]
    assert len(result["results"]) <= 3

    read = await _use(settings, "read_file", path=str(lease), find="sixty days notice")
    assert "[Page 37]" in read["content"]


async def test_only_allowed_files_are_read(
    settings: Settings, folder: Path, tmp_path: Path, spotlight: Spotlight
) -> None:
    def write(path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("The boiler code is 7.")
        return path

    good = write(folder / "House" / "boiler.md")
    outside = write(tmp_path / "outside.md")
    link = folder / "link.md"
    link.symlink_to(outside)
    spotlight.files = [
        good, outside, link, write(folder / ".env"), write(folder / "server.key"),
        write(folder / "id_rsa"),
        write(folder / ".hidden" / "a.md"), write(folder / "app" / "node_modules" / "a.md"),
        folder / "deleted.md",
    ]
    result = await _use(settings, "search_files", query="boiler code")
    assert _names(result) == ["boiler.md"]
    assert _names(await _use(settings, "search_files", query="boiler", folder="house"))
    assert not _names(await _use(settings, "search_files", query="boiler", folder="garage"))


async def test_secrets_are_removed_before_a_document_is_split(
    settings: Settings, folder: Path, spotlight: Spotlight
) -> None:
    note = folder / "server.txt"
    note.write_text(f"Server key\n\n{KEY}\n\nKeep it safe.")
    spotlight.files = [note]
    found = await _use(settings, "search_files", query="server key safe QUJDREVGR0g")
    assert found["results"] and "QUJD" not in str(found)
    read = await _use(settings, "read_file", path=str(note), find="QUJDREVGR0g safe")
    assert read["redacted"] and "QUJD" not in str(read)


async def test_newest_first_then_any_word(
    settings: Settings, folder: Path, spotlight: Spotlight
) -> None:
    for name, age in (("Budget old.txt", 1_600_000_000), ("Budget new.txt", 1_700_000_000)):
        (folder / name).write_text("The boiler budget is set.")
        os.utime(folder / name, (age, age))
        spotlight.files.append(folder / name)
    spotlight.only_any_word = True
    result = await _use(settings, "search_files", query="boilers budget zebra")
    assert _names(result) == ["Budget new.txt", "Budget old.txt"]
    assert result["results"][0]["modified"].startswith("2023-11")


async def test_says_what_was_not_read(
    settings: Settings, folder: Path, spotlight: Spotlight, monkeypatch: pytest.MonkeyPatch
) -> None:
    (folder / "scan.pdf").write_bytes(_pdf(""))
    (folder / "broken.pdf").write_bytes(b"nonsense")
    spotlight.files = [folder / "scan.pdf", folder / "broken.pdf"]
    result = await _use(settings, "search_files", query="tax")
    assert result["results"] == []
    assert "Nothing was found" in result["note"]
    assert "scan.pdf" in result["note"] and "broken.pdf" in result["note"]

    monkeypatch.setattr(documents, "MAX_FILES_READ", 1)
    assert "1 more files matched" in (await _use(settings, "search_files", query="tax"))["note"]
    monkeypatch.setattr(documents, "_ONLY_IN_ICLOUD", 0xFFFFFFFF)
    (folder / "scan.pdf").chmod(0o600)
    os.chflags(folder / "scan.pdf", 1)  # Any flag will do here.
    assert "Only in iCloud" in (await _use(settings, "search_files", query="tax"))["note"]


def test_queries_cannot_contain_spotlight_syntax() -> None:
    query = spotlight_query('tax" || kMDItemFSName == "*', any_word=False)
    assert query.count('"') == 4 * 2  # Two words, each tested against text and name.
    assert '"tax*"' in query and '"kmditemfsname*"' in query
    assert spotlight_query('"*" &&', any_word=True) == ""


async def test_reads_word_and_rtf_and_survives_bad_files(folder: Path) -> None:
    source = folder / "letter.txt"
    source.write_text("Dear Sam,\n\nThe boat is blue.")
    for kind in ("docx", "rtf", "odt"):
        subprocess.run(["/usr/bin/textutil", "-convert", kind, str(source)], check=True)
    (folder / "image.png").write_bytes(b"\x89PNG\0\0")
    (folder / "utf16.txt").write_text("The boat is blue.", encoding="utf-16")
    (folder / "empty.txt").write_text("")
    names = ["letter.docx", "image.png", "letter.rtf", "letter.odt", "utf16.txt", "empty.txt",
             "missing.txt"]
    read = await extract_documents([folder / name for name in names])
    assert [doc.path.name for doc in read] == names
    texts = {doc.path.name: " ".join(doc.blocks) for doc in read if not doc.problem}
    assert set(texts) == {"letter.docx", "letter.rtf", "letter.odt", "utf16.txt"}
    assert all("boat is blue" in text for text in texts.values())


async def test_a_file_that_stops_the_reader_does_not_stop_the_rest(
    folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crashing = tmp_path / "crash.py"
    crashing.write_text(
        "import json, os, sys\n"
        "for path in json.load(sys.stdin):\n"
        "    if 'bad' in path: os._exit(1)\n"
        "    if 'slow' in path:\n"
        "        import subprocess; subprocess.run(['/bin/sleep', '4321'])\n"
        "    print(json.dumps({'path': path, 'text': 'fine'}), flush=True)\n"
    )
    monkeypatch.setattr(documents, "_EXTRACTOR", crashing)
    monkeypatch.setattr(documents, "_READERS", 1)
    read = await extract_documents([folder / name for name in ("a", "bad", "b")])
    assert [bool(doc.problem) for doc in read] == [False, True, False]
    monkeypatch.setattr(documents, "EXTRACT_SECONDS", 1.0)
    read = await extract_documents([folder / name for name in ("a", "slow", "b")])
    assert [bool(doc.problem) for doc in read] == [False, True, True]
    # Nothing it started is left running.
    assert subprocess.run(["/usr/bin/pgrep", "-f", "sleep 4321"], check=False).returncode == 1


async def test_offered_only_with_folders(settings: Settings) -> None:
    registry, _ = build_tool_registry(settings, MemoryStore(settings.db_path))

    def offered() -> bool:
        return "search_files" in str(registry.openai_schemas())

    assert offered()
    settings.files.search_folders = []
    assert not offered()
    assert "error" in await registry.tools["search_files"].handler({"query": "tax"})


def test_sources_are_what_the_reply_names() -> None:
    def item(file: str, page: str) -> dict[str, str]:
        return {"title": f"{file}.pdf", "path": f"/x/{file}.pdf", "name": file, "page": page}

    def chosen(reply: str) -> list[dict[str, str]]:
        records = [{"sources": [item("Lease", "3"), item("Lease", "37"), item("Budget", "1")]}]
        _choose_sources(records, reply)
        return records[0]["sources"]

    lease = {"title": "Lease.pdf, page 37", "path": "/x/Lease.pdf"}
    budget = {"title": "Budget.pdf", "path": "/x/Budget.pdf"}
    assert chosen("Sixty days, on page 37 of your lease.") == [lease]
    assert chosen("The lease and the budget agree.") == [{**lease, "title": "Lease.pdf"}, budget]
    assert chosen("Sixty days.") == [{**lease, "title": "Lease.pdf"}]


def test_sources_from_before_files_are_still_listed(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "a.db")
    session = memory.create_session()
    page = {"title": "Bridge", "url": "https://example.com/"}
    file = {"title": "Lease.pdf", "path": "/x/Lease.pdf"}
    memory.append_message(
        session, "assistant", "Hi", tool_records=[{"source": page}, {"sources": [file, page]}]
    )
    assert memory.get_last_sources(session) == [page, file]


async def test_folder_problems(folder: Path, spotlight: Spotlight) -> None:
    assert await folder_problem(str(folder)) == ""
    (folder / "a.txt").write_text("a")
    assert "not indexed" in await folder_problem(str(folder))
    spotlight.files = [folder / "a.txt"]
    assert await folder_problem(str(folder)) == ""
    assert "can't be found" in await folder_problem(str(folder / "none"))


def test_broad_and_private_folders_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = (tmp_path / "home").resolve()
    (home / "Documents").mkdir(parents=True)
    (home / "link").symlink_to(home / "Library")
    monkeypatch.setattr(Path, "home", lambda: home)
    settings = Settings(data_dir=str(tmp_path / "data"))
    store = SettingsStore(settings)
    for bad in ("/", str(home), str(home.parent), str(home / "Library" / "Mail"),
                str(home / "link"), str(home / ".ssh"), "Documents", ""):
        with pytest.raises(SettingsError):
            store.update({"files.search_folders": [bad]})
    store.update({"files.search_folders": [str(home / "Documents")]})
    assert settings.files.search_folders == [str(home / "Documents")]


def test_folder_routes(
    settings: Settings, folder: Path, tmp_path: Path, spotlight: Spotlight,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.files.search_folders = []
    picks: list[Path | None] = [None, folder, folder, Path("/")]

    async def choose(_prompt: str) -> Path | None:
        return picks.pop(0)

    opened: list[tuple[str, ...]] = []

    class Done:
        async def wait(self) -> int:
            return 0

    async def run(*command: str, **_: Any) -> Done:
        opened.append(command)
        return Done()

    monkeypatch.setattr(folder_routes, "choose_folder", choose)
    monkeypatch.setattr(folder_routes.asyncio, "create_subprocess_exec", run)
    app = create_app(settings=settings, memory=MemoryStore(settings.db_path), auth_token="t")
    with TestClient(app) as client:
        for method, path in (("GET", "folders"), ("POST", "folders/add"),
                             ("POST", "folders/remove"), ("POST", "files/open")):
            assert client.request(method, f"/api/{path}", json={"path": "x"}).status_code == 401

        def post(route: str, **body: Any) -> Any:
            return client.post(f"/api/{route}", json=body, headers={"Authorization": "Bearer t"})

        assert post("folders/add").json() == {"folders": []}
        listed = {"folders": [{"path": str(folder), "problem": ""}]}
        assert post("folders/add").json() == listed
        assert post("folders/add").json() == listed
        refused = post("folders/add")
        assert refused.status_code == 422 and "too broad" in refused.json()["detail"]

        opened.clear()
        for name in ("a.pdf", "run.command", "server.key"):
            (folder / name).write_text("x")
        (tmp_path / "out.pdf").write_text("x")
        assert post("files/open", path=str(folder / "a.pdf")).json() == {"opened": True}
        assert post("files/open", path=str(folder / "run.command")).json() == {"opened": True}
        assert opened == [("/usr/bin/open", str(folder / "a.pdf")),
                          ("/usr/bin/open", "-R", str(folder / "run.command"))]
        assert post("files/open", path=str(folder / "server.key")).status_code == 403
        assert post("files/open", path=str(tmp_path / "out.pdf")).status_code == 403
        assert post("files/open", path=str(folder / "none.pdf")).status_code == 404

        assert post("folders/remove", path=str(folder)).json() == {"folders": []}
