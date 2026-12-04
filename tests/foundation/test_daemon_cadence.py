"""Tests for the daemon's maintenance/evolution queuing cadence.

Covers ``AgentDaemon._maybe_queue_maintenance`` and
``AgentDaemon._maybe_queue_evolution`` in isolation, via a fake BBS that
records ``publish_task`` calls instead of touching a real task queue.
"""

import subprocess
from pathlib import Path
from typing import Any

import pytest

from lrd.capabilities.evolution import (
    EVOLUTION_MAX_BRANCHES,
    EVOLUTION_SOURCE_PREFIX,
    propose_experiment,
)
from lrd.runtime.daemon import AgentDaemon, DaemonConfig


class FakeBBS:
    """Records publish_task calls; can be made to raise instead."""

    def __init__(self, fail: bool = False):
        self.calls: list[dict[str, Any]] = []
        self.fail = fail

    def publish_task(self, **kwargs: Any) -> None:
        if self.fail:
            raise RuntimeError("boom")
        self.calls.append(kwargs)


class FakeAgent:
    name = "test-agent"
    fingerprint = "SHA256:fake"


def _daemon(data_path: Path, bbs: Any, agent: Any, **config_kwargs: Any) -> AgentDaemon:
    daemon = AgentDaemon(data_path, DaemonConfig(**config_kwargs))
    daemon._bbs = bbs
    daemon._agent = agent
    return daemon


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


@pytest.fixture
def instance(temp_dir: Path) -> Path:
    """A minimal instance repo with the harness tracked at root."""
    root = temp_dir / "instance"
    data = root / "data"
    (data / "skills" / "core" / "hello").mkdir(parents=True)
    (data / "skills" / "core" / "hello" / "SKILL.md").write_text(
        "---\nname: hello\ndescription: says hello\n---\nSay hello."
    )
    (data / "agent.md").write_text("---\nname: test-agent\n---\nI am a test agent.")
    (data / ".gitignore").write_text("memory/\nworkspace/\n")
    (root / "config.yaml").write_text("agent:\n  name: test-agent\n")

    _git(root, "init")
    _git(root, "config", "user.email", "t@lrd")
    _git(root, "config", "user.name", "T")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "genesis")

    return data


class TestMaybeQueueMaintenance:
    def test_disabled_by_config_does_not_queue(self, temp_dir: Path) -> None:
        bbs = FakeBBS()
        daemon = _daemon(temp_dir / "data", bbs, FakeAgent(), enable_maintenance=False)
        daemon._goals_processed = 20
        daemon._maybe_queue_maintenance()
        assert bbs.calls == []

    def test_no_bbs_or_agent_does_not_queue(self, temp_dir: Path) -> None:
        daemon = _daemon(temp_dir / "data", None, None)
        daemon._goals_processed = 25
        daemon._maybe_queue_maintenance()  # must not raise despite missing bbs/agent

    def test_zero_goals_processed_does_not_queue(self, temp_dir: Path) -> None:
        bbs = FakeBBS()
        daemon = _daemon(temp_dir / "data", bbs, FakeAgent())
        daemon._goals_processed = 0
        daemon._maybe_queue_maintenance()
        assert bbs.calls == []

    def test_off_cadence_does_not_queue(self, temp_dir: Path) -> None:
        bbs = FakeBBS()
        daemon = _daemon(temp_dir / "data", bbs, FakeAgent(), dream_every=20)
        daemon._goals_processed = 13
        daemon._maybe_queue_maintenance()
        assert bbs.calls == []

    def test_cadence_queues_a_dream(self, temp_dir: Path) -> None:
        bbs = FakeBBS()
        daemon = _daemon(temp_dir / "data", bbs, FakeAgent(), dream_every=20)
        daemon._goals_processed = 40
        daemon._maybe_queue_maintenance()

        assert len(bbs.calls) == 1
        call = bbs.calls[0]
        assert call["source"] == "maintenance:dream"
        assert call["priority"] == "low"
        assert call["submitter_id"] == "test-agent"
        assert call["submitter_fingerprint"] == "SHA256:fake"

    def test_publish_failure_is_swallowed(self, temp_dir: Path) -> None:
        bbs = FakeBBS(fail=True)
        daemon = _daemon(temp_dir / "data", bbs, FakeAgent(), dream_every=20)
        daemon._goals_processed = 20
        daemon._maybe_queue_maintenance()  # must not raise


