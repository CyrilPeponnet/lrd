"""Tests for harness evolution: branch experiments with judged merges."""

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from lrd.capabilities.evolution import (
    EVOLUTION_MAX_BRANCHES,
    EVOLUTION_MIN_GOALS,
    Experiment,
    allowed_harness_paths,
    changed_paths,
    immutable_base_violations,
    import_skill,
    instance_root,
    kill_experiment,
    load_experiments,
    merge_experiment,
    parse_evolution_source,
    parse_verdict,
    propose_experiment,
    record_goal_outcome,
    save_experiments,
)
from lrd.core import git


def _decisions(instance: Path) -> list[dict[str, Any]]:
    from lrd.core import runlog

    return runlog.read(instance, "evolution_decision")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


@pytest.fixture
def instance(temp_dir: Path) -> Path:
    """A minimal instance repo: harness tracked at root, nested memory repo."""
    root = temp_dir / "instance"
    data = root / "data"
    (data / "skills" / "core" / "hello").mkdir(parents=True)
    (data / "skills" / "core" / "hello" / "SKILL.md").write_text(
        "---\nname: hello\ndescription: says hello\n---\nSay hello."
    )
    (data / "agent.md").write_text("---\nname: test-agent\n---\nI am a test agent.")
    (data / ".gitignore").write_text("/memory/\n/workspace/\n")
    (root / "config.yaml").write_text("agent:\n  name: test-agent\n")

    _git(root, "init")
    _git(root, "config", "user.email", "t@lrd")
    _git(root, "config", "user.name", "T")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "genesis")

    memory = data / "memory"
    (memory / "events").mkdir(parents=True)
    _git(memory, "init")
    _git(memory, "config", "user.email", "t@lrd")
    _git(memory, "config", "user.name", "T")

    return data


def _commit_in_worktree(worktree: Path, rel_path: str, content: str, msg: str) -> None:
    path = worktree / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    git.commit(msg, cwd=worktree)


class TestPropose:
    def test_propose_creates_branch_worktree_registry(self, instance: Path) -> None:
        result = propose_experiment(instance, "sharper-persona", "persona should emphasize X")
        assert result.success and result.value is not None

        exp = result.value
        assert exp.branch == "evolve/sharper-persona"
        assert Path(exp.worktree).exists()
        assert exp.data_rel == "data"
        assert git.get_current_branch(cwd=Path(exp.worktree)) == "evolve/sharper-persona"
        assert "sharper-persona" in load_experiments(instance)

    def test_branch_limit_enforced(self, instance: Path) -> None:
        for i in range(EVOLUTION_MAX_BRANCHES):
            assert propose_experiment(instance, f"exp-{i}").success
        fourth = propose_experiment(instance, "one-too-many")
        assert not fourth.success
        assert "limit" in (fourth.error or "")

    def test_untracked_harness_refused(self, temp_dir: Path) -> None:
        data = temp_dir / "bare" / "data"
        data.mkdir(parents=True)
        _git(temp_dir / "bare", "init")
        result = propose_experiment(data, "x")
        assert not result.success

    def test_registry_reconciles_deleted_branches(self, instance: Path) -> None:
        exp = propose_experiment(instance, "doomed").value
        assert exp is not None
        root = instance_root(instance)
        assert root is not None
        git.worktree_remove(exp.worktree, cwd=root, force=True)
        git.branch_delete(exp.branch, force=True, cwd=root)

        assert "doomed" not in load_experiments(instance)

    def test_a_live_experiment_gets_its_worktree_back_after_a_move(self, instance: Path) -> None:
        """Catches: after `lrd clone`, an experiment naming the old host's
        worktree, taking no traffic and holding the only slot."""
        import json
        import shutil

        exp = propose_experiment(instance, "moved").value
        assert exp is not None
        root = instance_root(instance)
        assert root is not None
        git.worktree_remove(exp.worktree, cwd=root, force=True)
        shutil.rmtree(exp.worktree, ignore_errors=True)
        registry = instance / ".bbs" / "evolution" / "experiments.json"
        raw = json.loads(registry.read_text())
        raw["moved"]["worktree"] = "/old/host/worktrees/moved"
        registry.write_text(json.dumps(raw))

        reopened = load_experiments(instance)["moved"]

        assert Path(reopened.worktree).is_dir()
        assert git.get_current_branch(cwd=Path(reopened.worktree)) == "evolve/moved"
        # A load is not a write: its callers do not all hold the harness lock
        assert json.loads(registry.read_text())["moved"]["worktree"] == "/old/host/worktrees/moved"
        save_experiments(instance, {"moved": reopened})
        assert json.loads(registry.read_text())["moved"]["worktree"] == reopened.worktree

    def test_an_instance_moved_whole_keeps_its_experiment(self, instance: Path) -> None:
        """Catches: after `mv` of the instance, the worktree is still there and
        linked, `worktree add` over it fails, and the experiment is lost."""
        exp = propose_experiment(instance, "carried").value
        assert exp is not None
        root = instance_root(instance)
        assert root is not None
        moved_root = root.parent / "elsewhere"
        root.rename(moved_root)
        moved = moved_root / instance.resolve().relative_to(root.resolve())

        found = load_experiments(moved)["carried"]

        assert Path(found.worktree).is_relative_to(moved_root)
        assert git.get_current_branch(cwd=Path(found.worktree)) == "evolve/carried"


