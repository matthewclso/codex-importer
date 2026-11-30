"""Codex: its app-server (which does the importing) and its projects."""

from __future__ import annotations

import datetime as dt
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import __version__
from .system import Fail, Host, Paths, setting


class RpcError(Exception):
    def __init__(self, error: dict):
        self.code = error.get("code")
        self.message = str(error.get("message", error))
        super().__init__(f"{self.message} (code {self.code})")


def codex_bin() -> str:
    found = setting("CODEX_BIN") or shutil.which("codex")
    if not found:
        raise Fail("The Codex CLI (`codex`) is not installed or not on PATH. "
                   "Install it from https://github.com/openai/codex, or set CODEX_IMPORTER_CODEX_BIN.")
    return found


class AppServer:
    """A private `codex app-server`, spoken to over stdio with JSON-RPC."""

    def __init__(self, paths: Paths, home: Path | None = None):
        for d in (paths.logs, paths.codex_home, paths.codex_sqlite_home):
            d.mkdir(parents=True, exist_ok=True)
        self.log_path = paths.logs / f"app-server-{dt.datetime.now():%Y%m%d-%H%M%S}.log"
        env = dict(os.environ)
        env.pop("CLAUDE_CONFIG_DIR", None)
        env.update(CODEX_HOME=str(paths.codex_home), CODEX_SQLITE_HOME=str(paths.codex_sqlite_home))
        if home:
            env["HOME"] = str(home)  # where Codex's importer looks for ~/.claude/projects
        self._log = open(self.log_path, "w")
        try:
            self.proc = subprocess.Popen(
                [codex_bin(), "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=self._log, text=True, bufsize=1, env=env, cwd=str(paths.home),
            )
        except OSError as e:
            self._log.close()
            raise Fail(f"Could not start the Codex app-server: {e}") from e
        self._queue: queue.Queue = queue.Queue()
        self._backlog: list[dict] = []
        self._next_id = 0
        threading.Thread(target=self._pump, daemon=True).start()
        try:
            self.request("initialize", {
                "clientInfo": {"name": "codex-importer", "title": "Codex Importer", "version": __version__},
                "capabilities": {"experimentalApi": True, "requestAttestation": False},
            }, timeout=60)
            self._send({"jsonrpc": "2.0", "method": "initialized"})
        except BaseException:
            self.close()
            raise

    def _pump(self) -> None:
        assert self.proc.stdout
        for line in self.proc.stdout:
            try:
                self._queue.put(json.loads(line))
            except ValueError:
                pass
        self._queue.put(None)

    def _send(self, msg: dict) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def _next(self, timeout: float) -> dict:
        try:
            msg = self._queue.get(timeout=max(0.1, timeout))
        except queue.Empty:
            raise TimeoutError from None
        if msg is None:
            raise Fail(f"The Codex app-server stopped unexpectedly; see {self.log_path}")
        if "method" in msg and "id" in msg:  # a request for us; we serve none
            self._send({"jsonrpc": "2.0", "id": msg["id"],
                        "error": {"code": -32601, "message": "not supported by codex-importer"}})
            return {}
        return msg

    def request(self, method: str, params: dict | None = None, timeout: float = 120):
        self._next_id += 1
        rid = self._next_id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            try:
                msg = self._next(deadline - time.monotonic())
            except TimeoutError:
                raise Fail(f"The Codex app-server did not answer {method} within {timeout:.0f}s") from None
            if msg.get("id") == rid and "method" not in msg:
                if "error" in msg:
                    raise RpcError(msg["error"])
                return msg.get("result")
            if msg:
                self._backlog.append(msg)

    def wait_for(self, method: str, match: Callable[[dict], bool], timeout: float,
                 on_other: Callable[[dict], bool] | None = None) -> dict:
        """Wait for notification `method` whose params satisfy `match`.

        `on_other` sees every other notification; returning True (progress) resets the timeout.
        """
        for msg in list(self._backlog):
            if msg.get("method") == method and match(msg.get("params") or {}):
                self._backlog.remove(msg)
                return msg["params"]
        deadline = time.monotonic() + timeout
        while True:
            try:
                msg = self._next(deadline - time.monotonic())
            except TimeoutError:
                raise Fail(f"Timed out waiting for Codex ({method}); see {self.log_path}") from None
            if msg.get("method") == method and match(msg.get("params") or {}):
                return msg["params"]
            if on_other and msg.get("method") and on_other(msg):
                deadline = time.monotonic() + timeout

    def thread_exists(self, thread_id: str) -> bool:
        try:
            self.request("thread/read", {"threadId": thread_id, "includeTurns": False})
            return True
        except RpcError as e:
            if re.search(r"not (loaded|found)|no such|unknown thread", e.message, re.I):
                return False
            raise

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
        self._log.close()

    def __enter__(self) -> AppServer:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


@dataclass(frozen=True)
class Project:
    """A Codex project a thread can be filed into.

    kind "desktop": a Codex desktop project on a WSL host. The desktop app owns these, so
    filing threads into one is written to its settings while it is closed.
    kind "server": a project in Codex's app-server, filed immediately through its API.
    """

    id: str
    name: str
    path: str
    kind: str
    host_id: str = ""

    @property
    def needs_codex_closed(self) -> bool:
        return self.kind == "desktop"

    def as_json(self) -> dict:
        return {"id": self.id, "name": self.name, "path": self.path, "kind": self.kind, "host_id": self.host_id}


class DesktopState:
    """The Codex desktop app's settings database (where it records which project a thread is in)."""

    def __init__(self, path: Path):
        self.path = path

    def _read(self, con: sqlite3.Connection, key: str, default):
        row = con.execute("SELECT value FROM settings WHERE scope = 'global' AND key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def get(self, key: str, default):
        uri = "file:" + urllib.parse.quote(str(self.path)) + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=15)
        try:
            return self._read(con, key, default)
        finally:
            con.close()

    def remote_projects(self, host_id: str) -> list[Project]:
        projects = [
            Project(p["id"], p.get("label") or p.get("remotePath") or p["id"], p.get("remotePath") or "",
                    "desktop", host_id)
            for p in self.get("remote-projects", [])
            if isinstance(p, dict) and p.get("id") and p.get("hostId") == host_id
        ]
        order = {pid: i for i, pid in enumerate(self.get("project-order", []))}
        return sorted(projects, key=lambda p: (order.get(p.id, len(order)), p.name.lower()))

    def assign(self, items: list[dict]) -> Path:
        """File threads into desktop projects. Codex desktop must not be running.

        Returns the path of the backup taken first.
        """
        backup = self.path.with_name(f"{self.path.name}.codex-importer-{dt.datetime.now():%Y%m%d-%H%M%S}.bak")
        shutil.copy2(self.path, backup)
        con = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            assignments = self._read(con, "thread-project-assignments", {})
            hosts = self._read(con, "thread-project-membership-host-ids", {})
            projectless = self._read(con, "projectless-thread-ids", [])
            for it in items:
                assignments[it["thread_id"]] = {"projectKind": "remote", "projectId": it["project_id"],
                                                "hostId": it["host_id"]}
                hosts[it["thread_id"]] = it["host_id"]
            filed = {it["thread_id"] for it in items}
            projectless = [t for t in projectless if t not in filed]
            for key, value in (("thread-project-assignments", assignments),
                               ("thread-project-membership-host-ids", hosts),
                               ("projectless-thread-ids", projectless)):
                con.execute(
                    "INSERT INTO settings VALUES ('global', ?, ?) "
                    "ON CONFLICT(scope, key) DO UPDATE SET value = excluded.value",
                    (key, json.dumps(value, separators=(",", ":"), ensure_ascii=False)),
                )
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()
        return backup


def list_projects(paths: Paths, host: Host) -> list[Project]:
    """The Codex projects that imported threads can be filed into."""
    if host.kind == "wsl" and host.wsl_host_id:
        state_path = host.codex_desktop_state()
        if state_path:
            remote = DesktopState(state_path).remote_projects(host.wsl_host_id)
            if remote:
                return remote
    with AppServer(paths) as srv:
        out, cursor = [], None
        while True:
            page = srv.request("project/list", {"cursor": cursor, "limit": 100})
            for p in page.get("data", []):
                roots = p.get("roots") or []
                out.append(Project(p["id"], p.get("name") or p["id"],
                                   roots[0].get("path", "") if roots else "", "server"))
            cursor = page.get("nextCursor")
            if not cursor:
                return out
