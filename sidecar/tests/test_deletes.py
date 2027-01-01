"""Tests for which delete commands are refused, and which may run once approved."""

from __future__ import annotations

from pathlib import Path

import pytest

from alfred.config import Settings, load_settings
from alfred.tools.deletes import deletes_files, parse_rm
from alfred.tools.files import FilesToolProvider
from alfred.tools.safety import SafetyGuard


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "home"
    for name in ("Downloads/old", "My Stuff", "Library/Caches/app", ".ssh", "work/dist"):
        (folder / name).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(folder))
    # Otherwise everything here would count as temporary.
    monkeypatch.setenv("TMPDIR", str(tmp_path / "temp"))
    return folder.resolve()


@pytest.fixture
def settings(home: Path) -> Settings:
    loaded = load_settings(Path(__file__).resolve().parents[2] / "config" / "settings.yaml")
    loaded.data_dir = str(home / ".alfred")
    return loaded


@pytest.fixture
def guard(settings: Settings) -> SafetyGuard:
    return SafetyGuard(settings)


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf ~/Downloads",
        "rm -rf ~/Downloads/",
        "rm -r -f ~/Downloads/old",
        "/bin/rm -rf -- ~/Downloads",
        "rm -rf $HOME/Downloads",
        'rm -rf "${HOME}/My Stuff"',
        "rm --recursive --force ~/Downloads",
        "rm -rf ~/Library/Caches/app",
        "rm -rf dist",
        "rm -rf ./dist",
        "rm -rf /tmp/build",
        "rm -rf /Volumes/Backup/old",
        "rm -f ~/Downloads/a.txt",
    ],
)
def test_plain_delete_of_one_folder_may_be_approved(
    guard: SafetyGuard, home: Path, command: str
) -> None:
    assert guard.check_shell_command(command, str(home / "work")) == (True, "")


@pytest.mark.parametrize(
    "command",
    [
        # The home folder and anything above it, in every spelling.
        "rm -rf ~", "rm -rf ~/", "rm -rf -- ~", "rm --recursive ~", "rm -rf ~/.", 'rm -rf "$HOME"',
        "rm -rf ~/Downloads/..", "rm -rf ..", "rm -rf /", "rm -rf //", "rm -rf /Users",
        "rm -rf ~/Downloads ~", "rm -rf dist ~", 'rm -rf "~"',
        # System folders and whole disks.
        "rm -rf /System", "rm -rf /usr/local", "rm -rf /Applications/Alfred.app", "rm -rf /tmp",
        "rm -rf /tmp/../etc", "rm -rf /Volumes/Backup", "rm -rf /System/Volumes/Data/Users",
        # Protected files, and folders holding them.
        "rm -rf ~/.ssh", "rm -rf ~/.SSH", "rm ~/.ssh/id_rsa", "rm -rf ~/Library", "rm -rf ~/library",
        "rm -rf ~/.config", "rm -rf ~/.alfred", "rm -rf ../.ssh",
        "rm -rf '/~/../.ssh'",
        "rm -rf ~/Library/Application\\ Support",
        'rm -rf "$HOME/Library/Application Support/Google/Chrome/Default"',
        # Anything uncertain.
        "rm -rf ~/*", "rm -rf ~/Downloads/*", "rm -rf ~/Down?oads", "rm -rf ~/{a,b}",
        "rm -rf ~/Downloads; ls", "rm -rf ~/Downloads && ls", "ls | rm -rf ~/Downloads",
        "cd / && rm -rf ~/Downloads", "rm -rf ~/Downloads\nls", "rm -rf ~/Downloads &",
        "rm -rf ~/$NAME", "rm -rf ~/$(echo x)", "rm -rf ~/`echo x`", "rm -rf ~root",
        'rm -rf ~/"Downloads"', "rm -rf ~/Downloads > /tmp/log", "rm -rf ~/Downloads ~/work",
        "rm -rf ~/Downloads\u00a0x", "rm -rf ~/Downloads -v", "env rm -rf ~/Downloads",
        "rm -rf ~/Down\\\nloads",
    ],
)
def test_dangerous_or_unclear_delete_is_refused(
    guard: SafetyGuard, home: Path, command: str
) -> None:
    allowed, reason = guard.check_shell_command(command, str(home / "work"))
    assert not allowed
    assert reason


def test_links_are_followed(guard: SafetyGuard, home: Path) -> None:
    (home / "work" / "keys").symlink_to(home / ".ssh")
    (home / "work" / "all").symlink_to(home)
    (home / "work" / "fine").symlink_to(home / "Downloads")
    cwd = str(home / "work")
    assert not guard.check_shell_command("rm -rf keys/", cwd)[0]
    assert not guard.check_shell_command("rm -rf ~/work/all/", cwd)[0]
    assert guard.check_shell_command("rm -rf ~/work/fine/", cwd)[0]


def test_relative_delete_depends_on_the_folder(guard: SafetyGuard, home: Path) -> None:
    assert guard.check_shell_command("rm -rf work", str(home))[0]
    assert not guard.check_shell_command("rm -rf .", str(home))[0]
    assert not guard.check_shell_command("rm -rf bin", "/usr")[0]


def test_terminal_input_cannot_delete_home_paths(guard: SafetyGuard) -> None:
    """The terminal may be connected to another computer, so paths can't be judged."""
    assert not guard.check_shell_command("rm -rf ~/Downloads")[0]
    assert not guard.check_shell_command("rm -rf -- ~")[0]
    assert guard.check_shell_command("rm -rf dist")[0]


def test_user_pattern_still_blocks(settings: Settings, home: Path) -> None:
    settings.safety.blocked_shell_patterns.append(r"\brm\b")
    assert not SafetyGuard(settings).check_shell_command("rm -rf dist", str(home / "work"))[0]


def test_delete_approval_cannot_be_saved(settings: Settings, home: Path) -> None:
    provider = FilesToolProvider(settings, SafetyGuard(settings))
    scope = next(tool for tool in provider.get_tools() if tool.name == "run_shell").approval_scope
    assert scope is not None
    for command in ("rm -rf ~/Downloads", "ls; rm a", "/bin/rm a", "find . -name x -delete", "rmdir a"):
        assert deletes_files(command)
        assert scope({"command": command, "cwd": str(home)}) is None, command
    for command in ("npm run build", "ls form", "docker run --rm x"):
        assert scope({"command": command, "cwd": str(home)}) is not None, command


def test_quoted_words_are_read_as_the_shell_would() -> None:
    parsed = parse_rm("rm -r 'a b' \"c d\"")
    assert parsed is not None
    assert parsed.targets == ("a b", "c d")
    assert parse_rm("rm") is None
    assert parse_rm("rm -rf") is None
    assert parse_rm("rm -rf ''") is None
    assert parse_rm("rm -rf 'unclosed") is None
    assert parse_rm("rm --no-preserve-root -rf x") is None


def test_unquoted_home_with_a_space_is_uncertain(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shell would read it as two targets."""
    monkeypatch.setenv("HOME", "/Users/Jo Smith")
    assert parse_rm("rm -rf $HOME/a") is None
    for command in ('rm -rf "$HOME/a"', "rm -rf ~/a"):
        parsed = parse_rm(command)
        assert parsed is not None
        assert parsed.targets == ("/Users/Jo Smith/a",)
