from __future__ import annotations

import shutil

import pytest
from textual.widgets import Button, Input, OptionList

from codex_importer.tui import ConfirmScreen, ImporterApp, ProgressScreen, ProjectScreen

from .conftest import HOST_ID

SIZE = (120, 36)


async def ready(pilot, app) -> None:
    for _ in range(50):
        await pilot.pause(0.05)
        if app.sessions and not app.query_one("#sessions").loading:
            return
    raise AssertionError("sessions never loaded")


async def until(pilot, condition, message: str = "condition") -> None:
    for _ in range(100):
        if condition():
            return
        await pilot.pause(0.05)
    raise AssertionError(f"timed out waiting for {message}")


def queue_one(imp) -> None:
    imp._queue([{"thread_id": "t1", "project_id": "proj-research", "project_name": "Research",
                 "host_id": HOST_ID, "title": "Something"}])


async def test_lists_sessions_and_selects_with_keys_and_clicks(world):
    app = ImporterApp(world.importer())
    async with app.run_test(size=SIZE) as pilot:
        await ready(pilot, app)
        assert [s.title for s in app.sessions] == ["Billing refactor", "Data pipeline plan", "Order book basics"]
        assert app.query_one("#banner").display is False
        assert app.query_one("#btn-import", Button).disabled

        await pilot.press("space")
        assert list(app.selected) == [app.sessions[0].key]
        await pilot.click("#sessions", offset=(10, 2))           # one click selects another row
        assert len(app.selected) == 2
        assert not app.query_one("#btn-import", Button).disabled
        await pilot.press("a")                                    # select all
        assert len(app.selected) == 3
        await pilot.press("a")                                    # and none
        assert not app.selected

        await pilot.press("slash")
        assert isinstance(app.focused, Input)
        await pilot.press(*"order")
        assert app.query_one("#sessions").row_count == 1
        await pilot.press("escape")
        assert app.query_one("#sessions").row_count == 3 and app.focused.id == "sessions"


async def test_project_and_keep_delete_choices(world):
    app = ImporterApp(world.importer())
    async with app.run_test(size=SIZE) as pilot:
        await ready(pilot, app)
        await pilot.press("space", "down", "space")
        await pilot.press("p")
        assert isinstance(app.screen, ProjectScreen)
        options = app.screen.query_one(OptionList)
        assert [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)][0] == "No project"
        await pilot.press("down", "down", "enter")              # No project, Website, Research
        assert {app.choices[k].project.name for k in app.selected} == {"Research"}
        assert app.last_project.name == "Research"

        # Newly selected sessions pick up the last project chosen.
        await pilot.press("down", "space")
        assert app.choices[app.sessions[2].key].project.name == "Research"

        app.sessions[0].running = True
        await pilot.press("d")                                    # running one stays "keep"
        assert [app.choices[s.key].delete for s in app.sessions] == [False, True, True]
        await pilot.press("d")
        assert not any(app.choices[s.key].delete for s in app.sessions)


async def test_banner_waits_for_codex_then_applies(world):
    imp = world.importer()
    queue_one(imp)
    world.apps["codex"] = True
    app = ImporterApp(imp)
    async with app.run_test(size=SIZE) as pilot:
        await ready(pilot, app)
        await until(pilot, lambda: app.codex_checked, "the Codex check")
        banner_text = str(app.query_one("#banner-text").render())
        assert app.query_one("#banner").display
        assert "1 imported thread is waiting" in banner_text and "Quit Codex desktop" in banner_text
        assert app.query_one("#apply", Button).disabled

        world.apps["codex"] = False
        app.poll_codex()
        await until(pilot, lambda: not app.query_one("#apply", Button).disabled, "Apply to enable")
        assert "can be filed now" in str(app.query_one("#banner-text").render())
        assert not app.query_one("#apply", Button).disabled

        await pilot.click("#apply")
        await until(pilot, lambda: not app.query_one("#banner").display, "the banner to hide")
        assert imp.pending() == []
        assert app.query_one("#banner").display is False
        assert world.desktop_setting("thread-project-assignments")["t1"]["projectId"] == "proj-research"


async def test_waiting_threads_are_marked_in_the_list(world):
    from codex_importer.system import write_json

    imp = world.importer()
    billing = next(s for s in imp.sessions if s.title == "Billing refactor")
    write_json(imp.paths.ledger, {"version": 1, "imports": [
        {"session_key": billing.key, "claude_session_ids": billing.cli_ids, "title": billing.title,
         "thread_id": "t1", "project_id": None, "project_name": None}]})
    queue_one(imp)
    world.apps["codex"] = True
    app = ImporterApp(imp)
    async with app.run_test(size=SIZE) as pilot:
        await ready(pilot, app)
        await until(pilot, lambda: app.pending_threads, "the waiting list")
        status = app.query_one("#sessions").get_cell(billing.key, "status")
        assert str(status) == "◷ Research"
        assert "once Codex desktop is closed" in str(app.query_one("#details").render())


async def test_trash_tab_restores(world):
    imp = world.importer()
    imp.trash(next(s for s in imp.sessions if s.title == "Order book basics"))
    app = ImporterApp(imp)
    async with app.run_test(size=SIZE) as pilot:
        await ready(pilot, app)
        assert "Order book basics" not in [s.title for s in app.sessions]
        await pilot.click("Tab#--content-tab-tab-trash")
        await pilot.pause(0.1)
        assert app.query_one("#trash").row_count == 1
        await pilot.click("#btn-restore")
        await until(pilot, lambda: "Order book basics" in [s.title for s in app.sessions], "the restore")
        assert "Order book basics" in [s.title for s in app.sessions]
        assert app.query_one("#trash").row_count == 0


@pytest.mark.skipif(shutil.which("codex") is None, reason="needs the Codex CLI")
async def test_full_import_from_the_ui(world):
    imp = world.importer()
    world.apps["codex"] = True
    app = ImporterApp(imp)
    async with app.run_test(size=SIZE) as pilot:
        await ready(pilot, app)
        await pilot.press("down", "down", "space", "p", "down", "down", "enter", "d", "i")
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("enter")                                # "Import 1" has focus
        assert isinstance(app.screen, ProgressScreen)
        screen = app.screen
        for _ in range(200):
            await pilot.pause(0.1)
            if screen.done:
                break
        assert screen.report and screen.report.ok, screen.report
        assert screen.report.filing == "queued"
        await pilot.click("#done")
        for _ in range(100):                                      # the list reloads in the background
            await pilot.pause(0.05)
            if not app.query_one("#sessions").loading and len(app.sessions) == 2:
                break
        assert "Order book basics" not in [s.title for s in app.sessions]   # moved to the trash
        assert app.query_one("#banner").display
        assert app.query_one("#trash").row_count == 1
