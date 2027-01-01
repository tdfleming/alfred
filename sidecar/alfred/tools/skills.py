"""Skills: folders of written instructions that teach Alfred a task.

They use the open Agent Skills format (https://agentskills.io/specification). A skill is text for
the model and nothing more: it never grants permission, and its scripts are ordinary commands.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from alfred.brain.memory import MemoryStore
from alfred.config import Settings
from alfred.tools.registry import Tool
from alfred.tools.safety import SafetyTier

logger = logging.getLogger(__name__)

SKILL_FILE = "SKILL.md"
MAX_TEXT_CHARS = 20_000
# Names and descriptions of the skills that are on are in every prompt.
MAX_CATALOG_CHARS = 6_000
_MAX_DESCRIPTION_CHARS = 1_024
_MAX_FILES = 500
_MAX_BYTES = 20_000_000
_REVIEWS_KEY = "skill_reviews"
_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_HEADER_RE = re.compile(r"\A\ufeff?---\s*\n(.*?)\n---\s*(?:\n|\Z)(.*)", re.DOTALL)
_BUILT_IN = "built-in"
BUILT_IN_FOLDER = Path(__file__).resolve().parents[1] / "builtin_skills"


class SkillError(Exception):
    """A skill could not be read, added or turned on, for a reason the user can act on."""


@dataclass
class Skill:
    """One skill folder as it is now."""

    source: str
    folder: Path
    name: str = ""
    description: str = ""
    instructions: str = ""
    # Every file but SKILL.md's own entry included, with its checksum.
    files: dict[str, str] = field(default_factory=dict)
    # Why it can't be used, or "".
    problem: str = ""

    @property
    def id(self) -> str:
        return f"{self.source}/{self.folder.name}"

    @property
    def digest(self) -> str:
        """Identify exactly this content, so what is turned on is what was shown."""
        return hashlib.sha256(json.dumps(self.files, sort_keys=True).encode()).hexdigest()


def _parse_header(text: str) -> dict[str, Any]:
    """Read the YAML header, allowing for the unquoted colons many skills have."""
    try:
        header = yaml.safe_load(text)
    except yaml.YAMLError:
        quoted = re.sub(
            r"^([\w-]+): (?![\"'|>])(.*:.*)$",
            lambda match: f"{match[1]}: {json.dumps(match[2])}",
            text,
            flags=re.MULTILINE,
        )
        try:
            header = yaml.safe_load(quoted)
        except yaml.YAMLError as exc:
            raise SkillError("The header of SKILL.md can't be read.") from exc
    if not isinstance(header, dict):
        raise SkillError("The header of SKILL.md can't be read.")
    return header


def _read_files(folder: Path) -> dict[str, bytes]:
    """Return every file in a skill, refusing links that lead out of it."""
    root = folder.resolve()
    contents: dict[str, bytes] = {}
    total = 0
    for path in sorted(root.rglob("*")):
        if path.name == ".DS_Store" or path.is_dir():
            continue
        if not path.resolve().is_relative_to(root) or not path.is_file():
            raise SkillError("It contains a link to something outside its folder.")
        total += path.stat().st_size
        if len(contents) >= _MAX_FILES or total > _MAX_BYTES:
            raise SkillError("It is too large.")
        contents[path.relative_to(root).as_posix()] = path.read_bytes()
    return contents


def read_skill(source: str, folder: Path) -> tuple[Skill, dict[str, bytes]]:
    """Read a skill folder. Anything wrong with it is described in `problem`."""
    skill = Skill(source=source, folder=folder, name=folder.name)
    contents: dict[str, bytes] = {}
    try:
        contents = _read_files(folder)
        skill.files = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}
        text = contents[SKILL_FILE].decode("utf-8", errors="replace")
        match = _HEADER_RE.match(text.replace("\r\n", "\n"))
        skill.instructions = text
        if match is None:
            raise SkillError("SKILL.md has no header with a name and description.")
        header = _parse_header(match[1])
        skill.instructions = match[2].strip()
        skill.name = str(header.get("name") or folder.name).strip()
        skill.description = " ".join(str(header.get("description") or "").split())[
            :_MAX_DESCRIPTION_CHARS
        ]
        if len(skill.name) > 64 or not _NAME_RE.fullmatch(skill.name):
            raise SkillError("Its name must use only lowercase letters, numbers and hyphens.")
        if not skill.description:
            raise SkillError("It has no description, so Alfred can't tell when to use it.")
    except SkillError as exc:
        skill.problem = str(exc)
    except OSError as exc:
        skill.problem = f"It can't be read: {exc.strerror or exc}"
    return skill, contents


class SkillStore:
    """Finds skills, and remembers which the user has reviewed and turned on."""

    def __init__(self, settings: Settings, memory: MemoryStore) -> None:
        self.settings = settings
        self.memory = memory

    @property
    def own_folder(self) -> Path:
        """Return where skills added to Alfred are kept."""
        return self.settings.resolved_data_dir / "skills"

    def _sources(self) -> list[tuple[str, Path]]:
        """Return the folders to look in. The first skill with a name wins."""
        return [
            ("alfred", self.own_folder),
            ("agents", Path.home() / ".agents" / "skills"),
            ("claude", Path.home() / ".claude" / "skills"),
            (_BUILT_IN, BUILT_IN_FOLDER),
        ]

    def _folders(self) -> list[tuple[str, Path]]:
        found = []
        for source, root in self._sources():
            try:
                children = sorted(root.iterdir()) if root.is_dir() else []
            except OSError:
                continue
            found += [(source, child) for child in children if (child / SKILL_FILE).is_file()]
        return found

    def _reviews(self) -> dict[str, dict[str, Any]]:
        try:
            saved = json.loads(self.memory.get_kv(_REVIEWS_KEY) or "{}")
        except ValueError:
            logger.warning("Ignoring unreadable skill reviews; added skills are off")
            return {}
        return saved if isinstance(saved, dict) else {}

    @staticmethod
    def _is_on(skill: Skill, review: dict[str, Any] | None) -> bool:
        if skill.problem:
            return False
        if skill.source == _BUILT_IN:
            return review is None or bool(review.get("on"))
        return bool(review and review.get("on") and review.get("files") == skill.files)

    def active(self) -> dict[str, Skill]:
        """Return the usable skills by name, checked against what the user reviewed."""
        reviews = self._reviews()
        usable: dict[str, Skill] = {}
        for source, folder in self._folders():
            review = reviews.get(f"{source}/{folder.name}")
            # Skills that are off are not even read.
            if source != _BUILT_IN and not (review and review.get("on")):
                continue
            skill, _contents = read_skill(source, folder)
            if self._is_on(skill, review):
                usable.setdefault(skill.name, skill)
        return usable

    def describe(self) -> list[dict[str, Any]]:
        """Return every skill found, for Settings."""
        reviews = self._reviews()
        used = {name: skill.id for name, skill in self.active().items()}
        shown = []
        for source, folder in self._folders():
            skill, _contents = read_skill(source, folder)
            review = reviews.get(skill.id)
            on = self._is_on(skill, review)
            before = (review or {}).get("files") or {}
            changed = (
                sorted(
                    name
                    for name in before.keys() | skill.files.keys()
                    if before.get(name) != skill.files.get(name)
                )
                if source != _BUILT_IN and review and review.get("on")
                else []
            )
            shown.append(
                {
                    "id": skill.id,
                    "name": skill.name,
                    "description": skill.description,
                    "source": source,
                    "on": on,
                    "problem": skill.problem,
                    "changed": changed,
                    # Another skill with this name is used instead.
                    "hidden": used.get(skill.name, skill.id) != skill.id,
                }
            )
        return shown

    def _find(self, skill_id: str) -> tuple[Skill, dict[str, bytes]]:
        for source, folder in self._folders():
            if f"{source}/{folder.name}" == skill_id:
                return read_skill(source, folder)
        raise SkillError("That skill no longer exists.")

    def review(self, skill_id: str) -> dict[str, Any]:
        """Return everything the user should see before turning a skill on."""
        skill, _contents = self._find(skill_id)
        return {
            "id": skill.id,
            "instructions": skill.instructions,
            "files": [name for name in skill.files if name != SKILL_FILE],
            "folder": str(skill.folder),
            "digest": skill.digest,
            "too_long": len(skill.instructions) > MAX_TEXT_CHARS,
        }

    def folder(self, skill_id: str) -> Path:
        """Return where a skill is kept."""
        return self._find(skill_id)[0].folder

    def set_on(self, skill_id: str, on: bool, digest: str = "") -> None:
        """Turn a skill on or off. Turning it on needs the digest of what was reviewed."""
        skill, _contents = self._find(skill_id)
        if on:
            if skill.problem:
                raise SkillError(skill.problem)
            if digest != skill.digest:
                raise SkillError("This skill has just changed. Please look at it again.")
            others = {name: item for name, item in self.active().items() if name != skill.name}
            if len(catalog([*others.values(), skill])) > MAX_CATALOG_CHARS:
                raise SkillError("Too many skills are on. Turn another one off first.")
        reviews = self._reviews()
        reviews[skill.id] = {"on": on, "files": skill.files}
        self.memory.set_kv(_REVIEWS_KEY, json.dumps(reviews))

    def add(self, folder: Path) -> str:
        """Copy a skill folder in, turned off, and return its ID."""
        if not (folder / SKILL_FILE).is_file():
            raise SkillError("That folder has no SKILL.md file, so it is not a skill.")
        skill, contents = read_skill("alfred", folder)
        if skill.problem:
            raise SkillError(skill.problem)
        target = self.own_folder / skill.name
        if target.exists():
            raise SkillError(f"You already have a skill called {skill.name}.")
        try:
            for name, data in contents.items():
                path = target / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        except OSError as exc:
            shutil.rmtree(target, ignore_errors=True)
            raise SkillError(f"The skill could not be copied: {exc.strerror or exc}") from exc
        return f"alfred/{skill.name}"

    def load(self, name: str, file: str = "") -> dict[str, Any]:
        """Return a usable skill's instructions, or one of its files."""
        skill = self.active().get(name)
        if skill is None:
            raise SkillError(f"There is no skill called {name!r} that is turned on.")
        current, contents = read_skill(skill.source, skill.folder)
        if current.files != skill.files:
            raise SkillError("The skill has just changed, so the user must review it again.")
        if not file:
            result: dict[str, Any] = {"skill": name, "instructions": _cut(skill.instructions)}
            if others := [item for item in skill.files if item != SKILL_FILE]:
                result["folder"] = str(skill.folder)
                result["files"] = others[:100]
            return result
        if file not in contents:
            raise SkillError(f"The skill has no file called {file!r}.")
        try:
            text = contents[file].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SkillError(f"{file} is not a text file.") from exc
        return {"skill": name, "file": file, "content": _cut(text)}


