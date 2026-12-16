"""Read selected Claude Code sessions through a user-paired browser tab."""

from __future__ import annotations

import datetime as dt
import json
import queue
import re
import secrets
import shutil
import subprocess
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from .claude import Session
from .system import Fail, Host

CLOUD_ID = re.compile(r"(?:session|cse)_[a-zA-Z0-9_-]{1,128}")
EXTENSION = re.compile(r"chrome-extension://[a-p]{32}")
SETUP = ("In Chrome or Edge, open chrome://extensions or edge://extensions. "
         "Enable Developer mode, choose Load unpacked and select this folder.")
CONNECT = ("Sign in at https://claude.ai/code. On that tab, open Extensions → Codex Importer "
           "and paste the code. Click Connect and leave both tabs open.")


def extension_folder(host: Host) -> str:
    """Keep a stable browser-visible path across upgrades and transient uvx environments."""
    folder = host.paths.state_dir / "extension"
    folder.mkdir(parents=True, exist_ok=True)
    for asset in Path(__file__).with_name("extension").iterdir():
        if asset.is_file():
            target = folder / asset.name
            if not target.exists() or target.read_bytes() != asset.read_bytes():
                shutil.copyfile(asset, target)
    if host.kind == "wsl" and shutil.which("wslpath"):
        path = subprocess.run(["wslpath", "-w", str(folder)], check=False, capture_output=True, text=True)
        if path.returncode == 0 and path.stdout.strip():
            return path.stdout.strip()
    return str(folder)


def _plain(value: str) -> str:
    return " ".join("".join(c if c.isprintable() else " " for c in value).split())[:300]


def cloud_session(row: dict, home: Path) -> Session:
    cid = row["id"]
    if not CLOUD_ID.fullmatch(cid):
        raise ValueError("invalid cloud ID")
    key = "session_" + cid.split("_", 1)[1]
    sid = uuid.uuid5(uuid.NAMESPACE_URL, "https://claude.ai/code/" + key)
    stamp = row.get("date")
    # Python 3.10 accepts three or six fractional digits, but the API can send nanoseconds.
    if stamp:
        stamp = re.sub(r"(\.\d{6})\d+", r"\1", stamp)
    when = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() if stamp else 0
    return Session(key, _plain(row.get("title") or "") or "(untitled)", str(home), when,
                   [str(sid)], None, archived=row.get("archived") is True, cloud_id=cid)


def write_transcript(session: Session, pages, dest: Path) -> None:
    """Convert the ordered cloud event stream to the local JSONL shape Codex recognizes."""
    previous = None
    seen = set()
    with dest.open("w", encoding="utf-8") as out:
        for events in pages:
            for event in events:
                payload = event.get("payload") or {}
                kind, message = payload.get("type"), payload.get("message")
                if kind not in ("user", "assistant") or not isinstance(message, dict):
                    continue
                if payload.get("parent_tool_use_id") or payload.get("isMeta") or payload.get("isReplay"):
                    continue
                if not isinstance(message.get("content"), (str, list)):
                    continue
                event_id = event.get("event_id") or payload.get("uuid") or event.get("sequence_num")
                if isinstance(event_id, (str, int)):
                    if event_id in seen:
                        continue
                    seen.add(event_id)
                uid = str(uuid.uuid4())
                record = {
                    "type": kind, "message": {**message, "role": kind}, "uuid": uid,
                    "parentUuid": previous, "sessionId": session.primary, "cwd": session.cwd,
                    "timestamp": event.get("created_at") or payload.get("timestamp"),
                    "isSidechain": False, "userType": "external",
                }
                out.write(json.dumps(record) + "\n")
                previous = uid
    if previous is None:
        raise Fail("Claude returned no importable messages for this session.")


class CloudBridge(HTTPServer):
    """One loopback listener per connection. The extension asks which session to read next."""

    def __init__(self, home: Path, *, list_only: bool = False):
        super().__init__(("127.0.0.1", 0), _Receiver)
        self.home = home
        self.list_only = list_only
        self.secret = secrets.token_hex(16)
        self.code = f"{self.server_port}-{self.secret}"
        self.origin: str | None = None
        self.sessions: list[Session] = []
        self.error = ""
        self.ready = threading.Event()
        self._commands: queue.Queue = queue.Queue()
        self._active: tuple[str, queue.Queue] | None = None
        self._waiting: queue.Queue | None = None
        threading.Thread(target=self.serve_forever, args=(0.1,), daemon=True).start()

    def close(self) -> None:
        self._commands.put(None)
        self.shutdown()
        self.server_close()

    def _fail(self, message: str) -> None:
        self.error = message
        self.ready.set()
        if self._waiting is not None:
            self._waiting.put(Fail(message))

    def _receive(self, action: str, body: dict, origin: str) -> dict:
        if action == "/pair" and not self.origin:
            if body.get("version") != 1:
                self._fail("Use the bundled Codex Importer extension. Reload it on the extensions page.")
                raise ValueError
            self.origin = origin
            return {"version": 1}
        if not self.origin or self.error or origin != self.origin:
            raise ValueError
        if action == "/error":
            self._fail(_plain(body["error"]))
        elif action == "/list" and not self.ready.is_set():
            rows = [cloud_session(row, self.home) for row in body["sessions"]]
            self.sessions = list({s.key: s for s in rows}.values())
            self.ready.set()
            return {"done": self.list_only}
        elif action == "/next" and self.ready.is_set() and not self._active:
            try:
                self._active = self._commands.get(timeout=8)
            except queue.Empty:
                return {"wait": True}
            return {"id": self._active[0] if self._active else None}
        elif action == "/page" and self._active and body["id"] == self._active[0]:
            _, inbox = self._active
            if "error" in body:
                inbox.put(Fail(_plain(body["error"])))
                self._active = None
            else:
                events = body["events"]
                if not isinstance(events, list) or not isinstance(body["last"], bool) or not all(
                    isinstance(event, dict) and isinstance(event.get("payload"), dict) for event in events
                ):
                    raise ValueError
                inbox.put(events)
                if body["last"]:
                    inbox.put(None)
                    self._active = None
        else:
            raise ValueError
        return {}

    def pages(self, cid: str):
        # If writing a transcript fails, its remaining pages must never reach the next file.
        inbox = self._waiting = queue.Queue()
        if self.error:
            raise Fail(self.error)
        self._commands.put((cid, inbox))
        while True:
            try:
                item = inbox.get(timeout=65)
            except queue.Empty:
                self._fail("Cloud connection timed out. Reconnect and keep both browser tabs open.")
                raise Fail(self.error) from None
            if isinstance(item, Fail):
                raise item
            if item is None:
                break
            yield item


class _Receiver(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # never log private requests

    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def do_POST(self):
        bridge = self.server
        origin = self.headers.get("Origin", "")
        if (self.headers.get("Host") != f"127.0.0.1:{bridge.server_port}"
                or not EXTENSION.fullmatch(origin) or (bridge.origin and bridge.origin != origin)
                or not secrets.compare_digest(self.headers.get("X-Pair-Code", "").encode(), bridge.secret.encode())
                or self.headers.get_content_type() != "application/json"):
            self.send_error(403)
            return
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 64 * 1024 * 1024:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise TypeError
            response = bridge._receive(self.path, body, origin)
        except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError):
            if not bridge.error:
                bridge._fail("Invalid response from the browser. Reload the extension and reconnect.")
            self.send_error(400)
            return
        data = json.dumps(response).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
