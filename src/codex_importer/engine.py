"""The import itself: staging transcripts, running Codex's importer, filing, cleaning up."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import antigravity
from .claude import discover_sessions
from .cloud import CloudBridge, write_transcript
from .codex import AppServer, DesktopState, Project, RpcError, list_projects
from .sessions import Session
from .system import Fail, Host, Paths, read_json, write_json
from .trash import TrashEntry, restore_entry, trash_entries, trash_session

Progress = Callable[[str, int, int], None]


@dataclass
class PlanItem:
    session: Session
    project: Project | None = None
    delete: bool = False
    # filled in by the import
    thread_id: str | None = None
    status: str = "pending"        # imported | already in Codex | failed
    detail: str = ""
    trashed: Path | None = None
    staged: Path | None = None
    codex_title: str | None = None

    @property
    def ok(self) -> bool:
        return self.thread_id is not None


@dataclass
class Report:
    items: list[PlanItem]
    filing: str = "none"           # none | filed | queued | failed
    filing_detail: str = ""
    claude_open: bool = False
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(it.ok and (not it.delete or it.trashed) for it in self.items) and self.filing != "failed"


class Importer:
    """Everything the CLI and the terminal UI do, in one place."""

    def __init__(self, paths: Paths | None = None, host: Host | None = None):
        self.paths = paths or Paths.from_env()
        self.host = host or Host(self.paths)
        self._sessions: list[Session] | None = None
        self._projects: list[Project] | None = None
        self.cloud: CloudBridge | None = None
        self.antigravity_cloud: antigravity.AntigravityCloud | None = None

    # ------------------------------------------------------------ reading state

    @property
    def sessions(self) -> list[Session]:
        if self._sessions is None:
            self._sessions = discover_sessions(self.paths, self.host)
            self._sessions.extend(antigravity.discover(self.host))
            for connection in (self.cloud, self.antigravity_cloud):
                if connection:
                    self._sessions.extend(connection.sessions)
            self._sessions.sort(key=lambda s: s.last_active, reverse=True)
        return self._sessions

    @property
    def projects(self) -> list[Project]:
        if self._projects is None:
            try:
                self._projects = list_projects(self.paths, self.host)
            except (Fail, RpcError):
                self._projects = []
        return self._projects

    def refresh(self) -> None:
        self._sessions = None

    def connect_antigravity(self) -> None:
        self.antigravity_cloud = antigravity.AntigravityCloud(self.host)
        self.refresh()

    def disconnect_cloud(self) -> None:
        if self.cloud:
            self.cloud.close()
            self.cloud = None
            self.refresh()

    def resolve_project(self, spec: str | None) -> Project | None:
        if spec is None or spec.strip().lower() in ("", "none", "-"):
            return None
        s = spec.strip().lower()
        hits = [p for p in self.projects if s in (p.id.lower(), p.name.lower())]
        if len(hits) == 1:
            return hits[0]
        names = ", ".join(p.name for p in self.projects) or "none found"
        if not hits:
            raise Fail(f"No Codex project named {spec!r} (projects: {names}).")
        raise Fail(f"{spec!r} matches several Codex projects; use its id (see `codex-importer projects`).")

    def ledger(self) -> list[dict]:
        return read_json(self.paths.ledger, {}).get("imports", [])

    def imported_as(self, session: Session) -> dict | None:
        """The newest ledger record for a session (it may since have been deleted in Codex)."""
        for rec in reversed(self.ledger()):
            if rec.get("session_key") == session.key or set(rec.get("claude_session_ids", [])) & set(session.cli_ids):
                return rec
        return None

    def pending(self) -> list[dict]:
        """Imported threads waiting to be filed into Codex desktop projects."""
        return read_json(self.paths.pending, [])

    def codex_open(self) -> bool | None:
        apps = self.host.running_apps()
        return None if apps is None else apps["codex"]

    def claude_open(self) -> bool | None:
        apps = self.host.running_apps()
        return None if apps is None else apps["claude"]

    # --------------------------------------------------------------- importing

    def _known_threads(self, session: Session) -> list[str]:
        ids = [r["thread_id"] for r in self.ledger()
               if r.get("session_key") == session.key or set(r.get("claude_session_ids", [])) & set(session.cli_ids)]
        records = read_json(self.paths.codex_home / "external_agent_session_imports.json", {}).get("records", [])
        ids += [r["imported_thread_id"] for r in records
                if Path(r.get("source_path", "")).stem in (session.cli_ids or [session.primary]) and r.get("imported_thread_id")]
        return list(dict.fromkeys(reversed(ids)))

    def _stage(self, it: PlanItem, stage_home: Path) -> None:
        """Prepare one transcript where Codex looks for it, under a private HOME."""
        s = it.session
        dest = stage_home / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", s.cwd) / f"{s.primary}.jsonl"
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            if s.antigravity_id:
                antigravity.write_transcript(s, self.antigravity_cloud, dest)
            elif s.cloud_id:
                if not self.cloud:
                    raise Fail("Connect Claude Cloud before importing.")
                write_transcript(s, self.cloud.pages(s.cloud_id), dest)
            else:
                assert s.transcript
                shutil.copyfile(s.transcript, dest)  # fresh mtime for Codex's recency window
        except (Fail, OSError) as e:
            dest.unlink(missing_ok=True)
            it.status, it.detail = "failed", str(e)
            return
        # Codex names the thread after the transcript's latest custom-title record. Add one
        # with the title shown in the source app (to this private copy only): renaming the thread
        # afterwards would make Codex reset its created and updated times.
        with open(dest, "rb+") as f:
            needs_newline = False
            if f.seek(0, os.SEEK_END) > 0:
                f.seek(-1, os.SEEK_END)
                needs_newline = f.read(1) != b"\n"
            record = {"type": "custom-title", "customTitle": s.title, "sessionId": s.primary}
            f.write((b"\n" if needs_newline else b"") + json.dumps(record, ensure_ascii=False).encode() + b"\n")
        it.staged = dest
        if s.cloud_id or s.antigravity_id:
            return
        src_dir = s.transcript.parent
        if src_dir.name == f"ssh-{s.primary}":  # Claude desktop's Windows mirror of a WSL session
            agents = sorted(src_dir.glob("agent-*"))
            if agents:
                sub = dest.parent / s.primary / "subagents"
                sub.mkdir(parents=True, exist_ok=True)
                for a in agents:
                    shutil.copyfile(a, sub / a.name)
        elif (src_dir / s.primary).is_dir():
            shutil.copytree(src_dir / s.primary, dest.parent / s.primary, dirs_exist_ok=True)

    def run(self, plan: list[PlanItem], *, force: bool = False,
            progress: Progress | None = None) -> Report:
        """Import, file into projects, then keep or trash each local session."""
        say = progress or (lambda msg, done, total: None)
        report = Report(plan)
        for it in plan:
            if it.session.cloud_id:
                it.delete = False
            if it.session.cloud_id or (it.session.antigravity_id and (it.project or not it.session.cwd)):
                cwd = it.project.path if it.project else str(self.paths.home)
                it.session = replace(it.session, cwd=cwd)
            if not it.session.importable:
                it.status, it.detail = "failed", "its transcript was not found"
            elif not it.session.cwd or not Path(it.session.cwd).is_dir():
                it.status, it.detail = "failed", (f"its folder {it.session.cwd} no longer exists, and Codex only "
                                                  "imports sessions whose folder exists")
        todo_all = [it for it in plan if it.status == "pending"]

        self.paths.cache_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="stage-", dir=self.paths.cache_dir) as stage:
            stage_home = Path(stage)
            say("Starting Codex…", 0, len(plan))
            with AppServer(self.paths, home=stage_home) as srv:
                todo = []
                for it in todo_all:
                    existing = None if force else next(
                        (t for t in self._known_threads(it.session) if srv.thread_exists(t)), None)
                    if existing:
                        it.thread_id, it.status = existing, "already in Codex"
                    else:
                        todo.append(it)
                for index, it in enumerate(todo):
                    if it.session.cloud_id:
                        say(f"Reading cloud session {index + 1} of {len(todo)}…", index, len(plan))
                    self._stage(it, stage_home)
                todo = [it for it in todo if it.staged]
                if todo:
                    self._import(srv, todo, say, len(plan) - len(todo), len(plan))
                for it in plan:
                    if it.ok and it.project and it.project.kind == "server":
                        try:
                            srv.request("thread/metadata/update", {"threadId": it.thread_id,
                                                                   "projectId": it.project.id})
                        except RpcError as e:
                            it.detail = f"not filed into {it.project.name}: {e.message}"
        self._record(plan)

        say("Filing into projects…", len(plan), len(plan))
        desktop = [it for it in plan if it.ok and it.project and it.project.kind == "desktop"]
        if desktop:
            items = [{"thread_id": it.thread_id, "project_id": it.project.id, "project_name": it.project.name,
                      "host_id": it.project.host_id, "title": it.session.title} for it in desktop]
            self._queue(items)
            if self.codex_open() is False:
                try:
                    self.apply_pending()
                    report.filing = "filed"
                except (Fail, OSError) as e:
                    report.filing, report.filing_detail = "queued", str(e)
            else:
                report.filing = "queued"
        elif any(it.ok and it.project for it in plan):
            report.filing = "filed"

        to_trash = [it for it in plan if it.ok and it.delete]
        if to_trash:
            say("Moving local sessions to the trash…", len(plan), len(plan))
            report.claude_open = bool(any(it.session.desktop_meta for it in to_trash) and self.claude_open())
        for it in to_trash:
            try:
                it.trashed = trash_session(it.session, self.paths, self.host)
            except (Fail, OSError) as e:
                it.detail = f"Original kept. {e}"
        self.refresh()
        say("Done", len(plan), len(plan))
        return report

    def _import(self, srv: AppServer, todo: list[PlanItem], say: Progress, base: int, total: int) -> None:
        say(f"Importing {len(todo)} session{'s' * (len(todo) != 1)}…", base, total)
        payload = {
            "itemType": "SESSIONS", "description": "Selected coding agent sessions", "cwd": None,
            "details": {
                "plugins": [], "skills": [], "mcpServers": [], "hooks": [], "subagents": [], "commands": [],
                "sessions": [{"path": str(it.staged), "cwd": it.session.cwd, "title": it.session.title}
                             for it in todo],
            },
        }
        import_id = srv.request("externalAgentConfig/import", {
            "migrationItems": [payload], "providerId": "claude-code", "source": "codex-importer",
        })["importId"]

        def on_progress(msg: dict) -> bool:
            if msg.get("method") != "externalAgentConfig/import/progress":
                return False
            done = sum(len(r.get("successes", [])) + len(r.get("failures", []))
                       for r in msg["params"].get("itemTypeResults", []))
            say(f"Imported {done} of {len(todo)}", base + done, total)
            return True

        result = srv.wait_for("externalAgentConfig/import/completed",
                              lambda p: p.get("importId") == import_id, timeout=300, on_other=on_progress)
        by_source = {str(it.staged): it for it in todo}
        for r in result.get("itemTypeResults", []):
            for ok in r.get("successes", []):
                it = by_source.get(ok.get("source") or "")
                if it and ok.get("target"):
                    it.thread_id, it.status, it.codex_title = ok["target"], "imported", ok.get("title")
                    if it.codex_title and it.codex_title != it.session.title:
                        it.detail = f"Codex titled it {it.codex_title!r}"
            for bad in r.get("failures", []):
                it = by_source.get(bad.get("source") or "")
                if it:
                    it.status, it.detail = "failed", bad.get("message") or bad.get("failureStage", "")
        for it in todo:
            if it.status == "pending":
                it.status, it.detail = "failed", "Codex did not recognize the transcript and skipped it"

    def _record(self, plan: list[PlanItem]) -> None:
        ledger = read_json(self.paths.ledger, {"version": 1, "imports": []})
        for it in plan:
            if it.status == "imported" or (it.ok and it.project):
                ledger["imports"].append({
                    "session_key": it.session.key,
                    **it.session.source_ids(),
                    "title": it.session.title, "thread_id": it.thread_id,
                    "project_id": it.project.id if it.project else None,
                    "project_name": it.project.name if it.project else None,
                    "imported_at": dt.datetime.now().isoformat(timespec="seconds"),
                })
        write_json(self.paths.ledger, ledger)

    # ----------------------------------------------------------------- filing

    def _queue(self, items: list[dict]) -> None:
        pending = {p["thread_id"]: p for p in self.pending()}
        pending.update({i["thread_id"]: i for i in items})
        write_json(self.paths.pending, list(pending.values()))

    def apply_pending(self, *, force: bool = False) -> tuple[int, Path | None]:
        """File queued threads into Codex desktop projects. Codex desktop must be closed.

        Returns (number filed, settings backup path).
        """
        pending = self.pending()
        if not pending:
            return 0, None
        if not force and self.codex_open():
            raise Fail("Codex desktop is still open. Quit it (including from the tray), then try again.")
        state_path = self.host.codex_desktop_state()
        if not state_path:
            raise Fail("Could not find the Codex desktop settings (.codex-global-state.sqlite). "
                       "Set CODEX_IMPORTER_CODEX_DESKTOP_HOME to the folder that holds it.")
        backup = DesktopState(state_path).assign(pending)
        write_json(self.paths.pending, [])
        return len(pending), backup

    # ------------------------------------------------------------------ trash

    def trash(self, session: Session) -> Path:
        entry = trash_session(session, self.paths, self.host)
        self.refresh()
        return entry

    def trash_entries(self) -> list[TrashEntry]:
        return trash_entries(self.paths)

    def restore(self, entry: Path) -> list[str]:
        blocked = restore_entry(entry)
        self.refresh()
        return blocked
