"""Strict reading of `rm` commands, so a delete can be judged by what it would remove."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

# Characters with no special meaning to the shell. Anything else makes a command uncertain.
_PLAIN = r"[^\s\"'`$\\;|&<>()*?\[\]{}!#~^]"
_HOME = r"(?:~|\$HOME|\$\{HOME\})(?=/|$)"
_WORD_RE = re.compile(
    rf"""
    (?P<bare>(?:{_HOME})?{_PLAIN}*)
    | "(?P<double>(?:(?:\$HOME|\$\{{HOME\}})(?=/|"))?[^"`$\\!~]*)"
    | '(?P<single>[^'~]*)'
    """,
    re.VERBOSE,
)
_HOME_PREFIX_RE = re.compile(_HOME)
_SHORT_FLAGS_RE = re.compile(r"-[dfiIPRrvWx]+")
_LONG_FLAGS = frozenset({"--recursive", "--force", "--verbose"})
_DELETING_RE = re.compile(r"(?<![\w-])(?:rm|rmdir|unlink|shred|srm)(?![\w-])|\s-delete\b")


@dataclass(frozen=True)
class RmCommand:
    """One plain `rm` command. Targets have the home folder filled in but may be relative."""

    targets: tuple[str, ...]
    recursive: bool


def deletes_files(command: str) -> bool:
    """Return whether a command appears to delete files, in any form."""
    return _DELETING_RE.search(command) is not None


def parse_rm(command: str) -> RmCommand | None:
    """Read a single `rm` command, or return None if any part of its meaning is uncertain.

    Chained commands, wildcards, variables other than $HOME, escapes and unknown options are
    all uncertain.
    """
    if not command.isprintable():
        return None
    words: list[str] = []
    for raw in re.findall(r"""(?:[^\s"']|"[^"]*"|'[^']*'|["'])+""", command):
        match = _WORD_RE.fullmatch(raw)
        if match is None:
            return None
        quoted = match.group("single")
        if quoted is not None:
            words.append(quoted)
            continue
        bare, text = match.group("bare"), match.group("double")
        home = os.path.expanduser("~")
        if text is None:
            text = bare or ""
            # The shell splits an unquoted $HOME at spaces, turning it into several targets.
            if text.startswith("$") and not re.fullmatch(f"{_PLAIN}+", home):
                return None
        prefix = _HOME_PREFIX_RE.match(text)
        words.append(home + text[prefix.end() :] if prefix else text)

    if not words or words[0] not in ("rm", "/bin/rm"):
        return None
    recursive = False
    rest = words[1:]
    while rest and rest[0].startswith("-"):
        flag = rest.pop(0)
        if flag == "--":
            break
        if flag not in _LONG_FLAGS and not _SHORT_FLAGS_RE.fullmatch(flag):
            return None
        recursive = recursive or flag == "--recursive" or (
            not flag.startswith("--") and "r" in flag.lower()
        )
    else:
        # Some versions of rm also read options that come after a target.
        if any(word.startswith("-") for word in rest):
            return None
    if not rest or not all(rest):
        return None
    return RmCommand(tuple(rest), recursive)


def outside_user_folders(path: Path) -> str | None:
    """Return why a folder is too important to delete because of where it is, if it is.

    Only folders inside the home folder, temporary folders and other disks are acceptable.
    """
    parts = _folded(path)
    home_paths = {_folded(Path.home()), _folded(Path.home().resolve())}
    if any(home[: len(parts)] == parts for home in home_paths):
        return "it contains your whole home folder"
    if any(parts[: len(home)] == home for home in home_paths):
        return None
    temp = Path(os.environ.get("TMPDIR") or "/tmp")
    for root in (Path("/tmp"), Path("/private/tmp"), temp, temp.resolve()):
        folder = _folded(root)
        # A misconfigured TMPDIR such as "/" must not open up the whole disk.
        if len(folder) > 1 and len(parts) > len(folder) and parts[: len(folder)] == folder:
            return None
    # /Volumes/<disk>/<folder>, but never a whole disk.
    if parts[:2] == ("/", "volumes") and len(parts) > 3:
        return None
    return "it is outside your home folder"


def _folded(path: Path) -> tuple[str, ...]:
    return tuple(part.casefold() for part in path.parts)
