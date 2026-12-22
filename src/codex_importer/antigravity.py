"""Antigravity's local transcript logs and signed-in desktop conversation service."""

from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import re
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlparse

from .fmt import clip
from .sessions import UUID, Session, write_messages
from .system import Fail, Host, setting


def roots(host: Host) -> list[Path]:
    override = setting("ANTIGRAVITY_DIR")
    if override:
        return [Path(override)]
    homes = [host.paths.home]
    if host.windows_home:
        homes.append(host.windows_home)
    return [home / ".gemini" / name for home in homes
            for name in ("antigravity", "antigravity-cli", "antigravity-ide")]


def daemon_alive(path: Path, pid: int) -> bool:
    """Ignore stale files, checking Windows daemon PIDs on the correct host."""
    if type(pid) is not int or not 0 < pid <= 2**31 - 1:
        raise Fail("Antigravity reported an invalid daemon PID.")
    if str(path).startswith("/mnt/") and os.environ.get("WSL_DISTRO_NAME"):
        try:
            process = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 f"(Get-Process -Id {pid} -ErrorAction SilentlyContinue).ProcessName"],
                capture_output=True, text=True, timeout=10, check=False,
            )
        except subprocess.TimeoutExpired:
            raise Fail("Could not check the Windows Antigravity process.") from None
        if process.stderr:
            raise Fail("Could not verify the Windows Antigravity process.")
        return process.stdout.strip().lower().startswith(("language_server", "antigravity", "agy"))
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _time(value: str) -> float:
    # Python 3.10 expects exactly three or six fractional digits.
    value = re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), value)
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _workspace(uris: str, host: Host) -> str:
    for uri in re.findall(r'file://[^\s,"\]]+', uris):
        path = unquote(urlparse(uri).path)
        if host.kind == "wsl" and re.match(r"^/[a-zA-Z]:/", path):
            path = "/mnt/" + path[1].lower() + path[3:]
        if path and Path(path).is_dir():
            return path
    return ""


