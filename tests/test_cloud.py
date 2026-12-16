"""Exercise the browser protocol locally, without a browser account or real user files."""

from __future__ import annotations

import http.client
import json
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from textual.widgets import Button

from codex_importer.claude import resolve_session
from codex_importer.cli import main
from codex_importer.cloud import CloudBridge, cloud_session, write_transcript
from codex_importer.engine import PlanItem
from codex_importer.system import Fail
from codex_importer.tui import CloudScreen, ImporterApp

from .test_tui import ready, until

ORIGIN = "chrome-extension://" + "a" * 32
ROW = {"id": "cse_Example", "title": "Cloud notes", "date": "2026-12-10T14:15:00.012345678Z"}
OTHER = {**ROW, "id": "session_Other", "title": "Archived one", "archived": True}


def event(kind, text, seq):
    return {"event_id": f"event_{seq}", "sequence_num": seq, "created_at": f"2026-12-10T14:15:0{seq}.000Z",
            "payload": {"type": kind, "message": {"role": kind, "content": text}}}


USER = event("user", "A synthetic prompt", 1)
ANSWER = event("assistant", [{"type": "text", "text": "A synthetic answer"}], 2)


def send(bridge, route, data, *, secret=None, origin=ORIGIN, status=200):
    con = http.client.HTTPConnection("127.0.0.1", bridge.server_port, timeout=10)
    try:
        con.request("POST", "/" + route, json.dumps(data), {
            "Origin": origin, "X-Pair-Code": secret or bridge.secret, "Content-Type": "application/json",
        })
        response = con.getresponse()
        assert response.status == status
        if status == 200:
            return json.loads(response.read())
    finally:
        con.close()


def pair(bridge):
    send(bridge, "pair", {"version": 1})
    send(bridge, "list", {"sessions": [ROW, OTHER, {**ROW, "id": "session_Example"}]})


def test_extension_setup(world, capsys):
    assert main(["extension"]) == 0
    text = capsys.readouterr().out
    assert "Load unpacked" in text and "claude.ai/code" in text
    assets = world.importer().paths.state_dir / "extension"
    assert {p.name for p in assets.iterdir()} == {"manifest.json", "open.js", "connect.html", "claude.js", "connect.js"}
    manifest = json.loads((assets / "manifest.json").read_text())
    assert set(manifest["permissions"]) == {"activeTab", "scripting"}
    assert manifest["host_permissions"] == ["http://127.0.0.1/*"]


def test_pairing_scope_and_failure(world):
    bridge = CloudBridge(world.home)
    try:
        assert bridge.server_address[0] == "127.0.0.1"
        send(bridge, "pair", {}, secret="wrong", status=403)
        send(bridge, "pair", {}, origin="https://example.org", status=403)
        assert not bridge.origin
        pair(bridge)
        assert len(bridge.sessions) == 2
        send(bridge, "next", {}, origin=ORIGIN.replace("a" * 32, "b" * 32), status=403)
        send(bridge, "page", {"id": ROW["id"], "events": [], "last": True}, status=400)
        assert bridge.error
    finally:
        bridge.close()


def test_abandoned_download_cannot_leak_into_next_session(world):
    bridge = CloudBridge(world.home)
    try:
        pair(bridge)
        first, second = bridge.sessions
        with ThreadPoolExecutor(1) as pool:
            stream = bridge.pages(first.cloud_id)
            page = pool.submit(next, stream)
            assert send(bridge, "next", {})["id"] == first.cloud_id
            send(bridge, "page", {"id": first.cloud_id, "events": [USER], "last": False})
            assert page.result() == [USER]
            stream.close()  # A failed disk write stops the consumer mid-stream.
            send(bridge, "page", {"id": first.cloud_id, "events": [ANSWER], "last": True})
            pages = pool.submit(list, bridge.pages(second.cloud_id))
            assert send(bridge, "next", {})["id"] == second.cloud_id
            send(bridge, "page", {"id": second.cloud_id, "events": [USER], "last": True})
            assert pages.result() == [[USER]]
    finally:
        bridge.close()


def test_transcript_preserves_turns_and_handles_empty_stream(world):
    s = cloud_session(ROW, world.home)
    assert cloud_session({**ROW, "id": "session_Example"}, world.home).primary == s.primary
    assert s.source == "cloud" and s.importable and s.transcript is None
    assert resolve_session("cse_Example", [s]) is resolve_session("session_Example", [s]) is s
    with pytest.raises(Fail, match="always kept"):
        world.importer().trash(s)
    dest = world.root / "staged.jsonl"
    tool = event("assistant", [{"type": "tool_use", "id": "tool", "name": "Read", "input": {}}], 3)
    result = event("user", [{"type": "tool_result", "tool_use_id": "tool", "content": "result"}], 4)
    write_transcript(s, [[USER, ANSWER], [ANSWER, tool, result, {"payload": {"type": "system"}}]], dest)
    records = [json.loads(line) for line in dest.read_text().splitlines()]
    assert [r["message"] for r in records] == [e["payload"]["message"] for e in (USER, ANSWER, tool, result)]
    assert all(r["cwd"] == str(world.home) and r["sessionId"] == s.primary for r in records)
    assert [r["parentUuid"] for r in records] == [None] + [r["uuid"] for r in records[:-1]]
    assert records[0]["timestamp"] == USER["created_at"]
    with pytest.raises(Fail, match="no importable"):
        write_transcript(s, [[]], dest)


