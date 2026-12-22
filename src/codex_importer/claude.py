"""Discover Claude Code sessions and their related files."""

from __future__ import annotations

import json
from pathlib import Path

from .fmt import clip
from .sessions import UUID, Session
from .sessions import resolve_session as resolve_session
from .system import Host, Paths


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


def trash_targets(session: Session, paths: Paths, host: Host) -> list[Path]:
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

    return targets
