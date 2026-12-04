"""Notifications are derived, idempotent, and polled by id (control center task 7)."""

from __future__ import annotations

from pathlib import Path

import pytest

from lrd.federation import commands, notify, people
from lrd.federation.bbs import BBS
from lrd.identity.signing import fingerprint_of_public_key, generate_keypair


@pytest.fixture
def bbs(tmp_path: Path) -> BBS:
    data = tmp_path / "data"
    key = data / "private" / "keys" / "id_ed25519"
    key.parent.mkdir(parents=True)
    generate_keypair(key)
    board = BBS(data, "me", fingerprint_of_public_key(Path(f"{key}.pub").read_text().strip()))
    for name, role, account in (("cyril", "operator", "cli:local"), ("ana", "member", "owui:7")):
        people.put(data, people.Person(person_id=name, role=role))
        assert people.link(data, people.issue_code(data, account), name).success
    return board


def _kinds(entries: list[notify.Notification]) -> list[tuple[str, str]]:
    return [(e.kind, e.key) for e in entries]


class TestEachThingIsSaidOnce:
    def test_a_settled_task_leaves_exactly_one_entry(self, bbs: BBS) -> None:
        task = commands.post(bbs, "cli:local", "tidy the logs").value
        bbs.claim_task(task.task_id)
        bbs.complete_task(task.task_id, outcome="success", summary="done")

        notify.sync(bbs.data_path)
        notify.sync(bbs.data_path)

        settled = [e for e in notify.since(bbs.data_path) if e.kind == "settled"]
        assert len(settled) == 1 and settled[0].to == ["person:cyril"]

    def test_polling_since_returns_each_entry_once(self, bbs: BBS) -> None:
        first = commands.post(bbs, "owui:7", "drop staging").value  # waits for an approver
        notify.sync(bbs.data_path)
        seen = notify.since(bbs.data_path)
        assert _kinds(seen) == [("needs_you", f"approve:{first.task_id}")]
        last = seen[-1].id

        assert notify.since(bbs.data_path, last) == []
        bbs.reject_task(first.task_id, reason="no")
        notify.sync(bbs.data_path)
        assert _kinds(notify.since(bbs.data_path, last)) == [
            ("settled", f"settled:{first.task_id}")
        ]

    def test_each_person_sees_what_is_theirs(self, bbs: BBS) -> None:
        task = commands.post(bbs, "owui:7", "drop staging").value
        notify.sync(bbs.data_path)
        assert notify.since(bbs.data_path, person="person:ana") == []  # not her own approval
        (entry,) = notify.since(bbs.data_path, person="person:cyril")
        assert entry.task_id == task.task_id and entry.options == ["approve", "reject"]

    def test_a_question_is_needs_you_for_who_was_asked(self, bbs: BBS) -> None:
        task = commands.post(bbs, "owui:7", "plan it").value
        bbs.approve_task(task.task_id, approved_by="human")
        bbs.claim_task(task.task_id)
        bbs.ask(task.task_id, task.task_id, "A or B?", ["A", "B"])
        notify.sync(bbs.data_path)
        (entry,) = notify.since(bbs.data_path, person="person:ana")
        assert entry.kind == "needs_you" and entry.message_id == task.task_id

    def test_the_instance_s_own_work_is_activity(self, bbs: BBS) -> None:
        task = bbs.submit_task(bbs.data_path, goal="dream", source="maintenance:dream").value
        bbs.approve_task(task.task_id, approved_by="human")
        bbs.claim_task(task.task_id)
        bbs.complete_task(task.task_id, outcome="success", summary="ok")
        notify.sync(bbs.data_path)
        (entry,) = notify.since(bbs.data_path)
        assert entry.kind == "activity" and entry.kind not in notify.INTERRUPTS


class TestTwoWritersAtOnce:
    def test_racing_syncs_still_write_each_entry_once(self, bbs: BBS) -> None:
        """The daemon and the gateway both sync; the lock makes them take turns."""
        from concurrent.futures import ThreadPoolExecutor

        for i in range(5):
            commands.post(bbs, "owui:7", f"request {i}")
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda _: notify.sync(bbs.data_path), range(8)))
        entries = notify.since(bbs.data_path)
        assert len(entries) == 5 == len({e.key for e in entries})
        assert [e.id for e in entries] == [1, 2, 3, 4, 5]
