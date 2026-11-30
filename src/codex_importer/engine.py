"""The import itself: staging transcripts, running Codex's importer, filing, cleaning up."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .claude import Session, TrashEntry, discover_sessions, restore_entry, trash_entries, trash_session
from .codex import AppServer, DesktopState, Project, RpcError, list_projects
from .system import Fail, Host, Paths, read_json, write_json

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
        return all(it.ok for it in self.items) and self.filing != "failed"


class Importer:
    """Everything the CLI and the terminal UI do, in one place."""

    def __init__(self, paths: Paths | None = None, host: Host | None = None):
        self.paths = paths or Paths.from_env()
        self.host = host or Host(self.paths)
        self._sessions: list[Session] | None = None
        self._projects: list[Project] | None = None

    # ------------------------------------------------------------ reading state

    @property
    def sessions(self) -> list[Session]:
        if self._sessions is None:
            self._sessions = discover_sessions(self.paths, self.host)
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
                if Path(r.get("source_path", "")).stem in session.cli_ids and r.get("imported_thread_id")]
        return list(dict.fromkeys(reversed(ids)))

    def _stage(self, items: list[PlanItem], stage_home: Path) -> None:
        """Copy transcripts where Codex's importer looks for them, under a private HOME."""
        for it in items:
            s = it.session
            assert s.transcript
            dest = stage_home / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", s.cwd) / f"{s.primary}.jsonl"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(s.transcript, dest)  # a fresh mtime keeps it in Codex's recency window
            # Codex names the thread after the transcript's latest custom-title record. Add one
            # with the title shown in Claude (to this private copy only): renaming the thread
            # afterwards would make Codex reset its created and updated times.
            with open(dest, "rb+") as f:
                needs_newline = False
                if f.seek(0, os.SEEK_END) > 0:
                    f.seek(-1, os.SEEK_END)
                    needs_newline = f.read(1) != b"\n"
                record = {"type": "custom-title", "customTitle": s.title, "sessionId": s.primary}
                f.write((b"\n" if needs_newline else b"") + json.dumps(record, ensure_ascii=False).encode() + b"\n")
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
            it.staged = dest

    def run(self, plan: list[PlanItem], *, force: bool = False,
            progress: Progress | None = None) -> Report:
        """Import, file into projects, then keep or trash each Claude Code session."""
        say = progress or (lambda msg, done, total: None)
        report = Report(plan)
        for it in plan:
            if not it.session.transcript:
                it.status, it.detail = "failed", "its transcript was not found"
            elif not Path(it.session.cwd).is_dir():
                it.status, it.detail = "failed", (f"its folder {it.session.cwd} no longer exists, and Codex only "
                                                  "imports sessions whose folder exists")
        todo_all = [it for it in plan if it.status == "pending"]

        stage_home = self.paths.cache_dir / f"stage-{dt.datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}"
        try:
            self._stage(todo_all, stage_home)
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
                if todo:
                    self._import(srv, todo, say, len(plan) - len(todo), len(plan))
                for it in plan:
                    if it.ok and it.project and it.project.kind == "server":
                        try:
                            srv.request("thread/metadata/update", {"threadId": it.thread_id,
                                                                   "projectId": it.project.id})
                        except RpcError as e:
                            it.detail = f"not filed into {it.project.name}: {e.message}"
        finally:
            shutil.rmtree(stage_home, ignore_errors=True)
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
            say("Moving Claude Code sessions to the trash…", len(plan), len(plan))
            report.claude_open = bool(any(it.session.desktop_meta for it in to_trash) and self.claude_open())
        for it in to_trash:
            try:
                it.trashed = trash_session(it.session, self.paths, self.host)
            except (Fail, OSError) as e:
                it.detail = f"Claude Code session kept: {e}"
        self.refresh()
        say("Done", len(plan), len(plan))
        return report

    def _import(self, srv: AppServer, todo: list[PlanItem], say: Progress, base: int, total: int) -> None:
        say(f"Importing {len(todo)} session{'s' * (len(todo) != 1)}…", base, total)
        payload = {
            "itemType": "SESSIONS", "description": "Selected Claude Code sessions", "cwd": None,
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
                    "session_key": it.session.key, "claude_session_ids": it.session.cli_ids,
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