def _summaries(root: Path) -> dict:
    index = root / "conversation_summaries.db"
    if not index.is_file():
        return {}
    try:
        with closing(sqlite3.connect(index.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            return {row["conversation_id"]: dict(row) for row in db.execute(
                "SELECT * FROM conversation_summaries")}
    except sqlite3.Error:
        return {}  # Private, optional index. The log itself is still usable.


def _prompt(content: str) -> str:
    match = re.match(r"\s*<USER_REQUEST>\r?\n?(.*?)\r?\n?</USER_REQUEST>", content, re.DOTALL)
    return match[1] if match else content


def _log(path: Path):
    with path.open(encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
                if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                    raise TypeError
                yield item
            except (ValueError, TypeError):
                raise Fail(f"Invalid Antigravity transcript at line {n}.") from None


def discover(host: Host) -> list[Session]:
    found = {}
    for root in roots(host):
        summaries = _summaries(root)
        for folder in (root / "brain").glob("*"):
            cid = folder.name
            if not UUID.fullmatch(cid) or folder.is_symlink():
                continue
            meta = summaries.get(cid, {})
            if meta.get("parent_conversation_id"):
                continue
            logs = folder / ".system_generated/logs"
            path = logs / "transcript_full.jsonl"
            if not path.is_file():
                path = logs / "transcript.jsonl"
            if not path.is_file():
                continue
            try:
                stamp = path.stat().st_mtime
                if meta.get("last_modified_time"):
                    try:
                        stamp = _time(meta["last_modified_time"])
                    except (ValueError, TypeError, OverflowError):
                        pass
                title = meta.get("title")
                if not title:
                    title = next((_prompt(step["content"]) for step in _log(path)
                                  if step["type"] == "USER_INPUT" and isinstance(step.get("content"), str)), "")
                note = root / "annotations" / (cid + ".pbtxt")
                archived = note.is_file() and bool(re.search(r"\barchived:\s*true\b", note.read_text(encoding="utf-8")))
            except (OSError, Fail, UnicodeError):
                continue
            if cid not in found or stamp > found[cid].last_active:
                found[cid] = Session(
                    f"antigravity:{cid}", clip(title or cid, 300), _workspace(meta.get("workspace_uris") or "", host),
                    stamp, [], path, archived=archived, running=bool(meta.get("not_fully_idle")), antigravity_id=cid,
                )
    return list(found.values())


class AntigravityCloud:
    """Read only remote-agent conversations via the app on this machine."""

    def __init__(self, host: Host):
        self.sessions: list[Session] = []
        candidates = [p for root in roots(host) for p in (root / "daemon").glob("hub_*.json")]
        error = "Open Antigravity desktop and sign in to access Antigravity Cloud."
        for path in candidates:
            try:
                hub = json.loads(path.read_text(encoding="utf-8"))
                if not daemon_alive(path, hub["pid"]):
                    continue
                self.port, self._token = hub["httpPort"], hub["csrfToken"]
                if type(self.port) is not int or not 0 < self.port <= 65535 or not isinstance(self._token, str) or not self._token:
                    continue
                self.sessions = self._list(host.paths.home)
                return
            except Fail as exc:
                error = str(exc)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
                error = "Unrecognized Antigravity desktop connection or session list."
        raise Fail(error)

    def _read(self, method: str, **body) -> dict:
        # Loopback only, no proxy, redirects, subprocess arguments or raw error bodies.
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)) as conn:
            try:
                conn.request("POST", "/exa.language_server_pb.LanguageServerService/" + method, json.dumps(body),
                             {"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                              "x-antigravity-csrf-token": self._token})
                response = conn.getresponse()
                if response.status != 200:
                    raise Fail(f"Antigravity returned HTTP {response.status} for {method}. Check your sign-in.")
                value = json.load(response)
                if not isinstance(value, dict) or "error" in value:
                    raise Fail("Unexpected Antigravity response.")
                return value
            except (OSError, ValueError, http.client.HTTPException):
                raise Fail("Cannot read Antigravity Cloud. Keep the signed-in app open and check localhost access.") from None

    def _list(self, home: Path) -> list[Session]:
        found = {}
        for archived in (False, True):
            page = self._read("SearchConversations", backend="BACKEND_TYPE_REMOTE_AICODE", query="", limit=10000,
                              filters={"archivedOnly": archived})
            rows = page.get("results", [])
            if not isinstance(rows, list) or page.get("nextPageToken") or len(rows) >= 10000:
                raise Fail("Incomplete Antigravity Cloud listing.")
            for row in rows:
                cid = row["cascadeId"]
                if not UUID.fullmatch(cid):
                    raise Fail("Invalid Antigravity conversation ID.")
                found[cid] = Session(
                    f"antigravity-cloud:{cid}", clip(row.get("title") or cid, 300), str(home),
                    _time(row["lastModifiedTime"]), [], None, archived=archived or bool(row.get("archived")),
                    cloud_id=cid, antigravity_id=cid,
                )
        return list(found.values())

    def steps(self, cid: str):
        if not any(s.cloud_id == cid for s in self.sessions):
            raise Fail("Connect Antigravity Cloud and select a listed conversation.")
        meta = self._read("GetConversationMetadata", conversationId=cid)
        total = meta.get("numSteps")
        if not isinstance(total, int) or total <= 0:
            raise Fail("Antigravity returned no conversation steps.")
        offset = 0
        while offset < total:
            page = self._read("GetCascadeTrajectorySteps", cascadeId=cid, stepOffset=offset, disableRehydration=True,
                              trajectoryVerbosity="CLIENT_TRAJECTORY_VERBOSITY_PROD_UI")
            steps = page.get("steps")
            if not isinstance(steps, list) or not steps or offset + len(steps) > total:
                raise Fail("Incomplete Antigravity Cloud transcript. Retry after the conversation finishes.")
            for step in steps:
                yield _cloud_step(offset, step)
                offset += 1
        end = self._read("GetConversationMetadata", conversationId=cid)
        if (end.get("trajectoryId"), end.get("numSteps")) != (meta.get("trajectoryId"), total):
            raise Fail("Antigravity changed during the download. Retry when the conversation is idle.")


def _cloud_step(index: int, step: dict) -> dict:
    """Project the service's typed step onto the local log format. Never copy model thinking."""
    meta = step.get("metadata", {})
    kind = step["type"].removeprefix("CORTEX_STEP_TYPE_")
    item = {"step_index": index, "type": kind, "created_at": meta.get("createdAt"),
            "status": step.get("status", "").removeprefix("CORTEX_STEP_STATUS_"),
            "source": meta.get("source", "").removeprefix("CORTEX_STEP_SOURCE_")}
    if kind == "USER_INPUT":
        user = step["userInput"]
        item["content"] = user.get("userResponse") or "\n".join(i["text"] for i in user.get("items", []) if "text" in i)
    elif kind == "PLANNER_RESPONSE":
        reply = step["plannerResponse"]
        item.update(content=reply.get("modifiedResponse") or reply.get("response", ""),
                    tool_calls=reply.get("toolCalls", []))
    else:
        call = meta.get("modifiedToolCall") or meta.get("toolCall")
        if call:
            item["tool_call"] = call
        field = "".join(word.title() for word in kind.split("_"))
        data = step.get(field[:1].lower() + field[1:], {})
        if kind == "GENERIC":
            data = data.get("result", {})
        if isinstance(data, dict):
            for key in ("result", "resultStruct", "resultValue", "combinedOutput", "output", "content", "text",
                        "toolResultStep", "results", "entries", "diff"):
                if key in data:
                    item["content"] = data[key]
                    break
        elif isinstance(data, str):
            item["content"] = data
        if step.get("errorDetails"):
            error = step["errorDetails"]
            item["content"] = error.get("userErrorMessage") or error.get("modelErrorMessage") or item.get("content")
            item["status"] = "ERROR"
    return item


def _tool(call: dict, fallback: str) -> dict:
    args = call.get("args", call.get("argumentsJson", call.get("arguments", {})))
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            pass
    return {"type": "tool_use", "id": call.get("id") or fallback, "name": call["name"],
            "input": args if isinstance(args, dict) else {"arguments": args}}


def _messages(steps):
    # Logs may omit a step. Match by call ID when supplied, otherwise by step index.
    pending = {}
    completed = set()
    for n, step in enumerate(steps):
        kind, stamp = step["type"], step.get("created_at")
        index = step.get("step_index", n)
        content = step.get("content", "")
        if kind == "USER_INPUT":
            pending.clear()
            if step.get("source") in (None, "", "USER_EXPLICIT") and content:
                yield "user", {"content": _prompt(content)}, stamp
        elif kind == "PLANNER_RESPONSE":
            pending.clear()
            blocks = [{"type": "text", "text": content}] if content else []
            for i, call in enumerate(step.get("tool_calls") or []):
                block = _tool(call, f"ag_{index}_{i}")
                blocks.append(block)
                pending[index + i + 1] = block
            if blocks:
                yield "assistant", {"content": blocks}, stamp
        elif kind not in ("CHECKPOINT", "CONVERSATION_HISTORY") and (pending or step.get("tool_call")):
            call = step.get("tool_call") or {}
            explicit = step.get("tool_call_id") or call.get("id")
            failed = kind == "ERROR_MESSAGE" or step.get("status") in ("ERROR", "FAILED", "CANCELLED")
            if explicit in completed or (not content and not failed and step.get("status") not in ("DONE", "COMPLETED")):
                continue
            key = index
            if explicit:
                key = next((k for k, b in pending.items() if b["id"] == explicit), None)
            elif call.get("name"):
                key = next((k for k, b in pending.items() if b["name"] == call["name"]), None)
            block = pending.pop(key, None)
            if not block and call:
                block = _tool(call, f"ag_{index}")
                yield "assistant", {"content": [block]}, stamp
            if not block:
                continue
            completed.add(block["id"])
            if not isinstance(content, str):
                content = json.dumps(content, ensure_ascii=False)
            result = {"type": "tool_result", "tool_use_id": block["id"], "content": content, "is_error": failed}
            yield "user", {"content": [result]}, stamp


def write_transcript(session: Session, cloud: AntigravityCloud | None, dest: Path) -> None:
    if session.cloud_id:
        if not cloud:
            raise Fail("Connect Antigravity Cloud before importing.")
        steps = cloud.steps(session.cloud_id)
    else:
        assert session.transcript
        steps = _log(session.transcript)
    try:
        write_messages(session, _messages(steps), dest)
    except (KeyError, TypeError, AttributeError, ValueError):
        raise Fail("Unrecognized Antigravity transcript. The original was kept.") from None
