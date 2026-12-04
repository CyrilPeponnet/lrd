"""The whole loop, once: propose → replay → canary → judge → merge → probation.

Every stage has unit tests. None of them proves the stages connect, and the
connections are where this has actually broken before — a counter read from the
wrong object, a verdict path the daemon never called. This drives the sequence
end to end with scripted outcomes, so it is deterministic and says nothing about
any particular model.
"""

import subprocess
from pathlib import Path

import pytest

from lrd.capabilities.evolution import (
    EVOLUTION_MIN_GOALS,
    load_experiments,
    load_watches,
    merge_experiment,
    propose_experiment,
    record_goal_outcome,
    review_watches,
)
from lrd.runtime import replay
from lrd.runtime.audit import AuditLog

CHEAP_WINS = """from lrd.runtime.policy import Policy as Base


class Policy(Base):
    \"\"\"Run the cheap profile alone rather than racing.\"\"\"

    def competitors(self, context: dict) -> list[str]:
        return ["cheap"]
"""


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


@pytest.fixture
def live(temp_dir: Path) -> Path:
    """An instance with a tracked harness and a history worth replaying."""
    root = temp_dir / "instance"
    data = root / "data"
    (data / "policies").mkdir(parents=True)
    (data / "agent.md").write_text("---\nname: loop\n---\nI close loops.")
    (data / ".gitignore").write_text("/memory/\n/workspace/\n")
    _git(root, "init")
    _git(root, "config", "user.email", "t@lrd")
    _git(root, "config", "user.name", "T")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "genesis")

    # Racing never bought a delivery the cheap run missed, and cost twice over
    log = AuditLog(data)
    for i in range(EVOLUTION_MIN_GOALS * 2):
        log.log(
            "decision",
            f"t-{i}",
            point="competitors",
            context={
                "goal": "ship",
                "kind": "deploy",
                "default_profile": "cheap",
                "requested": ["cheap", "dear"],
            },
            choice=["cheap", "dear"],
        )
        log.log(
            "tournament",
            f"t-{i}",
            candidates=[
                {"profile": "cheap", "outcome": "success", "usage": {"cost_usd": 0.01}},
                {"profile": "dear", "outcome": "success", "usage": {"cost_usd": 0.09}},
            ],
        )
    return data


