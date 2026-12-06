"""People are peers with a different transport (control center task 4).

An account a surface reports is nobody until an operator links it; a task a
person posts carries them in `requested_by`, which the signature covers.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lrd.federation import commands, people
from lrd.federation.bbs import BBS, TaskState
from lrd.federation.queue import signing_payload, verify_task
from lrd.identity.signing import fingerprint_of_public_key, generate_keypair


@pytest.fixture
def bbs(tmp_path: Path) -> BBS:
    data = tmp_path / "data"
    key = data / "private" / "keys" / "id_ed25519"
    key.parent.mkdir(parents=True)
    generate_keypair(key)
    fingerprint = fingerprint_of_public_key(Path(f"{key}.pub").read_text().strip())
    board = BBS(data, "me", fingerprint)
    return board


def _person(bbs: BBS, name: str, role: str, account: str) -> None:
    people.put(bbs.data_path, people.Person(person_id=name, role=role))
    code = people.issue_code(bbs.data_path, account)
    assert people.link(bbs.data_path, code, name).success


class TestAnAccountIsNobodyUntilLinked:
    def test_an_unlinked_account_is_refused(self, bbs: BBS) -> None:
        posted = commands.post(bbs, "owui:42", "rotate the keys")
        assert not posted.success and "not linked" in (posted.error or "")
        assert bbs.get_pending_tasks() == []

    def test_linking_needs_a_code_and_an_existing_person(self, bbs: BBS) -> None:
        code = people.issue_code(bbs.data_path, "owui:42")
        assert not people.link(bbs.data_path, code, "cyril").success  # nobody called cyril
        assert not people.link(bbs.data_path, code, "cyril").success  # and the code is spent
        assert not people.link(bbs.data_path, "nope", "cyril").success

    def test_an_old_code_does_not_link(self, bbs: BBS) -> None:
        import json

        people.put(bbs.data_path, people.Person(person_id="cyril", role="member"))
        code = people.issue_code(bbs.data_path, "owui:42")
        path = bbs.data_path / ".bbs" / people.PEOPLE_FILE
        raw = json.loads(path.read_text())
        raw["codes"][code]["issued_at"] = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        path.write_text(json.dumps(raw))
        linked = people.link(bbs.data_path, code, "cyril")
        assert not linked.success and "expired" in (linked.error or "")

    def test_an_account_belongs_to_one_person(self, bbs: BBS) -> None:
        _person(bbs, "ana", "member", "owui:7")
        people.put(bbs.data_path, people.Person(person_id="bo", role="member"))
        assert people.link(bbs.data_path, people.issue_code(bbs.data_path, "owui:7"), "bo").success
        assert people.who(bbs.data_path, "owui:7").person_id == "person:bo"
        assert people.get(bbs.data_path, "ana").accounts == []


class TestPostingByRole:
    def test_an_operator_s_task_runs_a_member_s_waits(self, bbs: BBS) -> None:
        _person(bbs, "cyril", "operator", "cli:local")
        _person(bbs, "ana", "member", "owui:7")

        mine = commands.post(bbs, "cli:local", "tidy the logs").value
        theirs = commands.post(bbs, "owui:7", "drop staging").value

        assert mine.state is TaskState.APPROVED and mine.approved_by == "person:cyril"
        assert theirs.state is TaskState.PENDING
        assert mine.requested_by == "person:cyril" and theirs.requested_by == "person:ana"
        assert mine.source == "surface:cli"


class TestTheRequesterIsSigned:
    def test_editing_it_breaks_the_signature(self, bbs: BBS) -> None:
        _person(bbs, "ana", "member", "owui:7")
        task = commands.post(bbs, "owui:7", "drop staging").value
        assert verify_task(task, bbs.fingerprint)

        task.requested_by = "person:cyril"
        assert not verify_task(task, bbs.fingerprint)

    def test_adding_one_to_a_task_that_had_none_breaks_it_too(self, bbs: BBS) -> None:
        task = bbs.submit_task(bbs.data_path, goal="g").value
        assert verify_task(task, bbs.fingerprint)
        task.requested_by = "person:cyril"
        assert not verify_task(task, bbs.fingerprint)

    def test_a_task_signed_before_the_field_existed_still_verifies(self, bbs: BBS) -> None:
        """No `requested_by` → the payload is byte-for-byte what it was."""
        task = bbs.submit_task(bbs.data_path, goal="g").value
        assert b"requested_by" not in signing_payload(task)


def _agent_md(bbs: BBS) -> None:
    (bbs.data_path / "agent.md").write_text(
        f"---\nname: me\nfingerprint: {bbs.fingerprint}\n---\nI am me.\n"
    )


class TestNobodyApprovesTheirOwnRequest:
    """Control center task 5: approval is checked against the people record."""

    def test_a_member_cannot_an_operator_can(self, bbs: BBS) -> None:
        _person(bbs, "ana", "member", "owui:7")
        _person(bbs, "cyril", "operator", "cli:local")
        people.put(
            bbs.data_path,
            people.Person(
                person_id="ana", role="member", may_approve=["deploy"], accounts=["owui:7"]
            ),
        )
        mine = bbs.submit_task(bbs.data_path, goal="g", kind="deploy", requested_by="person:ana")
        refused = commands.approve(bbs, "owui:7", mine.value.task_id)
        assert not refused.success and "own request" in (refused.error or "")
        assert commands.approve(bbs, "cli:local", mine.value.task_id).success

        own = commands.post(bbs, "cli:local", "tidy").value  # an operator's is approved at once
        assert own.state is TaskState.APPROVED

    def test_a_member_approves_only_the_kinds_they_were_given(self, bbs: BBS) -> None:
        _person(bbs, "ana", "member", "owui:7")
        people.put(
            bbs.data_path,
            people.Person(
                person_id="ana", role="member", may_approve=["deploy"], accounts=["owui:7"]
            ),
        )
        deploy = bbs.submit_task(bbs.data_path, goal="g", kind="deploy").value
        other = bbs.submit_task(bbs.data_path, goal="h", kind="security").value
        assert commands.approve(bbs, "owui:7", deploy.task_id).success
        refused = commands.approve(bbs, "owui:7", other.task_id)
        assert not refused.success and "security" in (refused.error or "")

    def test_a_rejection_names_who_rejected(self, bbs: BBS) -> None:
        _person(bbs, "cyril", "operator", "cli:local")
        task = bbs.submit_task(bbs.data_path, goal="g").value
        rejected = commands.reject(bbs, "cli:local", task.task_id, "not now")
        assert rejected.value.reason == "not now (by person:cyril)"


class TestAuthorityInsideATask:
    """A member's request cannot administer through the agent it asked."""

    def _run(self, bbs: BBS, task_id: str, monkeypatch: pytest.MonkeyPatch) -> int:
        from lrd.cli.app import load_commands, main

        load_commands()
        monkeypatch.setenv("LRD_TASK_ID", task_id)
        return main(
            [
                "bbs",
                "trust",
                "add",
                "b-02",
                "SHA256:peer",
                "--level",
                "delegated",
                "--data-path",
                str(bbs.data_path),
            ]
        )

    def _trusted(self, bbs: BBS) -> list[str]:
        return [e.agent_id for e in bbs.list_trusted() if e.agent_id == "b-02"]

    def test_a_member_s_task_is_refused(self, bbs: BBS, monkeypatch: pytest.MonkeyPatch) -> None:
        _agent_md(bbs)
        _person(bbs, "ana", "member", "owui:7")
        task = commands.post(bbs, "owui:7", "trust b-02").value
        assert self._run(bbs, task.task_id, monkeypatch) == 1
        assert self._trusted(bbs) == []

    def test_an_operator_s_task_may_and_is_recorded(
        self, bbs: BBS, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _agent_md(bbs)
        _person(bbs, "cyril", "operator", "cli:local")
        task = commands.post(bbs, "cli:local", "trust b-02").value
        assert self._run(bbs, task.task_id, monkeypatch) == 0
        (entry,) = [e for e in bbs.list_trusted() if e.agent_id == "b-02"]
        assert entry.granted_by == "person:cyril"

    def test_a_task_nobody_requested_is_refused(
        self, bbs: BBS, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _agent_md(bbs)
        task = bbs.submit_task(bbs.data_path, goal="evolve").value
        assert self._run(bbs, task.task_id, monkeypatch) == 1

    def test_a_forged_requester_is_refused(self, bbs: BBS, monkeypatch: pytest.MonkeyPatch) -> None:
        import json

        _agent_md(bbs)
        _person(bbs, "cyril", "operator", "cli:local")
        _person(bbs, "ana", "member", "owui:7")
        task = commands.post(bbs, "owui:7", "trust b-02").value
        path = next((bbs.data_path / ".bbs" / "tasks").rglob(f"{task.task_id}.json"))
        raw = json.loads(path.read_text())
        raw["requested_by"] = "person:cyril"
        path.write_text(json.dumps(raw))
        assert self._run(bbs, task.task_id, monkeypatch) == 1
        assert self._trusted(bbs) == []

    def test_a_person_at_a_terminal_is_not_asked(
        self, bbs: BBS, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from lrd.cli.app import load_commands, main

        _agent_md(bbs)
        load_commands()
        monkeypatch.delenv("LRD_TASK_ID", raising=False)
        args = ["bbs", "trust", "add", "b-02", "SHA256:p", "--data-path", str(bbs.data_path)]
        assert main(args) == 0


class TestATaskCannotWriteWhoMayDoWhat:
    def test_the_sandbox_leaves_trust_and_people_unwritable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from lrd.engine.sandbox import build_settings

        monkeypatch.delenv("TMPDIR", raising=False)  # tmp_path is in it
        work = tmp_path / "workspace" / "tasks" / "t-1"
        allowed = build_settings({}, tmp_path, work_dir=work)["filesystem"]["allowWrite"]

        for path in (tmp_path / ".bbs" / "trust.json", tmp_path / ".bbs" / "people.json"):
            assert not any(str(path).startswith(root.rstrip("/") + "/") for root in allowed)
