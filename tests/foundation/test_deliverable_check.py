"""What counts as delivered, when the goal never asked for a commit.

A `--verifier` is the submitter saying mechanically what done means for this
goal, and the executor contract puts it above the evaluator for exactly that
reason. It sat *below* the commit count: a task whose gate went green was
marked failed for having committed nothing, and the only route back was the
evaluator agreeing — an LLM's read of the run outranking a command the
submitter wrote.

Measured on a live run: a goal asking for a memory entry, `gate.passed: true`,
`deliverable: no_commits`, `outcome: failure`. The memory was there.
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture
def daemon(tmp_path: Path):
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import create_agent, save_agent
    from lrd.runtime.daemon import AgentDaemon, DaemonConfig

    data = tmp_path / "data"
    data.mkdir(parents=True)
    save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
    BBS(data, "a-01", "SHA256:x")
    return AgentDaemon(data, DaemonConfig())


def _run(gate: dict | None = None):
    from lrd.engine.base import ExecutorResult
    from lrd.federation.queue import Task

    task = Task(
        task_id="t-1",
        submitter_id="a-01",
        submitter_fingerprint="SHA256:x",
        goal="record a memory",
        verifier="test -f /tmp/x",
    )
    result = ExecutorResult(
        task_id="t-1", outcome="success", summary="did it", metadata={"gate": gate} if gate else {}
    )
    return task, result


class TestAPassingVerifierIsADeliverable:
    def test_a_green_gate_with_no_commits_is_not_a_failure(
        self, daemon, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setattr("lrd.core.git.head", lambda _p: "same-sha")
        task, result = _run(gate={"passed": True, "verifier": "test -f /tmp/x"})
        daemon._check_deliverable(task, result, tmp_path, "lrd/t-1", "same-sha")

        assert result.outcome == "success"
        assert result.metadata["deliverable"] == "gate_passed_without_commits"

    def test_a_red_gate_with_no_commits_still_fails(
        self, daemon, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setattr("lrd.core.git.head", lambda _p: "same-sha")
        task, result = _run(gate={"passed": False, "verifier": "test -f /tmp/x"})
        daemon._check_deliverable(task, result, tmp_path, "lrd/t-1", "same-sha")

        assert result.outcome == "failure"
        assert result.metadata["deliverable"] == "no_commits"

    def test_no_gate_at_all_still_fails(self, daemon, tmp_path: Path, monkeypatch) -> None:
        # Without a verifier there is no mechanical statement of done, so the
        # commit count is the only evidence there is. The evaluator can still
        # waive it later; that path is unchanged.
        monkeypatch.setattr("lrd.core.git.head", lambda _p: "same-sha")
        task, result = _run()
        daemon._check_deliverable(task, result, tmp_path, "lrd/t-1", "same-sha")

        assert result.outcome == "failure"
        assert result.metadata["deliverable"] == "no_commits"

    def test_commits_are_still_the_ordinary_deliverable(
        self, daemon, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setattr("lrd.core.git.head", lambda _p: "new-sha")
        task, result = _run(gate={"passed": False})
        daemon._check_deliverable(task, result, tmp_path, "lrd/t-1", "base-sha")

        assert result.outcome == "success"
        assert "deliverable" not in result.metadata

    def test_a_waived_run_counts_as_verified(self, daemon, tmp_path: Path, monkeypatch) -> None:
        """`record_goal_outcome` reads the same field, so the waiver has to
        use a value that is not `no_commits` or the run is delivered and
        uncounted — which is how the fix would have been half a fix."""
        monkeypatch.setattr("lrd.core.git.head", lambda _p: "same-sha")
        task, result = _run(gate={"passed": True})
        daemon._check_deliverable(task, result, tmp_path, "lrd/t-1", "same-sha")

        assert result.metadata["deliverable"] != "no_commits"
