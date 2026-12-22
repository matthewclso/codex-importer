"""Synthetic offline logs, a loopback desktop double and real isolated Codex imports."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import uuid
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from codex_importer import antigravity as ag
from codex_importer.cli import main
from codex_importer.engine import PlanItem
from codex_importer.sessions import resolve_session
from codex_importer.system import Fail, write_json
from codex_importer.tui import ImporterApp

from .conftest import write_jsonl
from .test_tui import ready, until

LOCAL, REMOTE, ARCHIVED = [str(uuid.uuid4()) for _ in range(3)]
STAMP = "2026-10-01T01:23:45.123456789Z"
PROMPT = "<USER_REQUEST>\nInspect the package\n</USER_REQUEST>\n<ADDITIONAL_METADATA>private</ADDITIONAL_METADATA>"
LOG = [
    {"type": "USER_INPUT", "content": PROMPT, "source": "USER_EXPLICIT"},
    {"type": "PLANNER_RESPONSE", "content": "Checking…", "thinking": "private", "tool_calls": [
        {"name": "run_command", "args": {"CommandLine": "pwd"}},
        {"name": "view_file", "args": '{"path":"missing.py"}'}]},
    {"type": "GENERIC", "content": "/work/demo"},
    {"type": "ERROR_MESSAGE", "content": "File missing", "status": "ERROR"},
    {"type": "CHECKPOINT", "content": "private"},
    {"type": "PLANNER_RESPONSE", "content": "All done."},
]
STEPS = [
    {"type": "USER_INPUT", "userInput": {"userResponse": "Test cloud 🚀"}},
    {"type": "PLANNER_RESPONSE", "plannerResponse": {
        "thinking": "private", "toolCalls": [{"name": "run_command", "argumentsJson": '{"CommandLine":"ls"}'}]}},
    {"type": "GENERIC", "generic": {"result": {"result": "cloud-output", "metadata": {"secret": "private"}}},
     "metadata": {"toolCall": {"name": "run_command", "argumentsJson": '{"CommandLine":"ls"}'}}},
    {"type": "PLANNER_RESPONSE", "plannerResponse": {"response": "Remote answer."}},
]


def frame(cid):
    body = b"\n$" + cid.encode() + b"\x12\x00"
    return b"\n" + bytes([len(body)]) + body


@pytest.fixture
def root(world):
    root = world.windows / ".gemini/antigravity"
    logs = root / "brain" / LOCAL / ".system_generated/logs"
    write_jsonl(logs / "transcript_full.jsonl", [
        {"step_index": n, "created_at": STAMP, "status": "DONE", **step} for n, step in enumerate(LOG)])
    write_jsonl(logs / "transcript.jsonl", [{"type": "USER_INPUT", "content": "truncated"}])
    for file in (f"annotations/{LOCAL}.pbtxt", f"conversations/{LOCAL}.db", f"presence/{LOCAL}.lock"):
        (root / file).parent.mkdir()
        (root / file).touch()
    (root / "agyhub_summaries_proto.pb").write_bytes(frame(ARCHIVED) + frame(LOCAL))
    with sqlite3.connect(root / "conversation_summaries.db") as db:
        db.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title, workspace_uris,"
                   " parent_conversation_id, not_fully_idle, raw_summary BLOB)")
        db.execute("CREATE VIRTUAL TABLE conversations_fts USING fts5(conversation_id UNINDEXED, user_body)")
        for cid in (LOCAL, ARCHIVED):
            db.execute("INSERT INTO conversation_summaries VALUES (?,?,?, '', 0, ?)",
                       (cid, "Local app", (world.home / "work").as_uri(), b"\x02\xff"))
            db.execute("INSERT INTO conversations_fts VALUES (?, 'searchable')", (cid,))
    return root


@pytest.fixture
def service(root):
    requests = []
    state = {"steps": STEPS, "count": len(STEPS)}

    class Service(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            assert self.headers["x-antigravity-csrf-token"] == "test-only"
            assert self.headers["Connect-Protocol-Version"] == "1"
            method = self.path.rsplit("/", 1)[-1]
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((method, body))
            if method == "SearchConversations":
                assert body["backend"] == "BACKEND_TYPE_REMOTE_AICODE"
                archived = body["filters"]["archivedOnly"]
                result = {"results": [{"cascadeId": ARCHIVED if archived else REMOTE,
                                       "title": "Old AG" if archived else "Remote AG", "lastModifiedTime": STAMP}]}
            elif method == "GetConversationMetadata":
                assert body["conversationId"] == REMOTE
                result = {"numSteps": state["count"], "trajectoryId": "trajectory"}
            else:
                assert method == "GetCascadeTrajectorySteps" and body["cascadeId"] == REMOTE
                assert body["disableRehydration"]
                start = body["stepOffset"]
                result = {"steps": [
                    {**s, "metadata": {"createdAt": STAMP, **s.get("metadata", {})},
                     "type": "CORTEX_STEP_TYPE_" + s["type"], "status": "CORTEX_STEP_STATUS_DONE"}
                    for s in state["steps"][start:start + 2]]}
            self.send_response(state.get("status", 200))
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

    with HTTPServer(("127.0.0.1", 0), Service) as server:
        write_json(root / "daemon/hub_1.json", {"pid": os.getpid(), "httpPort": server.server_port,
                                                "csrfToken": "test-only"})
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield requests, state
        finally:
            server.shutdown()
            thread.join()


def test_local_log_discovery_and_parallel_calls(world, root):
    imp = world.importer()
    local = resolve_session(LOCAL[:9], imp.sessions)
    assert local.key == "antigravity:" + LOCAL and local.title == "Local app"
    assert local.cwd == str(world.home / "work") and local.source_label == "Antigravity"
    assert local.as_json()["antigravity_id"] == LOCAL and local.primary != LOCAL
    dest = world.root / "stage.jsonl"
    ag.write_transcript(local, None, dest)
    assert "private" not in dest.read_text()
    rows = [json.loads(line) for line in dest.read_text().splitlines()]
    assert [r["type"] for r in rows] == ["user", "assistant", "user", "user", "assistant"]
    assert rows[0]["message"]["content"] == "Inspect the package" and rows[0]["timestamp"] == STAMP
    _, first, second = rows[1]["message"]["content"]
    assert first["input"] == {"CommandLine": "pwd"} and second["input"] == {"path": "missing.py"}
    for row, block, error in ((rows[2], first, False), (rows[3], second, True)):
        result = row["message"]["content"][0]
        assert result["tool_use_id"] == block["id"] and result["is_error"] is error
    assert [r["parentUuid"] for r in rows] == [None] + [r["uuid"] for r in rows[:-1]]
    # The short transcript and other app data roots work without an index.
    local.transcript.unlink()
    (root / "conversation_summaries.db").unlink()
    (root / "annotations" / f"{LOCAL}.pbtxt").write_text("archived: true")
    assert ag.discover(imp.host)[0].archived
    assert ag.discover(imp.host)[0].title == "truncated"
    write_jsonl(world.home / ".gemini/antigravity-cli/brain" / world.ids["cli"] /
                ".system_generated/logs/transcript.jsonl", LOG)
    imp.refresh()
    with pytest.raises(Fail, match="matches 2"):
        resolve_session(world.ids["cli"], imp.sessions)
    assert resolve_session("antigravity:" + world.ids["cli"], imp.sessions).primary != world.ids["cli"]


def test_missing_or_reordered_results():
    steps = [{"type": "PLANNER_RESPONSE", "step_index": 1,
              "tool_calls": [{"name": "first", "id": "x"}, {"name": "next", "id": "y"}]},
             {"type": "GENERIC", "step_index": 3, "content": "second"}]
    msgs = list(ag._messages(steps))
    assert msgs[1][1]["content"][0]["tool_use_id"] == "y"
    steps[1]["tool_call_id"] = "x"
    assert list(ag._messages(steps))[1][1]["content"][0]["tool_use_id"] == "x"


def test_cloud_discovery_and_cli_opt_in(world, service, capsys):
    requests, state = service
    assert main(["list", "--json"]) == 0
    assert "Remote AG" not in capsys.readouterr().out and not requests
    assert main(["list", "--antigravity-cloud", "--all", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {r["title"] for r in rows if r["source"] == "antigravity-cloud"} == {"Remote AG", "Old AG"}
    assert main(["import", "--antigravity-cloud", REMOTE, "--dry-run", "-p", "Website"]) == 0
    assert "Website" in capsys.readouterr().out
    assert main(["import", "--antigravity-cloud", "Remote AG", "--delete", "-y"]) == 1
    assert "always kept" in capsys.readouterr().err
    assert all(m == "SearchConversations" for m, _ in requests)
    state["status"] = 403
    assert main(["list", "--antigravity-cloud"]) == 1
    error = capsys.readouterr().err
    assert "403" in error and "test-only" not in error


def test_cloud_interrupted_download_and_local_failure(world, root, service):
    _, state = service
    imp = world.importer()
    imp.connect_antigravity()
    remote = resolve_session(REMOTE, imp.sessions)
    with pytest.raises(Fail, match="always kept"):
        imp.trash(remote)
    with pytest.raises(Fail, match="listed"):
        list(imp.antigravity_cloud.steps(LOCAL))
    state["count"] += 1
    item = PlanItem(remote)
    imp._stage(item, world.root / "stage")
    assert item.status == "failed" and "Incomplete" in item.detail
    assert not list((world.root / "stage").rglob("*.jsonl"))
    local = resolve_session(LOCAL, imp.sessions)
    with pytest.raises(Fail, match="Quit Antigravity"):
        imp.trash(local)
    local.transcript.write_text('{"type":"USER_INPUT","content":"visible"}\n{broken')
    item = PlanItem(local, delete=True)
    imp._stage(item, world.root / "stage")
    assert item.status == "failed" and not item.staged and local.transcript.exists()
    assert not list((world.root / "stage").rglob("*.jsonl"))


def test_trash_and_restore_only_selected_rows(world, root):
    imp = world.importer()
    local = resolve_session(LOCAL, imp.sessions)
    db_path = root / "conversation_summaries.db"
    sidebar = root / "agyhub_summaries_proto.pb"
    entry = imp.trash(local)
    assert not local.transcript.exists() and not (root / "conversations" / f"{LOCAL}.db").exists()
    assert sidebar.read_bytes() == frame(ARCHIVED)
    with sqlite3.connect(db_path) as db:
        for table in ("conversation_summaries", "conversations_fts"):
            assert db.execute(f"SELECT conversation_id FROM {table}").fetchall() == [(ARCHIVED,)]
        db.execute("UPDATE conversation_summaries SET title='newer' WHERE conversation_id=?", (ARCHIVED,))
    conflict = root / "annotations" / f"{LOCAL}.pbtxt"
    conflict.touch()
    assert imp.restore(entry) == [str(conflict)] and not local.transcript.exists()
    conflict.unlink()
    assert imp.restore(entry) == [] and local.transcript.exists()
    assert sidebar.read_bytes() == frame(ARCHIVED) + frame(LOCAL)
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT count(*) FROM conversations_fts WHERE conversations_fts MATCH 'searchable'").fetchone() == (2,)
        assert db.execute("SELECT title FROM conversation_summaries WHERE conversation_id=?", (ARCHIVED,)).fetchone() == ("newer",)
        assert db.execute("SELECT raw_summary FROM conversation_summaries WHERE conversation_id=?", (LOCAL,)).fetchone() == (b"\x02\xff",)


def test_trash_rolls_back_failure_and_rejects_unknown_sidebar(world, root, monkeypatch):
    imp = world.importer()
    local = resolve_session(LOCAL, imp.sessions)
    sidebar = root / "agyhub_summaries_proto.pb"
    before = sidebar.read_bytes()
    sidebar.write_bytes(b"bad index")
    with pytest.raises(Fail, match="sidebar"):
        imp.trash(local)
    sidebar.write_bytes(before)
    move = shutil.move

    def fail_db(src, dst):
        if src.endswith(".db"):
            raise OSError("move failed")
        return move(src, dst)

    monkeypatch.setattr(shutil, "move", fail_db)
    with pytest.raises(OSError, match="move failed"):
        imp.trash(local)
    assert local.transcript.exists() and sidebar.read_bytes() == before and not imp.trash_entries()
    with sqlite3.connect(root / "conversation_summaries.db") as db:
        assert db.execute("SELECT count(*) FROM conversation_summaries").fetchone() == (2,)


async def test_mixed_picker(world, service):
    app = ImporterApp(world.importer())
    async with app.run_test(size=(112, 32)) as pilot:
        await ready(pilot, app)
        await pilot.press("g")
        await until(pilot, lambda: len(app.sessions) == 6)
        await pilot.press("a", "d")
        assert len(app.selected) == 6
        for session in app.sessions:
            assert app.choices[session.key].delete == (not session.cloud_id)
        await pilot.click("#btn-antigravity")
        await until(pilot, lambda: len(app.sessions) == 4)
        assert len(app.selected) == 4


@pytest.mark.skipif(shutil.which("codex") is None, reason="needs the Codex CLI")
def test_real_codex_tool_history_and_repeat_import(world, root, service):
    requests, _ = service
    imp = world.importer()
    imp.connect_antigravity()
    remote, local, claude = [resolve_session(x, imp.sessions) for x in (REMOTE, LOCAL, "Billing refactor")]
    project = replace(imp.resolve_project("Research"), path=str(world.home / "work"))
    # The signed-in service can close after the conversation is listed.
    (root / "daemon/hub_1.json").unlink()
    items = [PlanItem(remote, project, delete=True), PlanItem(local, project, delete=True), PlanItem(claude)]
    report = imp.run(items)
    assert report.ok and report.filing == "filed"
    assert not items[0].delete and not items[0].trashed and items[1].trashed
    assert [body["stepOffset"] for method, body in requests if method == "GetCascadeTrajectorySteps"] == [0, 2]
    with sqlite3.connect(imp.paths.codex_sqlite_home / "state_5.sqlite") as db:
        assert db.execute("SELECT count(*) FROM threads").fetchone() == (3,)
        for it, texts in zip(items[:2], (["Test cloud 🚀", "run_command", "ls", "cloud-output", "Remote answer."],
                                        ["Inspect the package", "pwd", "missing.py", "/work/demo", "File missing", "All done."])):
            title, cwd, path = db.execute("SELECT title,cwd,rollout_path FROM threads WHERE id=?", (it.thread_id,)).fetchone()
            assert title == it.session.title and cwd == project.path
            rows = [json.loads(line) for line in Path(path).read_text().splitlines()]
            history = "\n".join(c.get("text", "") for r in rows if r["type"] == "response_item"
                                for c in r["payload"].get("content", []))
            assert "private" not in history and "external_agent_tool_result" in history
            positions = [history.index(text) for text in texts]
            assert positions == sorted(positions)
    assert imp.restore(items[1].trashed) == []
    requests.clear()
    again = imp.run([PlanItem(remote), PlanItem(local)])
    assert not requests and [i.thread_id for i in again.items] == [i.thread_id for i in items[:2]]


def test_restore_recovers_after_interrupted_moves(world, root):
    imp = world.importer()
    local = resolve_session(LOCAL, imp.sessions)
    sidebar = root / "agyhub_summaries_proto.pb"
    index = root / "conversation_summaries.db"
    original = index.read_bytes(), sidebar.read_bytes()
    entry = imp.trash(local)
    # Simulate exit after moving only the brain folder, before committing the shared indexes.
    index.write_bytes(original[0])
    sidebar.write_bytes(original[1])
    for move in json.loads((entry / "manifest.json").read_text())["moved"][1:]:
        shutil.move(move["to"], move["from"])
    assert not local.transcript.exists()
    assert imp.restore(entry) == []
    assert local.transcript.exists() and sidebar.read_bytes() == original[1]
    with sqlite3.connect(index) as db:
        assert db.execute("SELECT count(*) FROM conversations_fts").fetchone() == (2,)


def test_incomplete_tool_step_does_not_duplicate_call():
    call = {"name": "run_command", "id": "one", "args": {"CommandLine": "pwd"}}
    start = {"type": "PLANNER_RESPONSE", "tool_calls": [call]}
    partial = {"type": "GENERIC", "status": "RUNNING", "tool_call": call}
    result = {**partial, "status": "DONE", "content": "finished"}
    messages = list(ag._messages([start, partial, result, result]))
    assert [m[0] for m in messages] == ["assistant", "user"]
    assert messages[-1][1]["content"][0]["content"] == "finished"


def test_stale_hub_and_busy_presence_lock(world, root, monkeypatch):
    import fcntl

    imp = world.importer()
    local = resolve_session(LOCAL, imp.sessions)
    hub = root / "daemon/hub_123.json"
    write_json(hub, {"pid": 123, "httpPort": 50000, "csrfToken": "never-send"})
    monkeypatch.setattr(ag, "daemon_alive", lambda path, pid: False)
    monkeypatch.setattr(ag.AntigravityCloud, "_read", lambda *a, **kw: pytest.fail("contacted stale daemon"))
    with pytest.raises(Fail, match="Open Antigravity"):
        imp.connect_antigravity()
    hub.unlink()
    with (root / "presence" / f"{LOCAL}.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(Fail, match="Quit Antigravity"):
            imp.trash(local)
    assert local.transcript.exists() and not imp.trash_entries()