def test_cloud_cli_is_opt_in(world, capsys, monkeypatch):
    def connected(imp, *, list_only):
        imp.cloud = CloudBridge(world.home)
        pair(imp.cloud)
    monkeypatch.setattr("codex_importer.cli.connect_cloud", connected)
    assert main(["list", "--json"]) == 0
    assert "Cloud notes" not in capsys.readouterr().out
    assert main(["list", "--json", "--cloud", "--all"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {r["key"] for r in rows if r["source"] == "cloud"} == {"session_Example", "session_Other"}
    assert main(["import", "--cloud", "cse_Example", "--dry-run", "-p", "Research"]) == 0
    assert "Research" in capsys.readouterr().out
    assert main(["import", "--cloud", "--delete", "Cloud notes", "--yes"]) == 1
    assert "always kept" in capsys.readouterr().err


@pytest.mark.skipif(shutil.which("codex") is None, reason="needs the Codex CLI")
def test_mixed_import_partially_failed_and_repeated(world):
    imp = world.importer()
    imp.cloud = bridge = CloudBridge(world.home)
    pair(bridge)
    one, two = bridge.sessions
    local = resolve_session("Billing refactor", imp.sessions)
    project = imp.resolve_project("Research")
    # A project assignment and a real working folder on the fake WSL host.
    project = replace(project, path=str(world.home / "work"))

    def browser():
        for s in (one, two):
            assert send(bridge, "next", {}) == {"id": s.cloud_id}
            send(bridge, "page", {"id": s.cloud_id, "events": [USER], "last": False})
            if s is two:
                send(bridge, "page", {"id": s.cloud_id, "error": "Interrupted by the browser"})
            else:
                send(bridge, "page", {"id": s.cloud_id, "events": [ANSWER], "last": True})

    try:
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(browser)
            report = imp.run([PlanItem(one, project, delete=True), PlanItem(two), PlanItem(local)])
            future.result()
        good, failed, local_item = report.items
        assert good.ok and local_item.ok and not good.delete and not good.trashed
        assert not failed.ok and "Interrupted" in failed.detail
        assert not list(imp.paths.cache_dir.glob("stage-*"))
        assert world.desktop_setting("thread-project-assignments")[good.thread_id]["projectId"] == project.id
        with sqlite3.connect(imp.paths.codex_sqlite_home / "state_5.sqlite") as db:
            title, cwd, path = db.execute("SELECT title,cwd,rollout_path FROM threads WHERE id=?",
                                          (good.thread_id,)).fetchone()
            assert (title, cwd) == (one.title, project.path)
            content = Path(path).read_text()
            assert content.index("A synthetic prompt") < content.index("A synthetic answer")
            assert db.execute("SELECT count(*) FROM threads").fetchone()[0] == 2

        # A known thread should be filed without asking the browser for any pages.
        imp.disconnect_cloud()
        again = imp.run([PlanItem(one)])
        assert again.items[0].thread_id == good.thread_id
        assert again.items[0].status == "already in Codex"
    finally:
        imp.disconnect_cloud()


async def test_cloud_setup_and_mixed_selection(world):
    app = ImporterApp(world.importer())
    async with app.run_test(size=(80, 24)) as pilot:
        await ready(pilot, app)
        await pilot.press("space", "c")
        assert isinstance(app.screen, CloudScreen)
        assert app.screen.query_one("#copy-code", Button).region.bottom <= 24
        await pilot.press("escape")
        assert not app.importer.cloud
        await pilot.click("#btn-cloud")
        pair(app.screen.bridge)
        await until(pilot, lambda: len(app.sessions) == 5)
        assert len(app.selected) == 1
        await pilot.press("a", "d")
        assert len(app.selected) == 5
        for s in app.sessions:
            assert app.choices[s.key].delete == (not s.cloud_id)
        await pilot.press("p", "down", "enter")
        assert all(app.choices[k].project.name == "Website" for k in app.selected)
        await pilot.click("#btn-cloud")
        await until(pilot, lambda: len(app.sessions) == 3)
        assert len(app.selected) == 3 and not app.importer.cloud
