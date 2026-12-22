"""Recoverable, local-only deletion for imported sessions."""

from __future__ import annotations

import datetime as dt
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from . import antigravity_trash
from .claude import trash_targets
from .sessions import Session
from .system import Fail, Host, Paths, read_json, write_json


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
    """Move a local session to the trash. Returns the trash entry."""
    if session.cloud_id:
        raise Fail("Cloud originals are always kept.")
    if session.running:
        raise Fail(f"{session.title!r} is still open in {session.agent}. Close it before deleting it.")
    base = paths.trash / f"{_stamp()}-{_slug(session.title)}"
    entry, n = base, 2
    while entry.exists():
        entry, n = Path(f"{base}-{n}"), n + 1
    entry.mkdir(parents=True, mode=0o700)
    manifest = {"session": session.as_json(), "trashed_at": dt.datetime.now().isoformat(timespec="seconds"),
                "moved": [], "tombstones": []}

    if session.antigravity_id:
        try:
            return antigravity_trash.trash(session, entry, manifest)
        except BaseException:
            if not (entry / "manifest.json").exists():
                shutil.rmtree(entry)
            raise
    targets = trash_targets(session, paths, host)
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
    if "antigravity_root" in manifest:
        return antigravity_trash.restore(entry, manifest)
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
