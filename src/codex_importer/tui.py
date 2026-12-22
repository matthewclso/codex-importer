"""The terminal UI: pick sessions, choose projects, import."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.coordinate import Coordinate
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    OptionList,
    ProgressBar,
    Static,
    TabbedContent,
    TabPane,
)
from textual.widgets.option_list import Option

from . import fmt
from .cloud import CONNECT, SETUP, CloudBridge, extension_folder
from .codex import Project
from .engine import Importer, PlanItem, Report
from .sessions import Session
from .system import Fail

NO_PROJECT = "__none__"


@dataclass
class Choice:
    project: Project | None = None
    delete: bool = False


def _palette(app: App) -> dict[str, str]:
    theme = app.current_theme
    return {
        "accent": theme.accent or theme.primary,
        "primary": theme.primary,
        "success": theme.success or "green",
        "warning": theme.warning or "yellow",
        "error": theme.error or "red",
    }


# --------------------------------------------------------------------- dialogs


class CloudScreen(ModalScreen["CloudBridge | None"]):
    """Show the one-time browser setup and pair without blocking Textual."""

    BINDINGS = (Binding("escape", "cancel", "Cancel"),)

    def __init__(self, importer: Importer):
        super().__init__()
        self.host = importer.host
        self.folder = extension_folder(self.host)
        self.bridge = CloudBridge(importer.paths.home)
        self.connected = False

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="connect-cloud", classes="dialog wide"):
            yield Label("Connect Claude Code cloud", classes="dialog-title")
            yield Static("1  Install once", classes="step")
            yield Static(SETUP)
            yield Static(Text(self.folder), id="cloud-folder")
            yield Static("2  Pair this time", id="pair-step", classes="step")
            yield Static(CONNECT)
            yield Static(self.bridge.code, id="cloud-code")
            yield Static("Waiting for the browser…  Transcripts load only after confirmation.",
                         id="cloud-status", classes="dialog-note")
            with Horizontal(classes="dialog-buttons", id="cloud-actions"):
                yield Button("Cancel", id="cancel", compact=True)
                yield Button("Copy folder", id="copy-folder", compact=True)
                yield Button("Copy code", id="copy-code", variant="primary", compact=True)

    def on_mount(self) -> None:
        self.query_one("#copy-code", Button).focus(scroll_visible=False)
        self.set_interval(0.25, self.poll)

    def poll(self) -> None:
        if self.bridge.ready.is_set():
            if self.bridge.error:
                self.app.notify(self.bridge.error, title="Cloud connection failed", severity="error", timeout=10)
                self.action_cancel()
            else:
                self.connected = True
                self.dismiss(self.bridge)
        elif self.bridge.origin:
            self.query_one("#cloud-status", Static).update("Paired. Choose a workspace in the browser if prompted.")

    @on(Button.Pressed, "#copy-code")
    @on(Button.Pressed, "#copy-folder")
    def copy(self, event: Button.Pressed) -> None:
        text = self.folder if event.button.id == "copy-folder" else self.bridge.code
        if self.host.kind == "wsl" and shutil.which("clip.exe"):
            try:
                subprocess.run(["clip.exe"], input=text.encode("utf-16-le"), timeout=3, check=True)
            except (OSError, subprocess.SubprocessError):
                self.notify("Copy the text above manually.", severity="warning")
                return
        else:
            self.app.copy_to_clipboard(text)
        self.notify("Copied. If your terminal blocks clipboard access, select the text above.")

    @on(Button.Pressed, "#cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_unmount(self) -> None:
        if not self.connected:
            self.bridge.close()


class ProjectScreen(ModalScreen["tuple[bool, Project | None] | None"]):
    """Pick the Codex project for some sessions. Dismisses with (True, project) or None."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, projects: list[Project], count: int, current: Project | None):
        super().__init__()
        self.projects, self.count, self.current = projects, count, current

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label("Choose a Codex project", classes="dialog-title")
            yield Label(f"For {fmt.plural(self.count, 'selected session')}", classes="dialog-sub")
            if self.projects:
                options = [Option(Text("No project", style="italic"), id=NO_PROJECT)]
                for p in self.projects:
                    options.append(Option(Text.assemble((p.name, "bold"), "   ", (p.path, "dim")), id=p.id))
                yield OptionList(*options, id="project-list")
                if any(p.needs_codex_closed for p in self.projects):
                    yield Static("Codex desktop must be closed for threads to be filed into these projects. "
                                "If it is open, you will be asked to close it afterwards.", classes="dialog-note")
            else:
                yield Static("No Codex projects were found. Create a project in Codex first, "
                            "or import without one.", classes="dialog-note")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        if self.projects:
            option_list = self.query_one(OptionList)
            ids = [NO_PROJECT] + [p.id for p in self.projects]
            option_list.highlighted = ids.index(self.current.id) if self.current else 0
            option_list.focus()

    @on(OptionList.OptionSelected)
    def chosen(self, event: OptionList.OptionSelected) -> None:
        project = next((p for p in self.projects if p.id == event.option.id), None)
        self.dismiss((True, project))

    @on(Button.Pressed, "#cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmScreen(ModalScreen[bool]):
    """Review the plan before importing."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, plan: list[PlanItem]):
        super().__init__()
        self.plan = plan

    def compose(self) -> ComposeResult:
        n = len(self.plan)
        deleting = sum(it.delete for it in self.plan)
        with Vertical(classes="dialog wide"):
            yield Label(f"Import {fmt.plural(n, 'session')} into Codex?", classes="dialog-title")
            yield DataTable(id="plan", cursor_type="none", zebra_stripes=True)
            notes = []
            if any(it.session.cloud_id for it in self.plan):
                notes.append("Cloud originals are always kept. Without a project, cloud threads use your home folder.")
            if deleting:
                notes.append(f"After importing, {fmt.plural(deleting, 'local session')} will be moved to the "
                             "trash. You can restore them from the Trash tab.")
            if any(it.delete and it.session.antigravity_id for it in self.plan):
                notes.append("Quit Antigravity before local deletion. If it stays open, the original will be kept.")
            if any(it.project and it.project.needs_codex_closed for it in self.plan):
                notes.append("Threads are filed into Codex desktop projects while Codex is closed. "
                             "If it is open, a banner will ask you to close it.")
            for note in notes:
                yield Static(note, classes="dialog-note")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Cancel", id="cancel")
                yield Button(f"Import {n}", id="go", variant="primary")

    def on_mount(self) -> None:
        colors = _palette(self.app)
        table = self.query_one("#plan", DataTable)
        table.add_columns("Source", "Session", "Codex project", "Original")
        for it in self.plan:
            table.add_row(
                Text(it.session.source_label), Text(fmt.clip(it.session.title, max(16, min(48, self.size.width - 65)))),
                Text(it.project.name) if it.project else Text("no project", style="dim italic"),
                Text("delete", style=f"bold {colors['error']}") if it.delete else Text("keep", style="dim"),
            )
        self.query_one("#go", Button).focus()

    @on(Button.Pressed, "#go")
    def go(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#cancel")
    def action_cancel(self) -> None:
        self.dismiss(False)


class ProgressScreen(ModalScreen["Report | None"]):
    """Runs the import and shows how it went."""

    BINDINGS = [Binding("escape", "close", "Close", show=False)]

    def __init__(self, importer: Importer, plan: list[PlanItem]):
        super().__init__()
        self.importer, self.plan = importer, plan
        self.report: Report | None = None
        self.done = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog wide"):
            yield Label("Importing into Codex…", id="progress-title", classes="dialog-title")
            yield ProgressBar(total=len(self.plan), show_eta=False, id="bar")
            yield Static("Getting ready…", id="progress-status", classes="dialog-sub")
            yield DataTable(id="results", cursor_type="none", zebra_stripes=True)
            yield Static(id="result-notes")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Done", id="done", variant="primary", disabled=True)

    def on_mount(self) -> None:
        self.query_one("#results").display = False
        self.run_import()

    @work(thread=True)
    def run_import(self) -> None:
        def progress(message: str, done: int, total: int) -> None:
            self.app.call_from_thread(self._progress, message, done, total)

        try:
            report = self.importer.run(self.plan, progress=progress)
        except Exception as e:  # shown to the user rather than crashing the UI
            self.app.call_from_thread(self._failed, str(e) or e.__class__.__name__)
        else:
            self.app.call_from_thread(self._finished, report)

    def _progress(self, message: str, done: int, total: int) -> None:
        self.query_one("#progress-status", Static).update(message)
        self.query_one(ProgressBar).update(total=max(total, 1), progress=done)

    def _failed(self, message: str) -> None:
        self.done = True
        self.query_one("#progress-title", Label).update("The import did not finish")
        self.query_one("#progress-status", Static).update(Text(message, style=_palette(self.app)["error"]))
        self.query_one("#done", Button).disabled = False
        self.query_one("#done", Button).focus()

    def _finished(self, report: Report) -> None:
        self.done, self.report = True, report
        colors = _palette(self.app)
        ok = sum(it.ok for it in report.items)
        title = "Import complete" if report.ok else f"Imported {ok} of {len(report.items)}"
        self.query_one("#progress-title", Label).update(title)
        self.query_one(ProgressBar).update(total=len(report.items), progress=len(report.items))
        self.query_one("#progress-status", Static).display = False

        table = self.query_one("#results", DataTable)
        table.display = True
        table.add_columns(" ", "Session", "Result")
        for it in report.items:
            if it.ok:
                where = it.project.name if it.project else "no project"
                verb = "Already in Codex" if it.status == "already in Codex" else "Imported"
                result = Text(f"{verb} → {where}")
                if it.trashed:
                    result.append(" · Original in trash", style="dim")
                if it.detail:
                    result.append(f" · {it.detail}", style=colors["warning"])
                mark = Text("✔", style=f"bold {colors['success']}")
            else:
                result = Text(it.detail or it.status, style=colors["error"])
                mark = Text("✖", style=f"bold {colors['error']}")
            table.add_row(mark, Text(fmt.clip(it.session.title, 50)), result)

        notes = []
        if report.filing == "queued":
            notes.append(Text("Filing into Codex projects is waiting for Codex desktop to close. "
                              "The banner on the main screen will tell you when to apply it.",
                              style=colors["warning"]))
        elif report.filing == "filed":
            notes.append(Text("Filed into projects. If Codex desktop is open, it shows them after a restart.",
                              style="dim"))
        if report.claude_open and any(it.trashed for it in report.items):
            notes.append(Text("Claude desktop is open, so it may keep listing the deleted sessions "
                              "until it restarts.", style="dim"))
        self.query_one("#result-notes", Static).update(Text("\n").join(notes))
        self.query_one("#done", Button).disabled = False
        self.query_one("#done", Button).focus()

    @on(Button.Pressed, "#done")
    def action_close(self) -> None:
        if self.done:
            self.dismiss(self.report)


# ------------------------------------------------------------------ main view


class SessionTable(DataTable):
    BINDINGS = [
        Binding("space", "app.toggle", "Select"),
        Binding("a", "app.select_all", "All"),
        Binding("p", "app.project", "Project"),
        Binding("c", "app.cloud", "Claude"),
        Binding("g", "app.antigravity", "Antigravity"),
        Binding("d", "app.keep_delete", "Keep/Delete"),
        Binding("i", "app.import", "Import"),
        Binding("slash", "app.filter", "Filter"),
        Binding("q", "app.quit", "Quit"),
    ]

    async def _on_click(self, event) -> None:
        # One click selects a row; DataTable's own first click only highlights it. Textual
        # also runs DataTable's handler after this one unless the default is prevented.
        meta = event.style.meta
        row, column = meta.get("row"), meta.get("column")
        if isinstance(row, int) and isinstance(column, int) and row >= 0 and column >= 0 \
                and row != self.cursor_row:
            event.prevent_default()
            self.cursor_coordinate = Coordinate(row, column)
            self.app.action_toggle()


class TrashTable(DataTable):
    BINDINGS = [
        Binding("r", "app.restore", "Restore"),
        Binding("q", "app.quit", "Quit"),
    ]


class ImporterApp(App[None]):
    TITLE = "Codex Importer"
    SUB_TITLE = "Coding agent sessions → Codex"

    CSS = """
    Screen { background: $background; }

    #banner {
        display: none;
        height: auto;
        margin: 1 2 0 2;
        padding: 0 1 0 1;
        background: $warning 12%;
        border-left: outer $warning;
    }
    #banner.-shown { display: block; }
    #banner.-ready { background: $success 12%; border-left: outer $success; }
    #banner-text { width: 1fr; height: auto; padding: 0 1; content-align: left middle; min-height: 3; }
    #banner Button { margin: 0 0 0 1; min-width: 16; }

    TabbedContent { height: 1fr; margin: 0 1; }
    TabPane { padding: 1 1 0 1; }

    #top { height: 1; margin-bottom: 1; }
    #btn-cloud, #btn-antigravity { height: 1; width: auto; min-width: 16; margin-left: 1; padding: 0 1; }
    #filter { width: 1fr; border: none; height: 1; padding: 0 1; margin: 0 0 1 0; background: $boost; }
    #filter:focus { background: $boost; border: none; }
    #sessions, #trash { height: 1fr; min-height: 4; }
    #details {
        height: auto;
        max-height: 5;
        margin: 1 0 0 0;
        padding: 0 2;
        background: $boost;
        border-left: wide $accent;
        color: $text-muted;
    }
    .actions { height: 3; margin: 1 0 0 0; }
    .summary { width: 1fr; height: 3; content-align: left middle; color: $text-muted; }
    .actions Button { margin: 0 0 0 1; }
    .hint { color: $text-muted; margin: 0 0 1 0; }
    #empty { color: $text-muted; padding: 2 4; display: none; }

    ModalScreen { align: center middle; background: $background 60%; }
    .dialog {
        width: 72;
        max-width: 95%;
        height: auto;
        max-height: 90%;
        padding: 1 3;
        background: $surface;
        border: round $accent;
    }
    .dialog.wide { width: 100; }
    .step { color: $accent; text-style: bold; }
    #cloud-code, #cloud-folder { background: $boost; padding: 0 1; margin-top: 1; }
    #connect-cloud { max-height: 98%; padding: 0 2; }
    #pair-step { margin-top: 1; }
    #cloud-actions { height: 1; margin: 1 0; }
    #cloud-actions Button { min-width: 12; }
    .dialog-title { text-style: bold; color: $text; margin: 0 0 1 0; width: 100%; }
    .dialog-sub { color: $text-muted; margin: 0 0 1 0; width: 100%; height: auto; }
    .dialog-note { color: $text-muted; margin: 1 0 0 0; width: 100%; height: auto; }
    .dialog OptionList { height: auto; max-height: 16; }
    .dialog DataTable { height: auto; max-height: 14; }
    .dialog ProgressBar { margin: 0 0 1 0; width: 100%; }
    .dialog ProgressBar Bar { width: 1fr; }
    .dialog-buttons { height: 3; margin: 1 0 0 0; align-horizontal: right; }
    .dialog-buttons Button { margin: 0 0 0 1; }
    #result-notes { margin: 1 0 0 0; height: auto; }
    """

    BINDINGS = [Binding("escape", "back", "Back", show=False)]

    def __init__(self, importer: Importer):
        super().__init__()
        self.importer = importer
        self.sessions: list[Session] = []
        self.projects: list[Project] = []
        self.choices: dict[str, Choice] = {}
        self.selected: dict[str, None] = {}          # ordered set of session keys
        self.last_project: Project | None = None
        self.codex_open: bool | None = None
        self.codex_checked = False
        self.pending_count = 0
        self.pending_threads: dict[str, str] = {}
        self._width = 0

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="banner"):
            yield Static(id="banner-text")
            yield Button("Apply now", id="apply", variant="success")
        with TabbedContent(id="tabs"):
            with TabPane("Sessions", id="tab-sessions"):
                with Horizontal(id="top"):
                    yield Input(placeholder="Filter by title…   (press / from the list)", id="filter")
                    yield Button("Claude Cloud", id="btn-cloud", compact=True)
                    yield Button("Antigravity Cloud", id="btn-antigravity", compact=True)
                yield SessionTable(id="sessions", cursor_type="row", zebra_stripes=True)
                yield Static(id="empty")
                yield Static(id="details")
                with Horizontal(classes="actions"):
                    yield Static(id="summary", classes="summary")
                    yield Button("Project…", id="btn-project")
                    yield Button("Keep / Delete", id="btn-keep")
                    yield Button("Import", id="btn-import", variant="primary", disabled=True)
            with TabPane("Trash", id="tab-trash"):
                yield Static("Deleted local sessions are kept here. "
                             "Restore one to put it back where it was.", classes="hint")
                yield TrashTable(id="trash", cursor_type="row", zebra_stripes=True)
                with Horizontal(classes="actions"):
                    yield Static(id="trash-summary", classes="summary")
                    yield Button("Restore", id="btn-restore", variant="primary", disabled=True)
        yield Footer()

    def on_mount(self) -> None:
        self.theme = "tokyo-night"
        if self.importer.cloud:
            self.query_one("#btn-cloud", Button).label = "Disconnect Claude"
        if self.importer.antigravity_cloud:
            self.query_one("#btn-antigravity", Button).label = "Disconnect Antigravity"
        table = self.query_one(SessionTable)
        table.add_column(" ", key="sel", width=1)
        table.add_column("Session", key="title")
        table.add_column("Last active", key="active", width=11)
        table.add_column("Codex project", key="project", width=16)
        table.add_column("Original", key="copy", width=8)
        table.add_column("In Codex", key="status", width=16)
        self.query_one(TrashTable).add_columns("Deleted", "Session")
        table.loading = True
        table.focus()
        self.load()
        self.refresh_trash()
        self.refresh_banner()
        self.set_interval(4, self.poll_codex)

    def on_resize(self) -> None:
        self.query_one("#details").display = self.size.height >= 30
        if self.sessions and self.size.width != self._width:
            self._width = self.size.width
            self.rebuild()

    # ------------------------------------------------------------ loading data

    @work(thread=True, exclusive=True, group="load")
    def load(self, refresh: bool = False) -> None:
        if refresh:
            self.importer.refresh()
        sessions = [s for s in self.importer.sessions if not s.archived or s.cloud_id]
        projects = self.importer.projects
        self.call_from_thread(self._loaded, sessions, projects)

    def _loaded(self, sessions: list[Session], projects: list[Project]) -> None:
        self.sessions, self.projects = sessions, projects
        keys = {s.key for s in sessions}
        self.selected = {k: None for k in self.selected if k in keys}
        table = self.query_one(SessionTable)
        table.loading = False
        empty = self.query_one("#empty", Static)
        empty.display = not sessions
        table.display = bool(sessions)
        if not sessions:
            empty.update(Text.assemble(
                ("No local sessions found.\n\n", "bold"),
                "Choose Claude Cloud or Antigravity Cloud to look for remote sessions.",
            ))
        self.rebuild()
        if sessions and not isinstance(self.focused, Input):
            table.focus()
        self.poll_codex()

    def visible(self) -> list[Session]:
        needle = self.query_one("#filter", Input).value.strip().lower()
        return [s for s in self.sessions if needle in s.title.lower()]

    def rebuild(self) -> None:
        table = self.query_one(SessionTable)
        keep = self.current_key()
        table.clear()
        for s in self.visible():
            table.add_row(*self.cells(s), key=s.key)
        if keep and keep in {s.key for s in self.visible()}:
            table.move_cursor(row=table.get_row_index(keep))
        self.show_details()
        self.update_summary()

    def cells(self, s: Session) -> list:
        colors = _palette(self)
        chosen = s.key in self.selected
        choice = self.choices.get(s.key, Choice())
        badge = s.source_label + (" · archived" if s.archived else "")
        width = max(14, min(70, self.size.width - 73 - len(badge)))
        title = Text.assemble((badge + "  ", f"{colors['accent']}"),
                              (fmt.clip(s.title, width), "bold" if chosen else ""))
        if s.running:
            title.append(f"  open in {s.agent}", style=f"italic {colors['warning']}")
        if not s.importable:
            title.stylize("dim strike")
        record = self.importer.imported_as(s)
        return [
            Text("✔", style=f"bold {colors['accent']}") if chosen else Text("·", style="dim"),
            title,
            Text(fmt.ago(s.last_active), style="dim"),
            (Text(choice.project.name) if choice.project else Text("—", style="dim")) if chosen
            else Text(""),
            (Text("delete", style=f"bold {colors['error']}") if choice.delete else Text("keep", style="dim"))
            if chosen else Text(""),
            self.status_cell(record),
        ]

    def status_cell(self, record: dict | None) -> Text:
        """Where an imported session went: ✓ Project, or ◷ Project while filing waits for Codex."""
        if not record:
            return Text("")
        colors = _palette(self)
        waiting = self.pending_threads.get(record["thread_id"])
        if waiting:
            return Text(f"◷ {waiting}", style=colors["warning"])
        if "project_name" not in record:
            return Text("✓ imported", style=colors["success"])
        return Text(f"✓ {record['project_name'] or 'no project'}", style=colors["success"])

    def update_row(self, s: Session) -> None:
        table = self.query_one(SessionTable)
        for col, value in zip(("sel", "title", "active", "project", "copy", "status"), self.cells(s), strict=True):
            try:
                table.update_cell(s.key, col, value)
            except Exception:  # row filtered out
                return

    def current_key(self) -> str | None:
        table = self.query_one(SessionTable)
        if not table.row_count:
            return None
        try:
            return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        except Exception:
            return None

    def current_session(self) -> Session | None:
        key = self.current_key()
        return next((s for s in self.sessions if s.key == key), None)

    def show_details(self) -> None:
        s = self.current_session()
        details = self.query_one("#details", Static)
        if not s:
            details.update("")
            return
        colors = _palette(self)
        lines = [
            Text(s.title, style="bold"),
            Text(f"{s.source_label} session · last active {fmt.timestamp(s.last_active)} · "
                 f"{fmt.size(s.size)}" + (f" · ran in {self.tilde(s.cwd)}" if s.cwd else "")),
        ]
        if s.cloud_id:
            lines[1] = Text(f"{s.source_label} · {s.key} · original always kept")
        record = self.importer.imported_as(s)
        waiting = self.pending_threads.get(record["thread_id"]) if record else None
        if waiting:
            lines.append(Text(f"Imported (Codex thread {record['thread_id']}). It goes into {waiting} once Codex "
                              "desktop is closed: see the banner above.", style=colors["warning"]))
        elif record:
            lines.append(Text(f"Imported before → {record.get('project_name') or 'no project'} "
                              f"(Codex thread {record['thread_id']}). Importing again files that thread instead "
                              "of making a copy.", style=colors["success"]))
        if s.running:
            lines.append(Text(f"Open in {s.agent}. Close it before deleting the original.",
                              style=colors["warning"]))
        if not s.importable:
            lines.append(Text("Its transcript could not be found, so it cannot be imported.",
                              style=colors["error"]))
        elif s.cloud_id or s.antigravity_id:
            project = self.choices.get(s.key, Choice()).project
            lines.append(Text("Working folder: " + self.tilde(project.path if project else s.cwd or self.importer.paths.home)))
        elif not record and not s.running:
            lines.append(Text(f"Transcript: {self.tilde(s.transcript)}", style="dim"))
        details.update(Text("\n").join(lines))

    def tilde(self, path) -> str:
        home = str(self.importer.paths.home)
        text = str(path)
        return "~" + text[len(home):] if text == home or text.startswith(home + "/") else text

    def update_summary(self) -> None:
        chosen = [self.choices.get(k, Choice()) for k in self.selected]
        summary = self.query_one("#summary", Static)
        self.query_one("#btn-import", Button).disabled = not chosen
        self.query_one("#btn-import", Button).label = f"Import {len(chosen)}" if chosen else "Import"
        if not chosen:
            summary.update(Text("Click a session or press Space to select it.", style="dim"))
            return
        by_project: dict[str, int] = {}
        for c in chosen:
            name = c.project.name if c.project else "no project"
            by_project[name] = by_project.get(name, 0) + 1
        text = Text.assemble((f"{len(chosen)} selected", "bold"), "  →  ",
                             ", ".join(f"{name} ({n})" for name, n in by_project.items()))
        deleting = sum(c.delete for c in chosen)
        if deleting:
            text.append(f"\n{fmt.plural(deleting, 'original')} will be moved to Trash",
                        style=_palette(self)["error"])
        summary.update(text)

    # ----------------------------------------------------------------- banner

    def refresh_banner(self) -> None:
        pending = self.importer.pending()
        changed = {p["thread_id"]: p["project_name"] for p in pending} != self.pending_threads
        self.pending_threads = {p["thread_id"]: p["project_name"] for p in pending}
        self.pending_count = len(pending)
        if changed and self.sessions:
            self.rebuild()
        banner = self.query_one("#banner")
        banner.set_class(self.pending_count > 0, "-shown")
        if not self.pending_count:
            return
        things = fmt.plural(self.pending_count, "imported thread")
        verb = "is" if self.pending_count == 1 else "are"
        button = self.query_one("#apply", Button)
        ready = self.codex_checked and self.codex_open is not True
        banner.set_class(ready, "-ready")
        if not self.codex_checked:
            text = Text.assemble(("◷  ", ""), (f"{things} {verb} waiting to be filed into Codex projects. ", "bold"),
                                 "Checking whether Codex desktop is open…")
        elif self.codex_open:
            text = Text.assemble(("⚠  ", ""), (f"{things} {verb} waiting to be filed into Codex projects.", "bold"),
                                 "\nQuit Codex desktop (and its tray icon) to apply, then reopen it.")
        elif self.codex_open is False:
            text = Text.assemble(("✓  ", ""), (f"Codex desktop is closed: {things} can be filed now.", "bold"),
                                 "\nApply, then reopen Codex to see them in their projects.")
        else:
            text = Text.assemble((f"{things} {verb} waiting to be filed into Codex projects.", "bold"),
                                 "\nMake sure Codex desktop is closed, then apply and reopen it.")
        self.query_one("#banner-text", Static).update(text)
        button.disabled = not ready
        button.label = "Apply now" if ready else "Waiting…"
        button.variant = "success" if ready else "default"

    def poll_codex(self) -> None:
        if self.importer.pending():
            self._check_codex()
        elif self.pending_count:
            self.refresh_banner()

    @work(thread=True, exclusive=True, group="codex")
    def _check_codex(self) -> None:
        state = self.importer.codex_open()
        self.call_from_thread(self._codex_checked, state)

    def _codex_checked(self, state: bool | None) -> None:
        self.codex_open, self.codex_checked = state, True
        self.refresh_banner()

    @on(Button.Pressed, "#apply")
    def apply_now(self) -> None:
        self.query_one("#apply", Button).disabled = True
        self._apply()

    @work(thread=True, exclusive=True, group="apply")
    def _apply(self) -> None:
        try:
            count, _ = self.importer.apply_pending()
        except Exception as e:
            self.call_from_thread(self.notify, str(e), title="Not applied", severity="error", timeout=8)
        else:
            self.call_from_thread(self.notify, f"Filed {fmt.plural(count, 'thread')} into their projects. "
                                  "Open Codex to see them.", title="Done", timeout=10)
        self.call_from_thread(self._after_apply)

    def _after_apply(self) -> None:
        self.codex_checked = False
        self.refresh_banner()
        self.poll_codex()

    # ---------------------------------------------------------------- actions

    @on(Button.Pressed, "#btn-antigravity")
    @work(group="connect-antigravity")
    async def action_antigravity(self) -> None:
        button = self.query_one("#btn-antigravity", Button)
        if button.disabled:
            return
        if self.importer.antigravity_cloud:
            self.importer.antigravity_cloud = None
            button.label = "Antigravity Cloud"
        else:
            button.disabled = True
            button.label = "Connecting…"
            try:
                await asyncio.to_thread(self.importer.connect_antigravity)
            except (Fail, OSError) as e:
                button.label = "Antigravity Cloud"
                self.notify(str(e), title="Antigravity Cloud", severity="error", timeout=10)
                return
            finally:
                button.disabled = False
            button.label = "Disconnect Antigravity"
            self.query_one("#filter", Input).value = ""
            count = len(self.importer.antigravity_cloud.sessions)
            self.notify(f"Found {fmt.plural(count, 'remote session')}. Keep Antigravity open for import.")
        self.load(refresh=True)

    @on(Button.Pressed, "#btn-cloud")
    def action_cloud(self) -> None:
        button = self.query_one("#btn-cloud", Button)
        if self.importer.cloud:
            self.importer.disconnect_cloud()
            button.label = "Claude Cloud"
            self.load(refresh=True)
            return

        def connected(bridge: CloudBridge | None) -> None:
            if not bridge:
                return
            self.importer.cloud = bridge
            button.label = "Disconnect Claude"
            self.query_one("#filter", Input).value = ""
            self.load(refresh=True)
            self.notify(f"Connected to {fmt.plural(len(bridge.sessions), 'cloud session')}. Keep both tabs open.")

        try:
            self.push_screen(CloudScreen(self.importer), connected)
        except OSError as e:
            self.notify(str(e), severity="error")

    def on_unmount(self) -> None:
        self.importer.disconnect_cloud()

    def targets(self) -> list[Session]:
        """The selected sessions, or the highlighted one when nothing is selected."""
        if self.selected:
            return [s for s in self.sessions if s.key in self.selected]
        current = self.current_session()
        return [current] if current else []

    def select(self, s: Session, on: bool) -> None:
        if on and not s.importable:
            self.notify("Its transcript could not be found, so it cannot be imported.", severity="warning")
            return
        if on:
            self.selected[s.key] = None
            self.choices.setdefault(s.key, Choice(self.last_project))
        else:
            self.selected.pop(s.key, None)
        self.update_row(s)

    def action_toggle(self) -> None:
        s = self.current_session()
        if s:
            self.select(s, s.key not in self.selected)
            self.update_summary()

    @on(DataTable.RowSelected, "#sessions")
    def row_clicked(self) -> None:
        self.action_toggle()

    @on(DataTable.RowHighlighted, "#sessions")
    def row_highlighted(self) -> None:
        self.show_details()

    def action_select_all(self) -> None:
        visible = [s for s in self.visible() if s.importable]
        everything = all(s.key in self.selected for s in visible)
        for s in visible:
            self.select(s, not everything)
        self.update_summary()

    @on(Button.Pressed, "#btn-project")
    def action_project(self) -> None:
        sessions = self.targets()
        if not sessions:
            return
        current = self.choices.get(sessions[0].key, Choice()).project

        def chosen(result: tuple[bool, Project | None] | None) -> None:
            if not result:
                return
            project = result[1]
            self.last_project = project
            for s in sessions:
                self.choices.setdefault(s.key, Choice()).project = project
                self.select(s, True)
            self.show_details()
            self.update_summary()

        self.push_screen(ProjectScreen(self.projects, len(sessions), current), chosen)

    @on(Button.Pressed, "#btn-keep")
    def action_keep_delete(self) -> None:
        sessions = [s for s in self.targets() if s.importable]
        if not sessions:
            return
        if any(s.cloud_id for s in sessions):
            self.notify("Cloud originals are always kept.")
            sessions = [s for s in sessions if not s.cloud_id]
            if not sessions:
                return
        deletable = [s for s in sessions if not s.running]
        if not deletable:
            self.notify("Close the open session before deleting it.",
                        severity="warning")
        delete = bool(deletable) and not all(self.choices.get(s.key, Choice()).delete for s in deletable)
        skipped = []
        for s in sessions:
            self.select(s, True)
            if delete and s.running:
                skipped.append(s)
                continue
            self.choices.setdefault(s.key, Choice()).delete = delete
            self.update_row(s)
        if skipped:
            self.notify(f"{fmt.plural(len(skipped), 'session')} still open will be kept. "
                        "Close it there to delete it.", severity="warning")
        self.update_summary()

    @on(Button.Pressed, "#btn-import")
    def action_import(self) -> None:
        if not self.selected:
            self.notify("Select sessions first: click them or press Space.", severity="warning")
            return
        plan = [PlanItem(s, self.choices.get(s.key, Choice()).project, self.choices.get(s.key, Choice()).delete)
                for s in self.sessions if s.key in self.selected]

        def confirmed(go: bool | None) -> None:
            if go:
                self.push_screen(ProgressScreen(self.importer, plan), self.imported)

        self.push_screen(ConfirmScreen(plan), confirmed)

    def imported(self, report: Report | None) -> None:
        if report:
            for it in report.items:
                if it.ok:
                    self.selected.pop(it.session.key, None)
        self.codex_checked = False
        self.refresh_banner()
        self.refresh_trash()
        self.query_one(SessionTable).loading = True
        self.load(refresh=True)

    def action_filter(self) -> None:
        self.query_one("#filter", Input).focus()

    @on(Input.Changed, "#filter")
    def filter_changed(self) -> None:
        self.rebuild()

    @on(Input.Submitted, "#filter")
    def filter_done(self) -> None:
        self.query_one(SessionTable).focus()

    def action_back(self) -> None:
        box = self.query_one("#filter", Input)
        if box.has_focus:
            box.value = ""
            self.query_one(SessionTable).focus()

    # ------------------------------------------------------------------ trash

    def refresh_trash(self) -> None:
        entries = self.importer.trash_entries()
        table = self.query_one(TrashTable)
        table.clear()
        for e in entries:
            when = e.trashed_at.replace("T", " ")[:16] if e.trashed_at else "-"
            table.add_row(Text(when, style="dim"), e.title, key=str(e.path))
        self.query_one("#tabs", TabbedContent).get_tab("tab-trash").label = (
            f"Trash ({len(entries)})" if entries else "Trash")
        self.query_one("#btn-restore", Button).disabled = not entries
        self.query_one("#trash-summary", Static).update(
            Text(f"{fmt.plural(len(entries), 'session')} in the trash." if entries else "The trash is empty.",
                 style="dim"))

    @on(Button.Pressed, "#btn-restore")
    def action_restore(self) -> None:
        table = self.query_one(TrashTable)
        if not table.row_count:
            return
        key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        self._restore(Path(key))

    @work(thread=True, exclusive=True, group="restore")
    def _restore(self, entry: Path) -> None:
        try:
            blocked = self.importer.restore(entry)
        except Exception as e:
            self.call_from_thread(self.notify, str(e), title="Not restored", severity="error")
            return
        if blocked:
            self.call_from_thread(self.notify, "Some files already existed and were left in the trash.",
                                  severity="warning")
        else:
            self.call_from_thread(self.notify, "Restored to the original app.", title="Restored")
        self.call_from_thread(self.refresh_trash)
        self.call_from_thread(self.load, True)
