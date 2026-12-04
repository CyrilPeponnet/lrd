"""The gateway: people's surfaces reach the board through here, and only here.

A separate process (`lrd gateway`), so it survives daemon restarts and can
notice a dead daemon — a dead daemon cannot report itself. It binds
127.0.0.1; remote access is the operator's proxy or tunnel. It writes only
through `federation.commands`, so it adds no second set of rules to the board
(docs/DESIGN.md, "People and surfaces").

A surface authenticates with its own bearer token and names the account it
acts for in `X-LRD-Account`. It declares a **level**, and the gateway holds it
to that ceiling on every call, however the surface is written:

| level | allows |
|-------|--------|
| read  | GET tasks, a task's thread, activity |
| poll  | + notifications by polling |
| push  | + the stream (server-sent events) |
| act   | + every POST: post, note, cancel, approve, reject, answer |

A compromised surface acts at most as the people linked through it, and only
at its level. The stream is server-sent events rather than a WebSocket: the
standard library serves it, and the direction is one way anyway.
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from lrd.federation import commands, notify, people
from lrd.federation.bbs import BBS

LEVELS = ("read", "poll", "push", "act")
#: Seconds between checks that the daemon is alive.
HEARTBEAT = 5.0


@dataclass
class Surface:
    name: str
    token: str
    level: str = "read"

    def allows(self, needed: str) -> bool:
        return LEVELS.index(self.level) >= LEVELS.index(needed)


@dataclass
class Reply:
    status: int
    body: Any


def _err(status: int, message: str) -> Reply:
    return Reply(status, {"error": message})


class Gateway:
    def __init__(
        self,
        data_path: str | Path,
        bbs: BBS,
        surfaces: list[Surface],
        heartbeat: float = HEARTBEAT,
        target: str | None = None,
    ) -> None:
        self.data_path = Path(data_path)
        self.bbs = bbs
        self.surfaces = {s.token: s for s in surfaces if s.token}
        self.heartbeat = heartbeat
        self.target = target
        self._daemon_was_up: bool | None = None

    # --- the one entry point -------------------------------------------------

    def handle(
        self, method: str, url: str, headers: dict[str, str], body: dict[str, Any] | None = None
    ) -> Reply:
        """Route one request. Pure: no sockets, so every rule is testable."""
        auth = headers.get("authorization", "")
        surface = self.surfaces.get(auth.removeprefix("Bearer ").strip())
        if surface is None:
            return _err(401, "unknown surface token")
        account = headers.get("x-lrd-account", "")
        if not account:
            return _err(400, "name the account with X-LRD-Account")
        parsed = urlparse(url)
        path, query = parsed.path.rstrip("/") or "/", parse_qs(parsed.query)
        body = body or {}

        if method == "POST" and path == "/auth/link":
            return Reply(200, {"code": people.issue_code(self.data_path, account)})

        me = commands.whoami(self.data_path, account)
        if not me.success or me.value is None:
            return _err(403, me.error or "not linked")
        person = me.value

        needed = "act" if method == "POST" else "read"
        if path == "/notifications":
            needed = "poll"
        elif path == "/stream":
            needed = "push"
        if not surface.allows(needed):
            return _err(403, f"surface {surface.name} is {surface.level}; this needs {needed}")

        if method == "GET":
            return self._get(path, query, person)
        if method == "POST":
            return self._post(path, body, account)
        return _err(405, f"{method} is not served")

    # --- reads ---------------------------------------------------------------

    def _get(self, path: str, query: dict[str, list[str]], person: people.Person) -> Reply:
        if path == "/tasks":
            tasks = [t for t in self.bbs.get_all_tasks() if commands.visible(person, t)]
            tasks.sort(key=lambda t: t.created_at)
            return Reply(200, [_row(t) for t in tasks])
        if m := re.fullmatch(r"/tasks/([^/]+)", path):
            found = self.bbs.get_task(m.group(1))
            if not found.success or found.value is None:
                return _err(404, "no such task")
            task = found.value
            if not commands.visible(person, task):
                return _err(404, "no such task")
            thread = _thread(self.data_path, task)
            if task.state.value == "pending":
                thread["approval"] = commands.render_approval(
                    task, self.bbs.fingerprint, self.target
                )
            return Reply(200, thread)
        if path in ("/notifications", "/activity"):
            notify.sync(self.data_path)  # fresh as of this read; idempotent
            after = int((query.get("since") or ["0"])[0] or 0)
            entries = notify.since(self.data_path, after, person.person_id)
            if path == "/activity":
                entries = [e for e in entries if e.kind == "activity"]
            return Reply(200, [_entry(e) for e in entries])
        return _err(404, f"no such resource: {path}")

    # --- writes, all through the command layer ---------------------------------

    def _post(self, path: str, body: dict[str, Any], account: str) -> Reply:
        bbs = self.bbs
        result: Any
        if path == "/tasks":
            result = commands.post(
                bbs,
                account,
                str(body.get("goal", "")),
                surface="gateway",
                context=str(body.get("context", "")),
                priority=str(body.get("priority", "normal")),
                verifier=str(body.get("verifier", "")),
                kind=str(body.get("kind", "")),
            )
        elif m := re.fullmatch(r"/tasks/([^/]+)/(notes|cancel|approve|reject)", path):
            task_id, action = m.groups()
            if action == "notes":
                result = commands.note(bbs, account, task_id, str(body.get("text", "")))
            elif action == "cancel":
                result = commands.cancel(bbs, account, task_id, str(body.get("reason", "")))
            elif action == "approve":
                result = commands.approve(bbs, account, task_id)
            else:
                result = commands.reject(bbs, account, task_id, str(body.get("reason", "")))
        elif m := re.fullmatch(r"/messages/([^/]+)/answer", path):
            result = commands.answer(bbs, account, m.group(1), str(body.get("value", "")))
        elif m := re.fullmatch(r"/messages/([^/]+)/react", path):
            result = commands.react(bbs, account, m.group(1), str(body.get("emoji", "")))
            if not result.success and not result.error:
                return Reply(204, {})  # a reaction that decides nothing: ignored, silently
        elif m := re.fullmatch(r"/tasks/([^/]+)/reply", path):
            result = commands.reply(
                bbs,
                account,
                m.group(1),
                str(body.get("text", "")),
                str(body.get("in_reply_to", "")),
            )
        elif path == "/chat":
            result = commands.chat_command(
                bbs, account, str(body.get("text", "")), str(body.get("task_id", ""))
            )
        else:
            return _err(404, f"no such action: {path}")
        if not result.success:
            return _err(409, result.error or "refused")
        value = result.value
        return Reply(200, _row(value) if hasattr(value, "task_id") else {"ok": str(value)})

    # --- the daemon cannot report its own death ------------------------------------

    def watch_daemon(self) -> bool:
        """Raise one `alert` when the daemon goes from up to down. True if it did."""
        from lrd.tui.data import daemon_holds_lock

        up = daemon_holds_lock(self.data_path)
        was = self._daemon_was_up
        self._daemon_was_up = up
        if up or was is False:
            return False
        since = time.strftime("%Y-%m-%dT%H:%M:%S")
        return notify.post(
            self.data_path,
            "alert",
            f"alert:daemon_down:{since}",
            "the daemon is not running: nothing will be claimed or resumed",
            to=[notify.OPERATORS],
        )

    # --- serving ----------------------------------------------------------------

    def serve(self, host: str = "127.0.0.1", port: int = 8765) -> None:
        gateway = self

        def watch() -> None:
            while True:
                gateway.watch_daemon()
                notify.sync(gateway.data_path)
                time.sleep(gateway.heartbeat)

        threading.Thread(target=watch, daemon=True).start()

        class Handler(BaseHTTPRequestHandler):
            def _headers(self) -> dict[str, str]:
                return {k.lower(): v for k, v in self.headers.items()}

            def _send(self, reply: Reply) -> None:
                data = json.dumps(reply.body).encode()
                self.send_response(reply.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802 — the stdlib's name
                if urlparse(self.path).path == "/stream":
                    return self._stream()
                self._send(gateway.handle("GET", self.path, self._headers()))

            def do_POST(self) -> None:  # noqa: N802 — the stdlib's name
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    return self._send(_err(400, "body is not JSON"))
                self._send(gateway.handle("POST", self.path, self._headers(), body))

            def _stream(self) -> None:
                first = gateway.handle("GET", self.path, self._headers())
                if first.status != 200:
                    return self._send(first)
                person = commands.whoami(gateway.data_path, self._headers()["x-lrd-account"])
                assert person.value is not None
                query = parse_qs(urlparse(self.path).query)
                after = int((query.get("since") or ["0"])[0] or 0)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    while True:
                        for e in notify.since(gateway.data_path, after, person.value.person_id):
                            self.wfile.write(
                                f"id: {e.id}\ndata: {json.dumps(_entry(e))}\n\n".encode()
                            )
                            after = e.id
                        self.wfile.flush()
                        time.sleep(1.0)
                except (BrokenPipeError, ConnectionResetError):
                    return

            def log_message(self, *args: Any) -> None:
                pass

        ThreadingHTTPServer((host, port), Handler).serve_forever()


def _entry(entry: notify.Notification) -> dict[str, Any]:
    """A notification as a surface posts it: with the reaction legend when it decides."""
    out = asdict(entry)
    if entry.kind == "needs_you":
        out["legend"] = commands.legend(entry.options, entry.key.startswith("approve:"))
    return out


def _row(task: Any) -> dict[str, Any]:
    return {
        "task_id": task.task_id,
        "state": task.state.value,
        "goal": task.goal,
        "requested_by": task.requested_by,
        "kind": task.kind,
        "headline": task.headline,
        "reason": task.reason,
        "created_at": task.created_at,
    }


def _thread(data_path: Path, task: Any) -> dict[str, Any]:
    """A task as a person reads it: the request, its exchanges, notes and events."""
    from lrd.runtime.audit import read_task_events

    return {
        **_row(task),
        "context": task.context,
        "verifier": task.verifier,
        "asks": task.asks,
        "exchanges": task.exchanges,
        "notes": task.notes,
        "events": [
            {"ts": e.get("ts"), "event": e.get("event")}
            for e in read_task_events(data_path, task.task_id)
        ],
    }
