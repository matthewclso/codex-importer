"""Command line entry point. With no command, opens the terminal UI."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from . import __version__
from .cloud import CONNECT, SETUP, CloudBridge, extension_folder
from .engine import Importer, PlanItem, Report
from .fmt import clip
from .fmt import size as fmt_size
from .fmt import timestamp as fmt_time
from .sessions import Session, resolve_session
from .system import Fail, read_json


def _width() -> int:
    return shutil.get_terminal_size((110, 24)).columns


def print_sessions(sessions: list[Session]) -> None:
    head = f"{'#':>3}  {'Last active':<16}  {'Size':>8}  {'From':<17}  "
    print(head + "Title")
    title_w = max(20, _width() - len(head) - 1)
    for i, s in enumerate(sessions, 1):
        flags = (f" [open in {s.agent}]" if s.running else "") + (" [archived]" if s.archived else "") \
            + ("" if s.importable else " [no transcript]")
        print(f"{i:>3}  {fmt_time(s.last_active):<16}  {fmt_size(s.size):>8}  {s.source_label:<17}  "
              f"{clip(s.title + flags, title_w)}")


def print_plan(plan: list[PlanItem]) -> None:
    title_w = max(20, min(60, _width() - 55))
    print(f"  {'From':<17}  {'Session':<{title_w}}  {'Codex project':<16}  Original")
    for it in plan:
        proj = it.project.name if it.project else "(none)"
        print(f"  {it.session.source_label:<17}  {clip(it.session.title, title_w):<{title_w}}  {clip(proj, 16):<16}  "
              f"{'delete' if it.delete else 'keep'}")


def print_report(report: Report) -> None:
    width = max(20, min(60, _width() - 50))
    print("\nResult:")
    for it in report.items:
        if it.ok:
            where = it.project.name if it.project else "no project"
            gone = " · Original moved to the trash" if it.trashed else ""
            print(f"  ✓ {clip(it.session.title, width):<{width}}  {it.status} → {where}{gone}")
        else:
            print(f"  ✗ {clip(it.session.title, width):<{width}}  failed: {it.detail}")
        if it.ok and it.detail:
            print(f"      {it.detail}")
    if report.filing == "queued":
        print("\nProject filing is waiting for Codex desktop to close. Quit Codex (including from the tray),\n"
              "then run `codex-importer apply` or open `codex-importer` and press Apply.")
    elif report.filing == "filed":
        print("\nFiled into projects. Reopen Codex desktop if it was open.")
    if any(it.trashed for it in report.items):
        print("Trashed sessions can be restored with `codex-importer restore`.")
        if report.claude_open:
            print("Claude desktop is open; it may keep listing deleted sessions until it restarts.")


def load_plan(imp: Importer, path: Path, project, delete: bool) -> list[PlanItem]:
    data = read_json(path, None)
    if data is None:
        raise Fail(f"Plan file not found: {path}")
    defaults: dict = {}
    if isinstance(data, dict):
        defaults, data = data.get("defaults") or {}, data.get("sessions") or []
    if "project" in defaults:
        project = imp.resolve_project(defaults["project"])
    if "action" in defaults:
        delete = str(defaults["action"]).lower() == "delete"
    plan = []
    for entry in data:
        if isinstance(entry, str):
            entry = {"session": entry}
        session = resolve_session(str(entry["session"]), imp.sessions)
        proj = imp.resolve_project(entry["project"]) if "project" in entry else project
        action = str(entry.get("action", "delete" if delete else "keep")).lower()
        if action not in ("keep", "delete"):
            raise Fail(f"Plan entry {entry['session']!r}: action must be keep or delete")
        plan.append(PlanItem(session, proj, action == "delete"))
    return plan


# ------------------------------------------------------------------- commands


def cmd_extension(imp: Importer, args) -> int:
    print(SETUP)
    print(extension_folder(imp.host))
    print("\nRun codex-importer and choose Claude Cloud. " + CONNECT)
    return 0


def connect_cloud(imp: Importer, *, list_only: bool) -> None:
    print(SETUP, file=sys.stderr)
    print(extension_folder(imp.host), file=sys.stderr)
    imp.cloud = CloudBridge(imp.paths.home, list_only=list_only)
    print("\n" + CONNECT, file=sys.stderr)
    print(f"Pairing code   {imp.cloud.code}", file=sys.stderr, flush=True)
    if not imp.cloud.ready.wait(timeout=600):
        raise Fail("Cloud connection timed out. Start again for a new pairing code.")
    if imp.cloud.error:
        raise Fail(imp.cloud.error)
    print(f"Connected to {len(imp.cloud.sessions)} cloud sessions.", file=sys.stderr)


def cmd_list(imp: Importer, args) -> int:
    sessions = [s for s in imp.sessions if args.all or not s.archived]
    if args.json:
        print(json.dumps([s.as_json() for s in sessions], indent=2))
    elif sessions:
        print_sessions(sessions)
    else:
        print("No sessions found.")
    return 0


def cmd_projects(imp: Importer, args) -> int:
    if args.json:
        print(json.dumps([p.as_json() for p in imp.projects], indent=2))
    elif imp.projects:
        for p in imp.projects:
            note = "  (filed when Codex desktop is closed)" if p.needs_codex_closed else ""
            print(f"  {p.name:<20} {p.path}{note}")
    else:
        print("No Codex projects found.")
    return 0


def cmd_import(imp: Importer, args) -> int:
    if not args.sessions and not args.plan:
        if sys.stdin.isatty() and sys.stdout.isatty():
            return run_tui(imp)
        raise Fail("Name the sessions to import or pass --plan (or run in a terminal for the UI).")
    project = imp.resolve_project(args.project) if args.project else None
    if args.plan:
        plan = load_plan(imp, Path(args.plan), project, args.delete)
    else:
        plan = [PlanItem(resolve_session(s, imp.sessions), project, args.delete) for s in args.sessions]
    seen: set[str] = set()
    plan = [it for it in plan if not (it.session.key in seen or seen.add(it.session.key))]
    for it in plan:
        if it.session.cloud_id and it.delete:
            raise Fail("Cloud originals are always kept. Use --keep or set the cloud entry to keep in your plan.")
        if it.delete and it.session.running:
            raise Fail(f"{it.session.title!r} is open in {it.session.agent}. Close it or use --keep.")

    print(f"Plan ({len(plan)} session{'s' * (len(plan) != 1)}):")
    print_plan(plan)
    if args.dry_run:
        print("\nDry run: nothing changed.")
        return 0
    if not args.yes and sys.stdin.isatty():
        if input("\nProceed? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Nothing imported.")
            return 1

    def progress(msg: str, done: int, total: int) -> None:
        print(f"  {msg}")

    report = imp.run(plan, force=args.force, progress=progress)
    print_report(report)
    return 0 if report.ok else 1


def cmd_delete(imp: Importer, args) -> int:
    targets = [resolve_session(s, imp.sessions) for s in args.sessions]
    print("Move these local sessions to the trash:")
    for s in targets:
        print(f"  {s.source_label} · {s.title}")
    if not args.yes and (not sys.stdin.isatty() or input("Proceed? [y/N] ").strip().lower() not in ("y", "yes")):
        print("Nothing deleted.")
        return 1
    code = 0
    for s in targets:
        try:
            imp.trash(s)
            print(f"  ✓ {s.title}")
        except (Fail, OSError) as e:
            print(f"  ✗ {s.title}: {e}")
            code = 1
    return code


def cmd_restore(imp: Importer, args) -> int:
    entries = imp.trash_entries()
    if not args.entries:
        if not entries:
            print("The trash is empty.")
        for e in entries:
            print(f"  {e.path.name}  {e.title}")
        if entries:
            print("\nRestore with `codex-importer restore <name>`.")
        return 0
    code = 0
    for name in args.entries:
        path = Path(name) if Path(name).is_dir() else imp.paths.trash / name
        blocked = imp.restore(path)
        for b in blocked:
            print(f"  ! {b} already exists; left in the trash")
        code |= bool(blocked)
        print(f"  {'✓' if not blocked else '~'} {name}")
    return code


def cmd_apply(imp: Importer, args) -> int:
    pending = imp.pending()
    if not pending:
        print("Nothing is waiting to be filed.")
        return 0
    for p in pending:
        print(f"  {p['title']} → {p['project_name']}")
    count, backup = imp.apply_pending()
    print(f"Filed {count} thread{'s' * (count != 1)}. Open Codex to see them. (Settings backup: {backup})")
    return 0


def run_tui(imp: Importer) -> int:
    from .tui import ImporterApp

    ImporterApp(imp).run()
    return 0


def cloud_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--cloud", "--claude-cloud", action="store_true",
                        help="include Claude Cloud through the paired browser extension")
    parser.add_argument("--antigravity-cloud", action="store_true",
                        help="include remote sessions from the signed-in Antigravity desktop app")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="codex-importer",
        description="Bring coding agent sessions into Codex from Claude Code and Antigravity. Run with no command to open the terminal UI.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("extension", help="set up the Claude Cloud browser extension")
    p.set_defaults(func=cmd_extension)

    p = sub.add_parser("list", help="list local and optionally cloud sessions")
    p.add_argument("--all", action="store_true", help="include archived sessions")
    cloud_options(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("projects", help="list Codex projects")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_projects)

    p = sub.add_parser("import", help="import sessions without the UI")
    cloud_options(p)
    p.add_argument("sessions", nargs="*", metavar="SESSION",
                   help="exact title, session key, or unique native ID or prefix")
    p.add_argument("-p", "--project", help="Codex project name or id ('none' for no project)")
    act = p.add_mutually_exclusive_group()
    act.add_argument("--keep", action="store_true", help="keep original sessions (default)")
    act.add_argument("--delete", action="store_true", help="move them to the trash after importing")
    p.add_argument("--plan", metavar="FILE",
                   help='JSON: [{"session": "...", "project": "...", "action": "keep|delete"}, ...]')
    p.add_argument("--force", action="store_true", help="import again even if already in Codex")
    p.add_argument("--dry-run", action="store_true", help="show the plan and stop")
    p.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("delete", help="move local sessions to the trash without importing")
    p.add_argument("sessions", nargs="+", metavar="SESSION")
    p.add_argument("-y", "--yes", action="store_true")
    p.set_defaults(func=cmd_delete)

    p = sub.add_parser("restore", help="list the trash, or restore sessions from it")
    p.add_argument("entries", nargs="*", metavar="ENTRY")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("apply", aliases=["apply-pending"],
                       help="file waiting threads into Codex desktop projects (Codex must be closed)")
    p.set_defaults(func=cmd_apply)

    args = parser.parse_args(argv)
    try:
        imp = Importer()
        if not args.command:
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                parser.print_help()
                return 0
            return run_tui(imp)
        try:
            if getattr(args, "antigravity_cloud", False):
                imp.connect_antigravity()
            if getattr(args, "cloud", False):
                connect_cloud(imp, list_only=args.command == "list" or getattr(args, "dry_run", False))
            return args.func(imp, args)
        finally:
            imp.disconnect_cloud()
    except (Fail, OSError) as e:
        print(f"codex-importer: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
