"""An Open WebUI channel as a surface (control center task 12), against a fake channel.

A channel message posts a task; a question from the agent appears in its
thread; a reply resumes the task; ✅ on an approval approves it; the result
returns to the thread. The fake follows Open WebUI's REST shapes; a live
instance is the step after this.
"""

from __future__ import annotations

import itertools
from pathlib import Path
from typing import Any

import pytest

from lrd.federation import notify, people
from lrd.federation.bbs import BBS, TaskState
from lrd.identity.signing import fingerprint_of_public_key, generate_keypair
from lrd.runtime.gateway import Gateway, Surface
from lrd.surfaces.owui import Bridge


class FakeChannel:
    def __init__(self) -> None:
        self.ids = (f"m{i}" for i in itertools.count(1))
        self.top: list[dict[str, Any]] = []
        self.replies: dict[str, list[dict[str, Any]]] = {}

    def say(self, user: str, text: str, parent: str = "", reply_to: str = "") -> str:
        mid = next(self.ids)
        message = {
            "id": mid,
            "user_id": user,
            "content": text,
            "reactions": [],
            "reply_to_id": reply_to or None,
        }
        if parent:
            self.replies.setdefault(parent, []).append(message)
        else:
            self.top.append(message)
        return mid

    def react(self, mid: str, user: str, emoji: str) -> None:
        for m in self.top + [r for rs in self.replies.values() for r in rs]:
            if m["id"] == mid:
                m["reactions"].append({"name": emoji, "user_ids": [user], "count": 1})

    def find(self, mid: str) -> dict[str, Any]:
        return next(
            m for m in self.top + [r for rs in self.replies.values() for r in rs] if m["id"] == mid
        )

    # Channel protocol
    def messages(self) -> list[dict[str, Any]]:
        return list(reversed(self.top))  # newest first, as the API returns them

    def thread(self, message_id: str) -> list[dict[str, Any]]:
        return list(self.replies.get(message_id, []))

    def post(self, content: str, parent_id: str = "") -> str:
        return self.say("bot", content, parent=parent_id)


@pytest.fixture
def world(tmp_path: Path) -> tuple[BBS, FakeChannel, Bridge]:
    data = tmp_path / "data"
    key = data / "private" / "keys" / "id_ed25519"
    key.parent.mkdir(parents=True)
    generate_keypair(key)
    bbs = BBS(data, "me", fingerprint_of_public_key(Path(f"{key}.pub").read_text().strip()))
    for name, role, account in (
        ("cyril", "operator", "owui:1"),
        ("ana", "member", "owui:7"),
        ("bridge", "operator", "owui:bot"),
    ):
        people.put(data, people.Person(person_id=name, role=role))
        assert people.link(data, people.issue_code(data, account), name).success
    gw = Gateway(data, bbs, [Surface("owui", "tok", "act")])

    def call(method: str, path: str, account: str, body: dict[str, Any] | None):
        reply = gw.handle(
            method, path, {"authorization": "Bearer tok", "x-lrd-account": account}, body
        )
        return reply.status, reply.body

    channel = FakeChannel()
    return bbs, channel, Bridge(channel, call, "bot", tmp_path / "owui-state.json")


def _sync(bbs: BBS, bridge: Bridge) -> None:
    notify.sync(bbs.data_path)
    bridge.poll()


def _bot_says(channel: FakeChannel, root: str) -> list[str]:
    return [m["content"] for m in channel.thread(root) if m["user_id"] == "bot"]


class TestAChannelIsTheBoard:
    def test_the_whole_round(self, world: tuple[BBS, FakeChannel, Bridge]) -> None:
        bbs, channel, bridge = world
        root = channel.say("7", "plan the database migration")
        _sync(bbs, bridge)

        (task,) = bbs.get_pending_tasks()  # a member's post waits for approval
        assert task.requested_by == "person:ana"
        approval = channel.thread(root)[-1]
        assert "Approval needed" in approval["content"] and "✅ approve" in approval["content"]

        channel.react(approval["id"], "1", "✅")  # the operator approves
        _sync(bbs, bridge)
        assert bbs.get_task(task.task_id).value.state is TaskState.APPROVED

        bbs.claim_task(task.task_id)  # the agent runs and asks
        bbs.ask(task.task_id, task.task_id, "keep schema A or B?", [])
        bbs.park_for_peer(task.task_id)
        _sync(bbs, bridge)
        question = channel.thread(root)[-1]
        assert "keep schema A or B?" in question["content"]

        channel.say("7", "B", parent=root, reply_to=question["id"])  # ana answers
        _sync(bbs, bridge)
        back = bbs.get_task(task.task_id).value
        assert back.state is TaskState.APPROVED and back.exchanges[task.task_id] == "B"

        bbs.claim_task(task.task_id)
        bbs.complete_task(
            task.task_id, outcome="success", summary="migrated", headline="migrated to B"
        )
        _sync(bbs, bridge)
        assert any("completed" in t and "migrated to B" in t for t in _bot_says(channel, root))

    def test_anyone_else_s_reaction_changes_nothing(
        self, world: tuple[BBS, FakeChannel, Bridge]
    ) -> None:
        bbs, channel, bridge = world
        root = channel.say("7", "drop staging")
        _sync(bbs, bridge)
        approval = channel.thread(root)[-1]
        channel.react(approval["id"], "7", "✅")  # her own request
        _sync(bbs, bridge)
        (task,) = bbs.get_pending_tasks()
        assert "own request" in channel.thread(root)[-1]["content"]

    def test_an_ordinary_reply_is_a_note_and_commands_work(
        self, world: tuple[BBS, FakeChannel, Bridge]
    ) -> None:
        bbs, channel, bridge = world
        root = channel.say("1", "tidy the logs")  # an operator's: runs at once
        _sync(bbs, bridge)
        channel.say("1", "only the last week", parent=root)
        channel.say("1", "/status", parent=root)
        _sync(bbs, bridge)
        (task,) = bbs.get_approved_tasks()
        assert task.notes[0]["text"] == "only the last week"
        assert any("approved" in t for t in _bot_says(channel, root)[-2:])

    def test_an_unlinked_account_is_told_so(self, world: tuple[BBS, FakeChannel, Bridge]) -> None:
        bbs, channel, bridge = world
        root = channel.say("99", "do something")
        _sync(bbs, bridge)
        assert bbs.get_all_tasks() == []
        assert "not linked" in channel.thread(root)[-1]["content"]

    def test_nothing_is_handled_twice(self, world: tuple[BBS, FakeChannel, Bridge]) -> None:
        bbs, channel, bridge = world
        channel.say("1", "tidy the logs")
        _sync(bbs, bridge)
        _sync(bbs, bridge)
        assert len(bbs.get_all_tasks()) == 1