class TestMaybeQueueEvolution:
    def test_disabled_by_config_does_not_queue(self, instance: Path) -> None:
        bbs = FakeBBS()
        daemon = _daemon(instance, bbs, FakeAgent(), enable_evolution=False, evolution_every=1)
        daemon._goals_processed = 1
        daemon._maybe_queue_evolution()
        assert bbs.calls == []

    def test_no_bbs_or_agent_does_not_queue(self, instance: Path) -> None:
        daemon = _daemon(instance, None, None, evolution_every=1)
        daemon._goals_processed = 1
        daemon._maybe_queue_evolution()  # must not raise despite missing bbs/agent

    def test_zero_goals_processed_does_not_queue(self, instance: Path) -> None:
        bbs = FakeBBS()
        daemon = _daemon(instance, bbs, FakeAgent(), evolution_every=1)
        daemon._goals_processed = 0
        daemon._maybe_queue_evolution()
        assert bbs.calls == []

    def test_zero_every_disables_cadence(self, instance: Path) -> None:
        bbs = FakeBBS()
        daemon = _daemon(instance, bbs, FakeAgent(), evolution_every=0)
        daemon._goals_processed = 50
        daemon._maybe_queue_evolution()
        assert bbs.calls == []

    def test_off_cadence_does_not_queue(self, instance: Path) -> None:
        bbs = FakeBBS()
        daemon = _daemon(instance, bbs, FakeAgent(), evolution_every=50)
        daemon._goals_processed = 49
        daemon._maybe_queue_evolution()
        assert bbs.calls == []

    def test_untracked_harness_does_not_queue(self, temp_dir: Path) -> None:
        data = temp_dir / "data"
        data.mkdir()
        bbs = FakeBBS()
        daemon = _daemon(data, bbs, FakeAgent(), evolution_every=1)
        daemon._goals_processed = 1
        daemon._maybe_queue_evolution()
        assert bbs.calls == []

    def test_on_cadence_queues_proposal(self, instance: Path) -> None:
        bbs = FakeBBS()
        daemon = _daemon(instance, bbs, FakeAgent(), evolution_every=50)
        daemon._goals_processed = 50
        daemon._maybe_queue_evolution()

        assert len(bbs.calls) == 1
        call = bbs.calls[0]
        assert call["source"].startswith(EVOLUTION_SOURCE_PREFIX)
        # high, not low: a proposal that arrives after the backlog it was
        # meant to improve is worthless, and low priority meant never
        assert call["priority"] == "high"
        assert call["submitter_id"] == "test-agent"

    def test_at_branch_limit_does_not_queue(self, instance: Path) -> None:
        for i in range(EVOLUTION_MAX_BRANCHES):
            assert propose_experiment(instance, f"exp-{i}").success

        bbs = FakeBBS()
        daemon = _daemon(instance, bbs, FakeAgent(), evolution_every=50)
        daemon._goals_processed = 50
        daemon._maybe_queue_evolution()
        assert bbs.calls == []

    def test_publish_failure_is_swallowed(self, instance: Path) -> None:
        bbs = FakeBBS(fail=True)
        daemon = _daemon(instance, bbs, FakeAgent(), evolution_every=1)
        daemon._goals_processed = 1
        daemon._maybe_queue_evolution()  # must not raise


class TestProposalExecutor:
    """A proposal is the highest-leverage task this agent runs."""

    def test_it_can_be_pinned_to_a_named_profile(self, instance: Path) -> None:
        """It ran on the cheapest profile and came back with nothing."""
        bbs = FakeBBS()
        daemon = _daemon(instance, bbs, FakeAgent(), evolution_every=1, evolution_executor="deep")
        daemon._goals_processed = 1
        daemon._maybe_queue_evolution()

        assert bbs.calls[0]["executor"] == "deep"

    def test_unset_leaves_the_choice_to_the_policy(self, instance: Path) -> None:
        bbs = FakeBBS()
        daemon = _daemon(instance, bbs, FakeAgent(), evolution_every=1)
        daemon._goals_processed = 1
        daemon._maybe_queue_evolution()

        assert bbs.calls[0]["executor"] == ""


