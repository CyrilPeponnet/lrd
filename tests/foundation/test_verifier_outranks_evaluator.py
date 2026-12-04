"""A failed verifier is a failure, whatever the evaluator reads into the run.

Measured on a tool-only scheduling instance: five of its first fifteen
bookings failed the checker, and the evaluator — shown a run that booked a
slot and said so — scored every one goal met. The no-commit waiver then
turned each into a success, the instance's own record read fifteen for
fifteen, and its first self-improvement proposal began "15/15 meet tasks
already score 1.0, so ... no remaining error to fix".
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from lrd.engine.base import Executor, ExecutorResult
from lrd.engine.evaluator import Evaluation, Evaluator


class _Booked(Executor):
    async def execute(
        self, goal: str, work_dir: Path, task_id: str, system_prompt: str = "", **kwargs: Any
    ) -> ExecutorResult:
        return ExecutorResult(
            task_id=task_id,
            outcome="success",
            summary="Booked 13:00Z.",
            metadata={"usage": {"turns": 4, "provider_error": ""}},
        )


class _Says(Evaluator):
    def __init__(self, met: bool) -> None:
        self.met = met
        self.seen: dict[str, Any] = {}

    async def evaluate(
        self, goal: str, result: ExecutorResult, context: dict[str, Any]
    ) -> Evaluation:
        self.seen = context
        return Evaluation(
            task_id=result.task_id, outcome_assessment="looks right", quality=1.0, goal_met=self.met
        )


def _run(tmp: Path, verifier: str, met: bool):
    import asyncio

    from lrd.federation.bbs import BBS
    from lrd.identity.agent import create_agent, save_agent
    from lrd.runtime.daemon import AgentDaemon, DaemonConfig

    data = tmp / "data"
    data.mkdir(parents=True)
    repo = tmp / "work"
    repo.mkdir()
    for a in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "init"]):
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=repo, check=True
        )
    agent = create_agent(name="a-01", data_path=data)
    save_agent(agent, data / "agent.md")
    BBS(data, "a-01", agent.fingerprint)
    daemon = AgentDaemon(data, DaemonConfig(target_repo=str(repo), max_gate_retries=0))
    daemon._pool.register("fake", _Booked())
    daemon._pool.default = "fake"
    judge = _Says(met)
    daemon._evaluator = judge
    task = daemon._bbs.publish_task(
        goal="book it",
        submitter_id="a-01",
        submitter_fingerprint=agent.fingerprint,
        verifier=verifier,
    ).value
    daemon._bbs.approve_task(task.task_id, approved_by="human")
    task = daemon._bbs.claim_task(task.task_id).value or task
    seen: dict[str, Any] = {}

    async def capture(t, result, evaluation, **kw):
        seen["result"], seen["evaluation"] = result, evaluation

    daemon._process_result = capture  # type: ignore[method-assign]
    asyncio.run(daemon._execute_task(task))
    return seen, judge, data


def _events(data: Path, name: str) -> list[dict]:
    from lrd.runtime.audit import read_events

    return list(read_events(data, name))


def test_a_failed_gate_stays_failed_when_the_judge_disagrees(tmp_path: Path) -> None:
    seen, judge, data = _run(tmp_path, "sh -c 'echo FAIL: slot conflicts; exit 1'", met=True)
    assert seen["result"].outcome == "failure"
    assert seen["evaluation"].goal_met is False
    assert not _events(data, "deliverable_waived")
    assert _events(data, "evaluator_overruled")


def test_the_judge_is_shown_what_the_verifier_said(tmp_path: Path) -> None:
    _, judge, _ = _run(tmp_path, "sh -c 'echo FAIL: slot conflicts; exit 1'", met=True)
    assert judge.seen["verifier"]["passed"] is False
    assert "slot conflicts" in judge.seen["verifier"]["output"]


def test_a_passed_gate_is_met_even_if_the_judge_doubts_it(tmp_path: Path) -> None:
    seen, _, _ = _run(tmp_path, "true", met=False)
    assert seen["result"].is_success()
    assert seen["evaluation"].goal_met is True


def test_the_prompt_says_the_verifier_failed() -> None:
    from lrd.templates import load_prompt

    text = load_prompt(
        "evaluation",
        goal="g",
        outcome="failure",
        summary="s",
        output="o",
        deliverable="",
        verifier_cmd="check.py t",
        verifier_failed=True,
        verifier_output="FAIL: not the earliest",
    )
    assert "FAILED" in text and "not the earliest" in text and "`goal_met` is false" in text


def test_without_a_verifier_an_answer_needs_no_commit(tmp_path: Path) -> None:
    """The waiver's own case: a goal that asked for an answer got one."""
    seen, _, data = _run(tmp_path, "", met=True)
    assert seen["result"].outcome == "success"
    assert seen["result"].metadata["deliverable"] == "answered_without_commits"
    assert _events(data, "deliverable_waived")


def test_without_a_verifier_a_failed_answer_stays_failed(tmp_path: Path) -> None:
    seen, _, data = _run(tmp_path, "", met=False)
    assert seen["result"].outcome == "failure"
    assert not _events(data, "deliverable_waived")


def test_the_transcript_is_kept(tmp_path: Path) -> None:
    from lrd.engine.base import ExecutorResult
    from lrd.runtime.daemon import AgentDaemon, DaemonConfig

    data = tmp_path / "data"
    data.mkdir()
    daemon = AgentDaemon(data, DaemonConfig())
    task = type("T", (), {"task_id": "t-1"})()
    result = ExecutorResult(
        task_id="t-1", outcome="success", summary="s", output='{"type":"session"}\n'
    )
    daemon._persist_transcript(task, result, daemon._pool.default)  # type: ignore[arg-type]
    assert Path(result.transcript_path).read_text() == '{"type":"session"}\n'
