from __future__ import annotations

import json
import shutil
import sqlite3

import pytest

from codex_importer import fmt
from codex_importer.claude import resolve_session, scan_transcript
from codex_importer.cli import main
from codex_importer.engine import PlanItem
from codex_importer.system import Fail

from .conftest import HOST_ID


def by_title(imp, title):
    return next(s for s in imp.sessions if s.title == title)


def test_discovers_cli_and_desktop_sessions(world):
    imp = world.importer()
    titles = {s.title: s for s in imp.sessions}
    # Desktop sessions use the Claude app's title; their transcripts are not listed twice.
    assert set(titles) == {"Billing refactor", "Data pipeline plan", "Order book basics", "Old experiment"}
    hist = titles["Order book basics"]
    assert hist.source == "app"
    assert hist.cli_ids == [world.ids["app_hist"], world.ids["app_hist_prior"]]
    assert hist.transcript.parent.name == f"ssh-{world.ids['app_hist']}"   # Windows mirror
    assert titles["Data pipeline plan"].transcript.parent.parent == world.claude / "projects"
    assert titles["Old experiment"].archived
    assert titles["Billing refactor"].source == "cli"
    # Newest first.
    assert [s.title for s in imp.sessions][:2] == ["Billing refactor", "Data pipeline plan"]


def test_resolve_session(world):
    imp = world.importer()
    assert resolve_session("order book basics", imp.sessions).key == "local_hist"
    assert resolve_session(world.ids["app_hist"][:8], imp.sessions).key == "local_hist"
    assert resolve_session("local_live", imp.sessions).key == "local_live"
    with pytest.raises(Fail, match="matches 2 sessions"):   # shared by two desktop sessions
        resolve_session(world.ids["app_hist_prior"], imp.sessions)
    with pytest.raises(Fail, match="No Claude Code session"):
        resolve_session("nope", imp.sessions)


def test_scan_transcript_prefers_custom_title(world):
    path = next(world.claude.glob(f"projects/*/{world.ids['cli']}.jsonl"))
    assert scan_transcript(path) == {"title": "Billing refactor", "cwd": str(world.home / "work"),
                                     "first_prompt": "Refactor the billing module"}


def test_projects_come_from_codex_desktop_for_this_wsl_host(world):
    imp = world.importer()
    assert [p.name for p in imp.projects] == ["Website", "Research"]   # desktop order; other host hidden
    assert all(p.kind == "desktop" and p.host_id == HOST_ID for p in imp.projects)
    assert imp.resolve_project("research").id == "proj-research"
    assert imp.resolve_project("none") is None
    with pytest.raises(Fail, match="No Codex project"):
        imp.resolve_project("Nope")


def test_apply_pending_files_threads_and_keeps_other_settings(world):
    imp = world.importer()
    imp._queue([{"thread_id": "t1", "project_id": "proj-research", "project_name": "Research",
                 "host_id": HOST_ID, "title": "x"}])
    world.apps["codex"] = True
    with pytest.raises(Fail, match="still open"):
        imp.apply_pending()
    assert len(imp.pending()) == 1

    world.apps["codex"] = False
    count, backup = imp.apply_pending()
    assert count == 1 and backup.exists() and imp.pending() == []
    assignments = world.desktop_setting("thread-project-assignments")
    assert assignments["t1"] == {"projectKind": "remote", "projectId": "proj-research", "hostId": HOST_ID}
    assert "existing" in assignments
    assert world.desktop_setting("thread-project-membership-host-ids") == {"t1": HOST_ID}
    assert world.desktop_setting("projectless-thread-ids") == ["keep-me"]


