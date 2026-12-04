"""After a failed check: two candidates, and the verifier picks (gate_strategy).

`contrast` gives each candidate a different brief and the failure; `best_of`
gives them nothing. Every rollout is charged to the task.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from lrd.engine.base import Executor, ExecutorResult
from lrd.federation.bbs import Task
from lrd.runtime.daemon import AgentDaemon, DaemonConfig
from lrd.runtime.orchestration.tasks import BRIEFS


class _Picky(Executor):
    """Passes only when its goal contains `needle` (writes done.txt)."""

    def __init__(self, needle: str) -> None:
        super().__init__()
        self.needle = needle
        self.goals: list[str] = []

    async def execute(
        self, goal: str, work_dir: Path, task_id: str, system_prompt: str = "", **kw: Any
    ) -> ExecutorResult:
        self.goals.append(goal)
        if self.needle and self.needle in goal:
            (work_dir / "done.txt").write_text("ok")
        return ExecutorResult(
            task_id=task_id,
            outcome="success",
            summary="tried",
            metadata={"usage": {"input_tokens": 100, "output_tokens": 10, "cost_usd": 0.25}},
        )


def _daemon(tmp: Path, fake: Executor, strategy: str) -> AgentDaemon:
    daemon = AgentDaemon(
        tmp / "data",
        DaemonConfig(enable_evaluation=False, gate_strategy=strategy, max_gate_retries=2),
    )
    daemon._pool.register("fake", fake)
    daemon._pool.default = "fake"
    return daemon


def _task() -> Task:
    return Task(
        task_id="t-c",
        submitter_id="me",
        submitter_fingerprint="x",
        goal="book it",
        verifier="test -f done.txt",
    )


class TestContrast:
    async def test_the_brief_that_works_wins(self, temp_dir: Path) -> None:
        fake = _Picky(BRIEFS["inv"][:30])
        daemon = _daemon(temp_dir, fake, "contrast")
        first = await daemon._execute_with_gate(_task(), temp_dir, "", [], max_attempts=1)
        assert first.metadata["gate"]["passed"] is False

        result, work_dir, _, _ = await daemon._second_round(_task(), "", [], None, None, first)

        assert result.metadata["gate"]["passed"] is True
        assert result.metadata["second_round"] == {
            "strategy": "contrast",
            "winner": "inv",
            "candidates": {"inv": True, "dom": False},
        }
        assert work_dir is not None and work_dir.name.endswith("-inv")
        # the failure was shown to both candidates
        assert sum("failed its check" in g for g in fake.goals) == 2
        # three rollouts, the winner's own plus two charged as earlier
        assert result.metadata["earlier_attempts"]["input_tokens"] == 200

    async def test_nothing_passes_the_failure_stands_and_is_paid_for(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, _Picky(""), "contrast")
        first = await daemon._execute_with_gate(_task(), temp_dir, "", [], max_attempts=1)
        result, work_dir, _, _ = await daemon._second_round(_task(), "", [], None, None, first)
        assert result is first and work_dir is None
        assert result.metadata["earlier_attempts"]["input_tokens"] == 200
        # a retry is paid for in money too, not only tokens
        assert result.metadata["earlier_attempts"]["cost_usd"] == 0.5


class TestBestOf:
    async def test_fresh_candidates_are_told_nothing(self, temp_dir: Path) -> None:
        fake = _Picky("")
        daemon = _daemon(temp_dir, fake, "best_of")
        first = await daemon._execute_with_gate(_task(), temp_dir, "", [], max_attempts=1)
        await daemon._second_round(_task(), "", [], None, None, first)
        assert fake.goals[1:] == ["book it", "book it"]


class TestTheDaemonUsesIt:
    async def test_one_first_attempt_then_the_round(self, temp_dir: Path) -> None:
        """No sequential retries under a second-round strategy."""
        from lrd.identity.agent import create_agent, save_agent

        data = temp_dir / "data"
        data.mkdir(parents=True)
        agent = create_agent(name="a-01", data_path=data)
        save_agent(agent, data / "agent.md")
        fake = _Picky(BRIEFS["dom"][:30])
        daemon = _daemon(temp_dir, fake, "contrast")
        bbs = daemon._bbs
        task = bbs.publish_task(
            goal="book it",
            submitter_id="a-01",
            submitter_fingerprint=agent.fingerprint,
            verifier="test -f done.txt",
        ).value
        bbs.approve_task(task.task_id, approved_by="human")
        await daemon._execute_task(bbs.claim_task(task.task_id).value)

        assert len(fake.goals) == 3  # one first attempt, two candidates
        result = bbs.get_result(f"result-{task.task_id}").value
        assert result.outcome == "success"
