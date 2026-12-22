# Codex Importer

Bring conversations from other coding agents into Codex. Pick the sessions you want, choose a Codex project for each one, and review the batch before importing. You can mix local and cloud sessions from **Claude Code** and **Google Antigravity** in one run.

![Codex Importer showing Claude Code and Antigravity sessions, project choices and import status](docs/screenshot.svg)

## Supported sources

| Source | How to connect | Original |
| --- | --- | --- |
| Claude Code CLI and desktop | Found automatically | Keep or move to Trash |
| [Claude Code cloud](#claude-cloud) | Pair a signed-in Chrome or Edge tab | Always kept |
| Antigravity app, CLI and IDE logs | Found automatically, even with the app closed | Keep or move to Trash |
| [Antigravity Remote Agents](#antigravity-cloud) | Open the signed-in Antigravity desktop app | Always kept |

The importer brings over conversation history, including recorded tool calls and results. You can continue the conversation in Codex. Commands are never replayed. Files, repository checkouts, cloud environments and credentials stay with the source app. Tool arguments and output can contain sensitive information, so review what you choose to import.

## Install

You need Python 3.10 or newer and the [Codex CLI](https://github.com/openai/codex) on your PATH.

```bash
uv tool install git+https://github.com/matthewclso/codex-importer
codex-importer
```

With pipx, use `pipx install git+https://github.com/matthewclso/codex-importer`. To try it without installing, run `uvx --from git+https://github.com/matthewclso/codex-importer codex-importer`.

To upgrade a uv installation, run `uv tool upgrade codex-importer`. If you use the Claude extension, run `codex-importer extension` and click **Reload** on the browser’s extensions page after upgrading.

## Pick and import sessions

The session list starts with local conversations, newest first. Each row identifies its source. Cloud access is optional and each provider connects independently.

1. Select sessions with **Space** or a click. Use **/** to filter by title.
2. Press **p** and choose a Codex project or **No project**. New selections inherit your last choice.
3. Leave **Original** set to **keep**, or press **d** to move selected local originals to the recoverable Trash after import.
4. Press **i**, check the source, destination and action for each session, then confirm.

| Key | Action |
| --- | --- |
| Space or click | Toggle a session |
| a | Select all visible sessions or clear them |
| c | Connect or disconnect Claude Cloud |
| g | Connect or disconnect Antigravity Cloud |
| p | Assign a project |
| d | Toggle keep or delete for eligible local originals |
| / | Filter by title. Esc clears the filter |
| i | Review and import |
| r | Restore the highlighted session on the Trash tab |
| q | Quit |

The details panel shows the highlighted session’s source and import status. Reimporting a known session reuses its Codex thread and can change its project. It does not append messages added since the original import. Use `--force` to import an updated copy as a new thread.

### Antigravity Cloud

1. Open Google Antigravity desktop on the same computer, sign in and check that your [Remote Agents](https://antigravity.google/docs/remote-agents/) conversations are visible.
2. Choose **Antigravity Cloud** or press **g**. Leave the desktop app running until the import finishes. No browser extension or separate Google API key is required.
3. Choose the rows marked **Antigravity Cloud** and import them like local sessions. Choose **Disconnect Antigravity** when finished.

The importer uses the desktop app’s local service to list remote conversations. Only selected new sessions need their steps downloaded. If the app is unreachable, check the signed-in account and restart Antigravity. On WSL, the Windows app must be reachable on `127.0.0.1` from Linux. Local imports work independently of that connection.

### Claude Cloud

**Install the bundled extension once**

1. Choose **Claude Cloud** or press **c**, then click **Copy folder**. The command `codex-importer extension` also prints the path.
2. Open `chrome://extensions` or `edge://extensions`, enable **Developer mode**, and choose **Load unpacked**.
3. Select the folder containing `manifest.json`. On WSL the importer shows a Windows path. Pin **Codex Importer** in the browser for easy access.

**Connect and import**

1. In the Claude Cloud dialog, click **Copy code**. Only use a code from your own running importer.
2. Sign in at [claude.ai/code](https://claude.ai/code). On that tab, choose **Extensions → Codex Importer**. Paste the pairing code into the new tab, click **Connect**, and choose your workspace if asked.
3. Leave both tabs open. Return to the terminal and select the **Claude Cloud** rows you want to import.
4. Choose **Disconnect Claude** or quit when finished. Each connection uses a fresh code.

If pairing fails, start a new connection and click the extension on the signed-in Code tab. The browser and terminal must have localhost access to each other. The earlier standalone Cloud Session Export prototype cannot pair with this importer.

### Project folders and pending assignments

For cloud sessions and Antigravity imports, a selected project's folder becomes the new thread’s working directory. An unassigned local Antigravity session uses its available workspace folder. Other unassigned Antigravity and cloud sessions use your home folder. Local Claude sessions retain their original working folder. The destination folder must exist.

On Windows with WSL, Codex desktop keeps project settings in memory. If it is open, the importer creates the threads immediately and queues their project assignments. A yellow banner shows the number waiting.

1. Quit Codex desktop, including from the tray.
2. When the banner turns green, click **Apply now** or run `codex-importer apply`.
3. Reopen Codex to see the threads in their projects.

The waiting list survives closing the importer. It backs up desktop settings next to the original file before applying assignments. Other Codex projects use the app-server project API.

### Delete and restore

Keep is the default. **Delete** moves a local original to the importer’s Trash once its Codex thread exists. Cloud originals are always kept. You can also run the separate `delete` command without importing.

- **Claude Code** moves the transcript, related files and desktop entry. Close active sessions first. Claude desktop may need a restart to refresh its list.
- **Antigravity** moves the session’s transcript folder, conversation database and auxiliary files, plus its entries from the shared sidebar and search indexes. Quit the app and any running Antigravity processes using that data directory before deleting or restoring. For a mixed cloud import, keep the local originals, quit Antigravity after the import finishes, then use `codex-importer delete` for the local sessions you want to remove.

Use **Trash → Restore** or run `codex-importer restore` to list entries and `codex-importer restore ENTRY` to restore one. Existing files are never overwritten. Keep your own backups of important history, especially before using deletion with a new version of a source app.

## Command line

```bash
codex-importer list                                      # local sessions across agents
codex-importer list --antigravity-cloud --all --json     # include remote and archived sessions
codex-importer list --cloud                              # include Claude Cloud
codex-importer list --claude-cloud --antigravity-cloud   # connect both
codex-importer projects
codex-importer import "Billing refactor" -p Research --dry-run
codex-importer import --antigravity-cloud "Remote investigation" -p Research
codex-importer import --cloud "Cloud notes" -p Website
codex-importer import --antigravity-cloud --cloud --plan plan.json
codex-importer import "Old local experiment" --delete
codex-importer delete "Old local experiment"             # trash without importing
codex-importer restore                                   # list trash entries
codex-importer restore ENTRY
codex-importer apply
```

Use an exact title or a session key from `list --json`. A unique UUID prefix of at least six characters also works. For ambiguous names or IDs use the full key, such as `antigravity:<uuid>` or `antigravity-cloud:<uuid>`. Claude desktop keys, CLI UUIDs and cloud IDs (`session_…` or `cse_…`) still work.

`--cloud` remains an alias for `--claude-cloud` and waits for browser pairing. Pairing instructions go to stderr so JSON output stays machine-readable. `--antigravity-cloud` uses the running desktop app. A dry run lists the plan without downloading cloud transcripts or creating Codex threads.

A plan can mix agents and destinations. Enable the appropriate cloud flags and keep cloud entries set to `keep`.

```json
{
  "defaults": {"project": "Research", "action": "keep"},
  "sessions": [
    {"session": "Billing refactor", "action": "delete"},
    {"session": "Remote investigation", "project": "Website"},
    "Cloud notes"
  ]
}
```

## How it works

- **Local discovery** reads Claude’s project transcripts and desktop metadata, including Windows mirrors of WSL sessions. For Antigravity it looks under `~/.gemini/{antigravity,antigravity-cli,antigravity-ide}/brain/<id>/.system_generated/logs/` in the current profile and, on WSL, the Windows profile. It prefers `transcript_full.jsonl`, falls back to `transcript.jsonl` and uses the local summary database for titles and folders. Older sessions with only binary storage are outside this reader’s scope.
- **Cloud access** uses the signed-in app or browser on your machine. The Claude extension has temporary access to the tab you choose and pairs over loopback. Antigravity uses its local daemon’s connection information and read-only conversation requests. The importer never asks for a password, browser cookie or Google API key. Both cloud integrations rely on private interfaces that can change.
- **Conversion** keeps user and assistant text, timestamps and available tool calls and results. Antigravity’s private thinking and automatic request wrappers are excluded. Codex displays imported tool history as text. Missing, truncated or unsupported source records, attachments and nested subagent work may be absent. An interrupted cloud download fails that session without staging a partial import.
- **Import** uses a private temporary folder and Codex’s `externalAgentConfig/import` through `codex app-server`. Codex accepts Claude Code JSONL, so the importer converts other agents to that format before import. Temporary copies are removed afterward.
- **Local storage** includes an import ledger, pending assignments, app-server logs and recoverable Trash in `~/.local/state/codex-importer`. Treat these files as private. Source-specific identifiers keep similarly named sessions separate.

### Platform support

| Setup | Status |
| --- | --- |
| Windows desktop apps with Codex Importer in WSL | Tested with local and cloud Claude Code and Antigravity sessions |
| Claude Code CLI in WSL | Tested |
| Native Linux and macOS | Experimental. Desktop integration depends on the installed apps and their storage formats |
| Windows without WSL | Unsupported |

### Settings

| Environment variable | Default |
| --- | --- |
| `CODEX_HOME`, `CODEX_SQLITE_HOME` | `~/.codex`, `~/.codex/sqlite` |
| `CLAUDE_CONFIG_DIR` | `~/.claude` |
| `CODEX_IMPORTER_WINDOWS_HOME` | Windows profile directory on WSL |
| `CODEX_IMPORTER_ANTIGRAVITY_DIR` | Override discovery with one Antigravity data directory containing `brain/` and optionally `daemon/` |
| `CODEX_IMPORTER_CLAUDE_DESKTOP_DIR` | Claude desktop’s `claude-code-sessions` directory |
| `CODEX_IMPORTER_CODEX_DESKTOP_HOME` | Directory containing `.codex-global-state.sqlite` |
| `CODEX_IMPORTER_CODEX_BIN` | `codex` on PATH |

## Development

```bash
uv venv && uv pip install -e '.[test]'
.venv/bin/pytest
node --test tests/extension.mjs
.venv/bin/python docs/screenshot.py docs/screenshot.svg --size 112x32
```

Tests build an isolated machine with synthetic sessions, a mock Antigravity service, a browser protocol double and temporary Codex desktop settings. End-to-end tests run when the Codex CLI is installed. No signed-in accounts are needed.

For examples of Antigravity formats, see [ai_session_export](https://github.com/grapeot/ai_session_export) for on-disk logs and [google-antigravity-export](https://github.com/winters27/google-antigravity-export) for the desktop conversation service.

## Uninstall

Restore anything you want to keep from Trash first. Remove the optional Claude extension from the browser’s extensions page, then run `uv tool uninstall codex-importer` or `pipx uninstall codex-importer`. The local state directory remains in place. Removing it permanently discards the Trash, import records and pending assignments.

## License

MIT. Codex Importer is independent of OpenAI, Anthropic and Google.
