"""The whole loop, with a scripted executor standing in for the model.

Everything below the LLM boundary was covered; everything above it was not,
and that is where the loop actually lives: claim a task, run it, gate it on
its verifier, evaluate the result, record the outcome, write to memory. Those
paths were exercised only by hand against a real model, which is expensive,
slow and non-deterministic — so in practice they were exercised rarely.

The stand-in is the `command` adapter: a real executor, described entirely in
config, pointed at a shell script. That keeps the test honest — the adapter,
the pool, the gate, the evaluator's parsing and the board's lifecycle are all
the production code. Only the model is a script, and the script answers the
evaluation prompt the way the contract says to.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from lrd.__main__ import main

#: A model that does the work and then judges it. It tells the two apart by
#: looking for the evaluation prompt's own heading, which is as much protocol
#: as the real thing gets.
SCRIPT = r"""#!/bin/sh
goal="$1"
case "$goal" in
  *"Score it by answering four questions"*)
    cat <<'JSON'
{"outcome_assessment": "The file was written and the verifier passed.",
 "produced": true, "complete": true, "checked": true, "clean": true,
 "quality": 1.0, "goal_met": true, "new_entities": [], "follow_up_goals": []}
JSON
    ;;
  *)
    printf 'delivered\n' > delivered.txt
    git add -A >/dev/null 2>&1
    git -c user.email=fake@lrd -c user.name=fake commit -qm "feat: deliver" >/dev/null 2>&1
    echo "Wrote delivered.txt."
    echo "LRD-VERDICT: done"
    echo "LRD-HEADLINE: delivered.txt written and committed"
    echo "LRD-PRODUCED: delivered.txt"
    ;;
esac
"""


@pytest.fixture
def scripted(instance: Path, tmp_path: Path) -> Path:
    """An instance whose only executor is a shell script, and a repo to work in."""
    model = tmp_path / "fake-model"
    model.write_text(SCRIPT)
    model.chmod(0o755)

    repo = tmp_path / "target"
    repo.mkdir()
    (repo / "README.md").write_text("target repo\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=repo,
        check=True,
    )

    config = yaml.safe_load((instance / "config.yaml").read_text()) or {}
    config["daemon"] = {
        "executors": {
            "fake": {
                "adapter": "command",
                "description": "a shell script",
                "command": [str(model), "{goal}"],
            }
        },
        "executor": "fake",
        "evaluator": "fake",
        "target_repo": str(repo),
        "enable_evaluation": True,
        "enable_maintenance": False,
        "enable_evolution": False,
        "max_concurrent": 1,
        "max_followup_depth": 0,
        "task_timeout": 60,
    }
    (instance / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False))
    return instance


def _daemon(instance: Path, goals: int = 1) -> int:
    return main(
        [
            "daemon",
            "--data-path",
            str(instance / "data"),
            "--config",
            str(instance / "config.yaml"),
            "--max-goals",
            str(goals),
        ]
    )


def _submit(instance: Path, goal: str, verifier: str = "") -> str:
    argv = ["bbs", "submit", str(instance / "data"), goal, "--data-path", str(instance / "data")]
    if verifier:
        argv += ["--verifier", verifier]
    assert main(argv) == 0
    task = _board(instance)[-1]
    assert (
        main(["bbs", "tasks", "approve", task["task_id"], "--data-path", str(instance / "data")])
        == 0
    )
    return task["task_id"]


def _board(instance: Path) -> list[dict]:
    root = instance / "data" / ".bbs" / "tasks"
    return sorted(
        (json.loads(p.read_text()) for p in root.rglob("*.json")), key=lambda t: t["created_at"]
    )


def _task(instance: Path, task_id: str) -> dict:
    return next(t for t in _board(instance) if t["task_id"] == task_id)


class TestTheLoopCloses:
    def test_a_goal_goes_in_and_a_completed_task_comes_out(self, scripted: Path) -> None:
        task_id = _submit(scripted, "write delivered.txt")

        assert _daemon(scripted) == 0

        task = _task(scripted, task_id)
        assert task["state"] == "completed"
        assert task["result_id"]

    def test_the_headline_survives_the_whole_trip(self, scripted: Path) -> None:
        # Executor marker -> ExecutorResult -> TaskResult -> Task, where every
        # listing reads it.
        task_id = _submit(scripted, "write delivered.txt")
        _daemon(scripted)

        assert _task(scripted, task_id)["headline"] == "delivered.txt written and committed"

    def test_the_deliverable_lands_on_the_task_branch(self, scripted: Path) -> None:
        import yaml as _yaml

        task_id = _submit(scripted, "write delivered.txt")
        _daemon(scripted)

        repo = _yaml.safe_load((scripted / "config.yaml").read_text())["daemon"]["target_repo"]
        branches = subprocess.run(
            ["git", "branch", "--list", f"lrd/{task_id}"], cwd=repo, capture_output=True, text=True
        ).stdout
        assert f"lrd/{task_id}" in branches, "the branch IS the deliverable"
        listing = subprocess.run(
            ["git", "show", "--stat", f"lrd/{task_id}"], cwd=repo, capture_output=True, text=True
        ).stdout
        assert "delivered.txt" in listing

    def test_the_evaluator_score_reaches_the_run_log(self, scripted: Path) -> None:
        _submit(scripted, "write delivered.txt")
        _daemon(scripted)

        log = scripted / "data" / "workspace" / "logs" / "daemon.jsonl"
        rows = [json.loads(line) for line in log.read_text().splitlines() if line.strip()]
        evaluations = [r for r in rows if r.get("event") == "evaluation"]
        assert evaluations, "nothing recorded an evaluation"
        assert evaluations[-1]["score"] == 1.0
        assert evaluations[-1]["goal_met"] is True

    def test_a_passing_verifier_is_recorded_on_the_result(self, scripted: Path) -> None:
        task_id = _submit(scripted, "write delivered.txt", verifier="test -f delivered.txt")
        _daemon(scripted)

        result = json.loads(
            (scripted / "data" / ".bbs" / "results" / f"result-{task_id}.json").read_text()
        )
        assert result["metadata"]["gate"]["passed"] is True
        assert result["metadata"]["gate"]["verifier"] == "test -f delivered.txt"

    def test_a_failing_verifier_fails_the_task(self, scripted: Path) -> None:
        # The gate outranks the judge, which says this run was perfect.
        task_id = _submit(scripted, "write delivered.txt", verifier="test -f never-written.txt")
        _daemon(scripted)

        assert _task(scripted, task_id)["state"] == "failed"

    def test_a_gate_that_leaves_the_worktree_is_recorded_as_such(self, scripted: Path) -> None:
        # It grades a different tree than the task changed — and it is worse
        # when it passes, because nothing downstream can tell.
        task_id = _submit(scripted, "write delivered.txt", verifier="cd /tmp && true")
        _daemon(scripted)

        result = json.loads(
            (scripted / "data" / ".bbs" / "results" / f"result-{task_id}.json").read_text()
        )
        assert result["metadata"]["gate"]["escapes_workdir"]

    def test_the_run_is_recorded_and_memory_is_left_alone(self, scripted: Path) -> None:
        """A run's history is the run log; memory gets lessons, from dreaming."""
        from lrd.capabilities.memory import entries
        from lrd.core import runlog

        _submit(scripted, "write delivered.txt")
        _daemon(scripted)

        assert runlog.read(scripted / "data", "evaluation"), "the evaluation was not recorded"
        assert runlog.read(scripted / "data", "memory_used"), "usage was not recorded"
        assert entries(scripted / "data") == []
