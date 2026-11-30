"""Where things live on this machine, and whether the desktop apps are running."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

APP_NAME = "codex-importer"
GLOBAL_STATE_FILE = ".codex-global-state.sqlite"


class Fail(Exception):
    """An error shown to the user without a traceback."""


def setting(name: str) -> str | None:
    """An optional CODEX_IMPORTER_* environment override."""
    return os.environ.get(f"CODEX_IMPORTER_{name}") or None


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as e:
        raise Fail(f"Cannot read {path}: {e}") from e


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


@dataclass(frozen=True)
class Paths:
    home: Path
    claude_dir: Path           # Claude Code's data directory (~/.claude)
    codex_home: Path           # Codex's data directory (~/.codex)
    codex_sqlite_home: Path    # where Codex keeps its state databases
    state_dir: Path            # this tool's own state
    cache_dir: Path

    @classmethod
    def from_env(cls) -> Paths:
        home = Path.home()
        codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex")
        return cls(
            home=home,
            claude_dir=Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude"),
            codex_home=codex_home,
            codex_sqlite_home=_codex_sqlite_home(home, codex_home),
            state_dir=Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state") / APP_NAME,
            cache_dir=Path(os.environ.get("XDG_CACHE_HOME") or home / ".cache") / APP_NAME,
        )

    @property
    def ledger(self) -> Path:
        return self.state_dir / "imports.json"

    @property
    def pending(self) -> Path:
        return self.state_dir / "pending-assignments.json"

    @property
    def trash(self) -> Path:
        return self.state_dir / "trash"

    @property
    def logs(self) -> Path:
        return self.state_dir / "logs"


def _codex_sqlite_home(home: Path, codex_home: Path) -> Path:
    if os.environ.get("CODEX_SQLITE_HOME"):
        return Path(os.environ["CODEX_SQLITE_HOME"])
    try:
        import tomllib

        with open(codex_home / "config.toml", "rb") as f:
            configured = tomllib.load(f).get("sqlite_home")
        if configured:
            return Path(configured).expanduser()
    except (ImportError, OSError, ValueError):
        pass
    return home / ".codex" / "sqlite"


RunningCheck = Callable[[], "dict[str, bool] | None"]


class Host:
    """The platform we run on, and where the Claude and Codex desktop apps keep data.

    kind is "wsl" (Linux inside WSL, with the desktop apps on Windows), "macos" or "linux".
    """

    def __init__(self, paths: Paths, running_apps: RunningCheck | None = None):
        self.paths = paths
        self.distro = os.environ.get("WSL_DISTRO_NAME") or None
        if self.distro:
            self.kind = "wsl"
        elif sys.platform == "darwin":
            self.kind = "macos"
        else:
            self.kind = "linux"
        self._running_override = running_apps

    @property
    def wsl_host_id(self) -> str | None:
        """How Codex desktop names this WSL distro as a host."""
        return f"remote-wsl:{self.distro}" if self.distro else None

    @cached_property
    def windows_home(self) -> Path | None:
        override = setting("WINDOWS_HOME")
        if override:
            return Path(override)
        if self.kind != "wsl":
            return None
        try:
            out = subprocess.run(
                ["cmd.exe", "/d", "/c", "echo", "%USERPROFILE%"],
                cwd="/mnt/c", capture_output=True, text=True, timeout=30,
            ).stdout.strip()
            if out and "%" not in out:
                conv = subprocess.run(["wslpath", "-u", out], capture_output=True, text=True, timeout=10)
                if conv.returncode == 0 and conv.stdout.strip():
                    return Path(conv.stdout.strip())
        except (OSError, subprocess.TimeoutExpired):
            pass
        return None

    def claude_desktop_dirs(self) -> list[Path]:
        """Directories where the Claude desktop app keeps its Claude Code session list."""
        override = setting("CLAUDE_DESKTOP_DIR")
        if override:
            return [Path(override)]
        if self.kind == "wsl":
            win = self.windows_home
            if not win:
                return []
            local, roaming = win / "AppData/Local", win / "AppData/Roaming"
            roots = [
                *local.glob("Claude-Data/*/claude-code-sessions"),   # Microsoft Store build
                roaming / "Claude/claude-code-sessions",              # installer build
                *local.glob("Packages/Claude_*/LocalCache/Roaming/Claude/claude-code-sessions"),
            ]
        elif self.kind == "macos":
            roots = [self.paths.home / "Library/Application Support/Claude/claude-code-sessions"]
        else:
            roots = [self.paths.home / ".config/Claude/claude-code-sessions"]
        return [r for r in roots if r.is_dir()]

    def claude_mirror_dir(self) -> Path | None:
        """Where Claude desktop on Windows mirrors transcripts of sessions it ran in WSL."""
        if self.kind == "wsl" and self.windows_home:
            return self.windows_home / ".claude/projects"
        return None

    def codex_desktop_state(self) -> Path | None:
        """The Codex desktop app's settings database, if it exists."""
        override = setting("CODEX_DESKTOP_HOME")
        if override:
            base: Path | None = Path(override)
        elif self.kind == "wsl":
            base = self.windows_home / ".codex" if self.windows_home else None
        else:
            base = self.paths.codex_home
        path = base / GLOBAL_STATE_FILE if base else None
        return path if path and path.is_file() else None

    def running_apps(self) -> dict[str, bool] | None:
        """{"codex": bool, "claude": bool} for the desktop apps, or None when unknown."""
        if self._running_override:
            return self._running_override()
        if setting("ASSUME_APPS_CLOSED") == "1":
            return {"codex": False, "claude": False}
        if self.kind == "wsl":
            return _windows_running_apps()
        if self.kind == "macos":
            return {
                "codex": _pgrep("Codex.app/Contents/MacOS/"),
                "claude": _pgrep("Claude.app/Contents/MacOS/Claude"),
            }
        return None


def _windows_running_apps() -> dict[str, bool] | None:
    script = (
        "$p = Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path }; "
        # Only the main app executables: they own the state, helpers may linger after quit.
        "'codex=' + @($p | Where-Object { $_.Path -like '*\\OpenAI.Codex_*\\app\\ChatGPT.exe' "
        "-or $_.Path -like '*\\OpenAI.Codex_*\\app\\Codex.exe' }).Count; "
        "'claude=' + @($p | Where-Object { $_.Path -like '*\\Claude_*\\app\\claude.exe' "
        "-or $_.Path -like '*\\AnthropicClaude\\app-*\\claude.exe' }).Count"
    )
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            cwd="/mnt/c", capture_output=True, text=True, timeout=60,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    found = dict(re.findall(r"(codex|claude)=(\d+)", out))
    if len(found) != 2:
        return None
    return {k: int(v) > 0 for k, v in found.items()}


def _pgrep(pattern: str) -> bool:
    try:
        return subprocess.run(["pgrep", "-f", pattern], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