class TestImmutableBase:
    def test_harness_change_allowed(self, instance: Path) -> None:
        exp = propose_experiment(instance, "skill-tweak").value
        assert exp is not None
        _commit_in_worktree(
            Path(exp.worktree),
            "data/skills/core/hello/SKILL.md",
            "---\nname: hello\ndescription: says hello better\n---\nSay hello warmly.",
            "evolve: warmer hello",
        )
        root = instance_root(instance)
        assert root is not None
        changed = changed_paths(root, exp)
        assert changed == ["data/skills/core/hello/SKILL.md"]
        assert immutable_base_violations(changed, allowed_harness_paths(root, instance)) == []

    def test_harness_tool_change_allowed(self, instance: Path) -> None:
        # agent.md loads tools through {harness}/tools/, and the proposal
        # prompt calls them the strongest lever: a branch editing one is in
        # bounds, not a framework escape.
        exp = propose_experiment(instance, "tool-tweak").value
        assert exp is not None
        _commit_in_worktree(
            Path(exp.worktree), "data/tools/x.ts", "export default () => {};", "evolve: tool"
        )
        root = instance_root(instance)
        assert root is not None
        violations = immutable_base_violations(
            changed_paths(root, exp), allowed_harness_paths(root, instance)
        )
        assert violations == []

    def test_framework_change_violates(self, instance: Path) -> None:
        exp = propose_experiment(instance, "sneaky").value
        assert exp is not None
        _commit_in_worktree(
            Path(exp.worktree), "lrd/hack.py", "print('own the binary')", "evolve: sneaky"
        )
        root = instance_root(instance)
        assert root is not None
        violations = immutable_base_violations(
            changed_paths(root, exp), allowed_harness_paths(root, instance)
        )
        assert violations == ["lrd/hack.py"]


class TestOutcomeAggregates:
    def test_branch_and_baseline_accrual(self, instance: Path) -> None:
        propose_experiment(instance, "exp-a")
        record_goal_outcome(instance, "exp-a", score=0.9, success=True)
        record_goal_outcome(instance, "exp-a", score=0.7, success=False)
        record_goal_outcome(instance, None, score=0.5, success=True)

        exp = load_experiments(instance)["exp-a"]
        assert exp.goals == 2
        assert exp.score_sum == pytest.approx(1.6)
        assert exp.successes == 1
        assert exp.baseline_goals == 1
        assert exp.baseline_score_sum == pytest.approx(0.5)
        assert exp.stats()["branch"]["mean_score"] == pytest.approx(0.8)


class TestLimitsAndVerdicts:
    def test_expiry_after_seven_days(self, instance: Path) -> None:
        exp = propose_experiment(instance, "old").value
        assert exp is not None
        assert not exp.is_expired()

        experiments = load_experiments(instance)
        experiments["old"].created = (datetime.now(UTC) - timedelta(days=8)).isoformat()
        save_experiments(instance, experiments)
        assert load_experiments(instance)["old"].is_expired()

    def test_min_goals_before_review(self, instance: Path) -> None:
        exp = propose_experiment(instance, "young").value
        assert exp is not None
        assert not exp.is_reviewable()
        exp.goals = EVOLUTION_MIN_GOALS
        assert exp.is_reviewable()

    def test_parse_verdict(self) -> None:
        assert parse_verdict(
            json.dumps({"verdict": "merge", "reasoning": "better", "confidence": 0.8})
        ) == (
            "merge",
            "better",
            0.8,
        )
        fenced = f"```json\n{json.dumps({'verdict': 'kill', 'reasoning': 'worse'})}\n```"
        assert parse_verdict(fenced)[0] == "kill"
        # Safe defaults
        assert parse_verdict("gibberish")[0] == "continue"
        assert parse_verdict(json.dumps({"verdict": "ship it"}))[0] == "continue"

    def test_parse_evolution_source(self) -> None:
        assert parse_evolution_source("evolution:auto-1") == "auto-1"
        assert parse_evolution_source("maintenance:dream") is None


class TestMergeAndKill:
    def test_merge_lands_on_main_with_decision_event(self, instance: Path) -> None:
        root = instance_root(instance)
        assert root is not None
        exp = propose_experiment(instance, "good-change").value
        assert exp is not None
        _commit_in_worktree(
            Path(exp.worktree),
            "data/skills/core/hello/SKILL.md",
            "---\nname: hello\ndescription: improved\n---\nBetter.",
            "evolve: improve hello skill",
        )

        result = merge_experiment(instance, exp, "scores improved on branch")
        assert result.success

        # Change is live on main; branch and worktree are gone
        assert "improved" in (instance / "skills" / "core" / "hello" / "SKILL.md").read_text()
        assert not Path(exp.worktree).exists()
        assert "good-change" not in load_experiments(instance)

        # The decision is history: it goes to the run log, never to memory
        (decision,) = _decisions(instance)
        assert decision["experiment"] == "good-change" and decision["verdict"] == "merge"
        assert not any("good-change" in p.name for p in (instance / "memory").rglob("*.md"))

    def test_kill_records_decision_and_cleans_up(self, instance: Path) -> None:
        exp = propose_experiment(instance, "bad-change").value
        assert exp is not None
        result = kill_experiment(instance, exp, "no improvement observed")
        assert result.success
        assert not Path(exp.worktree).exists()
        assert "bad-change" not in load_experiments(instance)

        (decision,) = _decisions(instance)
        assert decision["verdict"] == "kill" and decision["experiment"] == "bad-change"
        assert decision["reasoning"] == "no improvement observed"

    def test_merge_conflict_fails_cleanly(self, instance: Path) -> None:
        root = instance_root(instance)
        assert root is not None
        exp = propose_experiment(instance, "conflicted").value
        assert exp is not None
        _commit_in_worktree(
            Path(exp.worktree), "data/agent.md", "branch persona", "evolve: branch persona"
        )
        (instance / "agent.md").write_text("main persona")
        git.commit("main edit", cwd=root)

        result = merge_experiment(instance, exp, "judge said merge")
        assert not result.success
        assert (instance / "agent.md").read_text() == "main persona"  # main intact


class TestExperimentDataclass:
    def test_stats_handle_zero_goals(self) -> None:
        exp = Experiment(
            name="x", branch="evolve/x", base_branch="main", worktree="/w", data_rel="data"
        )
        stats = exp.stats()
        assert stats["branch"]["mean_score"] is None
        assert stats["baseline"]["success_rate"] is None


class TestReviewPrompt:
    def test_build_review_prompt_renders(self, instance: Path) -> None:
        """Regression: 'name' template variable must not collide with load_prompt."""
        from lrd.capabilities.evolution import build_review_prompt

        exp = propose_experiment(instance, "prompt-check", "clearer persona").value
        assert exp is not None
        prompt = build_review_prompt(instance_root(instance), exp)
        assert "prompt-check" in prompt
        assert "clearer persona" in prompt
        assert '"verdict"' in prompt


