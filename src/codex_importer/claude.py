"""Claude Code sessions: finding them, and moving them to (and back from) the trash."""

from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from .fmt import clip
from .system import Fail, Host, Paths, read_json, write_json

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@dataclass
class Session:
    key: str                       # Claude desktop id (local_…) or Claude Code session id
    title: str
    cwd: str
    last_active: float             # unix seconds
    cli_ids: list[str]             # Claude Code session ids it owns; [0] is the transcript imported
    transcript: Path | None
    desktop_meta: Path | None = None
    archived: bool = False
    running: bool = False
    cloud_id: str | None = None

    @property
    def importable(self) -> bool:
        return bool(self.cloud_id or self.transcript)

    @property
    def source(self) -> str:
        if self.cloud_id:
            return "cloud"
        return "app" if self.desktop_meta else "cli"

    @property
    def source_label(self) -> str:
        if self.cloud_id:
            return "Claude Cloud"
        return "Claude app" if self.desktop_meta else "Claude Code"

    @property
    def primary(self) -> str:
        return self.cli_ids[0]

    @property
    def size(self) -> int | None:
        try:
            return self.transcript.stat().st_size if self.transcript else None
        except OSError:
            return None

    def as_json(self) -> dict:
        return {
            "key": self.key, "title": self.title, "source": self.source, "cwd": self.cwd,
            "last_active": self.last_active, "archived": self.archived, "running": self.running,
            "claude_session_ids": self.cli_ids,
            "transcript": str(self.transcript) if self.transcript else None, "size": self.size,
        }


def _pid_alive(pid: int, proc_start: str | None) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    if proc_start is None:
        return True
    fields = stat[stat.rfind(")") + 2:].split()
    return len(fields) > 19 and fields[19] == str(proc_start)


def running_session_ids(paths: Paths) -> set[str]:
    """Ids of Claude Code sessions that a live Claude process still holds open."""
    ids: set[str] = set()
    for f in (paths.claude_dir / "sessions").glob("*.json"):
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        pid = d.get("pid")
        if isinstance(pid, int) and _pid_alive(pid, d.get("procStart")):
            ids.update(x for x in (d.get("sessionId"), d.get("hostSessionId")) if x)
    return ids


def _transcript_copies(cid: str, paths: Paths, host: Host) -> list[Path]:
    found = list(paths.claude_dir.glob(f"projects/*/{cid}.jsonl"))
    mirror = host.claude_mirror_dir()
    if mirror:
        copy = mirror / f"ssh-{cid}" / f"{cid}.jsonl"
        if copy.is_file():
            found.append(copy)
    return found


def _best_transcript(cid: str, paths: Paths, host: Host) -> Path | None:
    found = _transcript_copies(cid, paths, host)
    if not found:
        return None
    # The newest copy wins; on a tie, the one in this machine's ~/.claude (listed first).
    return max(enumerate(found), key=lambda p: (int(p[1].stat().st_mtime), -p[0]))[1]


def scan_transcript(path: Path) -> dict:
    """The title, working directory and first prompt of a Claude Code transcript."""
    titles: dict[str, str] = {}
    cwd = first = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"custom-title"' in line or '"ai-title"' in line or '"summary"' in line:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                kind = d.get("type")
                value = d.get("customTitle") or d.get("aiTitle") or d.get("title") or d.get("summary")
                if kind in ("custom-title", "ai-title", "summary") and isinstance(value, str):
                    titles[kind] = value
            elif (cwd is None or first is None) and '"type":"user"' in line.replace(" ", ""):
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                cwd = cwd or d.get("cwd")
                if first is None and not d.get("isMeta"):
                    content = (d.get("message") or {}).get("content")
                    if isinstance(content, list):
                        content = " ".join(b.get("text", "") for b in content if isinstance(b, dict))
                    if isinstance(content, str) and content.strip() and not content.lstrip().startswith("<"):
                        first = content.strip()
    title = titles.get("custom-title") or titles.get("ai-title") or titles.get("summary") or first or path.stem
    return {"title": clip(title, 100), "cwd": cwd, "first_prompt": first}


def _runs_here(meta: dict, host: Host) -> bool:
    distro = (meta.get("wslConfig") or {}).get("distro")
    if host.kind == "wsl":
        return distro == host.distro
    return not distro and not meta.get("sshRemoteProcessId")


def discover_sessions(paths: Paths, host: Host) -> list[Session]:
    """Every Claude Code session on this machine that can be imported, newest first."""
    running = running_session_ids(paths)
    sessions: list[Session] = []
    owned: set[str] = set()

    for root in host.claude_desktop_dirs():
        for meta_path in sorted(root.glob("*/*/local_*.json")):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            ids: list[str] = []
            for k in ("cliSessionId", "historyOnlyCliSessionId", "lastAssistantCliSessionId"):
                if isinstance(meta.get(k), str) and meta[k] not in ids:
                    ids.append(meta[k])
            ids += [x for x in meta.get("priorRemoteCliSessionIds") or [] if isinstance(x, str) and x not in ids]
            owned.update(ids)
            if not ids or not _runs_here(meta, host):
                continue
            key = meta.get("sessionId") or meta_path.stem
            sessions.append(Session(
                key=key,
                title=meta.get("title") or "(untitled)",
                cwd=meta.get("cwd") or meta.get("originCwd") or str(paths.home),
                last_active=(meta.get("lastActivityAt") or meta.get("createdAt") or 0) / 1000,
                cli_ids=ids,
                transcript=_best_transcript(ids[0], paths, host),
                desktop_meta=meta_path,
                archived=bool(meta.get("isArchived")),
                running=key in running or any(i in running for i in ids),
            ))

    for path in sorted(paths.claude_dir.glob("projects/*/*.jsonl")):
        cid = path.stem
        if cid in owned or not UUID.fullmatch(cid):
            continue
        info = scan_transcript(path)
        if not info["first_prompt"] and info["title"] == cid:
            continue  # nothing was ever said in it
        sessions.append(Session(
            key=cid, title=info["title"], cwd=info["cwd"] or str(paths.home),
            last_active=path.stat().st_mtime, cli_ids=[cid], transcript=path,
            running=cid in running,
        ))

    sessions.sort(key=lambda s: s.last_active, reverse=True)
    return sessions


