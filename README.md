# Codex Importer

Choose which Claude Code sessions to bring into Codex, pick the Codex project each one lands in, and decide whether to keep or delete the Claude copy, all from a terminal UI.

![Codex Importer](docs/screenshot.svg)

Codex's built-in **Import from Claude Code** imports every recent session at once, and none of them go into a project. Codex Importer runs the same importer, but only on the sessions you pick, and then files each one into the project you chose.

## Install

You need Python 3.10+ and the [Codex CLI](https://github.com/openai/codex) (`codex` on your `PATH`). Codex Importer calls Codex's own importer through the CLI.

```bash
uv tool install git+https://github.com/matthewclso/codex-importer
```

or with pipx:

```bash
pipx install git+https://github.com/matthewclso/codex-importer
```

Then run:

```bash
codex-importer
```

To try it without installing:

```bash
uvx --from git+https://github.com/matthewclso/codex-importer codex-importer
```

## Using it

The main screen lists your Claude Code sessions, newest first. Pick the ones you want, choose where they go, and import.

| Key | What it does |
| --- | --- |
| `Space` or click | Select a session |
| `a` | Select all, or none |
| `p` | Choose the Codex project for the selected sessions |
| `d` | Toggle whether the Claude copy is kept or deleted after import |
| `/` | Filter by title (`Esc` clears it) |
| `i` | Import (you get to review the plan first) |
| `q` | Quit |

The buttons at the bottom do the same things with the mouse. Sessions you select after choosing a project get that project too, and the panel under the list shows details for the highlighted session, including whether it was imported before.

### "Waiting to be filed" banner

On Windows with WSL, Codex desktop keeps the record of which project a thread belongs to in its own settings, and holds them in memory while it runs. Codex Importer therefore only files threads into projects while Codex desktop is closed. If Codex is open when you import, the threads are created right away and a yellow banner shows how many are still waiting to be filed:

1. Quit Codex desktop, including from the tray.
2. The banner turns green. Press **Apply now**.
3. Reopen Codex. The threads are in their projects.

The waiting list is saved, so you can also close Codex Importer and apply later, either from the banner or with `codex-importer apply`.

### Keep or delete

If you choose **delete**, the Claude Code session (its transcript, related files and its entry in the Claude desktop app) is moved to a trash folder, and only after it has imported successfully. Restore it from the **Trash** tab or with `codex-importer restore`. A session that is still open in Claude can't be deleted until you close it there.

Importing a session again doesn't create a duplicate. Codex Importer finds the thread it made before and files that one instead (pass `--force` on the command line to import a fresh copy).

## Where it works

| Setup | Status |
| --- | --- |
| Codex desktop and Claude desktop on Windows, sessions running in WSL | Tested |
| Claude Code CLI sessions in WSL | Tested |
| macOS, or Linux without WSL | Experimental. Sessions are imported with Codex's importer and filed through Codex's project API, but this hasn't been tested against the desktop apps yet. |
| Windows without WSL | Not supported |

## Command line

Everything in the UI is also available as commands, for scripts:

```bash
codex-importer list                                   # sessions
codex-importer projects                               # Codex projects
codex-importer import "Billing refactor" -p Research  # import (add --delete to trash the Claude copy)
codex-importer import --plan plan.json                # a different project or action per session
codex-importer apply                                  # file waiting threads (Codex desktop closed)
codex-importer restore                                # list or restore trashed sessions
```

A plan file looks like this:

```json
{
  "defaults": {"project": "Research", "action": "keep"},
  "sessions": [
    {"session": "Billing refactor", "action": "delete"},
    {"session": "Data pipeline plan", "project": "Website"},
    "Order book basics"
  ]
}
```

Sessions can be named by exact title, Claude desktop id, or Claude Code session id (or a unique prefix of one).

## How it works

- **Finding sessions:** it reads `~/.claude/projects` and the Claude desktop app's session list. That covers desktop sessions whose history is only kept on the Windows side.
- **Importing:** each selected transcript is copied to a private staging folder, with the title you see in Claude added to the copy. It then starts `codex app-server` and sends `externalAgentConfig/import` for just those transcripts. This is the importer Codex's own "Import from Claude Code" uses. Your Claude files are never modified.
- **Filing:**
  - **Codex desktop projects on WSL:** it writes to Codex desktop's settings while Codex is closed. A backup is taken first, next to the original, as `.codex-global-state.sqlite.codex-importer-<time>.bak`.
  - **Other Codex projects:** it files threads through Codex's `thread/metadata/update` API.
- **Bookkeeping:** a ledger of imports, the waiting list, logs and the trash are kept in `~/.local/state/codex-importer`.

Things to know:

- Codex only imports a session if the folder it ran in still exists. Codex Importer tells you when that's why a session failed.
- Codex Importer reads and writes private files of the Codex and Claude desktop apps, and their formats can change between versions. Back up anything you can't afford to lose.

### Settings

These environment variables override where things are found:

| Variable | Default |
| --- | --- |
| `CODEX_HOME`, `CODEX_SQLITE_HOME` | `~/.codex`, `~/.codex/sqlite` |
| `CLAUDE_CONFIG_DIR` | `~/.claude` |
| `CODEX_IMPORTER_WINDOWS_HOME` | your Windows profile folder (WSL) |
| `CODEX_IMPORTER_CLAUDE_DESKTOP_DIR` | the Claude desktop app's `claude-code-sessions` folder |
| `CODEX_IMPORTER_CODEX_DESKTOP_HOME` | the folder holding `.codex-global-state.sqlite` |
| `CODEX_IMPORTER_CODEX_BIN` | `codex` on your `PATH` |

## Development

```bash
uv venv && uv pip install -e '.[test]'
.venv/bin/pytest                                     # end-to-end tests run when `codex` is installed
.venv/bin/python docs/screenshot.py docs/screenshot.svg --size 112x32
```

The tests build a fake machine (Claude Code and Claude desktop sessions, plus Codex desktop settings) in a temporary folder, so they never touch your real data.

## Uninstall

```bash
uv tool uninstall codex-importer      # or: pipx uninstall codex-importer
rm -rf ~/.local/state/codex-importer  # its ledger, logs and trash
```

## License

MIT. Codex Importer isn't affiliated with OpenAI or Anthropic.
