"""Reactions decide; replies answer or note (control center task 11).

✅ by an approver approves; ✅ by anyone else changes nothing; a second
reaction is refused naming the first; a reply to a question resumes the task,
any other reply is a note.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lrd.federation import commands, people
from lrd.federation.bbs import BBS, TaskState
from lrd.federation.commands import DIGITS, NO, YES
from lrd.identity.signing import fingerprint_of_public_key, generate_keypair


@pytest.fixture
def bbs(tmp_path: Path) -> BBS:
    data = tmp_path / "data"
    key = data / "private" / "keys" / "id_ed25519"
    key.parent.mkdir(parents=True)
    generate_keypair(key)
    board = BBS(data, "me", fingerprint_of_public_key(Path(f"{key}.pub").read_text().strip()))
    for name, role, account in (
        ("cyril", "operator", "owui:1"),
        ("ana", "member", "owui:7"),
        ("bo", "member", "owui:8"),
    ):
        people.put(data, people.Person(person_id=name, role=role))
        assert people.link(data, people.issue_code(data, account), name).success
    return board


def _asked(bbs: BBS, options: list[str]) -> str:
    """A task ana asked for, running, that has asked her something."""
    task = commands.post(bbs, "owui:7", "plan the migration").value
    bbs.approve_task(task.task_id, approved_by="human")
    bbs.claim_task(task.task_id)
    bbs.ask(task.task_id, task.task_id, "keep A or B?", options)
    bbs.park_for_peer(task.task_id)
    return task.task_id


class TestReactionsDecide:
    def test_yes_by_an_approver_approves(self, bbs: BBS) -> None:
        task = commands.post(bbs, "owui:7", "drop staging").value
        said = commands.react(bbs, "owui:1", f"approve:{task.task_id}", YES)
        assert said.success and said.value == "approved by person:cyril"
        assert bbs.get_task(task.task_id).value.state is TaskState.APPROVED

    def test_yes_by_anyone_else_changes_nothing_and_says_so_once(self, bbs: BBS) -> None:
        task = commands.post(bbs, "owui:7", "drop staging").value
        first = commands.react(bbs, "owui:8", f"approve:{task.task_id}", YES)
        again = commands.react(bbs, "owui:8", f"approve:{task.task_id}", YES)
        own = commands.react(bbs, "owui:7", f"approve:{task.task_id}", YES)
        assert not first.success and "may not approve" in (first.error or "")
        assert not again.success and again.error == ""  # told once
        assert not own.success and "own request" in (own.error or "")
        assert bbs.get_task(task.task_id).value.state is TaskState.PENDING

    def test_a_second_reaction_is_refused_naming_the_first(self, bbs: BBS) -> None:
        task = commands.post(bbs, "owui:7", "drop staging").value
        assert commands.react(bbs, "owui:1", f"approve:{task.task_id}", NO).success
        later = commands.react(bbs, "owui:1", f"approve:{task.task_id}", YES)
        assert not later.success and "already decided: rejected" in (later.error or "")
        assert "person:cyril" in (later.error or "")

    def test_a_digit_picks_an_option(self, bbs: BBS) -> None:
        tid = _asked(bbs, ["A", "B"])
        assert commands.react(bbs, "owui:7", tid, DIGITS[1]).success
        back = bbs.get_task(tid).value
        assert back.state is TaskState.APPROVED and back.exchanges[tid] == "B"
        second = commands.react(bbs, "owui:7", tid, DIGITS[0])
        assert not second.success and "already answered by person:ana: B" in (second.error or "")

    def test_reactions_elsewhere_mean_nothing(self, bbs: BBS) -> None:
        task = commands.post(bbs, "owui:7", "tidy").value
        said = commands.react(bbs, "owui:1", task.task_id, YES)  # not a needs_you message
        assert not said.success and said.error == ""


class TestRepliesAnswerOrNote:
    def test_a_reply_to_the_question_resumes_the_task(self, bbs: BBS) -> None:
        tid = _asked(bbs, [])
        assert commands.reply(bbs, "owui:7", tid, "B, the newer one", in_reply_to=tid).success
        back = bbs.get_task(tid).value
        assert back.state is TaskState.APPROVED and "B, the newer one" in back.context

    def test_any_other_reply_is_a_note(self, bbs: BBS) -> None:
        tid = _asked(bbs, [])
        said = commands.reply(bbs, "owui:7", tid, "also check the indexes")
        assert said.success and said.value == "noted — delivered at the next attempt"
        back = bbs.get_task(tid).value
        assert (
            back.state is TaskState.AWAITING_PEER
            and back.notes[0]["text"] == "also check the indexes"
        )

    def test_reject_with_a_reason_is_a_reply(self, bbs: BBS) -> None:
        task = commands.post(bbs, "owui:7", "drop staging").value
        said = commands.reply(
            bbs, "owui:1", task.task_id, "reject: not before the release", f"approve:{task.task_id}"
        )
        assert said.success
        assert bbs.get_task(task.task_id).value.reason == "not before the release (by person:cyril)"


class TestThroughTheGateway:
    def test_react_and_reply_endpoints(self, bbs: BBS) -> None:
        from lrd.runtime.gateway import Gateway, Surface

        gw = Gateway(bbs.data_path, bbs, [Surface("owui", "tok", "act")])
        h = {"authorization": "Bearer tok", "x-lrd-account": "owui:1"}
        task = commands.post(bbs, "owui:7", "drop staging").value
        from lrd.federation import notify

        notify.sync(bbs.data_path)
        (entry,) = gw.handle("GET", "/notifications", {**h}).body
        assert entry["legend"].startswith(YES) and entry["message_id"] == f"approve:{task.task_id}"
        reply = gw.handle("POST", f"/messages/{entry['message_id']}/react", h, {"emoji": YES})
        assert reply.status == 200
        ignored = gw.handle("POST", f"/messages/{task.task_id}/react", h, {"emoji": YES})
        assert ignored.status == 204