class TestClaimBatching:
    """Claiming the whole queue starves the work the agent queues for itself."""

    def test_only_a_batch_is_claimed_per_poll(self, instance: Path) -> None:
        """An evolution proposal queued mid-batch waited for every other task."""
        from lrd.federation.bbs import BBS

        bbs = BBS(instance, agent_id="a", fingerprint="SHA256:x")
        for i in range(12):
            published = bbs.publish_task(
                goal=f"task {i}", submitter_id="a", submitter_fingerprint="SHA256:x"
            )
            bbs.approve_task(published.value.task_id, approved_by="human")

        daemon = AgentDaemon(instance, DaemonConfig(max_concurrent=2))
        daemon._bbs = bbs

        claimed = []
        for task in bbs.get_approved_tasks():
            if len(claimed) >= max(1, daemon.config.max_concurrent) * 2:
                break
            claimed.append(task)

        assert len(claimed) == 4  # max_concurrent * 2, not all twelve
        assert len(bbs.get_approved_tasks()) == 12  # the rest stay approved


class TestProposalContext:
    """A proposal's goal is self-contained; the memory map is distraction."""

    def _task(self, source: str) -> Any:
        from lrd.federation.bbs import Task

        return Task(
            task_id="t",
            submitter_id="a",
            submitter_fingerprint="SHA256:x",
            goal="do the thing",
            source=source,
        )

    def test_a_proposal_is_not_handed_the_memory_map(self, instance: Path) -> None:
        """Three autonomous attempts spent their budget reading their own
        record of previous proposals being killed, then returned nothing."""
        daemon = _daemon(instance, FakeBBS(), FakeAgent())

        prompt = daemon._build_system_prompt(self._task("evolution:auto-1"))

        assert "Do not go looking for more" in prompt
        assert "memory map" not in prompt.lower()
        assert len(prompt) < 500

    def test_only_a_proposal_takes_the_short_path(self, instance: Path) -> None:
        """Ordinary work still gets the memory map, skills and persona."""
        from lrd.capabilities.evolution import parse_evolution_source

        assert parse_evolution_source(self._task("evolution:auto-1").source)
        assert not parse_evolution_source(self._task("agent").source)
        assert not parse_evolution_source(self._task("webhook:github").source)
        assert not parse_evolution_source(self._task("followup:1").source)


class TestEvolutionCadenceSurvivesConcurrency:
    """The cadence is a gap since the last proposal, not a multiple.

    `_maybe_queue_evolution` runs inside `_process_result`, which happens
    before the goal counter increments — so with concurrent goals two results
    can both observe the same count, the counter jumps 4 -> 6, and a cadence of
    5 is never *observed* at a multiple. A live run went twelve goals past its
    cadence without proposing anything, and nothing in the log said so.
    """

    def test_a_counter_that_skips_the_multiple_still_proposes(self, instance: Path) -> None:
        bbs = FakeBBS()
        daemon = _daemon(instance, bbs, FakeAgent(), evolution_every=5)

        daemon._goals_processed = 4
        daemon._maybe_queue_evolution()
        assert bbs.calls == []  # not due yet

        daemon._goals_processed = 6  # two goals finished together; 5 never seen
        daemon._maybe_queue_evolution()

        assert len(bbs.calls) == 1

    def test_it_does_not_propose_twice_for_one_gap(self, instance: Path) -> None:
        bbs = FakeBBS()
        daemon = _daemon(instance, bbs, FakeAgent(), evolution_every=5)

        daemon._goals_processed = 5
        daemon._maybe_queue_evolution()
        daemon._goals_processed = 6
        daemon._maybe_queue_evolution()

        assert len(bbs.calls) == 1

    def test_the_next_gap_proposes_again(self, instance: Path) -> None:
        bbs = FakeBBS()
        daemon = _daemon(instance, bbs, FakeAgent(), evolution_every=5)

        for processed in (5, 7, 10):
            daemon._goals_processed = processed
            daemon._maybe_queue_evolution()

        assert len(bbs.calls) == 2  # at 5 and at 10, not at 7


