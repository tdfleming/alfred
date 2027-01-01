"""Finding command-line tools when Alfred is opened from Finder."""

from __future__ import annotations

import os
import re
from pathlib import Path


def _newest_nvm(home: Path) -> Path | None:
    folders = [item for item in (home / ".nvm/versions/node").glob("v*") if (item / "bin").is_dir()]
    newest = max(folders, key=lambda item: [int(n) for n in re.findall(r"\d+", item.name)], default=None)
    return newest / "bin" if newest is not None else None


def add_usual_tool_folders() -> None:
    """Let Alfred, and what it starts, find tools that the user installed.

    macOS gives apps opened from Finder only its own folders, so without this npx, uvx, gh and
    the like are missing. They go last, so nothing that was already found changes.
    """
    home = Path.home()
    usual = [
        home / ".local/bin",
        Path("/opt/homebrew/bin"),
        Path("/opt/homebrew/sbin"),
        Path("/usr/local/bin"),
        home / ".volta/bin",
        home / ".local/share/fnm/aliases/default/bin",
        _newest_nvm(home),
        home / ".local/share/mise/shims",
        home / ".asdf/shims",
        home / ".bun/bin",
        home / ".deno/bin",
        home / ".cargo/bin",
    ]
    found = [part for part in os.environ.get("PATH", os.defpath).split(os.pathsep) if part]
    for folder in usual:
        if folder is not None and str(folder) not in found and folder.is_dir():
            found.append(str(folder))
    os.environ["PATH"] = os.pathsep.join(found)