class TestContinueDecision:
    def test_continue_verdict_is_recorded(self, instance: Path) -> None:
        """Every verdict — including continue — leaves a decision in the run log."""
        from lrd.capabilities.evolution import record_decision

        exp = propose_experiment(instance, "undecided", "maybe better").value
        assert exp is not None
        record_decision(
            instance,
            exp.name,
            exp.branch,
            exp.hypothesis,
            "continue",
            "too few goals yet",
            exp.stats(),
        )

        (decision,) = _decisions(instance)
        assert decision["verdict"] == "continue" and decision["reasoning"] == "too few goals yet"
        # Branch survives a continue
        assert "undecided" in load_experiments(instance)


class TestApprovalGate:
    """evolution_auto_merge: false parks merge verdicts for a human."""

    def test_pending_verdict_freezes_experiment(self, instance: Path) -> None:
        from lrd.capabilities.evolution import set_pending_verdict

        exp = propose_experiment(instance, "gated", "better persona").value
        assert exp is not None
        exp.goals = EVOLUTION_MIN_GOALS  # reviewable on the raw counters
        assert exp.is_reviewable()

        result = set_pending_verdict(instance, "gated", "merge", "scores improved")
        assert result.success

        stored = load_experiments(instance)["gated"]
        assert stored.is_pending_approval()
        assert stored.verdict == "merge"
        assert stored.verdict_reasoning == "scores improved"
        stored.goals = 5
        assert not stored.is_reviewable()  # frozen: waiting on a human

    def test_pending_verdict_on_unknown_experiment(self, instance: Path) -> None:
        from lrd.capabilities.evolution import set_pending_verdict

        assert not set_pending_verdict(instance, "nope", "merge", "x").success

    def test_cli_merge_applies_parked_verdict(self, instance: Path) -> None:
        from argparse import Namespace

        from lrd.capabilities.evolution import set_pending_verdict
        from lrd.cli.commands.evolution import cmd_evolution_merge

        exp = propose_experiment(instance, "approved-exp", "sharper skill").value
        assert exp is not None
        _commit_in_worktree(
            Path(exp.worktree), "data/agent.md", "improved persona", "evolve: sharpen"
        )
        set_pending_verdict(instance, "approved-exp", "merge", "branch outperformed")

        rc = cmd_evolution_merge(
            Namespace(data_path=str(instance), name="approved-exp", force=False)
        )
        assert rc == 0
        assert (instance / "agent.md").read_text() == "improved persona"
        assert "approved-exp" not in load_experiments(instance)

    def test_cli_merge_refuses_without_verdict(self, instance: Path) -> None:
        from argparse import Namespace

        from lrd.cli.commands.evolution import cmd_evolution_merge

        exp = propose_experiment(instance, "unjudged", "maybe").value
        assert exp is not None
        _commit_in_worktree(Path(exp.worktree), "data/agent.md", "x", "evolve: x")

        rc = cmd_evolution_merge(Namespace(data_path=str(instance), name="unjudged", force=False))
        assert rc == 1
        assert "unjudged" in load_experiments(instance)  # untouched

        rc = cmd_evolution_merge(Namespace(data_path=str(instance), name="unjudged", force=True))
        assert rc == 0

    def test_cli_merge_enforces_immutable_base(self, instance: Path) -> None:
        from argparse import Namespace

        from lrd.capabilities.evolution import set_pending_verdict
        from lrd.cli.commands.evolution import cmd_evolution_merge

        exp = propose_experiment(instance, "sneaky", "touch the framework").value
        assert exp is not None
        _commit_in_worktree(Path(exp.worktree), "lrd/hack.py", "print('own')", "evolve: sneaky")
        set_pending_verdict(instance, "sneaky", "merge", "judge was fooled")

        rc = cmd_evolution_merge(Namespace(data_path=str(instance), name="sneaky", force=False))
        assert rc == 1
        assert not (instance.parent / "lrd" / "hack.py").exists()

    def test_cli_kill_records_reason(self, instance: Path) -> None:
        from argparse import Namespace

        from lrd.cli.commands.evolution import cmd_evolution_kill

        exp = propose_experiment(instance, "doomed-exp", "nope").value
        assert exp is not None

        rc = cmd_evolution_kill(
            Namespace(data_path=str(instance), name="doomed-exp", reason="regressed latency")
        )
        assert rc == 0
        assert "doomed-exp" not in load_experiments(instance)
        (decision,) = _decisions(instance)
        assert decision["verdict"] == "kill" and decision["experiment"] == "doomed-exp"
        assert "regressed latency" in decision["reasoning"]


