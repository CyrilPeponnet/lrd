"""Tournaments: one goal, several executors, a judge elects the winner."""

import subprocess
from pathlib import Path
from typing import Any

from lrd.engine.base import Executor, ExecutorResult
from lrd.federation.bbs import Task
from lrd.runtime.daemon import AgentDaemon, DaemonConfig
from lrd.runtime.policy import load_policy
from tests.foundation.test_policy import write_policy


class ScriptedExecutor(Executor):
    """An executor with a fixed outcome, cost, and optional commit."""

    def __init__(
        self,
        label: str,
        outcome: str = "success",
        cost: float | None = 0.01,
        commit: bool = True,
        summary: str = "done",
    ):
        self.label = label
        self.outcome = outcome
        self.cost = cost
        self.commit = commit
        self.summary = summary
        self.calls: list[Path] = []

    async def execute(
        self, goal: str, work_dir: Path, task_id: str, system_prompt: str = "", **kwargs: Any
    ) -> ExecutorResult:
        self.calls.append(Path(work_dir))
        if self.commit and (Path(work_dir) / ".git").exists():
            (Path(work_dir) / f"{self.label}.txt").write_text(self.summary)
            subprocess.run(["git", "add", "-A"], cwd=work_dir, capture_output=True)
            subprocess.run(
                ["git", "commit", "-m", f"{self.label}: work"], cwd=work_dir, capture_output=True
            )
        usage = {"cost_usd": self.cost} if self.cost is not None else {}
        return ExecutorResult(
            task_id=task_id,
            outcome=self.outcome,
            summary=self.summary,
            output="",
            metadata={"usage": usage},
        )

    @property
    def name(self) -> str:
        return self.label


