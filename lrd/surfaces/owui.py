"""Open WebUI channel surface: a channel is the board, a thread is a task.

Mapping (docs/DESIGN.md, "People and surfaces"):

| in the channel | becomes |
|---|---|
| a new top-level message | a posted task; LRD replies in its thread with the task's id |
| a top-level message starting with `/` | a chat command (`/tasks`, `/status t-3f2a`) |
| a reply in a task's thread | a note — or, replying to a question, its answer; `/cancel`, `/up`, `/top` act on the thread's task |
| a reaction on a message LRD posted for `needs_you` | that message's decision |

and the other way, every notification for the channel's people is posted in
its task's thread: questions and approvals with their reaction legend, the
result when the task settles.

The bridge never decides anything: every action is a gateway call, so the
gateway's levels and the command layer's rules apply to it as to any surface.
It polls Open WebUI's REST API (`/api/v1/channels/...`) rather than holding
the socket.io stream, which needs no client library and survives restarts; a
missed poll is picked up by the next one.

**Not verified against a live Open WebUI.** Written to the REST shapes in
Open WebUI's source (`routers/channels.py`): post with `parent_id` for a
thread reply, messages carry `reactions: [{name, user_ids, count}]`. The
version this was written for (0.11.1) predates "Apps" (0.12.1), the
documented bot path. Point it at a channel with a bot account's key and run
`lrd surface owui --once` before trusting it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

#: `call(method, path, body) -> (status, body)` against the gateway, for one account.
GatewayCall = Callable[[str, str, str, dict[str, Any] | None], tuple[int, Any]]


class Channel(Protocol):
    """The four chat primitives, as the bridge needs them."""

    def messages(self) -> list[dict[str, Any]]:
        """Recent top-level messages: id, user_id, content, reactions."""
        ...

    def thread(self, message_id: str) -> list[dict[str, Any]]:
        """Replies under `message_id`, oldest first: id, user_id, content, reply_to_id."""
        ...

    def post(self, content: str, parent_id: str = "") -> str:
        """Post as the bot; in a thread when `parent_id` is given. Returns the id."""
        ...


@dataclass
class State:
    """What the bridge remembers between polls, kept in one JSON file."""

    seen: list[str] = field(default_factory=list)  # chat message ids already handled
    tasks: dict[str, str] = field(default_factory=dict)  # thread root id -> task id
    asks: dict[str, str] = field(default_factory=dict)  # bot message id -> LRD message id
    reacted: list[str] = field(default_factory=list)  # "message user emoji" handled
    since: int = 0  # last notification id posted

    @classmethod
    def load(cls, path: Path) -> State:
        if path.exists():
            return cls(**json.loads(path.read_text()))
        return cls()

    def save(self, path: Path) -> None:
        from lrd.core.staterepo import write_atomic

        write_atomic(path, json.dumps(self.__dict__, indent=2))


class Bridge:
    def __init__(self, channel: Channel, gateway: GatewayCall, bot_id: str, state_path: Path):
        self.channel = channel
        self.gateway = gateway
        self.bot_id = bot_id
        self.state_path = state_path
        self.state = State.load(state_path)

    def account(self, user_id: str) -> str:
        return f"owui:{user_id}"

    def _root_of(self, task_id: str) -> str:
        return next((root for root, t in self.state.tasks.items() if t == task_id), "")

    def poll(self) -> int:
        """One cycle: chat → board, then board → chat. Returns actions taken."""
        done = self._inbound() + self._outbound()
        self.state.save(self.state_path)
        return done

    # --- chat → board ---------------------------------------------------------

    def _inbound(self) -> int:
        done = 0
        seen = set(self.state.seen)
        for message in self.channel.messages():
            mid, user = str(message["id"]), str(message.get("user_id", ""))
            if user != self.bot_id and mid not in seen:
                done += self._top_level(mid, user, str(message.get("content", "")).strip())
                seen.add(mid)
            done += self._reactions(message)
            task_id = self.state.tasks.get(mid)
            if task_id:
                for reply in self.channel.thread(mid):
                    rid, ruser = str(reply["id"]), str(reply.get("user_id", ""))
                    if ruser == self.bot_id or rid in seen:
                        done += self._reactions(reply)
                        continue
                    seen.add(rid)
                    done += self._reply(mid, task_id, reply)
                    done += self._reactions(reply)
        self.state.seen = sorted(seen)
        return done

    def _top_level(self, mid: str, user: str, text: str) -> int:
        account = self.account(user)
        if text.startswith("/"):
            status, body = self.gateway("POST", "/chat", account, {"text": text})
            self.channel.post(_said(status, body), parent_id=mid)
            return 1
        status, body = self.gateway("POST", "/tasks", account, {"goal": text})
        if status == 200:
            self.state.tasks[mid] = body["task_id"]
            self.channel.post(f"`{_short(body['task_id'])}` {body['state']}", parent_id=mid)
        else:
            self.channel.post(_said(status, body), parent_id=mid)
        return 1

    def _reply(self, root: str, task_id: str, reply: dict[str, Any]) -> int:
        account = self.account(str(reply.get("user_id", "")))
        text = str(reply.get("content", "")).strip()
        if text.startswith("/"):
            status, body = self.gateway(
                "POST", "/chat", account, {"text": text, "task_id": task_id}
            )
        else:
            replying_to = self.state.asks.get(str(reply.get("reply_to_id") or ""), "")
            status, body = self.gateway(
                "POST",
                f"/tasks/{task_id}/reply",
                account,
                {"text": text, "in_reply_to": replying_to},
            )
        self.channel.post(_said(status, body), parent_id=root)
        return 1

    def _reactions(self, message: dict[str, Any]) -> int:
        """Reactions on a message LRD posted for `needs_you` decide it."""
        lrd_mid = self.state.asks.get(str(message["id"]))
        if not lrd_mid:
            return 0
        done = 0
        handled = set(self.state.reacted)
        for reaction in message.get("reactions") or []:
            for user in reaction.get("user_ids") or []:
                key = f"{message['id']} {user} {reaction.get('name')}"
                if key in handled or str(user) == self.bot_id:
                    continue
                handled.add(key)
                status, body = self.gateway(
                    "POST",
                    f"/messages/{lrd_mid}/react",
                    self.account(str(user)),
                    {"emoji": str(reaction.get("name", ""))},
                )
                done += 1
                if status == 204:  # decided nothing; the gateway says so by saying nothing
                    continue
                root = self._root_of(_task_of(lrd_mid)) or str(message["id"])
                self.channel.post(_said(status, body), parent_id=root)
        self.state.reacted = sorted(handled)
        return done

    # --- board → chat ---------------------------------------------------------

    def _outbound(self) -> int:
        """Post each notification in its task's thread. Read as the bot's own
        account, an operator's, so the channel hears about every task."""
        status, entries = self.gateway(
            "GET", f"/notifications?since={self.state.since}", self.account(self.bot_id), None
        )
        if status != 200:
            return 0
        done = 0
        for entry in entries:
            self.state.since = max(self.state.since, int(entry["id"]))
            root = self._root_of(str(entry.get("task_id", "")))
            if not root:
                continue  # a task this channel did not post
            text = entry["text"]
            if entry.get("legend"):
                text += f"\n\n{entry['legend']}"
            posted = self.channel.post(text, parent_id=root)
            if entry["kind"] == "needs_you" and entry.get("message_id"):
                self.state.asks[posted] = str(entry["message_id"])
            done += 1
        return done