class TestTheLoopCloses:
    def _through_the_gate(self, live: Path) -> tuple[Path, object]:
        """Propose a candidate policy and put it through replay."""
        exp = propose_experiment(live, "cheap-alone", hypothesis="racing buys nothing").value
        assert exp is not None
        exp_data = Path(exp.worktree) / exp.data_rel
        (exp_data / "policies").mkdir(parents=True, exist_ok=True)
        (exp_data / "policies" / "policy.py").write_text(CHEAP_WINS)
        return exp_data, exp

    def test_replay_lets_a_better_policy_through(self, live: Path) -> None:
        exp_data, _ = self._through_the_gate(live)

        passed, detail = replay.gate_policy(exp_data, live)
        assert passed, detail

    def test_replay_stops_a_worse_one(self, live: Path) -> None:
        exp_data, _ = self._through_the_gate(live)
        (exp_data / "policies" / "policy.py").write_text(
            CHEAP_WINS.replace('return ["cheap"]', 'return ["dear"]')
        )

        passed, detail = replay.gate_policy(exp_data, live)
        assert not passed
        assert "dear" in detail or "behind" in detail or "margin" in detail

    def test_a_merge_that_helps_is_confirmed(self, live: Path) -> None:
        exp_data, exp = self._through_the_gate(live)
        assert replay.gate_policy(exp_data, live)[0]

        # canary: the branch does better than the baseline it is measured against
        for _ in range(EVOLUTION_MIN_GOALS):
            record_goal_outcome(live, harness=None, score=0.5, success=True)
            record_goal_outcome(live, harness="cheap-alone", score=0.9, success=True)

        merged = merge_experiment(live, load_experiments(live)["cheap-alone"], "judge agreed")
        assert merged.success, merged.error
        assert "cheap-alone" in load_watches(live)

        # probation: ordinary goals, no worse than before the merge.
        # Probation reads verified rate and tool calls — the judge's rubric
        # correlated +0.031 with the thing being optimised, so it stopped
        # being read at all.
        for _ in range(EVOLUTION_MIN_GOALS):
            record_goal_outcome(
                live, harness=None, score=0.9, success=True, verified=True, usage={"tool_calls": 10}
            )

        ((name, verdict, _),) = review_watches(live)
        assert (name, verdict) == ("cheap-alone", "confirmed")
        assert load_watches(live) == {}

    def test_a_merge_that_regresses_is_reverted_by_a_commit(self, live: Path) -> None:
        exp_data, _ = self._through_the_gate(live)
        assert replay.gate_policy(exp_data, live)[0]

        for _ in range(EVOLUTION_MIN_GOALS):
            record_goal_outcome(
                live, harness=None, score=0.9, success=True, verified=True, usage={"tool_calls": 10}
            )
            record_goal_outcome(
                live,
                harness="cheap-alone",
                score=0.95,
                success=True,
                verified=True,
                usage={"tool_calls": 10},
            )

        merged = merge_experiment(live, load_experiments(live)["cheap-alone"], "judge agreed")
        assert merged.success, merged.error
        # live traffic disagrees with everything that came before it — and it
        # says so with a verifier, not with a judge's opinion
        for _ in range(EVOLUTION_MIN_GOALS):
            record_goal_outcome(
                live,
                harness=None,
                score=0.1,
                success=False,
                verified=False,
                usage={"tool_calls": 10},
            )

        name, verdict, detail = review_watches(live)[0]
        assert (name, verdict) == ("cheap-alone", "reverted"), detail

        # reverted by a commit, so what was tried is still in the history
        log = subprocess.run(
            ["git", "log", "--oneline", "-3"],
            cwd=live.parent,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "revert" in log.lower()

    def test_probation_waits_for_enough_goals(self, live: Path) -> None:
        """A merge is not judged on one task, any more than a policy is."""
        exp_data, _ = self._through_the_gate(live)
        for _ in range(EVOLUTION_MIN_GOALS):
            record_goal_outcome(live, harness=None, score=0.5, success=True)
            record_goal_outcome(live, harness="cheap-alone", score=0.9, success=True)
        merge_experiment(live, load_experiments(live)["cheap-alone"], "judge agreed")

        record_goal_outcome(live, harness=None, score=0.9, success=True)
        assert review_watches(live) == []
        assert "cheap-alone" in load_watches(live)


class TestTheFreeGateRunsFirst:
    """Mechanical gates must not wait for the canary to fill.

    `is_reviewable()` guarded every gate, so a policy replay could reject on
    arithmetic still had to be fed `EVOLUTION_MIN_GOALS` of live traffic
    first. On one run that was a third of every canary goal spent on branches
    that could never merge — and canary traffic is the scarcest thing in the
    loop, because it is what the judge needs to rule at all.
    """

    def _daemon(self, live: Path):
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        daemon = AgentDaemon(live, DaemonConfig(enable_evolution=True))
        daemon._judged = []

        async def _never(prompt: str, name: str) -> str:
            daemon._judged.append(name)
            return '{"verdict": "continue", "reasoning": "", "confidence": 0.1}'

        daemon._run_judge = _never  # type: ignore[assignment]
        return daemon

    def _experiment(self, live: Path, name: str, body: str) -> None:
        """A proposal that has committed, which is what `changed_paths` reads."""
        exp = propose_experiment(live, name, hypothesis="h").value
        assert exp is not None
        data = Path(exp.worktree) / exp.data_rel
        (data / "policies").mkdir(parents=True, exist_ok=True)
        (data / "policies" / "policy.py").write_text(body)
        _git(Path(exp.worktree), "add", "-A")
        _git(Path(exp.worktree), "commit", "-m", f"evolve: {name}")

    async def test_a_losing_policy_dies_before_it_costs_any_traffic(self, live: Path) -> None:
        self._experiment(live, "worse", CHEAP_WINS.replace('return ["cheap"]', 'return ["dear"]'))
        daemon = self._daemon(live)

        await daemon._maybe_review_evolution()  # zero canary goals so far

        assert "worse" not in load_experiments(live)
        assert daemon._judged == []  # and no judge call was spent on it

    async def test_a_winning_policy_waits_for_the_canary(self, live: Path) -> None:
        """Passing replay is not merging — the expensive gates still apply."""
        self._experiment(live, "better", CHEAP_WINS)
        daemon = self._daemon(live)

        await daemon._maybe_review_evolution()

        assert "better" in load_experiments(live)  # survived, not merged
        assert daemon._judged == []  # judge not asked without evidence

    async def test_the_judge_is_asked_once_the_canary_has_filled(self, live: Path) -> None:
        self._experiment(live, "better", CHEAP_WINS)
        daemon = self._daemon(live)
        for _ in range(EVOLUTION_MIN_GOALS):
            record_goal_outcome(live, harness="better", score=0.9, success=True)

        await daemon._maybe_review_evolution()

        assert daemon._judged == ["better"]

    async def test_an_unfinished_proposal_is_not_mistaken_for_an_empty_one(
        self, live: Path
    ) -> None:
        """A branch with no commits yet is a proposal still running."""
        exp = propose_experiment(live, "pending", hypothesis="h").value
        assert exp is not None
        daemon = self._daemon(live)

        await daemon._maybe_review_evolution()

        assert "pending" in load_experiments(live)
