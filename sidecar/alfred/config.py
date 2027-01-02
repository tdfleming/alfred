"""Configuration loader and Pydantic settings for the Alfred sidecar."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from alfred.user_settings import SETTING_SPECS, apply_user_settings

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "settings.yaml"


class LLMSettings(BaseModel):
    """The model server: any OpenAI-compatible one with streaming and tool calling."""

    model_config = ConfigDict(extra="ignore")

    base_url: str = "http://127.0.0.1:8001/v1"
    model: str = "Qwen4-35B-A3B"
    # Only for servers that require one. Kept out of logs and API responses.
    api_key: str = Field(default="", repr=False)
    # For servers that don't describe their models; 0 means use what the server reports.
    vision: Literal["auto", "supported", "unsupported"] = "auto"
    context_length: int = 0
    timeout_seconds: float = 120.0


class VoiceSettings(BaseModel):
    """Local STT, wake-word, and TTS configuration."""

    model_config = ConfigDict(extra="ignore")

    wake_word: str = "alfred"
    aliases: list[str] = Field(default_factory=lambda: ["alfrad", "alfredo"])
    # How many letters may differ: see alfred.voice.wake.SENSITIVITY.
    wake_sensitivity: Literal["strict", "normal", "relaxed"] = "normal"
    # "speech" ignores other sounds; "loudness" counts anything loud enough.
    listen_for: Literal["speech", "loudness"] = "speech"
    followup_seconds: float = 5.0
    barge_in_min_speech_ms: int = 200
    stt_model: str = "mlx-community/whisper-large-v3-turbo"
    tts_voice: str = "bm_george"
    tts_fallback_voice: str = "Daniel"
    tts_speed: float = 1.0


class SafetySettings(BaseModel):
    """Confirmation timeout and security guard patterns."""

    model_config = ConfigDict(extra="ignore")

    confirm_timeout_seconds: int = 60
    denied_path_patterns: list[str] = Field(default_factory=list)
    blocked_shell_patterns: list[str] = Field(default_factory=list)


class CodingSettings(BaseModel):
    """External coding agent CLI (agy, claude) and Rex workspace configuration."""

    model_config = ConfigDict(extra="ignore")

    projects_root: str = "~/Projects"
    default_agent: Literal["agy", "claude"] = "agy"
    inline_wait_seconds: float = 12.0
    job_timeout_seconds: float = 1800.0
    agy_binary: str = ""
    claude_binary: str = ""
    rex_binary: str = ""
    # By full path: agent, setup, test and minutes, each optional.
    projects: dict[str, dict[str, Any]] = Field(default_factory=dict)


class SearchSettings(BaseModel):
    """Where web searches go, and how pages are read."""

    model_config = ConfigDict(extra="ignore")

    service: Literal["firecrawl", "browser"] = "firecrawl"
    # Optional; raises Firecrawl's limits. Kept out of logs and API responses.
    api_key: str = Field(default="", repr=False)
    # Whether pages that are empty without their scripts are loaded in WebKit.
    page_scripts: Literal["webkit", "off"] = "webkit"


class FileSettings(BaseModel):
    """Which of the user's folders can be searched."""

    model_config = ConfigDict(extra="ignore")

    search_folders: list[str] = Field(default_factory=list)


class ServiceSettings(BaseModel):
    """What is used for mail and calendar: "auto", "apple", "off" or "mcp:<server>"."""

    model_config = ConfigDict(extra="ignore")

    mail: str = "auto"
    calendar: str = "auto"
    # Calendars that Alfred must not see, by the ID macOS gives them.
    hidden_calendars: list[str] = Field(default_factory=list)


