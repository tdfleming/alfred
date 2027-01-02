"""User-editable settings: validation, ~/.alfred/settings.json, and change tracking.

The file holds only values that differ from the defaults, keyed by dotted name, for example
{"voice.tts_speed": 1.1}. Reading it has no side effects; only SettingsStore changes files.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import tempfile
import threading
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypedDict
from urllib.parse import urlsplit

from pydantic import AfterValidator, Field, TypeAdapter, ValidationError

if TYPE_CHECKING:
    from alfred.config import Settings

logger = logging.getLogger(__name__)

# Stands in for a saved secret. Not ASCII, so it can never be saved as one.
SECRET_MASK = "•" * 8

# Model server settings were saved under this prefix until 0.9.1.
_OLD_LLM_PREFIX = "splash."


def _not_blank(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("must not be blank")
    if "\x00" in cleaned:
        raise ValueError("must not contain null bytes")
    return cleaned


def _optional_path(value: str) -> str:
    return _not_blank(value) if value.strip() else ""


def _spoken(value: str) -> str:
    cleaned = _not_blank(value)
    if not any(ch.isalnum() for ch in cleaned):
        raise ValueError("must contain a letter or number")
    return cleaned


def _server_url(value: str) -> str:
    cleaned = _not_blank(value)
    parts = urlsplit(cleaned)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("must be an http(s) address, such as http://127.0.0.1:8001/v1")
    if parts.username is not None or parts.password is not None:
        raise ValueError("must not contain a username or password")
    _ = parts.port  # raises ValueError if out of range
    return cleaned


def _api_key(value: str) -> str:
    cleaned = value.strip()
    if not all("!" <= ch <= "~" for ch in cleaned):
        raise ValueError("must contain only letters, numbers and symbols, without spaces")
    return cleaned


def _search_folder(value: str) -> str:
    """Accept a folder of documents, but nothing as broad as the disk or home folder."""
    folder = Path(_not_blank(value)).expanduser()
    if not folder.is_absolute():
        raise ValueError("must be a full path")
    folder = folder.resolve(strict=False)
    home = Path.home().resolve()
    if home.is_relative_to(folder):
        raise ValueError("is too broad. Choose a folder inside your home folder")
    if folder.is_relative_to(home):
        parts = folder.relative_to(home).parts
        if parts[0].casefold() == "library" or any(part.startswith(".") for part in parts):
            raise ValueError("holds settings and app data, so it can't be searched")
    return str(folder)


def _one_line(value: str) -> str:
    cleaned = _not_blank(value)
    if not cleaned.isprintable():
        raise ValueError("must be a single line")
    return cleaned


def _regex(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    try:
        re.compile(value)
    except re.error as exc:
        raise ValueError(f"is not a valid pattern: {exc}") from exc
    return value


def _service(value: str) -> str:
    if not re.fullmatch(r"auto|apple|off|mcp:[A-Za-z0-9][A-Za-z0-9._-]{0,47}", value):
        raise ValueError("must be auto, apple, off or mcp: and a server name")
    return value


def _projects(value: dict[str, _CodingProject]) -> dict[str, _CodingProject]:
    for path in value:
        if not os.path.isabs(path) or "\x00" in path:
            raise ValueError("must be listed by full path")
    return {path: project for path, project in value.items() if project}


_Command = Annotated[str, Field(max_length=500), AfterValidator(_one_line)]


class _CodingProject(TypedDict, total=False):
    """What the user saved about one project."""

    agent: Literal["agy", "claude"]
    setup: _Command
    test: _Command
    minutes: Annotated[int, Field(ge=1, le=1_440)]


_Service = Annotated[str, AfterValidator(_service)]
_Text = Annotated[str, Field(max_length=200), AfterValidator(_not_blank)]
_Path = Annotated[str, Field(max_length=1024), AfterValidator(_not_blank)]
_OptionalPath = Annotated[str, Field(max_length=1024), AfterValidator(_optional_path)]
_Spoken = Annotated[str, Field(max_length=40), AfterValidator(_spoken)]


def _number(low: float, high: float) -> Any:
    return Annotated[float, Field(ge=low, le=high, allow_inf_nan=False)]


@dataclass(frozen=True)
class SettingSpec:
    """One setting the user may change, and when a change takes effect."""

    key: str
    value_type: Any
    applies: Literal["now", "next_use", "next_turn", "restart"]
    # Users can add to the default list but not remove from it.
    additive: bool = False
    # Never returned to callers; describe() shows a mask instead.
    secret: bool = False

    def validate(self, value: Any) -> Any:
        """Return the cleaned value or raise ValueError with a readable message."""
        try:
            return TypeAdapter(self.value_type).validate_python(value, strict=True)
        except ValidationError as exc:
            message = exc.errors()[0]["msg"].removeprefix("Value error, ")
            raise ValueError(message) from exc


SETTING_SPECS: dict[str, SettingSpec] = {
    spec.key: spec
    for spec in (
        SettingSpec(
            "persona",
            Annotated[str, Field(max_length=20_000), AfterValidator(_not_blank)],
            "next_turn",
        ),
        SettingSpec("effort_mode", Literal["auto", "low", "high", "xhigh"], "next_turn"),
        SettingSpec(
            "llm.base_url",
            Annotated[str, Field(max_length=500), AfterValidator(_server_url)],
            "next_turn",
        ),
        SettingSpec("llm.model", _Text, "next_turn"),
        SettingSpec(
            "llm.api_key",
            Annotated[str, Field(max_length=500), AfterValidator(_api_key)],
            "next_turn",
            secret=True,
        ),
        SettingSpec("llm.vision", Literal["auto", "supported", "unsupported"], "next_turn"),
        SettingSpec("llm.context_length", Annotated[int, Field(ge=0, le=100_000_000)], "next_turn"),
        SettingSpec("search.service", Literal["firecrawl", "browser"], "next_use"),
        SettingSpec("search.page_scripts", Literal["webkit", "off"], "next_use"),
        SettingSpec(
            "search.api_key",
            Annotated[str, Field(max_length=500), AfterValidator(_api_key)],
            "next_use",
            secret=True,
        ),
        SettingSpec(
            "files.search_folders",
            Annotated[
                list[Annotated[str, Field(max_length=1024), AfterValidator(_search_folder)]],
                Field(max_length=20),
            ],
            "now",
        ),
        SettingSpec("services.mail", _Service, "next_turn"),
        SettingSpec("services.calendar", _Service, "next_turn"),
        SettingSpec(
            "services.hidden_calendars",
            Annotated[list[Annotated[str, Field(max_length=200)]], Field(max_length=500)],
            "next_use",
        ),
        SettingSpec("voice.tts_voice", _Text, "now"),
        SettingSpec("voice.tts_speed", _number(0.75, 1.4), "now"),
        SettingSpec("voice.wake_word", _Spoken, "now"),
        SettingSpec("voice.aliases", Annotated[list[_Spoken], Field(max_length=20)], "now"),
        SettingSpec("voice.wake_sensitivity", Literal["strict", "normal", "relaxed"], "now"),
        SettingSpec("voice.listen_for", Literal["speech", "loudness"], "now"),
        SettingSpec("voice.followup_seconds", _number(1, 60), "next_use"),
        SettingSpec("voice.stt_model", _Text, "restart"),
        SettingSpec(
            "safety.confirm_timeout_seconds", Annotated[int, Field(ge=10, le=600)], "next_use"
        ),
        SettingSpec("safety.denied_path_patterns", list[_Path], "now", additive=True),
        SettingSpec(
            "safety.blocked_shell_patterns",
            list[Annotated[str, Field(max_length=500), AfterValidator(_regex)]],
            "now",
            additive=True,
        ),
        SettingSpec("coding.projects_root", _Path, "next_use"),
        SettingSpec("coding.default_agent", Literal["agy", "claude"], "next_use"),
        SettingSpec("coding.inline_wait_seconds", _number(0, 120), "next_use"),
        SettingSpec("coding.job_timeout_seconds", _number(30, 86_400), "next_use"),
        SettingSpec("coding.agy_binary", _OptionalPath, "next_use"),
        SettingSpec("coding.claude_binary", _OptionalPath, "next_use"),
        SettingSpec("coding.rex_binary", _OptionalPath, "next_use"),
        SettingSpec(
            "coding.projects",
            Annotated[dict[str, _CodingProject], Field(max_length=200), AfterValidator(_projects)],
            "next_use",
        ),
    )
}


class SettingsError(ValueError):
    """A rejected update; `errors` maps each setting to what is wrong with it."""

    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__("; ".join(f"{key} {message}" for key, message in errors.items()))
        self.errors = errors


@dataclass
class UserSettingsFile:
    """Contents of settings.json, split into usable values and problems."""

    raw: dict[str, Any] = field(default_factory=dict)
    values: dict[str, Any] = field(default_factory=dict)
    problems: dict[str, str] = field(default_factory=dict)
    state: Literal["ok", "missing", "corrupt", "unreadable"] = "ok"


def get_value(settings: Settings, key: str) -> Any:
    """Read a dotted setting."""
    target: Any = settings
    for part in key.split("."):
        target = getattr(target, part)
    return target


def set_value(settings: Settings, key: str, value: Any) -> None:
    """Assign a dotted setting in place, so everything sharing the object sees it."""
    *parents, name = key.split(".")
    target: Any = settings
    for part in parents:
        target = getattr(target, part)
    setattr(target, name, copy.deepcopy(value))


def _merge_default(spec: SettingSpec, default: Any, override: Any) -> Any:
    if not spec.additive:
        return override
    return list(dict.fromkeys([*default, *override]))


def _rename_old_keys(saved: dict[str, Any]) -> dict[str, Any]:
    """Return saved settings with old names replaced; a value under the new name wins."""
    renamed = {
        f"llm.{key.removeprefix(_OLD_LLM_PREFIX)}": value
        for key, value in saved.items()
        if key.startswith(_OLD_LLM_PREFIX)
    }
    current = {k: v for k, v in saved.items() if not k.startswith(_OLD_LLM_PREFIX)}
    return {**renamed, **current}


def read_user_settings(path: Path) -> UserSettingsFile:
    """Read settings.json, skipping and reporting anything invalid."""
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return UserSettingsFile(state="missing")
    except OSError as exc:
        logger.warning("Could not read %s: %s", path, exc)
        return UserSettingsFile(
            state="unreadable", problems={"settings.json": f"could not be read: {exc}"}
        )
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        logger.warning("Ignoring %s: not a JSON object", path)
        return UserSettingsFile(
            state="corrupt", problems={"settings.json": "could not be understood and was set aside"}
        )

    parsed = _rename_old_keys(parsed)
    result = UserSettingsFile(raw=parsed)
    for key, value in parsed.items():
        spec = SETTING_SPECS.get(key)
        if spec is None:
            result.problems[key] = "is not a known setting"
            continue
        try:
            result.values[key] = spec.validate(value)
        except ValueError as exc:
            result.problems[key] = str(exc)
    for key, message in result.problems.items():
        logger.warning("Ignoring %s in %s: %s", key, path, message)
    return result


def read_legacy_voice(path: Path) -> dict[str, Any]:
    """Read voice and speed from the voice.json file used before settings.json."""
    if not path.is_file():
        return {}
    try:
        prefs = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Ignoring invalid voice preferences at %s: %s", path, exc)
        return {}
    if not isinstance(prefs, dict):
        return {}
    values: dict[str, Any] = {}
    for key, value in (
        ("voice.tts_voice", prefs.get("tts_voice")),
        ("voice.tts_speed", prefs.get("tts_speed")),
    ):
        if key == "voice.tts_speed" and type(value) in (int, float):
            value = max(0.75, min(1.4, float(value)))
        with suppress(ValueError):
            values[key] = SETTING_SPECS[key].validate(value)
    return values


def apply_user_settings(settings: Settings) -> None:
    """Layer voice.json and then settings.json over settings, without changing either file."""
    saved = read_user_settings(settings.user_settings_path).values
    for key, value in {**read_legacy_voice(settings.voice_prefs_path), **saved}.items():
        default = get_value(settings, key)
        set_value(settings, key, _merge_default(SETTING_SPECS[key], default, value))


class SettingsStore:
    """Validates and saves user changes, and updates the shared Settings object in place."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.path = settings.user_settings_path
        self._lock = threading.Lock()
        self._defaults = settings.defaults_snapshot()
        self._env_keys = settings.environment_keys

        loaded = read_user_settings(self.path)
        self._raw = loaded.raw
        self._values = loaded.values
        self._problems = loaded.problems
        self._writable = loaded.state != "unreadable"
        if loaded.state == "corrupt":
            try:
                os.replace(self.path, self.path.with_name(self.path.name + ".invalid"))
            except OSError as exc:
                logger.warning("Could not set aside %s: %s", self.path, exc)
                self._writable = False
        if self._writable:
            self._migrate_voice()
        for key in self._values:
            if key not in self._env_keys:
                set_value(settings, key, self._effective(key))
        self._running = {
            key: copy.deepcopy(get_value(settings, key))
            for key, spec in SETTING_SPECS.items()
            if spec.applies == "restart"
        }

    def default(self, key: str) -> Any:
        """Return a setting's value before the user's changes."""
        return copy.deepcopy(get_value(self._defaults, key))

    def _effective(self, key: str) -> Any:
        default = self.default(key)
        if key not in self._values:
            return default
        return _merge_default(SETTING_SPECS[key], default, self._values[key])

    def _migrate_voice(self) -> None:
        """Move voice.json into settings.json, keeping the old file under a new name."""
        legacy_path = self.settings.voice_prefs_path
        legacy = read_legacy_voice(legacy_path)
        if not legacy:
            return
        moved = {
            key: value
            for key, value in legacy.items()
            if key not in self._raw and value != self.default(key)
        }
        try:
            if moved:
                self._write({**self._raw, **moved})
            os.replace(legacy_path, legacy_path.with_name(legacy_path.name + ".migrated"))
        except OSError as exc:
            logger.warning("Could not move voice preferences into %s: %s", self.path, exc)
        self._raw.update(moved)
        self._values.update(moved)

    def _write(self, raw: dict[str, Any]) -> None:
        """Atomically replace settings.json; mkstemp creates it readable only by the user."""
        if not self._writable:
            raise OSError(f"{self.path} could not be read, so it was not overwritten")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(raw, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".settings.", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_name, self.path)
        except BaseException:
            with suppress(OSError):
                os.unlink(tmp_name)
            raise

    def _to_override(self, key: str, value: Any) -> Any:
        """Validate a new value and return what to store, or None if it equals the default."""
        if key not in SETTING_SPECS:
            raise ValueError("is not a known setting")
        if key in self._env_keys:
            raise ValueError("is set by an environment variable and cannot be changed here")
        if value is None:
            return None
        spec = SETTING_SPECS[key]
        cleaned = spec.validate(value)
        default = self.default(key)
        if spec.additive:
            if any(item not in cleaned for item in default):
                raise ValueError("must keep every built-in entry")
            return [item for item in dict.fromkeys(cleaned) if item not in default] or None
        return None if cleaned == default else cleaned

    def update(self, changes: dict[str, Any]) -> set[str]:
        """Save changes, where None resets a setting, and return the keys whose value changed.

        Raises SettingsError without saving anything if any change is invalid.
        """
        with self._lock:
            overrides: dict[str, Any] = {}
            errors: dict[str, str] = {}
            for key, value in changes.items():
                try:
                    overrides[key] = self._to_override(key, value)
                except ValueError as exc:
                    errors[key] = str(exc)
            if errors:
                raise SettingsError(errors)

            raw = {key: value for key, value in self._raw.items() if key not in overrides}
            raw.update({key: value for key, value in overrides.items() if value is not None})
            if raw != self._raw:
                self._write(raw)
            self._raw = raw

            changed: set[str] = set()
            for key, value in overrides.items():
                self._problems.pop(key, None)
                self._values.pop(key, None)
                if value is not None:
                    self._values[key] = value
                effective = self._effective(key)
                if effective != get_value(self.settings, key):
                    set_value(self.settings, key, effective)
                    changed.add(key)
            return changed

    def describe(self) -> dict[str, Any]:
        """Return every setting with its value, default, source, and when changes apply."""

        def shown(key: str, value: Any) -> Any:
            return SECRET_MASK if SETTING_SPECS[key].secret and value else copy.deepcopy(value)

        with self._lock:
            entries = {
                key: {
                    "value": shown(key, get_value(self.settings, key)),
                    "default": shown(key, self.default(key)),
                    "source": (
                        "environment"
                        if key in self._env_keys
                        else "user"
                        if key in self._values
                        else "default"
                    ),
                    "applies": spec.applies,
                }
                for key, spec in SETTING_SPECS.items()
            }
            return {
                "settings": entries,
                "restart_required": [
                    key
                    for key, running in self._running.items()
                    if get_value(self.settings, key) != running
                ],
                "problems": dict(self._problems),
            }
