"""A task asks a person, waits holding nothing, and resumes with the answer.

Control center task 6: `lrd ask` / `lrd answer`, and notes with a two-step
acknowledgement — noted now, delivered on attempt N, or listed with the result
as not seen when no attempt came after it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from lrd.engine.base import Executor, ExecutorResult
from lrd.federation import commands, people
from lrd.federation.bbs import TaskState


class _Asks(Executor):
    """Asks on its first run, as `lrd ask` would; then records what it was told."""

    def __init__(self, daemon: Any = None, note_during: str = "") -> None:
        super().__init__()
        self.daemon = daemon
        self.goals: list[str] = []
        self.note_during = note_during

    async def execute(
        self, goal: str, work_dir: Path, task_id: str, system_prompt: str = "", **kwargs: Any
    ) -> ExecutorResult:
        self.goals.append(goal)
        bbs = self.daemon._bbs
        if self.note_during and len(self.goals) == 1:
            assert commands.note(bbs, "cli:local", task_id, self.note_during).success
        if len(self.goals) == 1 and not self.note_during:
            assert bbs.ask(task_id, task_id, "keep A or B?", ["A", "B"]).success
            return ExecutorResult(task_id=task_id, outcome="success", summary="asked")
        return ExecutorResult(task_id=task_id, outcome="success", summary="done")


def _daemon(tmp: Path, fake: _Asks, verifier: str = "", retries: int = 0) -> Any:
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import create_agent, save_agent
    from lrd.runtime.daemon import AgentDaemon, DaemonConfig

    data = tmp / "data"
    data.mkdir(parents=True)
    agent = create_agent(name="a-01", data_path=data)
    save_agent(agent, data / "agent.md")
    BBS(data, "a-01", agent.fingerprint)
    daemon = AgentDaemon(data, DaemonConfig(enable_evaluation=False, max_gate_retries=retries))
    fake.daemon = daemon
    daemon._pool.register("fake", fake)
    daemon._pool.default = "fake"
    people.put(data, people.Person(person_id="cyril", role="operator"))
    assert people.link(data, people.issue_code(data, "cli:local"), "cyril").success
    return daemon


def _queued(daemon: Any, verifier: str = "") -> Any:
    bbs = daemon._bbs
    task = commands.post(bbs, "cli:local", "plan the migration", verifier=verifier).value
    return bbs.claim_task(task.task_id).value


class TestAskingAPerson:
    async def test_the_task_parks_and_resumes_with_the_answer(self, temp_dir: Path) -> None:
        fake = _Asks()
        daemon = _daemon(temp_dir, fake)
        task = _queued(daemon)

        await daemon._execute_task(task)

        parked = daemon._bbs.get_task(task.task_id).value
        assert parked.state is TaskState.AWAITING_PEER and parked.open_asks() == [task.task_id]
        assert (daemon.data_path / ".bbs" / "tasks" / "running" / f"{task.task_id}.json").exists()
        assert daemon._bbs.get_approved_tasks() == []  # claims nothing
        assert daemon._semaphore._value == daemon.config.max_concurrent  # holds no slot

        said = commands.answer(daemon._bbs, "cli:local", task.task_id, "B")
        assert said.success and "resumes" in str(said.value)
        again = daemon._bbs.claim_task(task.task_id).value
        await daemon._execute_task(again)

        assert "keep A or B?" in fake.goals[1] and "B" in fake.goals[1]
        assert daemon._bbs.get_task(task.task_id).value.state is TaskState.COMPLETED

    async def test_a_second_answer_is_refused_naming_the_first(self, temp_dir: Path) -> None:
        fake = _Asks()
        daemon = _daemon(temp_dir, fake)
        task = _queued(daemon)
        await daemon._execute_task(task)

        assert commands.answer(daemon._bbs, "cli:local", task.task_id, "B").success
        twice = commands.answer(daemon._bbs, "cli:local", task.task_id, "A")
        assert not twice.success and "already answered by person:cyril: B" in (twice.error or "")

    async def test_only_who_was_asked_or_an_operator_answers(self, temp_dir: Path) -> None:
        fake = _Asks()
        daemon = _daemon(temp_dir, fake)
        task = _queued(daemon)
        await daemon._execute_task(task)
        people.put(daemon.data_path, people.Person(person_id="ana", role="member"))
        people.link(daemon.data_path, people.issue_code(daemon.data_path, "owui:7"), "ana")

        refused = commands.answer(daemon._bbs, "owui:7", task.task_id, "A")
        assert not refused.success and "asked of person:cyril" in (refused.error or "")


class TestNotes:
    async def test_a_note_reaches_the_next_attempt(self, temp_dir: Path) -> None:
        """Added during attempt 1, which fails its gate; attempt 2 is given it."""
        fake = _Asks(note_during="use the staging DB")
        daemon = _daemon(temp_dir, fake, retries=1)
        task = _queued(daemon, verifier="test -f never-there")

        await daemon._execute_task(task)

        assert "use the staging DB" not in fake.goals[0]
        assert "use the staging DB" in fake.goals[1]
        (note,) = daemon._bbs.get_task(task.task_id).value.notes
        assert note["delivered"] == 2

    async def test_with_no_attempt_after_it_the_result_says_so(self, temp_dir: Path) -> None:
        fake = _Asks(note_during="use the staging DB")
        daemon = _daemon(temp_dir, fake)
        task = _queued(daemon)

        await daemon._execute_task(task)

        result = daemon._bbs.get_result(f"result-{task.task_id}").value
        assert "Not seen by this run — person:cyril: use the staging DB" in result.summary

    def test_noting_a_closed_task_says_reopen(self, temp_dir: Path) -> None:
        fake = _Asks()
        daemon = _daemon(temp_dir, fake)
        task = _queued(daemon)
        daemon._bbs.complete_task(task.task_id, outcome="success", summary="ok")
        said = commands.note(daemon._bbs, "cli:local", task.task_id, "late")
        assert not said.success and "reopen" in (said.error or "")


class TestTheCommands:
    def test_ask_then_answer_through_the_cli(self, temp_dir: Path, monkeypatch: Any) -> None:
        from lrd.cli.app import load_commands, main

        load_commands()
        daemon = _daemon(temp_dir, _Asks())
        task = _queued(daemon)
        monkeypatch.setenv("LRD_TASK_ID", task.task_id)
        data = ["--data-path", str(daemon.data_path)]
        assert main(["ask", "keep", "A", "or", "B?", "--options", "A,B", *data]) == 0
        assert main(["ask", "and", "the", "date?", *data]) == 0
        asks = daemon._bbs.get_task(task.task_id).value.asks
        assert list(asks) == [task.task_id, f"{task.task_id}~2"]
        assert asks[task.task_id]["options"] == ["A", "B"]

        monkeypatch.delenv("LRD_TASK_ID")
        assert main(["answer", task.task_id, "A", *data]) == 0
        assert main(["ask", "x", *data]) == 1  # outside a task there is nobody asking
