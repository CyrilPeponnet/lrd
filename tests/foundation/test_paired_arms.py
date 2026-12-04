"""Both arms run the same goal, or the comparison measures task difficulty.

`_pick_experiment` routed every Nth goal to a branch and the rest to
baseline, so the two arms ran **different tasks**. The gate then divided tool
calls by goal count on each side and subtracted, which estimates the
difference in difficulty between two samples plus whatever the change did,
with no way to tell them apart. Re-analysed paired, three experiments that
appeared to converge on −14…−17% have effects of −1.4%, −2.9% and **+10.2%**,
every interval straddling zero.

So a paired goal runs on the baseline harness and on each active experiment
at the same time, one worktree each. There is no judge and no winner: the
baseline is always what the task delivers, and the experiment arm exists only
to be counted.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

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
    return AgentDaemon(data, DaemonConfig(enable_evolution=True))


def _task(source: str = "agent"):
    from lrd.federation.queue import Task

    return Task(
        task_id="t-1", submitter_id="a", submitter_fingerprint="f", goal="do it", source=source
    )


def _experiment(daemon, tmp_path: Path, name: str = "auto-1"):
    from lrd.capabilities.evolution import Experiment, save_experiments

    worktree = tmp_path / "wt"
    (worktree / "data" / "skills").mkdir(parents=True)
    save_experiments(
        daemon.data_path,
        {
            name: Experiment(
                name=name,
                branch=f"evolve/{name}",
                base_branch="main",
                worktree=str(worktree),
                data_rel="data",
                hypothesis="h",
            )
        },
    )


class TestWhenAGoalIsPaired:
    def test_not_without_an_experiment_to_pair_against(self, daemon) -> None:
        assert daemon._paired_arms_wanted(_task(), []) is False

    def test_yes_with_one(self, daemon, tmp_path: Path) -> None:
        _experiment(daemon, tmp_path)
        assert daemon._paired_arms_wanted(_task(), []) is True

    def test_never_alongside_a_profile_tournament(self, daemon, tmp_path: Path) -> None:
        """One races executors and one compares harnesses; a single task
        cannot be the evidence for both without confounding them."""
        _experiment(daemon, tmp_path)
        assert daemon._paired_arms_wanted(_task(), ["fast", "base"]) is False

    def test_never_for_the_instance_s_own_system_work(self, daemon, tmp_path: Path) -> None:
        _experiment(daemon, tmp_path)
        assert daemon._paired_arms_wanted(_task("evolution:auto-1"), []) is False
        assert daemon._paired_arms_wanted(_task("maintenance:dream"), []) is False

    def test_an_experiment_awaiting_a_human_takes_no_traffic(self, daemon, tmp_path: Path) -> None:
        from lrd.capabilities.evolution import load_experiments, save_experiments

        _experiment(daemon, tmp_path)
        exps = load_experiments(daemon.data_path)
        exps["auto-1"].verdict = "merge"
        save_experiments(daemon.data_path, exps)
        assert daemon._paired_arms_wanted(_task(), []) is False

    def test_turning_it_off_restores_the_old_route(self, tmp_path: Path) -> None:
        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = tmp_path / "d"
        data.mkdir(parents=True)
        save_agent(create_agent(name="a-01", data_path=data), data / "agent.md")
        BBS(data, "a-01", "SHA256:x")
        d = AgentDaemon(data, DaemonConfig(enable_evolution=True, evolution_paired=False))
        _experiment(d, tmp_path)
        assert d._paired_arms_wanted(_task(), []) is False


class TestTheArmsAreCountedAgainstOneTask:
    async def test_the_experiment_arm_accrues_its_own_evidence(
        self, daemon, tmp_path: Path
    ) -> None:
        from lrd.capabilities.evolution import load_experiments
        from lrd.engine.base import ExecutorResult
        from lrd.engine.evaluator import Evaluation

        _experiment(daemon, tmp_path)
        arm = ExecutorResult(
            task_id="t-1",
            outcome="success",
            summary="done",
            metadata={"gate": {"passed": True}, "usage": {"tool_calls": 7}},
        )
        await daemon._record_arm(
            _task(),
            "auto-1",
            arm,
            Evaluation(task_id="t-1", outcome_assessment="", quality=0.9, goal_met=True),
        )

        exp = load_experiments(daemon.data_path)["auto-1"]
        assert exp.goals == 1
        assert exp.verified_passes == 1
        assert exp.tool_calls == 7

    async def test_an_arm_writes_no_memory_and_queues_no_goals(
        self, daemon, tmp_path: Path
    ) -> None:
        """A branch under test must not change the instance testing it."""
        from lrd.engine.base import ExecutorResult

        _experiment(daemon, tmp_path)
        before = sorted(p.name for p in (daemon.data_path / "memory").rglob("*.md"))

        with patch.object(daemon, "_process_result", AsyncMock()) as full:
            await daemon._record_arm(
                _task(),
                "auto-1",
                ExecutorResult(task_id="t-1", outcome="success", summary="done"),
                None,
            )
        full.assert_not_called()
        assert sorted(p.name for p in (daemon.data_path / "memory").rglob("*.md")) == before

    async def test_a_failed_arm_is_counted_as_one(self, daemon, tmp_path: Path) -> None:
        from lrd.capabilities.evolution import load_experiments
        from lrd.engine.base import ExecutorResult

        _experiment(daemon, tmp_path)
        await daemon._record_arm(
            _task(),
            "auto-1",
            ExecutorResult(
                task_id="t-1",
                outcome="failure",
                summary="broke",
                metadata={"gate": {"passed": False}, "usage": {"tool_calls": 30}},
            ),
            None,
        )
        exp = load_experiments(daemon.data_path)["auto-1"]
        assert exp.goals == 1 and exp.verified_passes == 0 and exp.tool_calls == 30

    async def test_it_is_audited_so_a_pair_can_be_reconstructed(
        self, daemon, tmp_path: Path
    ) -> None:
        from lrd.engine.base import ExecutorResult
        from lrd.runtime.audit import read_events

        _experiment(daemon, tmp_path)
        await daemon._record_arm(
            _task(),
            "auto-1",
            ExecutorResult(
                task_id="t-1",
                outcome="success",
                summary="ok",
                metadata={"gate": {"passed": True}, "usage": {"tool_calls": 5}},
            ),
            None,
        )
        [event] = read_events(daemon.data_path, "paired_arm")
        assert event["task_id"] == "t-1"
        assert event["harness"] == "auto-1"
        assert event["tool_calls"] == 5


class TestTheJudgeSeesThePairing:
    """Pairing collected and never computed buys bias correction and throws
    away the precision.

    `stats()` handed the judge two means, so a judge reviewing a *paired*
    experiment reasoned about it as though the arms were independent — and
    said so. Measured on the known-good-skill run: shown +14% against a 10%
    floor it answered "it **may be** a real effect" and returned `continue`,
    while the paired interval was [+4.0%, +24.5%] and the answer was "it is,
    and it is worse".

    The pairs come from the `paired_arm` audit events, not the experiment's
    running totals: a pair is the unit and a total cannot be un-summed — and
    the totals die with the record when a branch is reaped.
    """

    async def _record(self, daemon, pairs: list[tuple[int, int]]) -> None:
        from lrd.engine.base import ExecutorResult
        from lrd.federation.queue import Task

        for i, (b, a) in enumerate(pairs):
            tid = f"t-{i}"
            daemon._audit.log("outcome", tid, usage={"tool_calls": b})
            await daemon._record_arm(
                Task(
                    task_id=tid,
                    submitter_id="a",
                    submitter_fingerprint="f",
                    goal="g",
                    source="agent",
                ),
                "auto-1",
                ExecutorResult(
                    task_id=tid,
                    outcome="success",
                    summary="",
                    metadata={"gate": {"passed": True}, "usage": {"tool_calls": a}},
                ),
                None,
            )

    async def test_a_real_difference_is_reported_as_one(self, daemon, tmp_path: Path) -> None:
        from lrd.capabilities.evolution import paired_effect

        _experiment(daemon, tmp_path)
        await self._record(daemon, [(10, 12)] * 20)  # +20% on every pair

        effect = paired_effect(daemon.data_path, "auto-1")
        assert effect["pairs"] == 20
        assert effect["excludes_zero"] is True
        assert effect["direction"] == "worse"
        assert 15 < effect["tool_calls_pct"] < 25

    async def test_noise_is_reported_as_no_result(self, daemon, tmp_path: Path) -> None:
        _experiment(daemon, tmp_path)
        # Symmetric: the same goal costs more as often as it costs less.
        await self._record(daemon, [(10, 13), (10, 8)] * 12)

        from lrd.capabilities.evolution import paired_effect

        assert paired_effect(daemon.data_path, "auto-1")["excludes_zero"] is False

    async def test_too_few_pairs_says_nothing_rather_than_something(
        self, daemon, tmp_path: Path
    ) -> None:
        from lrd.capabilities.evolution import paired_effect

        _experiment(daemon, tmp_path)
        await self._record(daemon, [(10, 20), (10, 20)])
        assert paired_effect(daemon.data_path, "auto-1") is None

    async def test_an_improvement_reads_as_better(self, daemon, tmp_path: Path) -> None:
        from lrd.capabilities.evolution import paired_effect

        _experiment(daemon, tmp_path)
        await self._record(daemon, [(20, 14)] * 20)
        effect = paired_effect(daemon.data_path, "auto-1")
        assert effect["direction"] == "better" and effect["excludes_zero"]

    async def test_correctness_is_paired_too(self, daemon, tmp_path: Path) -> None:
        """Verified rates near 100% hide a correctness change; the tasks only
        one arm passed show it."""
        from lrd.capabilities.evolution import paired_effect
        from lrd.engine.base import ExecutorResult
        from lrd.federation.queue import Task

        _experiment(daemon, tmp_path)
        # 6 tasks only the branch passed, 1 only the baseline passed, 13 both.
        for i in range(20):
            tid = f"t-{i}"
            base_ok, arm_ok = (False, True) if i < 6 else (True, False) if i == 6 else (True, True)
            daemon._audit.log("outcome", tid, verified=base_ok, usage={"tool_calls": 10})
            await daemon._record_arm(
                Task(
                    task_id=tid,
                    submitter_id="a",
                    submitter_fingerprint="f",
                    goal="g",
                    source="agent",
                ),
                "auto-1",
                ExecutorResult(
                    task_id=tid,
                    outcome="success",
                    summary="",
                    metadata={"gate": {"passed": arm_ok}, "usage": {"tool_calls": 11}},
                ),
                None,
            )
        effect = paired_effect(daemon.data_path, "auto-1")
        assert effect["verified_pairs"] == 20
        assert effect["verified_branch_only"] == 6
        assert effect["verified_baseline_only"] == 1
        assert effect["verified_p"] == 0.125

    async def test_the_prompt_leads_with_it(self, daemon, tmp_path: Path) -> None:
        """A number the judge reads after two means is a number it has
        already made its mind up about."""
        from lrd.capabilities.evolution import _paired_text

        _experiment(daemon, tmp_path)
        await self._record(daemon, [(10, 12)] * 20)
        text = _paired_text(daemon.data_path, "auto-1")
        assert "excludes zero" in text and "pairs" in text

    async def test_an_experiment_with_no_pairs_is_told_the_evidence_is_weaker(
        self, daemon, tmp_path: Path
    ) -> None:
        from lrd.capabilities.evolution import _paired_text

        _experiment(daemon, tmp_path)
        text = _paired_text(daemon.data_path, "auto-1")
        assert "weaker evidence than it looks" in text


class TestTheIntervalSurvivesBeingLookedAt:
    """A review re-reads the paired interval every interval once a branch is
    ripe. Five looks at a fixed 95% interval are not a 95% interval: a change
    read "continue" at 47 pairs and "merge" at 94."""

    def test_it_costs_the_published_width_at_the_target(self) -> None:
        import math

        from lrd.capabilities.evolution import _cs_radius

        # Waudby-Smith et al.'s normal-mixture boundary at alpha 0.05, tuned
        # to n0, is 1.549x the fixed interval there (computed in the methods
        # review and here).
        assert round(_cs_radius(1.0, 47, n0=47) * math.sqrt(47) / 1.96, 3) == 1.549

    def test_it_is_wider_than_a_fixed_interval_at_every_n(self) -> None:
        import math

        from lrd.capabilities.evolution import _cs_radius

        for n in (10, 47, 94, 500):
            assert _cs_radius(1.0, n, n0=47) > 1.96 / math.sqrt(n)

    def test_repeated_looks_at_noise_rarely_call_it(self) -> None:
        """Simulated null: twenty looks per run, 400 runs. A fixed interval
        called a difference in far more than 5% of runs; the sequence must
        stay near or under it."""
        import math
        import random
        import statistics as st

        from lrd.capabilities.evolution import _cs_radius

        rng = random.Random(7)
        fixed = seq = 0
        for _ in range(400):
            xs: list[float] = []
            hit_fixed = hit_seq = False
            for _look in range(1, 21):
                xs += [rng.gauss(0, 1) for _ in range(10)]
                m, sd, n = st.mean(xs), st.stdev(xs), len(xs)
                hit_fixed |= abs(m) > 1.96 * sd / math.sqrt(n)
                hit_seq |= abs(m) > _cs_radius(sd, n, n0=47)
            fixed += hit_fixed
            seq += hit_seq
        assert fixed / 400 > 0.15  # the problem is real
        assert seq / 400 <= 0.06  # and this answers it


class TestAnExperimentThatCannotWinIsStopped:
    """Merge needs the interval off zero on the good side, kill on the bad
    side. One sitting on zero did neither: a slot checker ran 225 pairs at
    +7.3% [-0.0, +15.1], 10 vs 6 on correctness, `continue` every time, and the
    one-branch slot stayed taken all night."""

    @staticmethod
    def _effect(lo: float, pairs: int = 60, b_only: int = 3, base_only: int = 3, p=None):
        return {
            "pairs": pairs,
            "cs95_pct": [lo, lo + 15],
            "tool_calls_pct": lo + 7.5,
            "verified_branch_only": b_only,
            "verified_baseline_only": base_only,
            "verified_p": p,
        }

    def test_the_overnight_dud_is_futile(self) -> None:
        from lrd.capabilities.evolution import futile

        assert futile(self._effect(-0.0, pairs=225, b_only=10, base_only=6, p=0.4545))

    def test_a_small_real_gain_is_not(self) -> None:
        """b4's terminating submit: -2.6%, merged and confirmed. Its interval
        reached past the worthwhile bar, so it must survive."""
        from lrd.capabilities.evolution import futile

        e = self._effect(-3.8, pairs=94)
        e["tool_calls_pct"] = -2.6
        assert futile(e) is None

    def test_too_few_pairs_is_never_futile(self) -> None:
        from lrd.capabilities.evolution import futile

        assert futile(self._effect(0.0, pairs=20)) is None

    def test_an_estimate_near_zero_stops_after_two_samples(self) -> None:
        """-0.6% at 62 pairs with an interval still reaching -9.8%: the first
        clause would have needed ~1000 pairs."""
        from lrd.capabilities.evolution import futile

        e = self._effect(-9.8, pairs=94)
        e["tool_calls_pct"] = -0.6
        assert futile(e)
        e["pairs"] = 62
        assert futile(e) is None  # one sample is not enough to call it

    def test_the_small_real_gain_still_survives_two_samples(self) -> None:
        from lrd.capabilities.evolution import futile

        e = self._effect(-3.8, pairs=94)
        e["tool_calls_pct"] = -2.6
        assert futile(e) is None

    def test_a_correctness_gain_keeps_it_alive(self) -> None:
        from lrd.capabilities.evolution import futile

        assert futile(self._effect(+2.0, b_only=9, base_only=1, p=0.02)) is None


class TestAFreedSlotIsFilledAtOnce:
    """Waiting for the fifteen-goal cadence after a verdict left an instance
    with nothing under test for up to half an hour per cycle."""

    def test_a_proposal_does_not_wait_for_the_cadence(self, daemon, monkeypatch) -> None:
        import lrd.capabilities.evolution as evo

        monkeypatch.setattr(evo, "harness_is_tracked", lambda _p: True)
        queued: list[str] = []
        monkeypatch.setattr(daemon._bbs, "publish_task", lambda **kw: queued.append(kw["source"]))
        daemon.config.evolution_every = 15
        daemon._goals_processed = 20
        daemon._last_evolution_goal = 15  # five goals since the last one

        daemon._maybe_queue_evolution()
        assert queued == []  # not due, nothing freed

        daemon._slot_freed = True
        daemon._maybe_queue_evolution()
        assert len(queued) == 1 and not daemon._slot_freed


class TestAPairIsThePairItClaims:
    """Every arm records the commit of the harness it ran (Harness² fingerprints
    every rollout the same way). An arm from an earlier commit measured a
    harness that no longer exists, and a second event for one task used to
    overwrite the first in silence."""

    def _arm(self, daemon, tid: str, calls: int, sha: str = "") -> None:
        daemon._audit.log("outcome", tid, usage={"tool_calls": 10}, verified=True)
        daemon._audit.log(
            "paired_arm", tid, harness="auto-1", verified=True, tool_calls=calls, harness_sha=sha
        )

    def test_arms_from_an_earlier_commit_are_left_out(self, daemon) -> None:
        from lrd.capabilities.evolution import paired_effect

        for i in range(4):
            self._arm(daemon, f"old-{i}", 30, sha="aaa")
        for i in range(4):
            self._arm(daemon, f"new-{i}", 10 + i % 2, sha="bbb")
        effect = paired_effect(daemon.data_path, "auto-1")
        assert effect["pairs"] == 4 and effect["stale_arms"] == 4
        assert abs(effect["tool_calls_pct"]) < 10

    def test_a_second_arm_for_one_task_is_counted_not_used(self, daemon) -> None:
        from lrd.capabilities.evolution import paired_effect

        for i in range(3):
            self._arm(daemon, f"t-{i}", 10)
        self._arm(daemon, "t-0", 99)
        effect = paired_effect(daemon.data_path, "auto-1")
        assert effect["pairs"] == 3 and effect["duplicate_arms"] == 1
        assert abs(effect["tool_calls_pct"]) < 1

    def test_events_from_before_the_field_are_kept(self, daemon) -> None:
        from lrd.capabilities.evolution import paired_effect

        for i in range(3):
            self._arm(daemon, f"t-{i}", 10)
        self._arm(daemon, "t-3", 10, sha="ccc")
        assert paired_effect(daemon.data_path, "auto-1")["pairs"] == 4

    async def test_the_arm_logs_the_commit_it_ran(self, daemon) -> None:
        from lrd.engine.base import ExecutorResult
        from lrd.runtime.audit import read_events

        await daemon._record_arm(
            _task(),
            "auto-1",
            ExecutorResult(
                task_id="t-1",
                outcome="success",
                summary="",
                metadata={"gate": {"passed": True}, "harness_sha": "abc123"},
            ),
            None,
        )
        [event] = read_events(daemon.data_path, "paired_arm")
        assert event["harness_sha"] == "abc123"


class TestAProposalIsCheckedBeforeItTakesTraffic:
    def test_the_proposal_carries_the_harness_check_as_its_verifier(
        self, daemon, monkeypatch
    ) -> None:
        import lrd.capabilities.evolution as evo

        monkeypatch.setattr(evo, "harness_is_tracked", lambda _p: True)
        queued: list[dict] = []
        monkeypatch.setattr(daemon._bbs, "publish_task", lambda **kw: queued.append(kw))
        daemon.config.evolution_every = 1
        daemon._goals_processed = 1
        daemon._maybe_queue_evolution()
        (task,) = queued
        name = task["source"].removeprefix("evolution:")
        assert task["verifier"] == f"lrd evolution check {name}"
        assert f"lrd evolution check {name}" in task["goal"]
