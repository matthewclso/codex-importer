"""A fake machine: Claude Code + Claude desktop sessions, and Codex desktop settings.

It mimics Windows Codex/Claude desktop apps with a WSL distro, the setup this tool was
built for, entirely inside a temporary directory.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest

from codex_importer.engine import Importer
from codex_importer.system import Host, Paths

DISTRO = "TestDistro"
HOST_ID = f"remote-wsl:{DISTRO}"
PROJECTS = [
    {"id": "proj-research", "label": "Research", "remotePath": "/home/alex/research", "hostId": HOST_ID},
    {"id": "proj-website", "label": "Website", "remotePath": "/home/alex/website", "hostId": HOST_ID},
    {"id": "proj-other-host", "label": "Elsewhere", "remotePath": "/srv", "hostId": "remote-ssh:box"},
]


def transcript_lines(sid: str, cwd: str, prompt: str, answer: str, title: str | None = None,
                     when: str = "2026-01-05T10:00:00.000Z") -> list[dict]:
    user_id, asst_id = str(uuid.uuid4()), str(uuid.uuid4())
    common = {"sessionId": sid, "cwd": cwd, "version": "2.1.0", "isSidechain": False, "userType": "external"}
    lines = [
        {**common, "type": "user", "uuid": user_id, "parentUuid": None, "timestamp": when,
         "message": {"role": "user", "content": prompt}},
        {**common, "type": "assistant", "uuid": asst_id, "parentUuid": user_id,
         "timestamp": when.replace("10:00:00", "10:00:05"),
         "message": {"id": f"msg_{asst_id[:8]}", "type": "message", "role": "assistant", "model": "claude-test",
                     "content": [{"type": "text", "text": answer}], "stop_reason": "end_turn",
                     "usage": {"input_tokens": 10, "output_tokens": 5}}},
    ]
    if title:
        lines.append({"type": "custom-title", "customTitle": title, "sessionId": sid})
    return lines


def write_jsonl(path: Path, lines: list[dict], mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


@dataclass
class World:
    root: Path
    home: Path
    claude: Path
    windows: Path
    desktop: Path
    codex_desktop: Path
    ids: dict[str, str]
    apps: dict[str, bool]

    def importer(self) -> Importer:
        paths = Paths.from_env()
        return Importer(paths, Host(paths, running_apps=lambda: dict(self.apps)))

    def desktop_setting(self, key: str):
        con = sqlite3.connect(self.codex_desktop / ".codex-global-state.sqlite")
        row = con.execute("SELECT value FROM settings WHERE scope='global' AND key=?", (key,)).fetchone()
        con.close()
        return json.loads(row[0]) if row else None


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return make_world(tmp_path, monkeypatch.setenv, lambda key: monkeypatch.delenv(key, raising=False))


def make_world(tmp_path: Path, setenv, delenv) -> World:
    """Build the fake machine under tmp_path, pointing the environment at it."""
    home = tmp_path / "home"
    claude = home / ".claude"
    windows = tmp_path / "windows-home"
    desktop = windows / "AppData/Local/Claude-Data/claude_test/claude-code-sessions"
    org_dir = desktop / "acct" / "org"
    codex_desktop = windows / ".codex"
    for d in (home, org_dir, codex_desktop):
        d.mkdir(parents=True)

    for key, value in {
        "HOME": str(home), "WSL_DISTRO_NAME": DISTRO,
        "CODEX_IMPORTER_WINDOWS_HOME": str(windows),
        "CODEX_HOME": str(home / ".codex"), "CODEX_SQLITE_HOME": str(home / ".codex/sqlite"),
        "XDG_STATE_HOME": str(home / ".local/state"), "XDG_CACHE_HOME": str(home / ".cache"),
    }.items():
        setenv(key, value)
    for key in ("CLAUDE_CONFIG_DIR", "CODEX_IMPORTER_CLAUDE_DESKTOP_DIR", "CODEX_IMPORTER_CODEX_DESKTOP_HOME",
                "CODEX_IMPORTER_ANTIGRAVITY_DIR", "CODEX_IMPORTER_ASSUME_APPS_CLOSED"):
        delenv(key)

    now = time.time()
    ids = {name: str(uuid.uuid4()) for name in ("cli", "app_live", "app_hist", "app_hist_prior", "app_win")}
    work = home / "work"                     # sessions ran here; Codex needs the folder to exist
    work.mkdir()
    cwd = str(work)
    proj_dir = claude / "projects" / re.sub(r"[^A-Za-z0-9]", "-", cwd)

    # A plain Claude Code CLI session.
    write_jsonl(proj_dir / f"{ids['cli']}.jsonl",
                transcript_lines(ids["cli"], cwd, "Refactor the billing module", "Done.", "Billing refactor"),
                now - 3600)
    # A Claude desktop session whose transcript still lives in WSL.
    write_jsonl(proj_dir / f"{ids['app_live']}.jsonl",
                transcript_lines(ids["app_live"], cwd, "Plan the data pipeline", "Here is a plan.",
                                 "Data pipeline plan"), now - 7200)
    (claude / "file-history" / ids["app_live"]).mkdir(parents=True)
    # A Claude desktop session that is history-only: transcripts mirrored on Windows.
    mirror = windows / ".claude/projects"
    write_jsonl(mirror / f"ssh-{ids['app_hist']}" / f"{ids['app_hist']}.jsonl",
                transcript_lines(ids["app_hist"], cwd, "Explain the order book", "Sure.", "Order Book Basics"),
                now - 86400 * 3)
    write_jsonl(mirror / f"ssh-{ids['app_hist']}" / "agent-a1.jsonl", [{"type": "user", "message": {}}])
    write_jsonl(mirror / f"ssh-{ids['app_hist_prior']}" / f"{ids['app_hist_prior']}.jsonl",
                transcript_lines(ids["app_hist_prior"], cwd, "Explain the order book", "Sure."))

    def meta(local_id: str, title: str, last: float, **extra) -> None:
        data = {"sessionId": local_id, "cwd": cwd, "title": title, "isArchived": False,
                "createdAt": int((last - 600) * 1000), "lastActivityAt": int(last * 1000),
                "wslConfig": {"distro": DISTRO}, **extra}
        (org_dir / f"{local_id}.json").write_text(json.dumps(data))

    meta("local_live", "Data pipeline plan", now - 7200, cliSessionId=ids["app_live"])
    meta("local_hist", "Order book basics", now - 86400 * 3, historyOnlyCliSessionId=ids["app_hist"],
         priorRemoteCliSessionIds=[ids["app_hist_prior"], ids["app_hist"]])
    meta("local_archived", "Old experiment", now - 86400 * 30, historyOnlyCliSessionId=ids["app_hist_prior"],
         isArchived=True)
    # A session that ran on Windows itself: not importable from WSL.
    (org_dir / "local_win.json").write_text(json.dumps({
        "sessionId": "local_win", "cwd": "C:\\work", "title": "Windows session",
        "lastActivityAt": int(now * 1000), "cliSessionId": ids["app_win"]}))

    con = sqlite3.connect(codex_desktop / ".codex-global-state.sqlite")
    con.execute("CREATE TABLE settings (scope TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, "
                "PRIMARY KEY (scope, key)) WITHOUT ROWID")
    for key, value in {"remote-projects": PROJECTS, "project-order": ["proj-website", "proj-research"],
                       "thread-project-assignments": {"existing": {"projectKind": "remote", "projectId": "x",
                                                                   "hostId": HOST_ID}},
                       "projectless-thread-ids": ["keep-me"]}.items():
        con.execute("INSERT INTO settings VALUES ('global', ?, ?)", (key, json.dumps(value)))
    con.commit()
    con.close()

    return World(tmp_path, home, claude, windows, desktop, codex_desktop, ids, {"codex": False, "claude": False})
