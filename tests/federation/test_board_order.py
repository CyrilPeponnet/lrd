"""The board's order is the operator's to set (control center task 10)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from lrd.federation import commands, people
from lrd.federation.bbs import BBS, TaskState
from lrd.identity.agent import create_agent, save_agent


@pytest.fixture
def daemon(tmp_path: Path) -> Any:
    from lrd.runtime.daemon import AgentDaemon, DaemonConfig

    data = tmp_path / "data"
    data.mkdir(parents=True)
    agent = create_agent(name="a-01", data_path=data)
    save_agent(agent, data / "agent.md")
    BBS(data, "a-01", agent.fingerprint)
    for name, role, account in (("cyril", "operator", "cli:local"), ("ana", "member", "owui:7")):
        people.put(data, people.Person(person_id=name, role=role))
        assert people.link(data, people.issue_code(data, account), name).success
    return AgentDaemon(data, DaemonConfig(enable_evaluation=False))


def _two(daemon: Any) -> tuple[str, str]:
    a = commands.post(daemon._bbs, "cli:local", "first, task a").value
    b = commands.post(daemon._bbs, "cli:local", "second, task b").value
    return a.task_id, b.task_id


class TestTheOperatorsOrder:
    def test_moving_b_above_a_makes_b_run_first(self, daemon: Any) -> None:
        a, b = _two(daemon)
        assert [t.task_id for t in daemon._bbs.queued()] == [a, b]  # oldest first by default
        assert commands.reorder(daemon._bbs, "cli:local", b, "up").success
        assert [t.task_id for t in daemon._bbs.queued()] == [b, a]
        assert daemon._next_claimable(0).task_id == b

    def test_it_holds_over_priority(self, daemon: Any) -> None:
        bbs = daemon._bbs
        urgent = commands.post(bbs, "cli:local", "urgent", priority="critical").value.task_id
        calm = commands.post(bbs, "cli:local", "calm").value.task_id
        assert bbs.queued()[0].task_id == urgent
        commands.reorder(bbs, "cli:local", calm, "top")
        assert bbs.queued()[0].task_id == calm

    def test_a_member_cannot_reorder(self, daemon: Any) -> None:
        a, b = _two(daemon)
        refused = commands.reorder(daemon._bbs, "owui:7", b, "top")
        assert not refused.success and "only operators" in (refused.error or "")
        assert daemon._bbs.queued()[0].task_id == a

    def test_running_work_does_not_move(self, daemon: Any) -> None:
        a, _ = _two(daemon)
        daemon._bbs.claim_task(a)
        assert not commands.reorder(daemon._bbs, "cli:local", a, "top").success


class TestChatCommands:
    def test_tasks_up_top_and_status(self, daemon: Any) -> None:
        bbs = daemon._bbs
        a, b = _two(daemon)
        listed = commands.chat_command(bbs, "cli:local", "/tasks").value
        assert listed.splitlines()[0].startswith(commands.short(a))
        moved = commands.chat_command(bbs, "cli:local", "/top", task_id=b)
        assert moved.success and "#1 of 2" in str(moved.value)
        status = commands.chat_command(bbs, "cli:local", f"/status {commands.short(b)}")
        assert status.value.startswith(f"{commands.short(b)} approved")

    def test_cancel_in_a_thread_is_rejected_reason_cancelled(self, daemon: Any) -> None:
        bbs = daemon._bbs
        mine = commands.post(bbs, "owui:7", "drop staging").value.task_id
        said = commands.chat_command(bbs, "owui:7", "/cancel changed my mind", task_id=mine)
        assert said.success
        task = bbs.get_task(mine).value
        assert task.state is TaskState.REJECTED
        assert task.reason == "cancelled by person:ana: changed my mind"

    def test_a_member_cannot_cancel_someone_else_s(self, daemon: Any) -> None:
        a, _ = _two(daemon)
        refused = commands.chat_command(daemon._bbs, "owui:7", "/cancel", task_id=a)
        assert not refused.success
