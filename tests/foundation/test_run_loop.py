"""The daemon's own loop: it runs unattended, so nothing in it may fail silently.

Nothing exercised `run()` itself before these. Two defects were in it: an
exception inside a task was dropped by `asyncio.wait` and left the task
`running` on the board, and an exception in per-tick housekeeping ended the
daemon.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from lrd.engine.base import Executor, ExecutorResult


class _Done(Executor):
    def __init__(self) -> None:
        self.ran: list[str] = []

    async def execute(
        self, goal: str, work_dir: Path, task_id: str, system_prompt: str = "", **kwargs: Any
    ) -> ExecutorResult:
        self.ran.append(task_id)
        return ExecutorResult(
            task_id=task_id,
            outcome="success",
            summary="done",
            metadata={"usage": {"turns": 2, "provider_error": ""}},
        )


def _daemon(tmp: Path, **cfg: Any):
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import create_agent, save_agent
    from lrd.runtime.daemon import AgentDaemon, DaemonConfig

    data = tmp / "data"
    data.mkdir(parents=True)
    agent = create_agent(name="a-01", data_path=data)
    save_agent(agent, data / "agent.md")
    BBS(data, "a-01", agent.fingerprint)
    daemon = AgentDaemon(
        data,
        DaemonConfig(
            enable_evaluation=False, enable_self_repair=False, bbs_poll_interval=0.05, **cfg
        ),
    )
    fake = _Done()
    daemon._pool.register("fake", fake)
    daemon._pool.default = "fake"
    return daemon, fake, agent


def _queue(daemon: Any, agent: Any, goal: str = "say hello") -> Any:
    task = daemon._bbs.publish_task(
        goal=goal, submitter_id="a-01", submitter_fingerprint=agent.fingerprint
    ).value
    daemon._bbs.approve_task(task.task_id, approved_by="human")
    return task


def test_the_loop_runs_a_task_and_stops(tmp_path: Path) -> None:
    daemon, fake, agent = _daemon(tmp_path, max_goals_per_run=1)
    task = _queue(daemon, agent)

    asyncio.run(asyncio.wait_for(daemon.run(), timeout=60))

    assert fake.ran == [task.task_id]
    assert [t.task_id for t in daemon._bbs.get_completed_tasks()] == [task.task_id]


def test_a_task_that_crashes_the_daemon_fails_visibly(tmp_path: Path) -> None:
    from lrd.runtime.audit import read_events

    daemon, _, agent = _daemon(tmp_path)
    task = _queue(daemon, agent)
    task = daemon._bbs.claim_task(task.task_id).value

    async def explode(t: Any) -> None:
        raise RuntimeError("a bug in the daemon")

    daemon._execute_task = explode  # type: ignore[method-assign]
    asyncio.run(daemon._run_claimed(task))

    assert daemon._bbs.get_running_tasks() == []
    [done] = daemon._bbs.get_completed_tasks()
    assert done.task_id == task.task_id
    [crash] = list(read_events(daemon.data_path, "task_crashed"))
    assert "a bug in the daemon" in crash["error"] and "RuntimeError" in crash["traceback"]


def test_a_failing_tick_does_not_stop_the_daemon(tmp_path: Path) -> None:
    from lrd.runtime.audit import read_events

    daemon, fake, agent = _daemon(tmp_path, max_goals_per_run=1)
    task = _queue(daemon, agent)
    calls = {"n": 0}
    real = daemon._bbs.auto_approve_tasks

    def flaky() -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("board file being rewritten")
        return real()

    daemon._bbs.auto_approve_tasks = flaky  # type: ignore[method-assign]
    asyncio.run(asyncio.wait_for(daemon.run(), timeout=60))

    assert fake.ran == [task.task_id]
    assert any(e["step"] == "auto-approve" for e in read_events(daemon.data_path, "tick_failed"))


class TestDegradingIsOnTheRecord:
    """The daemon carries on after many failures on purpose. Before, it did so
    silently or with a print nobody reads."""

    def test_a_broken_arm_persona_is_recorded(self, tmp_path: Path) -> None:
        from lrd.federation.queue import Task
        from lrd.runtime.audit import read_events

        daemon, _, _ = _daemon(tmp_path)
        arm = tmp_path / "wt" / "data"
        arm.mkdir(parents=True)
        (arm / "agent.md").write_bytes(b"\xff\xfe not text")  # unreadable persona
        task = Task(task_id="t-1", submitter_id="a", submitter_fingerprint="f", goal="g")

        daemon._build_system_prompt(task, harness_data=arm)
        [event] = list(read_events(daemon.data_path, "degraded"))
        assert "this arm runs the live one" in event["what"] and event["task_id"] == "t-1"

    def test_lost_experiment_evidence_is_recorded(self, tmp_path: Path, monkeypatch) -> None:
        import lrd.capabilities.evolution as evo
        from lrd.engine.evaluator import Evaluation
        from lrd.federation.queue import Task
        from lrd.runtime.audit import read_events

        daemon, _, _ = _daemon(tmp_path)

        def broken(*a: Any, **k: Any) -> None:
            raise OSError("experiments.json locked")

        monkeypatch.setattr(evo, "record_goal_outcome", broken)
        task = Task(task_id="t-2", submitter_id="a", submitter_fingerprint="f", goal="g")
        result = ExecutorResult(task_id="t-2", outcome="success", summary="ok")
        evaluation = Evaluation(task_id="t-2", outcome_assessment="fine", quality=1.0)
        asyncio.run(daemon._process_result(task, result, evaluation, profile=None))

        whats = [e["what"] for e in read_events(daemon.data_path, "degraded")]
        assert "record this goal against the experiment" in whats

    def test_recording_a_degradation_never_raises(self, tmp_path: Path) -> None:
        daemon, _, _ = _daemon(tmp_path)

        def broken_log(*a: Any, **k: Any) -> None:
            raise OSError("disk full")

        daemon._audit.log = broken_log  # type: ignore[method-assign]
        daemon._degraded("do something", RuntimeError("x"))  # must not raise


class TestSystemJobsThatCannotStartFailCleanly:
    """A maintenance job or an evolution proposal whose workspace cannot be
    opened is failed with the reason, not left running."""

    def _system_task(self, daemon: Any, agent: Any, source: str) -> Any:
        task = daemon._bbs.publish_task(
            goal="system work",
            submitter_id="a-01",
            submitter_fingerprint=agent.fingerprint,
            source=source,
        ).value
        daemon._bbs.approve_task(task.task_id, approved_by="human")
        return daemon._bbs.claim_task(task.task_id).value

    def test_maintenance_without_a_memory_repo(self, tmp_path: Path) -> None:
        daemon, fake, agent = _daemon(tmp_path)
        task = self._system_task(daemon, agent, "maintenance:dream")
        asyncio.run(daemon._run_claimed(task))

        [done] = daemon._bbs.get_completed_tasks()
        assert done.task_id == task.task_id and fake.ran == []

    def test_evolution_without_an_instance_repo(self, tmp_path: Path) -> None:
        daemon, fake, agent = _daemon(tmp_path)
        task = self._system_task(daemon, agent, "evolution:auto-1")
        asyncio.run(daemon._run_claimed(task))

        [done] = daemon._bbs.get_completed_tasks()
        assert done.task_id == task.task_id and fake.ran == []
