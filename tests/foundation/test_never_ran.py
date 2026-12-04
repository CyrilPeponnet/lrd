"""An executor that cannot start must not spend the queue.

Measured: a daemon launched without its model key ran 54 tasks and a dozen
evolution proposals in two minutes. pi printed "No API key found" and exited,
each task was recorded as a failure, and nothing stopped the next one being
claimed. The work was lost and the record filled with runs that never ran.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from lrd.engine.base import Executor, ExecutorResult, never_ran


def _result(outcome: str = "failure", **metadata: Any) -> ExecutorResult:
    return ExecutorResult(task_id="t", outcome=outcome, summary="s", metadata=metadata)


class TestNeverRan:
    def test_no_turn_is_never_ran(self) -> None:
        assert never_ran(_result(usage={"turns": 0, "provider_error": ""}))

    def test_a_refused_call_is_never_ran(self) -> None:
        assert never_ran(_result(usage={"turns": 2, "provider_error": "429"}))

    def test_a_turn_then_failure_is_a_real_attempt(self) -> None:
        assert not never_ran(_result(usage={"turns": 3, "provider_error": ""}))

    def test_a_timeout_is_a_real_attempt(self) -> None:
        # pi reports a timeout with no usage block at all
        assert not never_ran(_result(error="timeout"))

    def test_a_cli_that_wrote_no_envelope_is_never_ran(self) -> None:
        assert never_ran(_result(parse_error="non_json_output", return_code=1))

    def test_success_is_never_never_ran(self) -> None:
        assert not never_ran(_result("success", usage={"turns": 0}))

    def test_pi_without_a_key(self) -> None:
        """The exact output that drained the queue."""
        from lrd.engine.executors.pi import PiExecutor

        stdout = b'{"type":"session","version":3,"id":"x","cwd":"/w"}\n'
        stderr = b"No API key found for lrdlocal.\n"
        result = PiExecutor()._parse_events(stdout, stderr, "t", 1)
        assert never_ran(result)


class _CannotStart(Executor):
    def __init__(self) -> None:
        self.calls = 0

    async def execute(
        self, goal: str, work_dir: Path, task_id: str, system_prompt: str = "", **kwargs: Any
    ) -> ExecutorResult:
        self.calls += 1
        return ExecutorResult(
            task_id=task_id,
            outcome="failure",
            summary="No API key found for lrdlocal.",
            metadata={"usage": {"turns": 0, "provider_error": ""}},
        )


def _daemon(tmp: Path):
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import create_agent, save_agent
    from lrd.runtime.daemon import AgentDaemon, DaemonConfig

    data = tmp / "data"
    data.mkdir(parents=True)
    agent = create_agent(name="a-01", data_path=data)
    save_agent(agent, data / "agent.md")
    BBS(data, "a-01", agent.fingerprint)
    daemon = AgentDaemon(data, DaemonConfig(enable_evaluation=False))
    fake = _CannotStart()
    daemon._pool.register("fake", fake)
    daemon._pool.default = "fake"
    assert daemon._bbs is not None
    task = daemon._bbs.publish_task(
        goal="book a trip", submitter_id="a-01", submitter_fingerprint=agent.fingerprint
    ).value
    assert task is not None
    daemon._bbs.approve_task(task.task_id, approved_by="human")
    claimed = daemon._bbs.claim_task(task.task_id).value
    return daemon, fake, claimed or task


class TestTheTaskIsGivenBack:
    async def test_requeued_not_failed(self, temp_dir: Path) -> None:
        daemon, fake, task = _daemon(temp_dir)

        await daemon._execute_task(task)

        assert fake.calls == 1
        assert [t.task_id for t in daemon._bbs.get_approved_tasks()] == [task.task_id]
        assert daemon._bbs.get_completed_tasks() == []
        assert daemon._goals_processed == 0  # did not count against --max-goals

    async def test_claiming_pauses_and_the_pause_grows(self, temp_dir: Path) -> None:
        daemon, _, task = _daemon(temp_dir)

        await daemon._execute_task(task)
        first = daemon._claims_paused_until - time.monotonic()
        daemon._bbs.claim_task(task.task_id)
        await daemon._execute_task(task)
        second = daemon._claims_paused_until - time.monotonic()

        assert 20 < first <= 30
        assert second > first * 1.5
        assert daemon._never_ran_streak == 2

    async def test_a_run_that_ran_resets_the_streak(self, temp_dir: Path) -> None:
        daemon, _, task = _daemon(temp_dir)
        daemon._never_ran_streak = 4
        ran = _result(usage={"turns": 5, "provider_error": ""})
        assert not daemon._executor_never_ran(task, ran, requeue=True)
        assert daemon._never_ran_streak == 0
