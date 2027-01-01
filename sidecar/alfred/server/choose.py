"""macOS's own folder chooser."""

from __future__ import annotations

import asyncio
from pathlib import Path


async def choose_folder(prompt: str) -> Path | None:
    """Ask the user for a folder, returning None if they cancel.

    Using macOS's chooser also lets Alfred read the folder that is picked. The prompt is passed as
    an argument, so it is never run as part of the script.
    """
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/osascript",
        "-e", "on run argv",
        "-e", "tell current application to activate",
        "-e", "return POSIX path of (choose folder with prompt (item 1 of argv))",
        "-e", "end run",
        prompt,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    output, _ = await process.communicate()
    chosen = output.decode("utf-8", errors="replace").strip()
    return Path(chosen) if process.returncode == 0 and chosen else None