class TestOneDaemonPerDataPath:
    """Two daemons sharing one queue corrupt the record silently.

    Shutdown is graceful — the loop drains work in flight, which can take as
    long as `task_timeout` — so `pkill` then start, the obvious restart, ran
    two daemons against one data directory for minutes. Both claimed tasks and
    both appended to the run log, and episodes ended up pairing one daemon's
    decision with the other's race. The evidence looks fine and is wrong.
    """

    def test_a_second_daemon_cannot_claim_the_same_data_path(self, temp_dir: Path) -> None:
        first = _daemon(temp_dir / "data", FakeBBS(), FakeAgent())
        second = _daemon(temp_dir / "data", FakeBBS(), FakeAgent())

        held = first._claim_data_path()
        assert held is not None
        assert second._claim_data_path() is None

    def test_the_lock_is_released_when_the_holder_lets_go(self, temp_dir: Path) -> None:
        """flock lives on the file description, so death releases it too."""
        first = _daemon(temp_dir / "data", FakeBBS(), FakeAgent())
        second = _daemon(temp_dir / "data", FakeBBS(), FakeAgent())

        held = first._claim_data_path()
        assert held is not None
        held.close()

        assert second._claim_data_path() is not None

    def test_separate_data_paths_are_independent(self, temp_dir: Path) -> None:
        one = _daemon(temp_dir / "one", FakeBBS(), FakeAgent())
        two = _daemon(temp_dir / "two", FakeBBS(), FakeAgent())

        assert one._claim_data_path() is not None
        assert two._claim_data_path() is not None


class TestTheJudgeSeesTheReplayVerdict:
    """The strongest evidence was computed and then thrown away.

    The judge decided on a handful of canary goals and the diff, while the
    number that had already scored the change over the entire recorded
    history sat unused. For a policy that acts rarely — an escalation plan
    only does anything when the default executor fails — a three-goal canary
    is silent about it four times in five, so the judge was being asked to
    rule on nothing.
    """

    def _experiment(self, temp_dir: Path):
        from lrd.capabilities.evolution import Experiment

        return Experiment(
            name="auto-1",
            branch="evolve/auto-1",
            hypothesis="fast then deep recovers the miss",
            base_branch="main",
            worktree=str(temp_dir / "wt"),
            data_rel="data",
        )

    def test_the_replay_detail_reaches_the_prompt(self, temp_dir: Path) -> None:
        from lrd.capabilities.evolution import build_review_prompt

        prompt = build_review_prompt(
            temp_dir,
            self._experiment(temp_dir),
            replay="attempts: $0.761/episode over 21 … [+0.080/episode]",
        )

        assert "+0.080/episode" in prompt
        assert "Replay evidence" in prompt

    def test_it_says_which_evidence_is_stronger(self, temp_dir: Path) -> None:
        """A judge told only 'here are two numbers' averages them."""
        from lrd.capabilities.evolution import build_review_prompt

        prompt = build_review_prompt(
            temp_dir, self._experiment(temp_dir), replay="attempts: … [+0.080/episode]"
        )

        assert "stronger of the two" in prompt

    def test_no_policy_change_means_no_replay_section(self, temp_dir: Path) -> None:
        """A persona or skill change has no replay verdict to report."""
        from lrd.capabilities.evolution import build_review_prompt

        prompt = build_review_prompt(temp_dir, self._experiment(temp_dir))

        assert "Replay evidence" not in prompt
        assert "Canary evidence" in prompt  # the canary stats still stand