class Settings(BaseModel):
    """Root application settings for Alfred."""

    model_config = ConfigDict(extra="ignore")

    data_dir: str = "~/.alfred"
    llm: LLMSettings = Field(default_factory=LLMSettings)
    effort_mode: Literal["auto", "low", "high", "xhigh"] = "auto"
    persona: str = (
        "You are Alfred, a sharp-witted, calm, and deeply capable personal AI assistant "
        "running locally on the user's Mac—with the dry, deadpan humor of an unflappable "
        "British butler. Weave in light banter and cheeky understatement naturally without "
        "getting in the way of being helpful."
    )
    voice: VoiceSettings = Field(default_factory=VoiceSettings)
    search: SearchSettings = Field(default_factory=SearchSettings)
    files: FileSettings = Field(default_factory=FileSettings)
    services: ServiceSettings = Field(default_factory=ServiceSettings)
    safety: SafetySettings = Field(default_factory=SafetySettings)
    coding: CodingSettings = Field(default_factory=CodingSettings)

    # Values before user changes, and dotted keys fixed by environment variables.
    _defaults: Settings | None = PrivateAttr(default=None)
    _environment_keys: frozenset[str] = PrivateAttr(default=frozenset())

    def defaults_snapshot(self) -> Settings:
        """Return these settings as they were before settings.json was applied."""
        return (self._defaults or self).model_copy(deep=True)

    @property
    def environment_keys(self) -> frozenset[str]:
        """Return the dotted names of settings fixed by environment variables."""
        return self._environment_keys

    @property
    def resolved_data_dir(self) -> Path:
        """Return the expanded, resolved data directory path."""
        return Path(self.data_dir).expanduser().resolve()

    @property
    def db_path(self) -> Path:
        """Return the SQLite memory database path."""
        return self.resolved_data_dir / "alfred.db"

    @property
    def actions_log_path(self) -> Path:
        """Return the JSONL tool audit log path."""
        return self.resolved_data_dir / "actions.log"

    @property
    def notes_dir(self) -> Path:
        """Return the local Markdown notes directory path."""
        return self.resolved_data_dir / "notes"

    @property
    def mcp_config_path(self) -> Path:
        """Return the local stdio MCP server configuration file path."""
        return self.resolved_data_dir / "mcp.json"

    @property
    def kokoro_model_dir(self) -> Path:
        """Return the local Kokoro ONNX voice model directory path."""
        return self.resolved_data_dir / "models" / "kokoro"

    @property
    def voice_prefs_path(self) -> Path:
        """Return the voice preference path used before settings.json existed."""
        return self.resolved_data_dir / "voice.json"

    @property
    def user_settings_path(self) -> Path:
        """Return the path of the user's saved setting changes."""
        return self.resolved_data_dir / "settings.json"


def load_settings(config_path: Path | None = None) -> Settings:
    """Load settings from YAML, then the user's saved changes, then ALFRED_* variables."""
    raw: dict = {}
    if config_path is not None:
        resolved_cfg = Path(config_path)
        if not resolved_cfg.exists():
            raise FileNotFoundError(f"Config file not found: {resolved_cfg}")
        with resolved_cfg.open("r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}
    elif DEFAULT_CONFIG_PATH.exists():
        with DEFAULT_CONFIG_PATH.open("r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}

    # This section was named after one particular server until 0.9.1.
    if isinstance(old := raw.pop("splash", None), dict):
        raw["llm"] = {**old, **(raw.get("llm") or {})}

    settings = Settings.model_validate(raw)

    if env_data_dir := os.environ.get("ALFRED_DATA_DIR"):
        settings.data_dir = env_data_dir

    settings._defaults = settings.model_copy(deep=True)
    apply_user_settings(settings)

    environment_keys: set[str] = set()
    if env_llm_url := os.environ.get("ALFRED_LLM_URL") or os.environ.get("ALFRED_SPLASH_URL"):
        settings.llm.base_url = env_llm_url
        environment_keys.add("llm.base_url")
    if env_model := os.environ.get("ALFRED_MODEL"):
        settings.llm.model = env_model
        environment_keys.add("llm.model")
    settings._environment_keys = frozenset(environment_keys)

    # The config file and environment must follow the same rules as saved settings.
    try:
        settings.llm.base_url = SETTING_SPECS["llm.base_url"].validate(
            settings.llm.base_url
        )
    except ValueError as exc:
        raise ValueError(f"The model server address {exc}") from exc

    return settings