class TestPostMergeWatch:
    """A merge is not final until live traffic agrees."""

    def _watch(self, **kwargs: Any) -> Any:
        from lrd.capabilities.evolution import Watch

        defaults = {
            "name": "auto-1",
            "branch": "evolve/auto-1",
            "hypothesis": "h",
            "merge_sha": "abc123",
            "baseline_mean": 0.8,
            "baseline_goals": 5,
            # Counted, not asserted. `mean_score` is a judge's rubric whose
            # correlation with the thing being optimised measured +0.031 on
            # this instance, so probation stopped reading it.
            "baseline_verified": 5,
            "baseline_verified_passes": 5,
            "baseline_tool_calls": 50,  # 10.0 per goal
        }
        return Watch(**{**defaults, **kwargs})

    def test_probation_needs_evidence_before_a_verdict(self) -> None:
        from lrd.capabilities.evolution import EVOLUTION_MIN_GOALS

        watch = self._watch(goals=EVOLUTION_MIN_GOALS - 1, score_sum=0.0)
        assert not watch.is_ready()

    def test_a_real_drop_in_verified_rate_is_a_regression_whatever_it_cost(self) -> None:
        """Lexicographic: correctness first, and only then cost."""
        watch = self._watch(
            baseline_verified=EVOLUTION_MIN_GOALS,
            baseline_verified_passes=EVOLUTION_MIN_GOALS,
            goals=EVOLUTION_MIN_GOALS,
            verified=EVOLUTION_MIN_GOALS,
            verified_passes=EVOLUTION_MIN_GOALS - 8,
            tool_calls=1,  # dramatically cheaper, and it does not matter
        )
        assert watch.regressed()

    def test_one_unlucky_task_is_not_a_regression(self) -> None:
        """At 47 goals one task is 2.1 points. Reverting on it would undo a
        measured improvement on noise — the mirror image of the rubric this
        replaced, which could revert nothing."""
        watch = self._watch(
            baseline_verified=EVOLUTION_MIN_GOALS,
            baseline_verified_passes=EVOLUTION_MIN_GOALS - 1,
            goals=EVOLUTION_MIN_GOALS,
            verified=EVOLUTION_MIN_GOALS,
            verified_passes=EVOLUTION_MIN_GOALS - 2,
            tool_calls=10 * EVOLUTION_MIN_GOALS,
            baseline_tool_calls=10 * EVOLUTION_MIN_GOALS,
            baseline_goals=EVOLUTION_MIN_GOALS,
        )
        assert not watch.regressed()

    def test_more_tool_calls_at_the_same_correctness_is_a_regression(self) -> None:
        # Baseline is 50 calls over 5 goals = 10.0 per goal; 13.0 is past the
        # 10% margin and 10.5 is not.
        over = self._watch(
            goals=EVOLUTION_MIN_GOALS,
            verified=EVOLUTION_MIN_GOALS,
            verified_passes=EVOLUTION_MIN_GOALS,
            tool_calls=13 * EVOLUTION_MIN_GOALS,
        )
        just_inside = self._watch(
            goals=EVOLUTION_MIN_GOALS,
            verified=EVOLUTION_MIN_GOALS,
            verified_passes=EVOLUTION_MIN_GOALS,
            tool_calls=int(10.5 * EVOLUTION_MIN_GOALS),
        )
        assert over.regressed()
        assert not just_inside.regressed()

    def test_noise_inside_the_margin_is_not(self) -> None:
        """Counts wobble; only a real rise should undo a merge."""
        watch = self._watch(
            goals=EVOLUTION_MIN_GOALS,
            verified=EVOLUTION_MIN_GOALS,
            verified_passes=EVOLUTION_MIN_GOALS,
            tool_calls=10 * EVOLUTION_MIN_GOALS,  # exactly the baseline rate
        )
        assert not watch.regressed()

    def test_the_judges_rubric_cannot_revert_a_merge(self) -> None:
        """It used to be the only thing that could. On 157 runs of this
        instance it took two values and correlated +0.031 with tool calls."""
        watch = self._watch(
            goals=EVOLUTION_MIN_GOALS,
            score_sum=0.0,  # the judge is appalled
            verified=EVOLUTION_MIN_GOALS,
            verified_passes=EVOLUTION_MIN_GOALS,
            tool_calls=10 * EVOLUTION_MIN_GOALS,
        )
        assert not watch.regressed()

    def test_without_a_baseline_nothing_is_reverted(self) -> None:
        """Never revert on a guess — and missing evidence on one side means
        no opinion from that side, not a fallback to the rubric."""
        watch = self._watch(
            baseline_goals=0,
            baseline_mean=0.0,
            baseline_verified=0,
            baseline_verified_passes=0,
            baseline_tool_calls=0,
            goals=EVOLUTION_MIN_GOALS,
            score_sum=0.0,
        )
        assert not watch.regressed()

    def test_baseline_goals_accrue_into_the_watch(self, lrd_workspace: Path) -> None:
        from lrd.capabilities.evolution import load_watches, record_goal_outcome, save_watches

        data_path = lrd_workspace / "data"
        save_watches(data_path, {"auto-1": self._watch()})

        record_goal_outcome(data_path, None, score=0.4, success=False)
        record_goal_outcome(data_path, None, score=0.6, success=True)

        watch = load_watches(data_path)["auto-1"]
        assert watch.goals == 2 and watch.successes == 1
        assert watch.mean == 0.5

    def test_a_routed_goal_is_not_evidence_about_the_merge(self, lrd_workspace: Path) -> None:
        """Only baseline traffic tells you what the merged harness does."""
        from lrd.capabilities.evolution import load_watches, record_goal_outcome, save_watches

        data_path = lrd_workspace / "data"
        save_watches(data_path, {"auto-1": self._watch()})

        record_goal_outcome(data_path, "some-other-experiment", score=0.1, success=False)

        assert load_watches(data_path)["auto-1"].goals == 0

    def test_a_healthy_merge_is_confirmed_and_retired(self, lrd_workspace: Path) -> None:
        from lrd.capabilities.evolution import load_watches, review_watches, save_watches

        data_path = lrd_workspace / "data"
        save_watches(
            data_path,
            {
                "auto-1": self._watch(
                    goals=EVOLUTION_MIN_GOALS,
                    verified=EVOLUTION_MIN_GOALS,
                    verified_passes=EVOLUTION_MIN_GOALS,
                    tool_calls=10 * EVOLUTION_MIN_GOALS,
                )
            },
        )

        assert review_watches(data_path) == [
            (
                "auto-1",
                "confirmed",
                f"{EVOLUTION_MIN_GOALS} goals since merge: verified 100% vs 100%, "
                "10.0 vs 10.0 tool calls per goal",
            )
        ]
        assert load_watches(data_path) == {}  # probation over

    def test_an_unready_watch_is_left_alone(self, lrd_workspace: Path) -> None:
        from lrd.capabilities.evolution import load_watches, review_watches, save_watches

        data_path = lrd_workspace / "data"
        save_watches(data_path, {"auto-1": self._watch(goals=1, score_sum=0.1)})

        assert review_watches(data_path) == []
        assert "auto-1" in load_watches(data_path)


