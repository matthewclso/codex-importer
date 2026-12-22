"""Render the terminal UI against sample data and save it as an SVG.

    python docs/screenshot.py docs/screenshot.svg [--dialog project|confirm]
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codex_importer.system import write_json  # noqa: E402
from tests.conftest import make_world, transcript_lines, write_jsonl  # noqa: E402

SAMPLE = [
    ("Migrate auth to OAuth 2.1", 0.4),
    ("Fix flaky checkout E2E tests", 5),
    ("Postgres index tuning", 30),
    ("Design the onboarding flow", 52),
    ("Investigate memory leak in worker", 100),
    ("Write release notes for v2.4", 200),
]


async def render(out: Path, dialog: str | None, size: tuple[int, int] = (118, 34)) -> None:
    from codex_importer.sessions import Session
    from codex_importer.tui import ImporterApp

    temp = tempfile.TemporaryDirectory(prefix="codex-importer-shot-")
    root = Path(temp.name)
    world = make_world(root, os.environ.__setitem__, lambda k: os.environ.pop(k, None))
    work = world.home / "work"
    ids = {}
    for title, hours in SAMPLE:
        sid = ids[title] = str(uuid.uuid4())
        if title in ("Migrate auth to OAuth 2.1", "Postgres index tuning"):
            path = world.windows / ".gemini/antigravity/brain" / sid / ".system_generated/logs/transcript_full.jsonl"
            write_jsonl(path, [{"type": "USER_INPUT", "content": title}], time.time() - hours * 3600)
            continue
        path = world.claude / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(work)) / f"{sid}.jsonl"
        write_jsonl(path, transcript_lines(sid, str(work), title, "Done.", title), time.time() - hours * 3600)
    imp = world.importer()
    cloud_id = str(uuid.uuid4())
    imp.antigravity_cloud = SimpleNamespace(sessions=[
        Session("antigravity-cloud:" + cloud_id, "Review checkout flow", str(world.home),
                time.time() - 3 * 3600, [], None, cloud_id=cloud_id, antigravity_id=cloud_id)])
    # One session imported earlier, to show how that looks.
    write_json(imp.paths.ledger, {"version": 1, "imports": [{
        "session_key": ids["Fix flaky checkout E2E tests"], "claude_session_ids": [ids["Fix flaky checkout E2E tests"]],
        "title": "Fix flaky checkout E2E tests", "thread_id": "019a3c2e-5b7d-7f10-9c4e-2d8b6a1f0e93",
        "project_id": "proj-website", "project_name": "Website", "imported_at": "2026-01-01T00:00:00"}]})
    imp._queue([{"thread_id": f"t{i}", "project_id": "proj-research", "project_name": "Research",
                 "host_id": "remote-wsl:TestDistro", "title": f"t{i}"} for i in range(3)])
    world.apps["codex"] = True

    app = ImporterApp(imp)
    async with app.run_test(size=size) as pilot:
        await pilot.pause(0.5)
        table = app.query_one("#sessions")
        for row in (0, 2, 4):
            table.move_cursor(row=row)
            await pilot.press("space")
        research = imp.resolve_project("Research")
        website = imp.resolve_project("Website")
        app.last_project = research
        for key in list(app.selected):
            app.choices[key].project = research
        app.choices[list(app.selected)[-1]].project = website
        app.choices[next(iter(app.selected))].delete = True
        app.rebuild()
        table.move_cursor(row=3)
        await pilot.pause(0.3)
        if dialog == "project":
            await pilot.press("p")
        elif dialog == "confirm":
            await pilot.press("i")
        elif dialog == "results":
            await pilot.press("i", "enter")
            for _ in range(300):
                await pilot.pause(0.1)
                if getattr(app.screen, "done", False):
                    break
        await pilot.pause(0.6)
        app.save_screenshot(filename=out.name, path=str(out.parent))
    temp.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    parser.add_argument("--dialog", choices=["project", "confirm", "results"])
    parser.add_argument("--size", default="118x34")
    args = parser.parse_args()
    asyncio.run(render(args.out.resolve(), args.dialog, tuple(map(int, args.size.split("x")))))
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