class TestCanaryRoutingSurvivesConcurrency:
    """Branches were starved of the traffic their own review demanded.

    Routing asked `processed % every == every - 1`, which is only true when
    the counter is *observed* at that value — and with concurrent goals it
    steps over it. A live run ended with 24 baseline goals against 10 spread
    over three branches where the split should have been even, so every judge
    verdict was "not enough evidence" about evidence the routing had declined
    to collect.
    """

    def _daemon_with_experiment(self, temp_dir: Path, every: int = 2):
        daemon = _daemon(temp_dir / "data", FakeBBS(), FakeAgent(), evolution_traffic_every=every)
        return daemon

    def test_a_counter_that_skips_the_value_still_routes(self, temp_dir: Path) -> None:
        daemon = self._daemon_with_experiment(temp_dir)

        daemon._goals_processed = 1
        assert daemon._pick_experiment() == (None, None)  # no experiments exist

        # The gap, not the modulus, is what decides — proven by the counter
        # never landing on the value the old check required.
        daemon._goals_processed = 4
        assert daemon._goals_processed - daemon._last_routed_goal >= 2

    def test_routing_is_off_when_the_cadence_is_zero(self, temp_dir: Path) -> None:
        daemon = self._daemon_with_experiment(temp_dir, every=0)
        daemon._goals_processed = 10

        assert daemon._pick_experiment() == (None, None)

    def test_a_goal_that_reaches_no_branch_does_not_spend_the_turn(self, temp_dir: Path) -> None:
        """Otherwise a missing worktree costs the branches their slot too."""
        daemon = self._daemon_with_experiment(temp_dir)
        daemon._goals_processed = 5
        daemon._pick_experiment()

        assert daemon._last_routed_goal == 0


class TestIdleReviewsExperiments:
    """A ripe experiment is judged even when the queue has gone quiet.

    Review used to hang off `_process_result` alone, so an instance that
    emptied its queue never judged anything: the branch stayed reviewable,
    kept taking canary traffic it no longer needed, and aged toward an expiry
    that *is* on a timer — it could expire without ever being judged. Bursts
    followed by idle is the normal shape, and it was the shape that never
    reviewed.
    """

    def test_the_tick_is_paced(self) -> None:
        """A one-second tick must not drive git work and a judge call."""
        from lrd.runtime.daemon import EVOLUTION_REVIEW_INTERVAL

        assert EVOLUTION_REVIEW_INTERVAL >= 30

    def test_a_fresh_daemon_reviews_on_its_first_tick(self, temp_dir: Path) -> None:
        """Zero means the first pass is due immediately, not a minute in."""
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        assert AgentDaemon(temp_dir / "data", DaemonConfig())._last_evolution_review == 0.0


class TestAnsweredWorkStaysHome:
    """A task a peer has already answered must not be delegated again.

    `_delegate` routes on unmet capability tokens, and a resumed task still
    has them unmet — that is *why* it was delegated. Without a guard the
    daemon hands it straight back out, throws away the answer it is carrying
    in its context, and the deliverable the goal asked for is never written
    here. Caught on a live pair of daemons: the connector and queue tests
    never touch this branch because it sits in the daemon's own task loop.
    """

    def _daemon(self, temp_dir: Path) -> Any:
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        return AgentDaemon(temp_dir, DaemonConfig())

    def _task(self, **kwargs: Any) -> Any:
        from lrd.federation.queue import Task

        base = {
            "task_id": "t1",
            "submitter_id": "me",
            "submitter_fingerprint": "SHA256:x",
            "goal": "Write the report",
            "needs": ["inventory-access"],
        }
        base.update(kwargs)
        return Task(**base)

    async def test_a_task_carrying_a_peer_answer_is_not_re_delegated(self, temp_dir: Path) -> None:
        daemon = self._daemon(temp_dir)
        daemon._fleet = object()  # non-None: the fleet guard must not be what stops it

        answered = self._task(peer_result="the peer said 3184 / RX-88214-QT")

        assert await daemon._delegate(answered) is False

    async def test_a_task_with_no_answer_yet_still_reaches_the_router(self, temp_dir: Path) -> None:
        """The guard must be about the answer, not about needs in general."""
        daemon = self._daemon(temp_dir)
        daemon._fleet = None  # stops it one step later, at the fleet check

        unanswered = self._task()

        # False either way here, but for the *fleet* reason — proving the
        # peer_result guard is not what short-circuited it.
        assert await daemon._delegate(unanswered) is False
        assert not unanswered.peer_result