def test_trash_and_restore_desktop_session(world):
    imp = world.importer()
    session = by_title(imp, "Order book basics")
    meta = session.desktop_meta
    entry = imp.trash(session)

    assert not meta.exists()
    assert not (world.windows / ".claude/projects" / f"ssh-{world.ids['app_hist']}").exists()
    tombstones = sorted(p.name for p in meta.parent.glob("deleted_*"))
    assert tombstones == sorted(f"deleted_{i}" for i in ("hist", world.ids["app_hist"], world.ids["app_hist_prior"]))
    assert "Order book basics" not in {s.title for s in imp.sessions}
    assert [e.title for e in imp.trash_entries()] == ["Order book basics"]

    assert imp.restore(entry) == []
    assert meta.exists() and not list(meta.parent.glob("deleted_*"))
    assert "Order book basics" in {s.title for s in imp.sessions}
    assert imp.trash_entries() == []


def test_running_session_cannot_be_trashed(world):
    imp = world.importer()
    session = by_title(imp, "Billing refactor")
    session.running = True
    with pytest.raises(Fail, match="still open"):
        imp.trash(session)


def test_cli_list_and_dry_run(world, capsys):
    assert main(["list"]) == 0
    out = capsys.readouterr().out
    assert "Billing refactor" in out and "Old experiment" not in out
    assert main(["import", "--dry-run", "-p", "Research", "--delete", "Order book basics"]) == 0
    out = capsys.readouterr().out
    assert "Order book basics" in out and "Research" in out and "delete" in out
    assert main(["import", "-y", "-p", "Nope", "Billing refactor"]) == 1
    assert "No Codex project" in capsys.readouterr().err


def test_ago():
    import datetime as dt

    now = dt.datetime(2026, 3, 10, 12, 0)
    assert fmt.ago((now - dt.timedelta(minutes=5)).timestamp(), now) == "5 min ago"
    assert fmt.ago((now - dt.timedelta(hours=3)).timestamp(), now) == "3 h ago"
    assert fmt.ago((now - dt.timedelta(days=1)).timestamp(), now) == "yesterday"
    assert fmt.ago(dt.datetime(2026, 1, 2).timestamp(), now) == "Jan 2"
    assert fmt.ago(dt.datetime(2025, 1, 2).timestamp(), now) == "Jan 2 2025"


@pytest.mark.skipif(shutil.which("codex") is None, reason="needs the Codex CLI")
def test_end_to_end_import_with_real_codex(world):
    imp = world.importer()
    research = imp.resolve_project("Research")
    plan = [PlanItem(by_title(imp, "Order book basics"), research, delete=True),
            PlanItem(by_title(imp, "Billing refactor"), None, delete=False)]
    world.apps["codex"] = True                       # Codex desktop open: filing must wait
    events = []
    report = imp.run(plan, progress=lambda m, d, t: events.append(m))

    assert [it.status for it in report.items] == ["imported", "imported"], [it.detail for it in report.items]
    assert report.filing == "queued" and len(imp.pending()) == 1
    assert report.items[0].trashed and report.items[0].trashed.exists()
    assert events[-1] == "Done"

    con = sqlite3.connect(world.home / ".codex/sqlite/state_5.sqlite")
    titles = dict(con.execute("SELECT id, title FROM threads").fetchall())
    con.close()
    # Codex shows the title the Claude app showed, not the transcript's own title.
    assert titles[report.items[0].thread_id] == "Order book basics"
    assert titles[report.items[1].thread_id] == "Billing refactor"

    # Running again finds the existing thread instead of importing a copy.
    again = imp.run([PlanItem(by_title(imp, "Billing refactor"))])
    assert again.items[0].status == "already in Codex"
    assert again.items[0].thread_id == report.items[1].thread_id

    # A session whose folder is gone fails with a reason instead of silently.
    shutil.rmtree(world.home / "work")
    gone = imp.run([PlanItem(by_title(imp, "Data pipeline plan"))])
    assert gone.items[0].status == "failed" and "no longer exists" in gone.items[0].detail

    world.apps["codex"] = False
    assert imp.apply_pending()[0] == 1
    assigned = world.desktop_setting("thread-project-assignments")[report.items[0].thread_id]
    assert assigned["projectId"] == "proj-research"
    ledger = json.loads((world.home / ".local/state/codex-importer/imports.json").read_text())
    assert {r["title"] for r in ledger["imports"]} == {"Order book basics", "Billing refactor"}