def resolve_session(spec: str, sessions: list[Session]) -> Session:
    """Find a session by exact title, Claude desktop id, or Claude Code session id (or prefix)."""
    s = spec.strip()
    if s.startswith(("session_", "cse_")):
        key = "session_" + s.split("_", 1)[1]
        for session in sessions:
            if session.cloud_id and session.key == key:
                return session
    low = s.lower().removeprefix("local_")
    by_id = [x for x in sessions if low in (x.key.lower().removeprefix("local_"), *x.cli_ids)]
    if not by_id and re.fullmatch(r"[0-9a-f-]{6,36}", low):
        by_id = [x for x in sessions
                 if x.key.lower().removeprefix("local_").startswith(low)
                 or any(c.startswith(low) for c in x.cli_ids)]
    matches = by_id or [x for x in sessions if x.title.lower() == s.lower()]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise Fail(f"No Claude Code session matches {spec!r}. Run `codex-importer list` to see them.")
    lines = "\n".join(f"  {m.key}  {m.title}" for m in matches)
    raise Fail(f"{spec!r} matches {len(matches)} sessions; name one by id:\n{lines}")


# ----------------------------------------------------------------------- trash


@dataclass
class TrashEntry:
    path: Path
    title: str
    trashed_at: str


def _stamp() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")[:60] or "session"


def trash_session(session: Session, paths: Paths, host: Host) -> Path:
    """Move every file of a Claude Code session to the trash. Returns the trash entry."""
    if session.cloud_id:
        raise Fail("Cloud originals are always kept.")
    if session.running:
        raise Fail(f"{session.title!r} is still open in Claude; close it before deleting it.")
    base = paths.trash / f"{_stamp()}-{_slug(session.title)}"
    entry, n = base, 2
    while entry.exists():
        entry, n = Path(f"{base}-{n}"), n + 1
    entry.mkdir(parents=True)
    manifest = {"session": session.as_json(), "trashed_at": dt.datetime.now().isoformat(timespec="seconds"),
                "moved": [], "tombstones": []}

    claude = paths.claude_dir
    mirror = host.claude_mirror_dir()
    targets: list[Path] = []
    for cid in session.cli_ids:
        targets += claude.glob(f"projects/*/{cid}.jsonl")
        targets += [p for p in claude.glob(f"projects/*/{cid}") if p.is_dir()]
        targets += [claude / "file-history" / cid, claude / "session-env" / cid, claude / "tasks" / cid]
        targets += claude.glob(f"todos/{cid}*.json")
        if mirror:
            targets.append(mirror / f"ssh-{cid}")
    if session.desktop_meta:
        targets.append(session.desktop_meta)

    for i, src in enumerate(p for p in dict.fromkeys(targets) if p.exists()):
        dst = entry / f"{i:02d}-{src.name}"
        shutil.move(str(src), str(dst))
        manifest["moved"].append({"from": str(src), "to": str(dst)})
        write_json(entry / "manifest.json", manifest)

    if session.desktop_meta:
        # Claude desktop leaves `deleted_<id>` tombstones when it deletes a session so it
        # does not rediscover the transcripts as new sessions. Do the same.
        now_ms = str(int(time.time() * 1000))
        for sid in [session.key.removeprefix("local_"), *session.cli_ids]:
            tomb = session.desktop_meta.parent / f"deleted_{sid}"
            if not tomb.exists():
                tomb.write_text(now_ms)
                manifest["tombstones"].append(str(tomb))
    write_json(entry / "manifest.json", manifest)
    return entry


def trash_entries(paths: Paths) -> list[TrashEntry]:
    out = []
    for p in sorted(paths.trash.glob("*"), reverse=True):
        manifest = read_json(p / "manifest.json", None) if p.is_dir() else None
        if manifest:
            out.append(TrashEntry(p, manifest.get("session", {}).get("title", p.name),
                                  manifest.get("trashed_at", "")))
    return out


def restore_entry(entry: Path) -> list[str]:
    """Put a trashed session back. Returns paths that could not be restored."""
    manifest = read_json(entry / "manifest.json", None)
    if manifest is None:
        raise Fail(f"{entry} is not a trash entry")
    blocked = []
    for move in manifest["moved"]:
        src, dst = Path(move["to"]), Path(move["from"])
        if not src.exists():
            continue
        if dst.exists():
            blocked.append(str(dst))
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
    for tomb in manifest.get("tombstones", []):
        Path(tomb).unlink(missing_ok=True)
    if not blocked:
        shutil.rmtree(entry)
    return blocked
