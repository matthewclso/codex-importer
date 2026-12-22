"""Move one Antigravity session and its entries in the two shared sidebar indexes."""

from __future__ import annotations

import fcntl
import shutil
import sqlite3
import tempfile
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from .antigravity import daemon_alive
from .sessions import UUID, Session
from .system import Fail, read_json, write_json


def _check_closed(root: Path, cid: str) -> None:
    message = "Quit Antigravity before deleting or restoring a local session."
    for path in (root / "daemon").glob("*.json"):
        hub = read_json(path, {})
        if not isinstance(hub, dict) or daemon_alive(path, hub.get("pid")):
            raise Fail(message)
    lock = root / "presence" / f"{cid}.lock"
    if lock.exists():
        try:
            with lock.open("rb") as f:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Fail(message) from None


def _split_index(data: bytes, cid: str) -> tuple[bytes, bytes]:
    """Keep other protobuf map entries byte-for-byte. Only read the outer length and UUID key."""
    start = 0
    kept = bytearray()
    match = b""
    while start < len(data):
        pos = start + 1
        length = 0
        for shift in range(0, 35, 7):
            if pos >= len(data):
                raise Fail("Truncated Antigravity sidebar index.")
            byte = data[pos]
            pos += 1
            length |= (byte & 127) << shift
            if byte < 128:
                break
        end = pos + length
        if data[start] != 10 or byte >= 128 or end > len(data) or length < 38 or data[pos:pos + 2] != b"\n$":
            raise Fail("Unknown Antigravity sidebar format. No entries changed.")
        if data[pos + 2:pos + 38] == cid.encode():
            match += data[start:end]
        else:
            kept.extend(data[start:end])
        start = end
    return bytes(kept), match


def _replace(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _index_rows(db, entry, cid, restoring):
    # Copy just this session's rows, including the original blobs and search text.
    backup = entry / "rows.sqlite"
    if restoring and not backup.exists():
        return
    db.execute("ATTACH DATABASE ? AS saved", (str(backup),))
    schema = "saved" if restoring else "main"
    tables = {row[0] for row in db.execute(f"SELECT name FROM {schema}.sqlite_master WHERE type='table'")}
    tables &= {"conversation_summaries", "conversations_fts", "conversation_parents"}
    if "conversation_summaries" not in tables:
        raise Fail("Unrecognized Antigravity index. No files moved.")
    where = "WHERE conversation_id=?"
    if not restoring:
        # Durably save the rows before any file moves or changes to the original database.
        db.execute("BEGIN IMMEDIATE")
        for table in tables:
            db.execute(f"CREATE TABLE saved.{table} AS SELECT * FROM main.{table} {where}", (cid,))
        db.commit()
    db.execute("BEGIN IMMEDIATE")
    for table in tables:
        columns = [r[1] for r in db.execute(f"PRAGMA saved.table_info({table})")]
        if columns != [r[1] for r in db.execute(f"PRAGMA main.table_info({table})")]:
            raise Fail("Antigravity's sidebar schema has changed. No files moved.")
        current = db.execute(f"SELECT * FROM main.{table} {where}", (cid,)).fetchall()
        saved = db.execute(f"SELECT * FROM saved.{table} {where}", (cid,)).fetchall()
        if restoring and not current:
            db.execute(f"INSERT INTO main.{table} SELECT * FROM saved.{table} {where}", (cid,))
        elif current != saved:
            raise Fail("Antigravity's session changed. No files moved.")
        elif not restoring:
            db.execute(f"DELETE FROM main.{table} {where}", (cid,))


@contextmanager
def _indexes(entry: Path, manifest: dict, restoring: bool):
    root = Path(manifest["antigravity_root"])
    cid = manifest["session"]["antigravity_id"]
    _check_closed(root, cid)
    sidebar = root / "agyhub_summaries_proto.pb"
    saved = entry / "sidebar.pb"
    data = sidebar.read_bytes() if sidebar.exists() else b""
    remaining, row = _split_index(data, cid)
    if restoring:
        previous = saved.read_bytes() if saved.exists() else b""
        if row and row != previous:
            raise Fail("Antigravity already lists this session. The trash entry was kept.")
        remaining = data if row else data + previous
    elif row:
        saved.write_bytes(row)
    db_path = root / "conversation_summaries.db"
    if restoring and (entry / "rows.sqlite").exists() and not db_path.exists():
        raise Fail("Antigravity's session database is missing. The trash entry was kept.")
    changed = False
    try:
        with ExitStack() as stack:
            if db_path.exists():
                db = stack.enter_context(closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True)))
                stack.enter_context(db)
                _index_rows(db, entry, cid, restoring)
            yield
            if remaining != data:
                _replace(sidebar, remaining)
                changed = True
    except BaseException as exc:
        if changed:
            _replace(sidebar, data)
        if isinstance(exc, sqlite3.Error):
            raise Fail(f"Cannot update the Antigravity session index. {exc}") from exc
        raise


def _move(entry: Path, manifest: dict, restoring: bool) -> None:
    with ExitStack() as rollback:
        with _indexes(entry, manifest, restoring):
            if not restoring:
                write_json(entry / "manifest.json", manifest)
            for move in manifest["moved"]:
                src, dst = Path(move["from"]), Path(move["to"])
                if restoring:
                    src, dst = dst, src
                    if not src.exists() and dst.exists():
                        continue  # A prior move was interrupted before this file changed sides.
                if dst.exists() or dst.is_symlink():
                    raise Fail(f"{dst} already exists.")
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                rollback.callback(shutil.move, str(dst), str(src))
        rollback.pop_all()


def trash(session: Session, entry: Path, manifest: dict) -> Path:
    cid, path = session.antigravity_id, session.transcript
    if not cid or not UUID.fullmatch(cid) or not path or not path.is_file():
        raise Fail("The Antigravity transcript is missing.")
    root = path.parents[4]
    brain = root / "brain" / cid
    if path.parent != brain / ".system_generated/logs" or brain.is_symlink():
        raise Fail("Unexpected Antigravity transcript location.")
    files = [brain, root / "annotations" / f"{cid}.pbtxt", root / "presence" / f"{cid}.lock"]
    files += [root / "conversations" / (cid + ext) for ext in (".db", ".db-wal", ".db-shm", ".db-journal", ".pb")]
    manifest["antigravity_root"] = str(root)
    manifest["moved"] = [{"from": str(p), "to": str(entry / p.name)} for p in files if p.exists()]
    try:
        _move(entry, manifest, False)
    except BaseException:
        if all(Path(m["from"]).exists() and not Path(m["to"]).exists() for m in manifest["moved"]):
            (entry / "manifest.json").unlink(missing_ok=True)
        raise
    return entry


def restore(entry: Path, manifest: dict) -> list[str]:
    blocked = [m["from"] for m in manifest["moved"] if Path(m["from"]).exists() and Path(m["to"]).exists()]
    if blocked:
        return blocked
    _move(entry, manifest, True)
    shutil.rmtree(entry)
    return []
