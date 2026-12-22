"""Session identities and the temporary JSONL format accepted by Codex."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from .system import Fail

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@dataclass
class Session:
    key: str                       # Stable, source-specific identifier
    title: str
    cwd: str
    last_active: float             # unix seconds
    cli_ids: list[str]             # Original Claude IDs, including prior desktop sessions
    transcript: Path | None
    desktop_meta: Path | None = None
    archived: bool = False
    running: bool = False
    cloud_id: str | None = None
    antigravity_id: str | None = None

    @property
    def agent(self) -> str:
        return "Antigravity" if self.antigravity_id else "Claude"

    @property
    def importable(self) -> bool:
        return bool(self.cloud_id or self.transcript)

    @property
    def source(self) -> str:
        if self.antigravity_id:
            return "antigravity-cloud" if self.cloud_id else "antigravity"
        if self.cloud_id:
            return "cloud"
        return "app" if self.desktop_meta else "cli"

    @property
    def source_label(self) -> str:
        if self.antigravity_id:
            return "Antigravity Cloud" if self.cloud_id else "Antigravity"
        if self.cloud_id:
            return "Claude Cloud"
        return "Claude app" if self.desktop_meta else "Claude Code"

    @property
    def primary(self) -> str:
        if self.antigravity_id:
            return str(uuid.uuid5(uuid.NAMESPACE_URL, "https://antigravity.google/" + self.key))
        return self.cli_ids[0]

    @property
    def size(self) -> int | None:
        try:
            return self.transcript.stat().st_size if self.transcript else None
        except OSError:
            return None

    def source_ids(self) -> dict:
        if self.antigravity_id:
            return {"antigravity_id": self.antigravity_id}
        return {"claude_session_ids": self.cli_ids}

    def as_json(self) -> dict:
        return {
            "key": self.key, "title": self.title, "source": self.source, "cwd": self.cwd,
            "last_active": self.last_active, "archived": self.archived, "running": self.running,
            **self.source_ids(),
            "transcript": str(self.transcript) if self.transcript else None, "size": self.size,
        }


def resolve_session(spec: str, sessions: list[Session]) -> Session:
    """Find a session by title, source key, native ID or unique ID prefix."""
    s = spec.strip()
    if s.startswith(("session_", "cse_")):
        key = "session_" + s.split("_", 1)[1]
        for session in sessions:
            if session.cloud_id and session.key == key:
                return session
    low = s.lower().removeprefix("local_")

    def ids(x: Session):
        native = [x.antigravity_id] if x.antigravity_id else x.cli_ids
        return (x.key.lower().removeprefix("local_"), *native)

    by_id = [x for x in sessions if low in ids(x)]
    if not by_id and re.fullmatch(r"[0-9a-f-]{6,36}", low):
        by_id = [x for x in sessions if any(c.startswith(low) for c in ids(x))]
    matches = by_id or [x for x in sessions if x.title.lower() == s.lower()]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise Fail(f"No session matches {spec!r}. Run `codex-importer list` to see them.")
    lines = "\n".join(f"  {m.key}  {m.title}" for m in matches)
    raise Fail(f"{spec!r} matches {len(matches)} sessions; name one by id:\n{lines}")


def write_messages(session: Session, messages, dest: Path) -> None:
    """Write only normalized chat messages, preserving their order and timestamps."""
    previous = None
    with dest.open("w", encoding="utf-8") as out:
        for kind, message, stamp in messages:
            uid = str(uuid.uuid4())
            record = {
                "type": kind, "message": {**message, "role": kind}, "uuid": uid,
                "parentUuid": previous, "sessionId": session.primary, "cwd": session.cwd,
                "timestamp": stamp, "isSidechain": False, "userType": "external",
            }
            out.write(json.dumps(record) + "\n")
            previous = uid
    if previous is None:
        raise Fail(f"{session.agent} returned no importable messages for this session.")