def _short(task_id: str) -> str:
    return f"t-{task_id[-4:]}"


def _task_of(lrd_mid: str) -> str:
    return lrd_mid.removeprefix("approve:").split("~")[0]


def _said(status: int, body: Any) -> str:
    if isinstance(body, dict):
        if body.get("error"):
            return f"⚠ {body['error']}"
        if "ok" in body:
            return str(body["ok"])
        if "task_id" in body:
            return f"`{_short(body['task_id'])}` {body.get('state', '')}"
    return "ok" if status == 200 else f"⚠ {status}"


class OpenWebUIChannel:
    """The REST half of Open WebUI's channels, for one channel and one bot key."""

    def __init__(self, base_url: str, token: str, channel_id: str, limit: int = 50):
        self.base = base_url.rstrip("/") + f"/api/v1/channels/{channel_id}"
        self.headers = {"Authorization": f"Bearer {token}"}
        self.limit = limit

    def _get(self, path: str) -> Any:
        import httpx

        reply = httpx.get(self.base + path, headers=self.headers, timeout=20)
        reply.raise_for_status()
        return reply.json()

    def messages(self) -> list[dict[str, Any]]:
        return list(self._get(f"/messages?skip=0&limit={self.limit}"))

    def thread(self, message_id: str) -> list[dict[str, Any]]:
        return list(self._get(f"/messages/{message_id}/thread?skip=0&limit={self.limit}"))

    def post(self, content: str, parent_id: str = "") -> str:
        import httpx

        body: dict[str, Any] = {"content": content}
        if parent_id:
            body["parent_id"] = parent_id
        reply = httpx.post(
            self.base + "/messages/post", headers=self.headers, json=body, timeout=20
        )
        reply.raise_for_status()
        return str(reply.json()["id"])
