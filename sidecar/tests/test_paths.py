"""Finding tools with the short PATH that macOS gives apps opened from Finder."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from alfred.paths import add_usual_tool_folders
from alfred.tools.mcp import MCPServerConfig, StdioMCPClient


def _tool(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    tool = folder / name
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    return tool


def test_installed_tools_are_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    _tool(tmp_path / ".nvm/versions/node/v9.1.0/bin", "alfred-test-npx")
    newest = _tool(tmp_path / ".nvm/versions/node/v22.3.0/bin", "alfred-test-npx")
    _tool(tmp_path / ".local/bin", "ls")
    add_usual_tool_folders()
    assert shutil.which("alfred-test-npx") == str(newest)
    assert shutil.which("ls") in {"/bin/ls", "/usr/bin/ls"}  # What was found before still wins.
    once = os.environ["PATH"]
    assert str(tmp_path / ".cargo/bin") not in once  # Only folders that exist.
    add_usual_tool_folders()
    assert os.environ["PATH"] == once


async def test_a_missing_server_program_is_explained() -> None:
    client = StdioMCPClient("demo", MCPServerConfig(command="alfred-no-such-program"))
    with pytest.raises(ConnectionError, match="can't find 'alfred-no-such-program'"):
        await client.connect()
