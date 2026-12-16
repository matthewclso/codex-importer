# Codex Importer

Pick local and [cloud Claude Code sessions](#cloud-sessions), select a Codex project for each, and import them together. Cloud originals always stay in Claude.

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

The main screen starts with local sessions, newest first. Choose **Connect cloud** to include sessions from Claude Code on the web, desktop or mobile. Local imports work without a browser.

| Key | What it does |
| --- | --- |
| `Space` or click | Select a session |
| `a` | Select all visible sessions, or none |
| `c` | Connect or disconnect Claude Code cloud |
| `p` | Choose the Codex project for the selected sessions |
| `d` | Toggle keep or delete for selected local sessions |
| `/` | Filter by title (`Esc` clears it) |
| `i` | Import (you get to review the plan first) |
| `q` | Quit |

Sessions you select after choosing a project get that project too, and the panel under the list shows details for the highlighted session, including whether it was imported before.

### Cloud sessions

**Install the bundled extension once**

1. Run `codex-importer` and click **Connect cloud** next to the filter. Click **Copy folder**. You can also run `codex-importer extension` to print the folder path.
2. In Chrome, open `chrome://extensions`. In Edge, open `edge://extensions`. Turn on **Developer mode** and click **Load unpacked**.
3. Paste the folder path into the folder picker and select the folder containing `manifest.json`. On WSL the importer shows a Windows path. Look for **Codex Importer** in the browser's Extensions menu. Pin it for easier access.

**Connect and import**

1. In **Connect cloud**, click **Copy code**. Only use a code from your own running importer.
2. Sign in at [claude.ai/code](https://claude.ai/code). While viewing that tab, click **Extensions → Codex Importer**. Paste the pairing code in the new tab and click **Connect**. Choose your workspace if asked.
3. Leave both tabs open. Return to the terminal. Rows marked **Cloud** appear alongside local sessions. Select one or more with Space, press `p` for a project, then `i` to review and confirm. Only selected new sessions need their transcripts downloaded.
4. Choose **Disconnect cloud** or quit when finished. Each new connection uses a fresh code.

The selected project's folder becomes the working directory for a new cloud thread. Without a project it uses your home folder. Importing brings over conversation history. It does not check out code, transfer the cloud environment or delete anything in Claude.

**If pairing fails**, start a new connection and check that you clicked the extension on the signed-in Code tab. The terminal and browser must be on the same machine with localhost access between them. After upgrading, run `codex-importer extension`, then click **Reload** on the browser's extensions page. The earlier standalone **Cloud Session Export** prototype cannot pair with this importer.

### "Waiting to be filed" banner

On Windows with WSL, Codex desktop keeps the record of which project a thread belongs to in its own settings, and holds them in memory while it runs. Codex Importer therefore only files threads into projects while Codex desktop is closed. If Codex is open when you import, the threads are created right away and a yellow banner shows how many are still waiting to be filed:

1. Quit Codex desktop, including from the tray.
2. The banner turns green. Press **Apply now**.
3. Reopen Codex. The threads are in their projects.

The waiting list is saved, so you can also close Codex Importer and apply later, either from the banner or with `codex-importer apply`.

### Keep or delete

If you choose **delete**, the local Claude Code session (its transcript, related files and its entry in the Claude desktop app) is moved to a trash folder, and only after it has imported successfully. Restore it from the **Trash** tab or with `codex-importer restore`. A session that is still open in Claude can't be deleted until you close it there.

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
codex-importer list                                   # local sessions
codex-importer extension                              # show browser setup and folder
codex-importer list --cloud --all                     # include cloud and archived sessions
codex-importer import --cloud "Cloud notes" -p Research
codex-importer projects                               # Codex projects
codex-importer import "Billing refactor" -p Research  # import (add --delete to trash the Claude copy)
codex-importer import --plan plan.json                # a different project or action per session
codex-importer apply                                  # file waiting threads (Codex desktop closed)
codex-importer restore                                # list or restore trashed sessions
```

Each `--cloud` command waits for browser pairing. Instructions go to stderr, so `list --cloud --json` still outputs JSON. Use an exact title or a full cloud ID (`session_…` or `cse_…`). For a mixed plan, run `codex-importer import --cloud --plan plan.json` and keep cloud entries set to `keep`. A dry run only lists metadata.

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

Local sessions can be named by exact title, Claude desktop ID or Claude Code session ID (or a unique prefix).

## How it works

- **Finding sessions:** it reads `~/.claude/projects` and the Claude desktop app's session list. That covers desktop sessions whose history is only kept on the Windows side.
- **Cloud access** is optional. The extension uses temporary access to the tab where you click it. The browser handles authentication. The extension reads Claude's session list and passes session IDs, titles, dates and archive flags to the importer over a paired loopback connection. No password, cookie or API key is sent to the importer.
- **Importing** uses Codex's own `externalAgentConfig/import` through `codex app-server`. The importer prepares private temporary copies of local transcripts and converts cloud user and assistant events to the same JSONL format. The temporary folder is removed after the import.
- **Filing:**
  - **Codex desktop projects on WSL:** it writes to Codex desktop's settings while Codex is closed. A backup is taken first, next to the original, as `.codex-global-state.sqlite.codex-importer-<time>.bak`.
  - **Other Codex projects:** it files threads through Codex's `thread/metadata/update` API.
- **Bookkeeping:** a ledger of imports, the waiting list, logs and the trash are kept in `~/.local/state/codex-importer`.

Things to know:

- The local working folder must exist. For a cloud session, choose an existing project folder or leave it unassigned.
- The cloud integration uses undocumented Claude web interfaces that can change. It follows all available event pages. It skips non-conversation events and nested subagent messages. Missing history and external files cannot be reconstructed. Session titles and IDs stay in the local import ledger.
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
node --test tests/extension.mjs  # offline browser protocol tests
.venv/bin/python docs/screenshot.py docs/screenshot.svg --size 112x32
```

The tests build a fake machine (Claude Code and Claude desktop sessions, plus Codex desktop settings) in a temporary folder, so they never touch your real data.

## Uninstall

If you loaded the extension, remove **Codex Importer** from your browser's extensions page.

```bash
uv tool uninstall codex-importer      # or: pipx uninstall codex-importer
rm -rf ~/.local/state/codex-importer  # its ledger, logs and trash
```

## License

MIT. Codex Importer isn't affiliated with OpenAI or Anthropic.