def _target_repo(temp_dir: Path) -> Path:
    repo = temp_dir / "target"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "t@lrd"], cwd=repo, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, capture_output=True)
    (repo / "README.md").write_text("# target\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, capture_output=True)
    return repo


def _daemon(temp_dir: Path, executors: dict[str, Executor], **overrides: Any) -> AgentDaemon:
    repo = _target_repo(temp_dir)
    daemon = AgentDaemon(temp_dir / "data", DaemonConfig(target_repo=str(repo), **overrides))
    for name, executor in executors.items():
        daemon._pool.register(name, executor)
    daemon._pool.default = next(iter(executors))
    return daemon


def _task(compete: list[str] | None = None) -> Task:
    return Task(
        task_id="task-cmp",
        submitter_id="t",
        submitter_fingerprint="SHA256:x",
        goal="add a feature",
        compete=compete or [],
    )


class TestCompetitorSelection:
    def test_no_compete_means_no_tournament(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, {"a": ScriptedExecutor("a"), "b": ScriptedExecutor("b")})
        assert daemon._competitors(_task()) == []

    def test_unknown_names_resolve_to_the_default(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, {"a": ScriptedExecutor("a"), "b": ScriptedExecutor("b")})
        # 'ghost' resolves to default 'a', leaving a real two-way race
        assert daemon._competitors(_task(["ghost", "b"])) == ["a", "b"]

    def test_duplicates_collapse_to_a_single_profile(self, temp_dir: Path) -> None:
        """One profile is a decision — run it alone — not an empty answer."""
        daemon = _daemon(temp_dir, {"a": ScriptedExecutor("a"), "b": ScriptedExecutor("b")})
        assert daemon._competitors(_task(["a", "a"])) == ["a"]

    def test_a_named_single_profile_runs_alone(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir, {"a": ScriptedExecutor("a"), "b": ScriptedExecutor("b")})
        assert daemon._competitors(_task(["b"])) == ["b"]

    def test_fan_out_is_capped(self, temp_dir: Path) -> None:
        pool = {n: ScriptedExecutor(n) for n in ("a", "b", "c", "d")}
        daemon = _daemon(temp_dir, pool, max_compete=2)
        assert daemon._competitors(_task(["a", "b", "c", "d"])) == ["a", "b"]

    def test_single_profile_instance_has_nothing_to_decide(self, temp_dir: Path) -> None:
        """With one profile there is no choice to make, so the policy is skipped.

        The pool is trimmed explicitly: registering one executor leaves the
        configured default in place, so this used to pass only because a
        single-element answer was being collapsed to "no race".
        """
        daemon = _daemon(temp_dir, {"a": ScriptedExecutor("a")})
        daemon._pool.profiles = {"a": daemon._pool.profiles["a"]}
        daemon._pool.default = "a"

        assert daemon._competitors(_task(["a", "b"])) == []


class TestFallbackWinner:
    """Without a usable judge, the objective best candidate wins."""

    def _candidate(self, profile: str, **meta: Any) -> dict[str, Any]:
        return {
            "profile": profile,
            "result": ExecutorResult(
                task_id="t",
                outcome=meta.pop("outcome", "success"),
                summary="s",
                metadata=meta,
            ),
        }

    def test_cheapest_delivering_candidate_wins(self) -> None:
        candidates = [
            self._candidate("pricey", usage={"cost_usd": 0.9}),
            self._candidate("thrifty", usage={"cost_usd": 0.1}),
        ]
        assert AgentDaemon._fallback_winner(candidates) == "thrifty"

    def test_delivering_beats_cheap_failure(self) -> None:
        candidates = [
            self._candidate("cheap_fail", outcome="failure", usage={"cost_usd": 0.0}),
            self._candidate("works", usage={"cost_usd": 0.5}),
        ]
        assert AgentDaemon._fallback_winner(candidates) == "works"

    def test_gate_failure_loses(self) -> None:
        candidates = [
            self._candidate("gated_out", usage={"cost_usd": 0.0}, gate={"passed": False}),
            self._candidate("gated_ok", usage={"cost_usd": 0.4}, gate={"passed": True}),
        ]
        assert AgentDaemon._fallback_winner(candidates) == "gated_ok"

    def test_empty_deliverable_loses(self) -> None:
        candidates = [
            self._candidate("no_commits", usage={"cost_usd": 0.0}, deliverable="no_commits"),
            self._candidate("delivered", usage={"cost_usd": 0.3}),
        ]
        assert AgentDaemon._fallback_winner(candidates) == "delivered"


class TestTournamentRun:
    async def test_each_competitor_gets_its_own_branch_and_winner_is_returned(
        self, temp_dir: Path
    ) -> None:
        from lrd.core import git

        cheap = ScriptedExecutor("cheap", cost=0.01)
        pricey = ScriptedExecutor("pricey", cost=0.50)
        daemon = _daemon(temp_dir, {"cheap": cheap, "pricey": pricey})
        # No judge available in tests → objective fallback picks the cheap one
        task = _task(["cheap", "pricey"])

        result, work_dir, branch, base_sha, profile = await daemon._run_tournament(
            task, "context", [], ["cheap", "pricey"]
        )

        # Separate worktrees, separate branches, both actually ran
        assert cheap.calls and pricey.calls and cheap.calls[0] != pricey.calls[0]
        repo = Path(daemon.config.target_repo)
        branches = git._run_git("branch", "--list", "lrd/*", cwd=repo).stdout
        assert "lrd/task-cmp-cheap" in branches and "lrd/task-cmp-pricey" in branches

        # The winner's context comes back for the rest of the pipeline
        assert profile == "cheap"
        assert branch == "lrd/task-cmp-cheap"
        assert git.head(work_dir) != base_sha  # it committed

        # Losing branches are kept — they are the evidence for the verdict
        assert "lrd/task-cmp-pricey" in branches

    async def test_tournament_metadata_records_every_candidate_and_total_cost(
        self, temp_dir: Path
    ) -> None:
        daemon = _daemon(
            temp_dir,
            {"a": ScriptedExecutor("a", cost=0.02), "b": ScriptedExecutor("b", cost=0.03)},
        )
        result, *_ = await daemon._run_tournament(_task(["a", "b"]), "ctx", [], ["a", "b"])

        tournament = result.metadata["tournament"]
        assert tournament["winner"] in ("a", "b")
        assert {c["profile"] for c in tournament["candidates"]} == {"a", "b"}
        # Losers' spend is counted: a feature that multiplies cost must report it
        assert tournament["total_cost_usd"] == 0.05

    async def test_failed_candidate_does_not_win(self, temp_dir: Path) -> None:
        daemon = _daemon(
            temp_dir,
            {
                "broken": ScriptedExecutor("broken", outcome="failure", cost=0.0, commit=False),
                "good": ScriptedExecutor("good", cost=0.40),
            },
        )
        _, _, _, _, profile = await daemon._run_tournament(
            _task(["broken", "good"]), "ctx", [], ["broken", "good"]
        )
        assert profile == "good"


class TestDeliverableCheckedBeforeJudging:
    """A candidate that committed nothing must not reach the judge as a success."""

    async def test_empty_branch_candidate_is_marked_failed(self, temp_dir: Path) -> None:
        talker = ScriptedExecutor("talker", commit=False, cost=0.06, summary="I would add it")
        doer = ScriptedExecutor("doer", commit=True, cost=0.005)
        daemon = _daemon(temp_dir, {"talker": talker, "doer": doer})

        result, _, _, _, profile = await daemon._run_tournament(
            _task(["talker", "doer"]), "ctx", [], ["talker", "doer"]
        )

        candidates = {c["profile"]: c for c in result.metadata["tournament"]["candidates"]}
        assert candidates["talker"]["outcome"] == "failure"  # not "success"
        assert candidates["doer"]["outcome"] == "success"
        # The cheap talker must not win on price
        assert profile == "doer"

    async def test_tool_calls_are_available_at_judging_time(self, temp_dir: Path) -> None:
        a, b = ScriptedExecutor("a"), ScriptedExecutor("b")
        daemon = _daemon(temp_dir, {"a": a, "b": b})
        result, *_ = await daemon._run_tournament(_task(["a", "b"]), "ctx", [], ["a", "b"])
        # ScriptedExecutor emits no output, so the count is absent rather than wrong;
        # what matters is that nothing raises and usage survives
        for c in result.metadata["tournament"]["candidates"]:
            assert isinstance(c["usage"], dict)


class TestUnknownCostIsNotFree:
    """A missing cost must not win the tiebreak — local models report none."""

    def _candidate(self, profile: str, **usage: Any) -> dict[str, Any]:
        return {
            "profile": profile,
            "result": ExecutorResult(
                task_id="t", outcome="success", summary="s", metadata={"usage": usage}
            ),
        }

    def test_silent_executor_does_not_beat_a_priced_one_on_cost(self) -> None:
        candidates = [
            self._candidate("silent", output_tokens=5000),  # no cost_usd at all
            self._candidate("priced", output_tokens=100, cost_usd=0.5),
        ]
        # Cost isn't comparable across these, so output tokens decide
        assert AgentDaemon._fallback_winner(candidates) == "priced"

    def test_cost_decides_when_every_candidate_reports_it(self) -> None:
        candidates = [
            self._candidate("dear", output_tokens=100, cost_usd=0.9),
            self._candidate("cheap", output_tokens=5000, cost_usd=0.1),
        ]
        assert AgentDaemon._fallback_winner(candidates) == "cheap"


class TestExplorationIsReserved:
    """Exploration is the framework's, not the policy's — and here is why.

    Every episode a policy is scored on exists because the agent once raced
    profiles it had no immediate reason to race. A policy that stops doing
    that scores better at once, because it stops paying for the runs it
    discards, and then records nothing — so no later policy can be evaluated
    at all. The best-scoring policy reachable by the replay gate is the one
    that ends the loop. The daemon therefore keeps the cadence.
    """

    def _pool(self, temp_dir: Path, every: int = 1):
        return _daemon(
            temp_dir,
            {
                "fast": ScriptedExecutor("fast"),
                "base": ScriptedExecutor("base"),
                "deep": ScriptedExecutor("deep"),
            },
            explore_every=every,
        )

    def test_a_policy_cannot_switch_exploration_off(self, temp_dir: Path) -> None:
        """The whole point: a greedy policy must not be able to end the loop."""
        daemon = self._pool(temp_dir)
        write_policy(
            daemon.data_path,
            "class Policy(Base):\n    def competitors(self, context):\n        return ['fast']\n",
        )
        daemon._policy.policy, daemon._policy.source = load_policy(daemon.data_path)

        raced = daemon._competitors(_task())
        assert len(raced) == daemon.config.max_compete  # not the one it asked for
        assert set(raced) <= set(daemon._pool.names())

    def test_the_policy_still_decides_ordinary_traffic(self, temp_dir: Path) -> None:
        """Reserving exploration must not mean ignoring the policy."""
        daemon = self._pool(temp_dir, every=2)
        write_policy(
            daemon.data_path,
            "class Policy(Base):\n    def competitors(self, context):\n        return ['fast']\n",
        )
        daemon._policy.policy, daemon._policy.source = load_policy(daemon.data_path)

        choices = [daemon._competitors(_task()) for _ in range(4)]
        assert ["fast"] in choices  # the non-exploring decisions are the policy's

    def test_an_explicit_request_outranks_the_cadence(self, temp_dir: Path) -> None:
        """`--compete fast,base` is an instruction, not a preference."""
        daemon = self._pool(temp_dir)
        task = _task()
        task.compete = ["fast", "base"]

        assert daemon._competitors(task) == ["fast", "base"]

    def test_the_window_always_keeps_the_default_profile(self, temp_dir: Path) -> None:
        """ "No race" replays as "the default ran alone", so it has to be there.

        A window that rotates past the default records an episode the
        incumbent's own choice cannot be scored on — evidence bought and then
        thrown away without a word.
        """
        daemon = self._pool(temp_dir)
        default = daemon._pool.default
        windows = [daemon._competitors(_task()) for _ in range(len(daemon._pool.names()))]

        assert all(default in w for w in windows)

    def test_no_profile_is_left_unsampled(self, temp_dir: Path) -> None:
        daemon = self._pool(temp_dir)
        seen: set[str] = set()
        for _ in range(len(daemon._pool.names())):
            seen.update(daemon._competitors(_task()))

        assert seen == set(daemon._pool.names())

    def test_the_counter_advances_between_decisions(self, temp_dir: Path) -> None:
        """With every=2 the daemon must alternate: explore, skip, explore.

        `processed` counted completed goals, and every task in a batch is
        decided before any completes, so it was 0 for all of them — fifteen
        goals raced the same two profiles and the third was never sampled.
        """
        daemon = self._pool(temp_dir, every=2)
        raced = [len(daemon._competitors(_task())) > 1 for _ in range(4)]

        assert len(set(raced)) == 2  # a frozen counter gives all-True or all-False


class TestRaceToFirstDelivery:
    """A race pays sum(cost) and max(seconds); first-delivery pays neither."""

    def _slow_and_fast(self, temp_dir: Path, **overrides: Any) -> AgentDaemon:
        # The pool only has to exist; `_runner` below supplies the timing, so
        # these tests are about settlement and never touch an executor.
        return _daemon(
            temp_dir,
            {"quick": ScriptedExecutor("quick"), "slow": ScriptedExecutor("slow")},
            **overrides,
        )

    async def test_off_by_default_every_competitor_is_observed(self, temp_dir: Path) -> None:
        """The tape is the point: an unobserved run is evidence not collected."""
        daemon = self._slow_and_fast(temp_dir)
        observed, abandoned = await daemon._settle_tournament(
            _task(["quick", "slow"]), ["quick", "slow"], self._runner()
        )

        assert {c["profile"] for c in observed} == {"quick", "slow"}
        assert abandoned == []

    async def test_a_verifier_is_required_to_abandon_anyone(self, temp_dir: Path) -> None:
        """Without a mechanical bar, 'first' and 'best' are different questions."""
        daemon = self._slow_and_fast(temp_dir, race_to_first=True)
        task = _task(["quick", "slow"])
        task.verifier = ""

        observed, abandoned = await daemon._settle_tournament(
            task, ["quick", "slow"], self._runner()
        )
        assert abandoned == []
        assert len(observed) == 2

    async def test_the_losers_are_abandoned_once_one_clears_the_gate(self, temp_dir: Path) -> None:
        daemon = self._slow_and_fast(temp_dir, race_to_first=True)
        task = _task(["quick", "slow"])
        task.verifier = "true"

        observed, abandoned = await daemon._settle_tournament(
            task, ["quick", "slow"], self._runner()
        )

        assert abandoned == ["slow"]
        assert [c["profile"] for c in observed] == ["quick"]

    async def test_a_failure_does_not_end_the_race(self, temp_dir: Path) -> None:
        """Only delivery stops it — otherwise the first crash decides the task."""
        daemon = self._slow_and_fast(temp_dir, race_to_first=True)
        task = _task(["quick", "slow"])
        task.verifier = "true"

        observed, abandoned = await daemon._settle_tournament(
            task, ["quick", "slow"], self._runner(failing={"quick"})
        )

        assert abandoned == []
        assert {c["profile"] for c in observed} == {"quick", "slow"}

    def _runner(self, failing: set[str] | None = None) -> Any:
        import asyncio

        from lrd.engine.base import ExecutorResult

        delays = {"quick": 0.01, "slow": 0.6}
        failed = failing or set()

        async def run_one(profile: str) -> dict[str, Any]:
            await asyncio.sleep(delays.get(profile, 0.01))
            return {
                "profile": profile,
                "result": ExecutorResult(
                    task_id="t",
                    outcome="failure" if profile in failed else "success",
                    summary="",
                ),
                "work_dir": Path(),
                "branch": "",
                "base_sha": "",
                "evidence": "",
            }

        return run_one


class TestClaimingTopsUpRatherThanBatches:
    """Self-generated work must not wait for the batch it was born in.

    The daemon used to claim `max_concurrent × 2` tasks, run them all, and
    only then approve and re-read the queue. A proposal the agent queued for
    itself at goal 6 of 20 therefore waited out that whole batch — up to
    `max_concurrent × task_timeout`, half an hour in a normal configuration —
    however high its priority. Claiming one at a time, every tick, is what
    makes `priority` mean anything.
    """

    def _daemon_with(self, temp_dir: Path, *specs: tuple[str, str], **overrides: Any):
        from lrd.federation.bbs import BBS

        daemon = _daemon(temp_dir, {"a": ScriptedExecutor("a")}, **overrides)
        bbs = BBS(daemon.data_path, agent_id="me", fingerprint="SHA256:me")
        for goal, priority in specs:
            published = bbs.publish_task(
                goal=goal,
                submitter_id="me",
                submitter_fingerprint="SHA256:me",
                priority=priority,
            )
            bbs.approve_task(published.value.task_id, approved_by="human")
        daemon._bbs = bbs
        return daemon

    def test_it_claims_one_task_at_a_time(self, temp_dir: Path) -> None:
        """So the queue is re-read before the next one is chosen."""
        daemon = self._daemon_with(temp_dir, ("first", "normal"), ("second", "normal"))

        assert daemon._next_claimable(0).goal == "first"
        assert daemon._next_claimable(1).goal == "second"
        assert daemon._next_claimable(2) is None

    def test_a_task_that_arrives_late_still_goes_next_if_urgent(self, temp_dir: Path) -> None:
        """The proposal case: queued mid-run, taken as soon as a slot frees."""
        daemon = self._daemon_with(temp_dir, ("backlog", "normal"))
        daemon._next_claimable(0)  # the slot filled by the ordinary task

        published = daemon._bbs.publish_task(
            goal="evolution proposal",
            submitter_id="me",
            submitter_fingerprint="SHA256:me",
            priority="high",
        )
        daemon._bbs.approve_task(published.value.task_id, approved_by="human")

        assert daemon._next_claimable(1).goal == "evolution proposal"

    def test_the_goal_cap_counts_work_started_not_finished(self, temp_dir: Path) -> None:
        """Claiming past the cap would run goals the operator capped out."""
        daemon = self._daemon_with(
            temp_dir, ("one", "normal"), ("two", "normal"), max_goals_per_run=1
        )

        assert daemon._next_claimable(0).goal == "one"
        assert daemon._next_claimable(1) is None  # one already in flight


class TestDaemonDelegation:
    """Work this instance cannot run goes to a peer, without a human.

    `decide("peer", ...)` was reachable only from `lrd fleet send`, so a fleet
    passed work around only while somebody watched it. The daemon now asks
    before executing, which is what makes an unattended fleet possible at all.
    """

    def _daemon(self, temp_dir: Path, **over: Any):
        return _daemon(temp_dir, {"a": ScriptedExecutor("a")}, **over)

    def _task(self, **over: Any) -> Task:
        base = {
            "task_id": "t-1",
            "submitter_id": "s",
            "submitter_fingerprint": "f",
            "goal": "roll out v2",
        }
        return Task(**{**base, **over})

    async def test_no_fleet_means_no_question(self, temp_dir: Path) -> None:
        daemon = self._daemon(temp_dir)

        assert await daemon._delegate(self._task(needs=["cmd:nope-xyz"])) is False

    async def test_work_with_no_declared_needs_stays_home(self, temp_dir: Path) -> None:
        """Most work names no capabilities; it must not pay a fleet round trip."""
        daemon = self._daemon(temp_dir)
        daemon._fleet = object()  # never consulted

        assert await daemon._delegate(self._task()) is False

    def test_declared_tokens_come_from_config(self, temp_dir: Path) -> None:
        daemon = self._daemon(temp_dir, capabilities=["cmd:kubectl"])

        assert daemon._declared_tokens() == ["cmd:kubectl"]