def _cut(text: str) -> str:
    if len(text) <= MAX_TEXT_CHARS:
        return text
    return f"{text[:MAX_TEXT_CHARS]}\n\n[The rest is left out because it is too long.]"


def catalog(skills: list[Skill]) -> str:
    """List skills for the prompt."""
    return "\n".join(f"- {skill.name}: {skill.description}" for skill in skills)


def skills_prompt(skills: dict[str, Skill]) -> str:
    """Return the part of the prompt about skills, or "" if none are on."""
    if not skills:
        return ""
    return (
        "Skills are written instructions for particular tasks. If a request clearly matches one, "
        "call use_skill first, then follow what it says. They don't change what needs approval.\n"
        f"{catalog(list(skills.values()))}"
    )


class SkillToolProvider:
    """Provides the tool that loads a skill's instructions."""

    def __init__(self, store: SkillStore) -> None:
        self.store = store

    def get_tools(self) -> list[Tool]:
        return [
            Tool(
                name="use_skill",
                description="Load the instructions of a skill listed in your prompt.",
                parameters={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "The skill's name."},
                        "file": {
                            "type": "string",
                            "description": "One of its other files, if the instructions ask for it.",
                        },
                    },
                    "required": ["name"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._use_skill,
                # Loaded again if needed, so a skill that was turned off doesn't stay in the chat.
                keep_result=False,
                available=lambda: bool(self.store.active()),
                summary_builder=lambda args: f"Use skill '{args.get('name', '')}'",
            ),
        ]

    def _use_skill(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            return self.store.load(args["name"], str(args.get("file") or ""))
        except SkillError as exc:
            return {"error": str(exc)}