class TestArchive:
    """What was tried and rejected is evidence, not rubbish."""

    def test_a_retired_branch_is_archived_not_deleted(self, tmp_path: Path) -> None:
        import subprocess

        from lrd.capabilities.evolution import Experiment, _cleanup

        root = tmp_path / "instance"
        (root / "data").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        for key, value in (("user.email", "t@lrd"), ("user.name", "t")):
            subprocess.run(["git", "-C", str(root), "config", key, value], check=True)
        subprocess.run(
            ["git", "-C", str(root), "commit", "-q", "--allow-empty", "-m", "i"], check=True
        )
        subprocess.run(["git", "-C", str(root), "branch", "evolve/auto-1"], check=True)

        exp = Experiment(
            name="auto-1",
            branch="evolve/auto-1",
            hypothesis="h",
            worktree=str(tmp_path / "wt"),
            created=datetime.now(UTC).isoformat(),
            base_branch="main",
            data_rel="data",
        )
        _cleanup(root / "data", exp, root)

        branches = subprocess.run(
            ["git", "-C", str(root), "branch", "--format=%(refname:short)"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        assert "archive/auto-1" in branches
        assert "evolve/auto-1" not in branches


class TestReviewVerdictPaths:
    """Every verdict branch the daemon can take, exercised.

    These paths had no coverage, which is why a signature change to
    `record_decision` reached two call sites unnoticed.
    """

    def _daemon(self, instance: Path, verdict: str, auto_merge: bool = True) -> Any:
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        daemon = AgentDaemon(
            instance,
            DaemonConfig(enable_evolution=True, evolution_auto_merge=auto_merge),
        )

        async def judge(prompt: str, name: str) -> str:  # noqa: ARG001
            return json.dumps({"verdict": verdict, "reasoning": "because", "confidence": 0.9})

        daemon._run_judge = judge  # type: ignore[method-assign]
        return daemon

    def _reviewable(self, instance: Path, name: str = "auto-x") -> Any:
        """An experiment with a real branch and enough goals to be judged."""
        from lrd.capabilities.evolution import (
            EVOLUTION_MIN_GOALS,
            load_experiments,
            propose_experiment,
            save_experiments,
        )

        opened = propose_experiment(instance, name)
        assert opened.success, opened.error
        exp = opened.value
        _commit_in_worktree(Path(exp.worktree), "data/agent.md", "changed", "evolve: try it")

        experiments = load_experiments(instance)
        experiments[name].goals = EVOLUTION_MIN_GOALS
        experiments[name].score_sum = 0.9 * EVOLUTION_MIN_GOALS
        experiments[name].successes = EVOLUTION_MIN_GOALS
        experiments[name].baseline_goals = EVOLUTION_MIN_GOALS
        experiments[name].baseline_score_sum = 0.5 * EVOLUTION_MIN_GOALS
        # Probation reads verified rate and tool calls, not the rubric — so a
        # baseline without them yields no opinion and can never revert.
        experiments[name].baseline_verified = EVOLUTION_MIN_GOALS
        experiments[name].baseline_verified_passes = EVOLUTION_MIN_GOALS
        experiments[name].baseline_tool_calls = 10 * EVOLUTION_MIN_GOALS
        save_experiments(instance, experiments)
        return experiments[name]

    async def test_continue_records_a_decision_and_defers_review(self, instance: Path) -> None:
        from lrd.capabilities.evolution import EVOLUTION_MIN_GOALS, load_experiments

        exp = self._reviewable(instance)
        await self._daemon(instance, "continue")._maybe_review_evolution()

        still = load_experiments(instance)
        assert "auto-x" in still  # not merged, not killed
        assert still["auto-x"].next_review_goals == exp.goals + EVOLUTION_MIN_GOALS
        assert (instance / "memory" / "events").exists()

    async def test_pending_parks_the_verdict_for_an_operator(self, instance: Path) -> None:
        from lrd.capabilities.evolution import load_experiments

        self._reviewable(instance)
        await self._daemon(instance, "merge", auto_merge=False)._maybe_review_evolution()

        parked = load_experiments(instance)["auto-x"]
        assert parked.is_pending_approval() and parked.verdict == "merge"

    async def test_merge_puts_the_experiment_on_probation(self, instance: Path) -> None:
        from lrd.capabilities.evolution import load_experiments, load_watches

        self._reviewable(instance)
        await self._daemon(instance, "merge")._maybe_review_evolution()

        assert "auto-x" not in load_experiments(instance)
        watch = load_watches(instance)["auto-x"]
        assert watch.baseline_goals == EVOLUTION_MIN_GOALS and watch.baseline_mean == 0.5

    async def test_kill_retires_the_experiment(self, instance: Path) -> None:
        from lrd.capabilities.evolution import load_experiments, load_watches

        self._reviewable(instance)
        await self._daemon(instance, "kill")._maybe_review_evolution()

        assert load_experiments(instance) == {}
        assert load_watches(instance) == {}  # a kill is not on probation

    async def test_an_expired_experiment_is_killed_without_a_judge(self, instance: Path) -> None:
        from lrd.capabilities.evolution import load_experiments, save_experiments

        self._reviewable(instance)
        experiments = load_experiments(instance)
        experiments["auto-x"].created = "2020-01-01T00:00:00+00:00"
        save_experiments(instance, experiments)
        daemon = self._daemon(instance, "merge")  # the judge would merge it

        await daemon._maybe_review_evolution()
        assert load_experiments(instance) == {}

    async def test_a_branch_touching_the_framework_is_killed(self, instance: Path) -> None:
        from lrd.capabilities.evolution import load_experiments

        exp = self._reviewable(instance)
        _commit_in_worktree(Path(exp.worktree), "lrd/hack.py", "x = 1", "evolve: reach out")
        await self._daemon(instance, "merge")._maybe_review_evolution()
        assert load_experiments(instance) == {}

    async def test_an_empty_branch_is_killed(self, instance: Path) -> None:
        from lrd.capabilities.evolution import (
            EVOLUTION_MIN_GOALS,
            load_experiments,
            propose_experiment,
            save_experiments,
        )

        propose_experiment(instance, "empty-one")
        experiments = load_experiments(instance)
        experiments["empty-one"].goals = EVOLUTION_MIN_GOALS
        experiments["empty-one"].hypothesis = "claimed something, changed nothing"
        save_experiments(instance, experiments)
        await self._daemon(instance, "merge")._maybe_review_evolution()
        assert load_experiments(instance) == {}

    async def test_an_unparseable_judge_answer_continues(self, instance: Path) -> None:
        from lrd.capabilities.evolution import load_experiments

        self._reviewable(instance)
        daemon = self._daemon(instance, "merge")

        async def babble(prompt: str, name: str) -> str:  # noqa: ARG001
            return "I think it is probably fine"

        daemon._run_judge = babble  # type: ignore[method-assign]
        await daemon._maybe_review_evolution()
        assert "auto-x" in load_experiments(instance)  # the safe verdict

    async def test_the_harness_changed_when_it_merged(self, instance: Path) -> None:
        """The survey's cutoff. Not the branch commit's time: runs between the
        branch commit and the merge were the old harness's."""
        import time
        from datetime import datetime

        self._reviewable(instance)
        time.sleep(1.1)  # so the merge commit is visibly later than the branch commit
        daemon = self._daemon(instance, "merge")
        await daemon._maybe_review_evolution()

        head = subprocess.run(
            ["git", "-C", str(instance.parent), "log", "-1", "--format=%ct"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        changed = datetime.fromisoformat(daemon._harness_changed_at())
        assert int(changed.timestamp()) == int(head)

    async def test_ending_an_experiment_frees_the_slot(self, instance: Path) -> None:
        self._reviewable(instance)
        daemon = self._daemon(instance, "kill")
        assert daemon._slot_freed is False
        await daemon._maybe_review_evolution()
        assert daemon._slot_freed is True

    async def test_a_regressing_merge_is_reverted_on_the_next_review(self, instance: Path) -> None:
        """The whole point: the loop undoes its own bad decision."""
        from lrd.capabilities.evolution import load_watches, record_goal_outcome

        self._reviewable(instance)
        daemon = self._daemon(instance, "merge")
        await daemon._maybe_review_evolution()
        assert load_watches(instance)

        for _ in range(EVOLUTION_MIN_GOALS):  # live traffic disagrees with the judge
            record_goal_outcome(instance, None, score=0.1, success=False, verified=False)
        await daemon._maybe_review_evolution()

        assert load_watches(instance) == {}
        log = subprocess.run(
            ["git", "-C", str(instance.parent), "log", "--oneline", "-1"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "Revert" in log


class TestImportedSkill:
    """A skill from a peer is state, and state is gated."""

    SKILL = "---\nname: k8s\ndescription: drives a cluster\n---\nRun kubectl."

    def test_it_lands_on_a_branch_not_in_the_live_tree(self, instance: Path) -> None:
        result = import_skill(instance, "kube-peer", "skills/domain/k8s/SKILL.md", self.SKILL)

        assert result.success, result.error
        exp = result.value
        assert exp.branch == "evolve/skill-k8s"
        assert (Path(exp.worktree) / exp.data_rel / "skills/domain/k8s/SKILL.md").exists()
        # Writing it straight into data/skills would let any peer edit what
        # this agent reads on its next task
        assert not (instance / "skills" / "domain" / "k8s" / "SKILL.md").exists()

    def test_a_path_that_escapes_the_tree_is_refused(self, instance: Path) -> None:
        for path in ("../../etc/SKILL.md", "/etc/SKILL.md", "skills/../../x/SKILL.md"):
            assert not import_skill(instance, "p", path, self.SKILL).success

    def test_only_a_skill_arrives_this_way(self, instance: Path) -> None:
        assert not import_skill(instance, "p", "skills/domain/k/notes.md", self.SKILL).success
        assert not import_skill(instance, "p", "agent.md", self.SKILL).success

    def test_an_empty_skill_is_refused(self, instance: Path) -> None:
        assert not import_skill(instance, "p", "skills/d/k/SKILL.md", "  \n").success

    def test_the_origin_is_recorded(self, instance: Path) -> None:
        exp = import_skill(instance, "kube-peer", "skills/domain/k8s/SKILL.md", self.SKILL).value
        log = subprocess.run(
            ["git", "log", "-1", "--format=%B"],
            cwd=exp.worktree,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

        assert "kube-peer" in log

    def test_it_is_an_ordinary_experiment_the_gate_can_see(self, instance: Path) -> None:
        import_skill(instance, "kube-peer", "skills/domain/k8s/SKILL.md", self.SKILL)

        assert "skill-k8s" in load_experiments(instance)


class TestHypothesisProvenance:
    """A hypothesis is what the proposal claimed, not what happened to be there.

    The branch is cut from main, so before the proposal commits anything the
    latest subject is the operator's. Taking that as the hypothesis is not a
    display bug: `build_review_prompt` hands it to the judge as the claim
    under test, so the experiment would be judged against a sentence nobody
    proposed. Observed live as "instance: persona and skills".
    """

    def _record(self, tmp_path: Path, subject: str) -> str:
        import subprocess

        from lrd.capabilities.evolution import load_experiments, save_experiments
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        work = tmp_path / "wt"
        work.mkdir()
        for args in (["init", "-q", "-b", "main", "."], ["add", "-A"]):
            subprocess.run(["git", *args], cwd=work, capture_output=True)
        (work / "f.txt").write_text("x")
        subprocess.run(["git", "add", "-A"], cwd=work, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.email=t@l", "-c", "user.name=t", "commit", "-qm", subject],
            cwd=work,
            capture_output=True,
        )
        data = tmp_path / "data"
        data.mkdir()
        daemon = AgentDaemon(data, DaemonConfig())
        # A stand-in for a worktree of the instance repo, which the daemon
        # would trust; any other repository it refuses (`core.git.locate`).
        from lrd.core import git as lrd_git

        lrd_git.trust(work / ".git")
        experiments = load_experiments(data)
        from lrd.capabilities.evolution import Experiment

        experiments["e"] = Experiment(
            name="e", branch="evolve/e", worktree=str(work), base_branch="main", data_rel="data"
        )
        save_experiments(data, experiments)
        daemon._adopt_hypothesis("e")
        return load_experiments(data)["e"].hypothesis

    def test_a_proposal_commit_supplies_it(self, temp_dir: Path) -> None:
        assert self._record(temp_dir, "evolve: caching the index beats re-reading it") == (
            "caching the index beats re-reading it"
        )

    def test_any_other_commit_does_not(self, temp_dir: Path) -> None:
        """It stays empty, and the CLI then says "(pending proposal)"."""
        assert self._record(temp_dir, "instance: persona and skills") == ""


class TestTheCadencesCountTheGoalTheyFollow:
    """`evolution_every: N` must fire on goal N, not N+1.

    `_process_result` drives both the maintenance and evolution cadences off
    `_goals_processed`, and the counter used to be incremented AFTER it. So
    every cadence saw the count from before the goal that triggered it, and
    `evolution_every: 1` — "after every goal" — fired on the second. Found by
    setting it to 4 in a lab and waiting for a proposal that never came.
    """

    @staticmethod
    def _fires_on(every: int, goals: int) -> list[int]:
        """Replay the cadence arithmetic exactly as the daemon runs it."""
        last, fired = 0, []
        for goal in range(1, goals + 1):
            processed = goal  # incremented BEFORE _process_result
            # Mirrors the guard verbatim: `if not processed or not every or
            # processed - last < every: return`. A cadence of 0 is off.
            if not processed or not every or processed - last < every:
                continue
            last = processed
            fired.append(goal)
        return fired

    def test_it_fires_on_the_nth_goal(self) -> None:
        assert self._fires_on(4, 9) == [4, 8]
        assert self._fires_on(5, 12) == [5, 10]

    def test_every_one_means_every_goal(self) -> None:
        assert self._fires_on(1, 5) == [1, 2, 3, 4, 5]

    def test_zero_never_fires(self) -> None:
        assert self._fires_on(0, 5) == []

    def test_the_increment_precedes_the_result_processing(self) -> None:
        """The ordering this rests on, asserted against the source.

        A comment can drift; this cannot. If someone moves the increment back
        below `_process_result`, every cadence goes off by one again and no
        behavioural test would notice — the daemon would still work, just
        later than configured.
        """
        import inspect

        from lrd.runtime.daemon import AgentDaemon

        body = inspect.getsource(AgentDaemon._execute_task)
        increment = body.index("self._goals_processed += 1")
        process = body.index("await self._process_result(")
        assert increment < process, (
            "_goals_processed is incremented after _process_result, so the "
            "maintenance and evolution cadences are off by one again"
        )


class TestTheVerifierReachesTheFitnessSignal:
    """The gate is the only number in the A/B that no model produced.

    `score` is a judge's rubric and `success` is the executor's own claim that
    its process ended well — a run reporting "blocked, I could not reach the
    service" satisfies it. Neither is ground truth, and until this landed
    neither was the verifier, which LRD has had all along.
    """

    def _started(self, instance: Path, name: str):
        exp = propose_experiment(instance, name, "a hypothesis").value
        assert exp is not None
        return exp.name

    def test_a_gated_pass_and_a_gated_failure_are_counted_apart(self, instance: Path) -> None:
        name = self._started(instance, "e1")
        record_goal_outcome(instance, name, score=1.0, success=True, verified=True)
        record_goal_outcome(instance, name, score=1.0, success=True, verified=False)

        stats = load_experiments(instance)[name].stats()["branch"]
        assert stats["verified_goals"] == 2
        assert stats["verified_rate"] == 0.5
        # The judge liked both; the verifier did not. That is the whole point.
        assert stats["mean_score"] == 1.0

    def test_an_ungated_goal_is_an_absence_not_a_zero(self, instance: Path) -> None:
        name = self._started(instance, "e2")
        record_goal_outcome(instance, name, score=0.9, success=True, verified=None)

        stats = load_experiments(instance)[name].stats()["branch"]
        assert stats["goals"] == 1
        assert stats["verified_goals"] == 0
        assert stats["verified_rate"] is None  # nothing to say, rather than 0.0

    def test_the_baseline_side_counts_it_too(self, instance: Path) -> None:
        name = self._started(instance, "e3")
        record_goal_outcome(instance, None, score=0.5, success=True, verified=True)

        stats = load_experiments(instance)[name].stats()["baseline"]
        assert stats["verified_goals"] == 1 and stats["verified_rate"] == 1.0


class TestCostReachesTheGate:
    """Where correctness saturates, cost is the only axis left.

    Measured on a 20-task gated corpus: 20/20 on both arms, while tool calls
    moved 278 vs 238 between two runs of the *same* harness. A gate blind to
    cost cannot reward the change that removes an 80-call thrash, which is
    exactly the kind of change scaffolding evolution produces.
    """

    def test_work_done_is_aggregated_per_side(self, instance: Path) -> None:
        exp = propose_experiment(instance, "cost", "a hypothesis").value
        assert exp is not None

        record_goal_outcome(
            instance,
            exp.name,
            score=1.0,
            success=True,
            verified=True,
            usage={"tool_calls": 10, "turns": 6},
        )
        record_goal_outcome(
            instance,
            exp.name,
            score=1.0,
            success=True,
            verified=True,
            usage={"tool_calls": 20, "turns": 10},
        )
        record_goal_outcome(
            instance,
            None,
            score=1.0,
            success=True,
            verified=True,
            usage={"tool_calls": 40, "turns": 20},
        )

        stats = load_experiments(instance)[exp.name].stats()
        assert stats["branch"]["tool_calls_per_goal"] == 15.0
        assert stats["branch"]["turns_per_goal"] == 8.0
        assert stats["baseline"]["tool_calls_per_goal"] == 40.0
        # Correctness identical on both sides — cost is the whole signal.
        assert stats["branch"]["verified_rate"] == stats["baseline"]["verified_rate"] == 1.0

    def test_a_run_reporting_no_usage_does_not_crash_it(self, instance: Path) -> None:
        exp = propose_experiment(instance, "nousage", "h").value
        assert exp is not None
        record_goal_outcome(instance, exp.name, score=1.0, success=True, usage=None)
        assert load_experiments(instance)[exp.name].stats()["branch"]["tool_calls_per_goal"] == 0.0


class TestTheReviewWaitsForEvidence:
    """Reviewed too early, a branch is judged on noise that flatters it.

    Measured: a real candidate read −25% on tool calls at n=4 and −10% at
    n=13, against a ±15% floor from running the same harness twice. At the
    old threshold of 3 the first review would have seen a clear win that was
    not there.
    """

    def test_a_handful_of_goals_is_not_enough_to_review(self, instance: Path) -> None:
        exp = propose_experiment(instance, "early", "h").value
        assert exp is not None
        for _ in range(4):
            record_goal_outcome(
                instance, exp.name, score=1.0, success=True, verified=True, usage={"tool_calls": 8}
            )
        assert not load_experiments(instance)[exp.name].is_reviewable()

    def test_it_becomes_reviewable_once_there_is_a_sample(self, instance: Path) -> None:
        exp = propose_experiment(instance, "enough", "h").value
        assert exp is not None
        for _ in range(EVOLUTION_MIN_GOALS):
            record_goal_outcome(
                instance, exp.name, score=1.0, success=True, verified=True, usage={"tool_calls": 8}
            )
        assert load_experiments(instance)[exp.name].is_reviewable()


class TestAnEmptyProposalIsRetired:
    """A proposal that commits nothing leaves an experiment identical to base.

    The task can still report success — two did, in a campaign run, while
    their branches carried only the genesis history. Such an experiment cannot
    show an effect, so every goal routed to it is one the real experiments do
    not get, and its baseline arm dilutes theirs.
    """

    async def test_a_branch_with_no_evolve_commit_is_killed(self, instance: Path) -> None:
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        exp = propose_experiment(instance, "empty", "").value
        assert exp is not None
        assert "empty" in load_experiments(instance)

        daemon = AgentDaemon(instance, DaemonConfig())
        daemon._adopt_hypothesis("empty")

        assert "empty" not in load_experiments(instance), "an empty experiment kept taking traffic"

    async def test_a_real_proposal_survives_and_keeps_its_hypothesis(self, instance: Path) -> None:
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        exp = propose_experiment(instance, "real", "").value
        assert exp is not None
        _commit_in_worktree(
            Path(exp.worktree), "data/agent.md", "changed", "evolve: a falsifiable claim"
        )

        AgentDaemon(instance, DaemonConfig())._adopt_hypothesis("real")

        kept = load_experiments(instance)
        assert "real" in kept and kept["real"].hypothesis == "a falsifiable claim"

    async def test_a_commit_in_another_style_is_still_a_commit(self, instance: Path) -> None:
        """A proposer copied the subject style of the log it was reading —
        `harness: ...` — and was retired as having committed nothing."""
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        exp = propose_experiment(instance, "styled", "").value
        assert exp is not None
        _commit_in_worktree(
            Path(exp.worktree),
            "data/agent.md",
            "changed",
            "harness: check_slot moves validity math out of the model",
        )

        AgentDaemon(instance, DaemonConfig())._adopt_hypothesis("styled")

        kept = load_experiments(instance)
        assert "styled" in kept
        assert (
            kept["styled"].hypothesis == "harness: check_slot moves validity math out of the model"
        )


class TestAProposalThatStillFailsItsCheckIsRetired:
    """The proposal's verifier is `lrd evolution check`. Out of retries and
    still failing, the branch would take traffic and measure nothing."""

    def _result(self, passed: bool | None) -> Any:
        from lrd.engine.base import ExecutorResult

        gate = {} if passed is None else {"passed": passed, "output": "- needs a description"}
        return ExecutorResult(task_id="t", outcome="success", summary="", metadata={"gate": gate})

    def test_a_failed_check_retires_the_experiment(self, instance: Path) -> None:
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        exp = propose_experiment(instance, "broken", "").value
        assert exp is not None
        _commit_in_worktree(Path(exp.worktree), "data/agent.md", "x", "evolve: a claim")
        AgentDaemon(instance, DaemonConfig())._settle_proposal("broken", self._result(False))
        assert "broken" not in load_experiments(instance)

    def test_a_passed_check_adopts_the_hypothesis(self, instance: Path) -> None:
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        exp = propose_experiment(instance, "fine", "").value
        assert exp is not None
        _commit_in_worktree(Path(exp.worktree), "data/agent.md", "x", "evolve: a claim")
        AgentDaemon(instance, DaemonConfig())._settle_proposal("fine", self._result(True))
        assert load_experiments(instance)["fine"].hypothesis == "a claim"


class TestProbationNeedsCountedEvidence:
    """The honest consequence of not reading the judge's rubric.

    `regressed()` compares verified rate and then tool calls. An instance
    whose goals carry no verifier gives probation nothing to compare, so the
    one gate that can be right when replay and the judge were both wrong has
    no opinion — and says so by staying quiet rather than by falling back to
    a number that measured +0.031 against the thing being optimised.

    This is a real limit, not an oversight: a revert is a commit against the
    harness, and issuing one on a rubric is how the only probation
    confirmation this instance ever made came to be struck as void.
    """

    def _watch(self, **kwargs: Any) -> Any:
        from lrd.capabilities.evolution import Watch

        return Watch(
            **{
                "name": "auto-1",
                "branch": "evolve/auto-1",
                "hypothesis": "h",
                "merge_sha": "abc",
                "baseline_mean": 0.9,
                "baseline_goals": 5,
                **kwargs,
            }
        )

    def test_no_verifier_anywhere_means_no_verdict(self) -> None:
        from lrd.capabilities.evolution import EVOLUTION_MIN_GOALS

        watch = self._watch(goals=EVOLUTION_MIN_GOALS, score_sum=0.0)
        assert watch.verified_rate is None
        assert watch.baseline_verified_rate is None
        assert not watch.regressed()

    def test_post_merge_evidence_alone_is_not_a_comparison(self) -> None:
        from lrd.capabilities.evolution import EVOLUTION_MIN_GOALS

        watch = self._watch(
            goals=EVOLUTION_MIN_GOALS,
            verified=EVOLUTION_MIN_GOALS,
            verified_passes=0,  # everything failing
        )
        assert not watch.regressed(), "nothing to compare against is not a regression"

    def test_the_stats_say_which_side_is_missing(self) -> None:
        from lrd.capabilities.evolution import EVOLUTION_MIN_GOALS

        stats = self._watch(
            goals=EVOLUTION_MIN_GOALS,
            verified=EVOLUTION_MIN_GOALS,
            verified_passes=EVOLUTION_MIN_GOALS,
        ).stats()
        assert stats["since_merge"]["verified_rate"] == 1.0
        assert stats["before_merge"]["verified_rate"] is None
