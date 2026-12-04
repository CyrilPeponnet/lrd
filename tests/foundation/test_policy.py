"""The decision seam and its replay gate — the inner loop of self-improvement."""

from pathlib import Path
from typing import Any

import pytest

from lrd.runtime import replay
from lrd.runtime.policy import Policy, PolicyRunner, load_policy


def write_policy(data_path: Path, body: str) -> Path:
    path = data_path / "policies" / "policy.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("from lrd.runtime.policy import Policy as Base\n\n\n" + body)
    return path


class TestDefaultPolicy:
    """The default must be exactly what LRD did before policies existed."""

    def test_requested_profiles_are_raced(self) -> None:
        assert Policy().competitors({"requested": ["fast", "deep"]}) == ["fast", "deep"]

    def test_nothing_requested_means_no_race(self) -> None:
        assert Policy().competitors({"requested": [], "profiles": ["a", "b"]}) == []

    def test_a_policy_is_never_asked_to_explore(self) -> None:
        """Exploration belongs to the daemon — see TestExplorationIsReserved.

        A policy scored on episodes it also decides whether to record can
        raise its own score by recording nothing.
        """
        assert Policy().competitors({"profiles": ["a", "b"], "explore_every": 1}) == []


class TestLoading:
    def test_no_file_means_the_default(self, temp_dir: Path) -> None:
        policy, source = load_policy(temp_dir)
        assert source == "default" and type(policy) is Policy

    def test_an_instance_policy_is_loaded(self, temp_dir: Path) -> None:
        write_policy(
            temp_dir,
            "class Policy(Base):\n    def competitors(self, context):\n        return ['a', 'b']\n",
        )
        policy, source = load_policy(temp_dir)
        assert source.endswith("policy.py")
        assert policy.competitors({}) == ["a", "b"]

    def test_a_broken_file_does_not_stop_the_daemon(self, temp_dir: Path) -> None:
        """An instance that cannot even be imported still runs, on the default."""
        write_policy(temp_dir, "this is not python(")
        policy, source = load_policy(temp_dir)
        assert source == "default" and type(policy) is Policy

    def test_a_file_without_a_policy_class_is_ignored(self, temp_dir: Path) -> None:
        write_policy(temp_dir, "VALUE = 1\n")
        assert load_policy(temp_dir)[1] == "default"


class TestGuarding:
    """A bad policy costs a bad choice, never a broken run."""

    def _runner(self, decide: Any) -> PolicyRunner:
        class Custom(Policy):
            competitors = decide

        return PolicyRunner(policy=Custom(), source="test")

    def test_an_exception_falls_back_to_the_default(self) -> None:
        def boom(self, context):  # noqa: ARG001
            raise RuntimeError("bad policy")

        runner = self._runner(boom)
        assert runner.decide("competitors", {"requested": ["a", "b"]}) == ["a", "b"]
        assert runner.decisions[-1].fallback
        assert "RuntimeError" in runner.decisions[-1].detail

    def test_a_rejected_answer_falls_back(self) -> None:
        runner = self._runner(lambda self, context: "not a list")
        chosen = runner.decide(
            "competitors",
            {"requested": ["a", "b"]},
            validate=lambda v: v if isinstance(v, list) else None,
        )
        assert chosen == ["a", "b"] and runner.decisions[-1].fallback

    def test_a_good_answer_is_kept_and_recorded(self) -> None:
        runner = self._runner(lambda self, context: ["x"])
        assert runner.decide("competitors", {"goal": "g"}) == ["x"]
        decision = runner.decisions[-1]
        assert not decision.fallback
        assert decision.context == {"goal": "g"} and decision.choice == ["x"]

    def test_decisions_reach_the_audit_log(self, temp_dir: Path) -> None:
        from lrd.runtime.audit import AuditLog, read_events

        runner = PolicyRunner(audit=AuditLog(temp_dir))
        runner.decide("competitors", {"requested": ["a", "b"]}, task_id="t-1")

        (event,) = read_events(temp_dir, "decision")
        assert event["point"] == "competitors"
        assert event["context"] == {"requested": ["a", "b"]}
        assert event["choice"] == ["a", "b"]


class TestEpisodes:
    """Replay reads the tape the runner wrote, joined to what actually ran."""

    def _history(self, data_path: Path, costs: dict[str, float], delivered: list[str]) -> None:
        from lrd.runtime.audit import AuditLog

        log = AuditLog(data_path)
        log.log(
            "decision",
            "t-1",
            point="competitors",
            context={"goal": "ship it", "requested": list(costs), "default_profile": "deep"},
            choice=list(costs),
        )
        log.log(
            "tournament",
            "t-1",
            winner=delivered[0] if delivered else "",
            candidates=[
                {
                    "profile": name,
                    "outcome": "success" if name in delivered else "failure",
                    "usage": {"cost_usd": cost},
                }
                for name, cost in costs.items()
            ],
        )

    def test_an_episode_is_rebuilt_from_the_log(self, temp_dir: Path) -> None:
        self._history(temp_dir, {"fast": 0.01, "deep": 0.09}, delivered=["fast", "deep"])

        (episode,) = replay.episodes(temp_dir)
        assert episode.task_id == "t-1"
        assert set(episode.options) == {"fast", "deep"}
        assert episode.options["fast"].delivered and episode.options["fast"].cost == 0.01

    def test_a_race_of_one_is_nothing_to_choose_between(self, temp_dir: Path) -> None:
        self._history(temp_dir, {"deep": 0.09}, delivered=["deep"])
        assert replay.episodes(temp_dir) == []

    def test_cheaper_delivery_scores_higher(self, temp_dir: Path) -> None:
        """The whole point: same result, less spend."""
        self._history(temp_dir, {"fast": 0.01, "deep": 0.09}, delivered=["fast", "deep"])
        (episode,) = replay.episodes(temp_dir)

        both = episode.value(["fast", "deep"])
        cheap = episode.value(["fast"])
        assert cheap is not None and both is not None and cheap > both

    def test_choosing_the_loser_loses_delivery(self, temp_dir: Path) -> None:
        self._history(temp_dir, {"fast": 0.01, "deep": 0.09}, delivered=["deep"])
        (episode,) = replay.episodes(temp_dir)

        assert episode.value(["fast"]) < episode.value(["deep"])

    def test_not_racing_is_scored_as_the_default_running_alone(self, temp_dir: Path) -> None:
        self._history(temp_dir, {"fast": 0.01, "deep": 0.09}, delivered=["fast", "deep"])
        (episode,) = replay.episodes(temp_dir)

        assert episode.value([]) == episode.value(["deep"])  # default_profile is deep

    def test_an_unrecorded_profile_is_unscorable(self, temp_dir: Path) -> None:
        """Replay refuses to guess about roads never taken."""
        self._history(temp_dir, {"fast": 0.01, "deep": 0.09}, delivered=["deep"])
        (episode,) = replay.episodes(temp_dir)

        assert episode.value(["never-ran"]) is None

    def test_an_unpriced_executor_is_free_and_the_report_says_so(self, temp_dir: Path) -> None:
        """It *does* look free, because it is — the warning is what keeps that honest.

        An earlier version flattened every run in a mixed episode to 1.0 so the
        local one could not undercut the billed one. That threw away the price
        the billed executor actually reported, and put a token count where a
        dollar belonged. Record the truth; name the profile that has no price.
        """
        from lrd.runtime.audit import AuditLog

        log = AuditLog(temp_dir)
        log.log("decision", "t-1", point="competitors", context={"default_profile": "a"}, choice=[])
        log.log(
            "tournament",
            "t-1",
            candidates=[
                {"profile": "a", "outcome": "success", "usage": {"cost_usd": 0.5}},
                {"profile": "b", "outcome": "success", "usage": {}},
            ],
        )
        (episode,) = replay.episodes(temp_dir)
        assert episode.options["a"].price() == pytest.approx(0.5)
        assert episode.options["b"].price() == 0.0
        assert "b reported" in replay.pricing_note(replay.rates([episode]))


class TestScoring:
    def _episodes(self, temp_dir: Path, count: int = 3) -> list[replay.Episode]:
        from lrd.runtime.audit import AuditLog

        log = AuditLog(temp_dir)
        for i in range(count):
            log.log(
                "decision",
                f"t-{i}",
                point="competitors",
                context={
                    "goal": "ship it",
                    "requested": ["fast", "deep"],
                    "default_profile": "deep",
                },
                choice=["fast", "deep"],
            )
            log.log(
                "tournament",
                f"t-{i}",
                candidates=[
                    {"profile": "fast", "outcome": "success", "usage": {"cost_usd": 0.01}},
                    {"profile": "deep", "outcome": "success", "usage": {"cost_usd": 0.09}},
                ],
            )
        return replay.episodes(temp_dir)

    def test_a_thriftier_policy_beats_the_incumbent(self, temp_dir: Path) -> None:
        history = self._episodes(temp_dir)

        class Thrifty(Policy):
            def competitors(self, context):
                return ["fast"]

        before = replay.score(Policy(), history)
        after = replay.score(Thrifty(), history)
        assert after.value > before.value
        assert after.delivered == before.delivered == len(history)  # same result
        assert after.cost_ratio < before.cost_ratio  # for less money

    def test_a_crashing_policy_is_skipped_not_flattered(self, temp_dir: Path) -> None:
        history = self._episodes(temp_dir)

        class Flaky(Policy):
            def competitors(self, context):
                raise ValueError("nope")

        result = replay.score(Flaky(), history)
        assert result.scored == 0 and result.skipped == len(history)

    def test_no_history_scores_nothing(self, temp_dir: Path) -> None:
        assert replay.score(Policy(), []).summary() == "no scorable episodes"


class TestReplayGate:
    """The cheap gate in front of the expensive one."""

    def _history(self, data_path: Path, count: int = 6) -> None:
        from lrd.runtime.audit import AuditLog

        log = AuditLog(data_path)
        for i in range(count):
            log.log(
                "decision",
                f"t-{i}",
                point="competitors",
                context={"goal": "g", "requested": ["fast", "deep"], "default_profile": "deep"},
                choice=["fast", "deep"],
            )
            log.log(
                "tournament",
                f"t-{i}",
                candidates=[
                    {"profile": "fast", "outcome": "success", "usage": {"cost_usd": 0.01}},
                    {"profile": "deep", "outcome": "success", "usage": {"cost_usd": 0.09}},
                ],
            )

    def test_an_experiment_without_a_policy_is_waved_through(self, temp_dir: Path) -> None:
        passed, detail = replay.gate_policy(temp_dir / "exp", temp_dir / "live")
        assert passed and detail == "no policy change"

    def test_no_history_abstains_rather_than_blocking(self, temp_dir: Path) -> None:
        """Refusing everything until evidence exists would stall the loop."""
        write_policy(
            temp_dir / "exp",
            "class Policy(Base):\n    def competitors(self, c):\n        return ['fast']\n",
        )
        passed, detail = replay.gate_policy(temp_dir / "exp", temp_dir / "live")
        assert passed and "not replayed" in detail

    def test_a_thin_history_is_not_evidence(self, temp_dir: Path) -> None:
        """Below the minimum, replay abstains instead of promoting a coin flip."""
        self._history(temp_dir / "live", count=replay.GATE_MIN_EPISODES - 1)
        write_policy(
            temp_dir / "exp",
            "class Policy(Base):\n    def competitors(self, c):\n        return ['fast']\n",
        )

        passed, detail = replay.gate_policy(temp_dir / "exp", temp_dir / "live")
        assert passed and "need" in detail

    def test_a_tie_does_not_promote(self, temp_dir: Path) -> None:
        """Equal is not better; the margin keeps churn out of the harness."""
        self._history(temp_dir / "live")
        body = (
            "class Policy(Base):\n    def competitors(self, c):\n        return ['fast', 'deep']\n"
        )
        write_policy(temp_dir / "exp", body)

        passed, detail = replay.gate_policy(temp_dir / "exp", temp_dir / "live")
        assert not passed and "margin" in detail

    def test_a_better_policy_passes(self, temp_dir: Path) -> None:
        self._history(temp_dir / "live")
        write_policy(
            temp_dir / "exp",
            "class Policy(Base):\n    def competitors(self, c):\n        return ['fast']\n",
        )

        passed, detail = replay.gate_policy(temp_dir / "exp", temp_dir / "live")
        # the detail names the point judged and the margin it won by
        assert passed and "competitors:" in detail and "/episode]" in detail

    def test_a_worse_policy_is_killed_before_the_judge(self, temp_dir: Path) -> None:
        self._history(temp_dir / "live")
        # Racing everything costs more for the same delivery
        write_policy(
            temp_dir / "exp",
            "class Policy(Base):\n    def competitors(self, c):\n        return ['fast', 'deep']\n",
        )
        # ...and the incumbent already chose the cheap one
        write_policy(
            temp_dir / "live",
            "class Policy(Base):\n    def competitors(self, c):\n        return ['fast']\n",
        )

        passed, _ = replay.gate_policy(temp_dir / "exp", temp_dir / "live")
        assert not passed

    def test_a_policy_that_crashes_on_history_is_killed(self, temp_dir: Path) -> None:
        self._history(temp_dir / "live")
        write_policy(
            temp_dir / "exp",
            "class Policy(Base):\n    def competitors(self, c):\n        raise ValueError('x')\n",
        )

        passed, detail = replay.gate_policy(temp_dir / "exp", temp_dir / "live")
        assert not passed and "failed on most episodes" in detail


class TestPricedScoring:
    """Dream-RSI's three terms — quality, work, parallelism — in dollars."""

    def _episode(self, **options: tuple) -> replay.Episode:
        return replay.Episode(
            task_id="t",
            point="competitors",
            context={"default_profile": "deep"},
            options={
                name: replay.Option(delivered=d, cost=c, quality=q, seconds=s)
                for name, (d, c, q, s) in options.items()
            },
        )

    def test_quality_is_the_best_of_the_chosen(self) -> None:
        """Racing pays because you keep the best answer and discard the rest."""
        episode = self._episode(fast=(False, 0.01, 0.0, 10), deep=(True, 0.09, 1.0, 20))
        both = episode.value(["fast", "deep"], replay.Weights(delivery_value=1.0))
        only_fast = episode.value(["fast"], replay.Weights(delivery_value=1.0))

        assert both == pytest.approx(1.0 - 0.10)  # best quality, both costs
        assert only_fast == pytest.approx(0.0 - 0.01)

    def test_a_failed_gate_scores_zero_however_it_is_judged(self) -> None:
        """The judged number may refine quality; it may never rescue a failure."""
        options = replay._options(
            [
                {"profile": "a", "outcome": "failure", "score": 0.95, "usage": {"cost_usd": 0.1}},
                {"profile": "b", "outcome": "success", "score": 0.6, "usage": {"cost_usd": 0.1}},
            ]
        )
        assert options["a"].quality == 0.0
        assert options["b"].quality == pytest.approx(0.6)

    def test_parallel_runs_cost_the_longest_not_the_sum(self) -> None:
        """The paper's parallelism bonus, as a latency penalty racing reduces."""
        episode = self._episode(fast=(True, 0.01, 1.0, 1800), deep=(True, 0.01, 1.0, 3600))
        weights = replay.Weights(delivery_value=0.0, hour_value=1.0)

        assert episode.value(["fast", "deep"], weights) == pytest.approx(-1.0 - 0.02)
        assert episode.value(["deep"], weights) == pytest.approx(-1.0 - 0.01)

    def test_what_a_delivery_is_worth_decides_the_verdict(self) -> None:
        """The weight is a business judgement, so it is the operator's to set."""
        episode = self._episode(fast=(False, 0.04, 0.0, 10), deep=(True, 0.05, 1.0, 10))

        cheap = replay.Weights(delivery_value=0.05)
        rich = replay.Weights(delivery_value=100.0)
        # When a delivery is worth little, the wasted racer dominates
        assert episode.value(["deep"], cheap) > episode.value(["fast", "deep"], cheap)
        # When it is worth a lot, the difference is rounding
        assert abs(episode.value(["deep"], rich) - episode.value(["fast", "deep"], rich)) < 0.05

    def test_weights_come_from_config(self) -> None:
        weights = replay.Weights.from_config({"delivery_value": 2.5, "hour_value": 30})
        assert weights.delivery_value == 2.5 and weights.hour_value == 30


class TestGateConfidence:
    """Replay is an estimate from a sample; LLM runs are stochastic."""

    def test_the_margin_and_minimum_are_both_enforced(self, temp_dir: Path) -> None:
        from lrd.runtime.audit import AuditLog

        log = AuditLog(temp_dir / "live")
        for i in range(replay.GATE_MIN_EPISODES):
            # The context is replayed verbatim, so the incumbent re-derives the
            # race it actually ran — omit `requested` and it would choose alone
            log.log(
                "decision",
                f"t-{i}",
                point="competitors",
                context={"goal": "g", "default_profile": "deep", "requested": ["fast", "deep"]},
                choice=["fast", "deep"],
            )
            log.log(
                "tournament",
                f"t-{i}",
                candidates=[
                    {"profile": "fast", "outcome": "failure", "usage": {"cost_usd": 0.04}},
                    {"profile": "deep", "outcome": "success", "usage": {"cost_usd": 0.05}},
                ],
            )
        write_policy(
            temp_dir / "exp",
            "class Policy(Base):\n    def competitors(self, c):\n        return ['deep']\n",
        )

        passed, detail = replay.gate_policy(temp_dir / "exp", temp_dir / "live")
        assert passed and "/episode]" in detail  # dropping the wasted racer pays


class TestCrossover:
    """How much would an hour have to be worth for the answer to change?"""

    def _history(self) -> list[replay.Episode]:
        # cheap is half the price and twice the wall-clock; neither dominates
        return [
            replay.Episode(
                task_id=f"t-{i}",
                point="competitors",
                context={"default_profile": "cheap"},
                options={
                    "cheap": replay.Option(delivered=True, cost=0.04, quality=1.0, seconds=40),
                    "capable": replay.Option(delivered=True, cost=0.08, quality=1.0, seconds=20),
                },
            )
            for i in range(replay.GATE_MIN_EPISODES)
        ]

    def _alone(self, name: str) -> Any:
        class Alone(Policy):
            def competitors(self, context: dict) -> list[str]:
                return [name]

        return Alone()

    def test_it_agrees_with_a_brute_force_sweep(self) -> None:
        """Closed form, so it must land exactly where re-scoring would."""
        history = self._history()
        cheap, capable = self._alone("cheap"), self._alone("capable")
        price = replay.crossover(replay.score(cheap, history), replay.score(capable, history))

        assert price is not None
        for offset, ahead in ((-1.0, "cheap"), (1.0, "capable")):
            weights = replay.Weights(hour_value=price + offset)
            scores = {
                "cheap": replay.score(cheap, history, weights=weights).value,
                "capable": replay.score(capable, history, weights=weights).value,
            }
            assert max(scores, key=lambda name: scores[name]) == ahead
        tie = replay.Weights(hour_value=price)
        assert replay.score(cheap, history, weights=tie).value == pytest.approx(
            replay.score(capable, history, weights=tie).value
        )

    def test_a_dominated_option_never_crosses(self) -> None:
        """Cheaper *and* faster wins at every price — there is no trade to make."""
        history = self._history()
        for episode in history:
            episode.options["capable"].cost = 0.02  # now better on both axes

        price = replay.crossover(
            replay.score(self._alone("cheap"), history),
            replay.score(self._alone("capable"), history),
        )
        assert price is None

    def test_equal_latency_has_no_crossover(self) -> None:
        """Same wall-clock, so the price of time cannot separate them."""
        history = self._history()
        for episode in history:
            episode.options["capable"].seconds = 40

        assert (
            replay.crossover(
                replay.score(self._alone("cheap"), history),
                replay.score(self._alone("capable"), history),
            )
            is None
        )


class TestRates:
    """The evidence a proposing agent reasons over, not a policy's score."""

    def test_it_aggregates_every_option_not_just_the_chosen(self) -> None:
        history = TestCrossover()._history()
        history[0].options["cheap"].delivered = False

        seen = replay.rates(history)
        assert seen["cheap"].runs == replay.GATE_MIN_EPISODES
        assert seen["cheap"].delivered == replay.GATE_MIN_EPISODES - 1
        assert seen["capable"].cost == pytest.approx(0.08 * replay.GATE_MIN_EPISODES)

    def test_latency_is_a_median_so_one_stall_does_not_define_a_profile(self) -> None:
        history = TestCrossover()._history()
        history[0].options["cheap"].seconds = 4000

        assert replay.rates(history)["cheap"].median_seconds == pytest.approx(40)

    def test_a_thin_sample_says_so(self) -> None:
        history = TestCrossover()._history()[:2]
        line = replay.rates(history)["cheap"].line("cheap")

        assert "thin sample" in line
        assert "delivered 2/2" in line
        assert "$0.040/run" in line


class TestUnpricedExecutors:
    """Local and self-hosted models bill nothing, and must not break the score."""

    def _options(self, *rows: dict) -> dict[str, replay.Option]:
        return replay._options(list(rows))

    def _run(self, profile: str, delivered: bool, **usage: object) -> dict:
        return {
            "profile": profile,
            "outcome": "success" if delivered else "failure",
            "usage": usage,
        }

    def test_an_unpriced_run_costs_nothing_rather_than_a_made_up_unit(self) -> None:
        """The hardware is already paid for; quality and wall-clock decide."""
        options = self._options(
            self._run("local", True, duration_ms=40000),
            self._run("other", True, duration_ms=20000),
        )
        assert all(option.price() == 0.0 for option in options.values())

    def test_a_failed_run_never_outscores_a_delivery_on_token_count(self) -> None:
        """Tokens are not dollars — pricing them against delivery_value inverted the gate."""
        episode = replay.Episode(
            task_id="t",
            point="competitors",
            context={"default_profile": "local"},
            options=self._options(
                self._run("local", True, output_tokens=1800, duration_ms=40000),
                self._run("terse", False, output_tokens=900, duration_ms=20000),
            ),
        )
        assert episode.value(["local"]) > episode.value(["terse"])

    def test_one_unpriced_peer_does_not_deprice_the_rest(self) -> None:
        """A mixed fleet keeps the dollars the billed executor actually reported."""
        options = self._options(
            self._run("cloud", True, cost_usd=0.05, output_tokens=1200),
            self._run("local", True, output_tokens=1800),
        )
        assert options["cloud"].price() == pytest.approx(0.05)
        assert options["local"].price() == 0.0

    def test_tokens_cost_what_the_operator_says_they_cost(self) -> None:
        options = self._options(self._run("local", True, output_tokens=2_000_000))
        assert options["local"].price(replay.Weights(token_price=0.6)) == pytest.approx(1.2)

    def test_fan_out_share_survives_a_history_worth_nothing(self) -> None:
        """Every option free means the share is how many were run, not a divide by zero."""
        history = [
            replay.Episode(
                task_id=f"t-{i}",
                point="competitors",
                context={"default_profile": "a"},
                options=self._options(
                    self._run("a", True, duration_ms=1000),
                    self._run("b", True, duration_ms=1000),
                ),
            )
            for i in range(replay.GATE_MIN_EPISODES)
        ]

        class Alone(Policy):
            def competitors(self, context: dict) -> list[str]:
                return ["a"]

        assert replay.score(Alone(), history).cost_ratio == pytest.approx(0.5)

    def test_the_report_says_which_question_it_is_answering(self) -> None:
        priced = {"a": replay.Rate(runs=2, cost=0.1)}
        counted = {"a": replay.Rate(runs=2, tokens=900)}

        assert replay.pricing_note(priced) == ""
        assert "token_price" in replay.pricing_note(counted)
        assert replay.pricing_note(counted, replay.Weights(token_price=0.6)) == ""
        assert "quality and wall-clock" in replay.pricing_note({"a": replay.Rate(runs=2)})

    def test_an_unpriced_profile_is_reported_in_tokens_not_dollars(self) -> None:
        line = replay.Rate(runs=2, delivered=2, tokens=3000, won_seconds=[10, 20]).line("local")

        assert "1,500 out-tok/run, unpriced" in line
        assert "$" not in line


class TestKindRates:
    """ "How good is this profile?" is not the question a policy needs answered."""

    def _episode(self, kind: str, **outcomes: bool) -> replay.Episode:
        return replay.Episode(
            task_id="t",
            point="competitors",
            context={"goal": "g", "kind": kind, "default_profile": "fast"},
            options={
                name: replay.Option(delivered=ok, cost=0.0, quality=float(ok), seconds=10)
                for name, ok in outcomes.items()
            },
        )

    def test_it_aggregates_per_kind(self) -> None:
        history = [self._episode("deploy", fast=True, deep=True) for _ in range(3)]
        history += [self._episode("parse", fast=False, deep=True) for _ in range(2)]

        seen = replay.kind_rates(history)
        assert seen["deploy"]["fast"].delivered == 3
        assert seen["parse"]["fast"].delivered == 0
        assert seen["parse"]["deep"].delivered == 2

    def test_unlabelled_work_is_named_not_dropped(self) -> None:
        seen = replay.kind_rates([self._episode("", fast=True, deep=True)])
        assert list(seen) == [replay.UNLABELLED]

    def test_one_kind_carries_no_signal_a_profile_rate_lacks(self) -> None:
        """Reporting it would dress a single number up as a finding."""
        history = [self._episode("deploy", fast=True, deep=True) for _ in range(3)]
        assert replay.informative_kinds(history) == {}

    def test_a_kind_only_one_profile_ran_cannot_be_compared(self) -> None:
        history = [self._episode("deploy", fast=True, deep=True) for _ in range(2)]
        history += [self._episode("parse", fast=True)]

        assert set(replay.informative_kinds(history)) == set()

    def test_two_comparable_kinds_are_reported(self) -> None:
        history = [self._episode("deploy", fast=True, deep=True) for _ in range(2)]
        history += [self._episode("parse", fast=False, deep=True) for _ in range(2)]

        assert set(replay.informative_kinds(history)) == {"deploy", "parse"}

    def test_the_kind_reaches_replay_from_the_submitted_task(self, temp_dir: Path) -> None:
        """Declared on the task, recorded in the decision, read back by replay.

        Guessing it from the goal text was tried: fifteen goals bucketed into
        fifteen kinds of one run each, which is the problem this solves.
        """
        from lrd.runtime.audit import AuditLog

        log = AuditLog(temp_dir)
        log.log(
            "decision",
            "t-1",
            point="competitors",
            context={
                "goal": "ship it",
                "kind": "deploy",
                "default_profile": "fast",
                "requested": ["fast", "deep"],
            },
            choice=["fast", "deep"],
        )
        log.log(
            "tournament",
            "t-1",
            candidates=[
                {"profile": "fast", "outcome": "success", "usage": {"cost_usd": 0.01}},
                {"profile": "deep", "outcome": "success", "usage": {"cost_usd": 0.02}},
            ],
        )

        (episode,) = replay.episodes(temp_dir)
        assert list(replay.kind_rates([episode])) == ["deploy"]


class TestEvidenceCost:
    """Replay is free; the evidence it reads is not."""

    def _episode(self, **options: tuple) -> replay.Episode:
        return replay.Episode(
            task_id="t",
            point="competitors",
            context={"default_profile": "cheap"},
            options={
                name: replay.Option(delivered=d, cost=c, quality=q, seconds=s)
                for name, (d, c, q, s) in options.items()
            },
        )

    def test_racing_is_charged_against_running_the_default_alone(self) -> None:
        history = [
            self._episode(cheap=(True, 0.05, 1.0, 10), dear=(True, 0.10, 1.0, 10)) for _ in range(4)
        ]
        spent, counted = replay.evidence_cost(history)

        assert counted == 4
        assert spent == pytest.approx(0.40)  # the second run, four times over

    def test_a_race_that_rescued_a_delivery_is_credited_for_it(self) -> None:
        """Overhead is value forgone, not money spent — quality counts too."""
        history = [self._episode(cheap=(False, 0.05, 0.0, 10), dear=(True, 0.10, 1.0, 10))]

        spent, _ = replay.evidence_cost(history)
        assert spent < 0  # racing was worth more than the default alone

    def test_an_unscorable_episode_is_skipped_not_guessed(self) -> None:
        episode = self._episode(other=(True, 0.05, 1.0, 10))  # no 'cheap' recorded
        spent, counted = replay.evidence_cost([episode])

        assert (spent, counted) == (0.0, 0)

    def test_free_executors_make_the_evidence_free(self) -> None:
        history = [self._episode(a=(True, 0.0, 1.0, 10), b=(True, 0.0, 1.0, 10))]
        history[0].context["default_profile"] = "a"

        spent, counted = replay.evidence_cost(history)
        assert (spent, counted) == (0.0, 1)


class TestPeerPoint:
    """Choosing a peer is the same question as choosing which profiles race.

    Every case here presumes the instance has already established it cannot
    run the work — `local_missing` non-empty — because that is the only
    circumstance in which the default delegates at all.
    """

    def _facts(self, agent_id: str, **over: Any) -> dict:
        base = {
            "agent_id": agent_id,
            "missing": [],
            "skill_match": 0.0,
            "queue_depth": 0,
            "delivered": 0,
            "runs": 0,
        }
        return {**base, **over}

    def test_it_is_a_decision_point(self) -> None:
        from lrd.runtime.policy import POINTS

        assert "peer" in POINTS

    def test_a_peer_that_cannot_run_it_is_never_chosen(self) -> None:
        choice = Policy().peer(
            {
                "local_missing": ["cmd:x"],
                "peers": [
                    self._facts("nope", missing=["cmd:kubectl"], skill_match=1.0),
                    self._facts("yes", skill_match=0.1),
                ],
            }
        )
        assert choice == "yes"

    def test_nobody_eligible_means_no_address(self) -> None:
        assert (
            Policy().peer(
                {"local_missing": ["cmd:x"], "peers": [self._facts("x", missing=["cmd:kubectl"])]}
            )
            == ""
        )
        assert Policy().peer({}) == ""

    def test_proven_delivery_outranks_a_better_card(self) -> None:
        choice = Policy().peer(
            {
                "local_missing": ["cmd:x"],
                "peers": [
                    self._facts("shiny", skill_match=0.9),
                    self._facts("proven", skill_match=0.1, delivered=9, runs=10),
                ],
            }
        )
        assert choice == "proven"

    def test_a_handful_of_results_is_a_claim_not_a_record(self) -> None:
        """Below the minimum, ranking falls back to what the card advertises."""
        from lrd.federation.routing import EVIDENCE_MIN_RESULTS

        choice = Policy().peer(
            {
                "local_missing": ["cmd:x"],
                "peers": [
                    self._facts("shiny", skill_match=0.9),
                    self._facts(
                        "lucky",
                        skill_match=0.1,
                        delivered=EVIDENCE_MIN_RESULTS - 1,
                        runs=EVIDENCE_MIN_RESULTS - 1,
                    ),
                ],
            }
        )
        assert choice == "shiny"

    def test_the_router_and_the_policy_agree_by_construction(self) -> None:
        """One preference function, so the tape can never describe another peer."""
        from lrd.federation.routing import preference

        facts = [
            self._facts("a", skill_match=0.5, queue_depth=3),
            self._facts("b", skill_match=0.5, queue_depth=1),
            self._facts("c", delivered=8, runs=10),
        ]
        ranked = sorted(facts, key=preference)

        assert Policy().peer({"local_missing": ["cmd:x"], "peers": facts}) == ranked[0]["agent_id"]


class TestEscalationScoring:
    """A plan stops at the first delivery; a race pays for everything."""

    def _episode(self, cheap_ok: bool) -> replay.Episode:
        return replay.Episode(
            task_id="t",
            point="attempts",
            context={"goal": "g", "kind": "hard", "default_profile": "cheap"},
            options={
                "cheap": replay.Option(
                    delivered=cheap_ok, cost=0.0, quality=float(cheap_ok), seconds=50
                ),
                "capable": replay.Option(delivered=True, cost=0.0, quality=1.0, seconds=100),
            },
        )

    # A delivery is worth $1 and an hour $7.20, so a second costs two tenths of
    # a cent. Price time much higher and a delivery is worth one capable run,
    # which collapses every policy onto the same number and proves nothing.
    HOURLY = replay.Weights(hour_value=7.2)

    def test_a_plan_pays_only_as_far_as_it_had_to_go(self) -> None:
        done = self._episode(cheap_ok=True)

        assert done.value(["cheap", "capable"], self.HOURLY, sequential=True) == pytest.approx(
            done.value(["cheap"], self.HOURLY, sequential=True)
        )

    def test_a_plan_that_escalates_pays_for_both_in_turn(self) -> None:
        failed = self._episode(cheap_ok=False)
        both = failed.value(["cheap", "capable"], self.HOURLY, sequential=True)

        # 150s of wall-clock, against 100s for going straight to the capable one
        assert both == pytest.approx(1.0 - 150 / 3600 * 7.2)
        assert both < failed.value(["capable"], self.HOURLY, sequential=True)

    def test_racing_the_same_pair_is_a_different_number(self) -> None:
        """A race waits for the slowest; a plan waits for each in turn."""
        failed = self._episode(cheap_ok=False)

        assert failed.value(["cheap", "capable"], self.HOURLY) == pytest.approx(
            1.0 - 100 / 3600 * 7.2
        )

    def test_escalation_beats_both_constants_when_cheap_usually_works(self) -> None:
        """The whole claim, in one assertion.

        No single profile can express 'pay for the capable one only on the
        tasks that needed it', which is why a stateless decision point could
        never find this and four experiments never did.
        """
        history = [self._episode(cheap_ok=True) for _ in range(7)]
        history += [self._episode(cheap_ok=False) for _ in range(3)]

        class Plan(Policy):
            def attempts(self, context: dict) -> list[str]:
                return ["cheap", "capable"]

        class Cheap(Policy):
            def attempts(self, context: dict) -> list[str]:
                return ["cheap"]

        class Capable(Policy):
            def attempts(self, context: dict) -> list[str]:
                return ["capable"]

        scored = {
            name: replay.score(policy, history, "attempts", self.HOURLY).value
            for name, policy in (("plan", Plan()), ("cheap", Cheap()), ("capable", Capable()))
        }

        assert scored["plan"] > scored["cheap"]
        assert scored["plan"] > scored["capable"]

    def test_and_loses_when_the_cheap_one_usually_fails(self) -> None:
        """It is a real trade, not a free lunch — the failure rate decides."""
        history = [self._episode(cheap_ok=False) for _ in range(9)]
        history += [self._episode(cheap_ok=True)]

        class Plan(Policy):
            def attempts(self, context: dict) -> list[str]:
                return ["cheap", "capable"]

        class Capable(Policy):
            def attempts(self, context: dict) -> list[str]:
                return ["capable"]

        plan = replay.score(Plan(), history, "attempts", self.HOURLY).value
        capable = replay.score(Capable(), history, "attempts", self.HOURLY).value
        assert plan < capable


class TestBudgetedEscalation:
    """A cheap profile that fails *slowly* is worse than the one it replaces."""

    def _episode(self, cheap_ok: bool, cheap_secs: float) -> replay.Episode:
        return replay.Episode(
            task_id="t",
            point="attempts",
            context={"goal": "g", "default_profile": "cheap"},
            options={
                "cheap": replay.Option(
                    delivered=cheap_ok, cost=0.0, quality=float(cheap_ok), seconds=cheap_secs
                ),
                "capable": replay.Option(delivered=True, cost=0.0, quality=1.0, seconds=40),
            },
        )

    SECONDS = replay.Weights(hour_value=3600.0)  # one unit per second

    def test_a_budget_cuts_a_slow_attempt_short(self) -> None:
        slow = self._episode(cheap_ok=False, cheap_secs=300)
        capped = [{"profile": "cheap", "budget": 30}, "capable"]

        # 30s wasted, then 40s to deliver — not 300 + 40
        assert slow.value(capped, self.SECONDS, sequential=True) == pytest.approx(1 - 70)

    def test_a_budget_can_cut_off_a_run_that_would_have_worked(self) -> None:
        """The honest counterfactual: cut it off and you did not get the answer."""
        late = self._episode(cheap_ok=True, cheap_secs=90)
        capped = [{"profile": "cheap", "budget": 30}, "capable"]

        assert late.value(capped, self.SECONDS, sequential=True) == pytest.approx(1 - 70)
        assert late.value(["cheap", "capable"], self.SECONDS, sequential=True) == pytest.approx(
            1 - 90
        )

    def test_the_reported_wall_clock_honours_the_budget_too(self) -> None:
        """value and score walked separately once, and disagreed."""
        history = [self._episode(cheap_ok=False, cheap_secs=300) for _ in range(5)]

        class Capped(Policy):
            def attempts(self, context: dict) -> list:
                return [{"profile": "cheap", "budget": 30}, "capable"]

        scored = replay.score(Capped(), history, "attempts")
        assert scored.latency * 3600 == pytest.approx(70)
        assert scored.delivered == 5

    def test_an_unbudgeted_plan_is_unchanged(self) -> None:
        from lrd.runtime.policy import plan_steps

        assert plan_steps(["a", "b"]) == [("a", None), ("b", None)]
        assert plan_steps([{"profile": "a", "budget": 30}]) == [("a", 30.0)]
        assert plan_steps(["a", {"nope": 1}, 7]) == [("a", None)]


class TestOutcomeSplitLatency:
    """A single median hides the fact that decides the answer."""

    def _history(self, slow_failure: float) -> list[replay.Episode]:
        made = []
        for i in range(6):
            ok = i < 4
            made.append(
                replay.Episode(
                    task_id=f"t-{i}",
                    point="competitors",
                    context={"goal": "g", "default_profile": "cheap"},
                    options={
                        "cheap": replay.Option(
                            delivered=ok,
                            cost=0.0,
                            quality=float(ok),
                            seconds=30 if ok else slow_failure,
                        ),
                        "capable": replay.Option(delivered=True, cost=0.0, quality=1.0, seconds=60),
                    },
                )
            )
        return made

    def test_the_report_separates_winning_from_losing_runs(self) -> None:
        seen = replay.rates(self._history(slow_failure=300))["cheap"]

        assert seen.median_won == pytest.approx(30)
        assert seen.median_lost == pytest.approx(300)
        assert "30s median when it delivers, 300s when it does not" in seen.line("cheap")

    def test_a_profile_that_never_fails_reports_one_median(self) -> None:
        seen = replay.rates(self._history(slow_failure=300))["capable"]

        assert "when it does not" not in seen.line("capable")
        assert "60s median" in seen.line("capable")

    def test_the_split_is_what_makes_a_deadline_findable(self) -> None:
        """Without it the record cannot distinguish these two worlds."""
        quick_to_fail = replay.rates(self._history(slow_failure=31))["cheap"]
        slow_to_fail = replay.rates(self._history(slow_failure=300))["cheap"]

        # identical on every headline number
        assert quick_to_fail.delivered == slow_to_fail.delivered
        assert quick_to_fail.runs == slow_to_fail.runs
        # and the reason a deadline pays shows up only in the split
        assert quick_to_fail.median_lost != slow_to_fail.median_lost


class TestGateJudgesWhatChanged:
    """A gate that looks at the wrong point is not a gate."""

    def _live(self, temp_dir: Path) -> Path:
        from lrd.runtime.audit import AuditLog

        live = temp_dir / "live"
        log = AuditLog(live)
        for i in range(replay.GATE_MIN_EPISODES + 1):
            log.log(
                "decision",
                f"t-{i}",
                point="competitors",
                context={"goal": "g", "default_profile": "cheap", "requested": ["cheap", "dear"]},
                choice=["cheap", "dear"],
            )
            log.log(
                "tournament",
                f"t-{i}",
                candidates=[
                    {
                        "profile": "cheap",
                        "outcome": "success",
                        "usage": {"cost_usd": 0.01, "duration_ms": 30_000},
                    },
                    {
                        "profile": "dear",
                        "outcome": "success",
                        "usage": {"cost_usd": 0.09, "duration_ms": 50_000},
                    },
                ],
            )
        return live

    def _candidate(self, temp_dir: Path, body: str) -> Path:
        exp = temp_dir / "exp" / "policies"
        exp.mkdir(parents=True, exist_ok=True)
        (exp / "policy.py").write_text(
            "from lrd.runtime.policy import Policy as Base\n\n\nclass Policy(Base):\n" + body
        )
        return temp_dir / "exp"

    def test_a_change_to_attempts_is_judged_at_attempts(self, temp_dir: Path) -> None:
        """Judged at `competitors` it changes nothing and passes for free."""
        live = self._live(temp_dir)
        # a plan that always spends both, sequentially — strictly worse
        exp = self._candidate(
            temp_dir,
            "    def attempts(self, context: dict) -> list:\n        return ['dear', 'cheap']\n",
        )

        passed, detail = replay.gate_policy(exp, live)
        assert not passed
        assert "attempts:" in detail

    def test_a_policy_that_overrides_nothing_is_not_evidence(self, temp_dir: Path) -> None:
        live = self._live(temp_dir)
        exp = self._candidate(temp_dir, "    pass\n")

        passed, detail = replay.gate_policy(exp, live)
        assert passed and "overrides nothing" in detail

    def test_an_unscorable_point_is_left_to_the_canary(self, temp_dir: Path) -> None:
        """No peer's counterfactual was ever run, so replay must not pretend."""
        live = self._live(temp_dir)
        exp = self._candidate(
            temp_dir, "    def peer(self, context: dict) -> str:\n        return 'someone'\n"
        )

        passed, detail = replay.gate_policy(exp, live)
        assert passed and "cannot be replayed" in detail


class TestComparableEpisodes:
    """Two policies scored over different subsets answer different questions."""

    def _history(self, temp_dir: Path) -> list[replay.Episode]:
        made = []
        for i in range(replay.GATE_MIN_EPISODES + 3):
            # only half the episodes ever ran 'rare'
            options = {
                "common": replay.Option(delivered=True, cost=0.01, quality=1.0, seconds=30),
            }
            if i % 2 == 0:
                options["rare"] = replay.Option(delivered=True, cost=0.02, quality=1.0, seconds=20)
            made.append(
                replay.Episode(f"t-{i}", "competitors", {"default_profile": "common"}, options)
            )
        return made

    def test_only_episodes_both_can_be_scored_on_are_compared(self, temp_dir: Path) -> None:
        history = self._history(temp_dir)

        class Rare(Policy):
            def attempts(self, context: dict) -> list:
                return ["rare"]

        shared = replay.comparable(Policy(), Rare(), history, "attempts")
        assert 0 < len(shared) < len(history)
        assert all("rare" in e.options for e in shared)

    def test_the_gate_uses_the_shared_subset(self, temp_dir: Path) -> None:
        """Scored over all of it, the two means cover different episodes."""
        history = self._history(temp_dir)

        class Rare(Policy):
            def attempts(self, context: dict) -> list:
                return ["rare"]

        everywhere = replay.score(Rare(), history, "attempts")
        shared = replay.comparable(Policy(), Rare(), history, "attempts")
        on_shared = replay.score(Rare(), shared, "attempts")

        assert everywhere.scored == on_shared.scored  # 'rare' only scores where it ran
        assert replay.score(Policy(), history, "attempts").scored > on_shared.scored


class TestRacedTogether:
    """What the rates suggest and what replay can score are different sets.

    A live proposal read "deep loses to base on tooling", moved tooling to a
    base+fast race, and scored exactly +0.000: no tooling episode had ever
    raced base against fast, so every episode was either dropped as unscorable
    or agreed with the incumbent. The record has to say which pairings exist.
    """

    def _episode(self, kind: str, *profiles: str) -> replay.Episode:
        return replay.Episode(
            task_id="t",
            point="competitors",
            context={"goal": "g", "kind": kind, "default_profile": "fast"},
            options={
                name: replay.Option(delivered=True, cost=0.0, quality=1.0, seconds=10)
                for name in profiles
            },
        )

    def test_it_counts_the_combinations_actually_raced(self) -> None:
        history = [self._episode("tooling", "base", "deep") for _ in range(3)]
        history += [self._episode("tooling", "deep", "fast")]
        history += [self._episode("api", "base", "fast") for _ in range(2)]

        seen = replay.raced_together(history)
        assert seen["tooling"] == {("base", "deep"): 3, ("deep", "fast"): 1}
        assert seen["api"] == {("base", "fast"): 2}

    def test_a_pairing_never_raced_is_simply_absent(self) -> None:
        seen = replay.raced_together([self._episode("tooling", "base", "deep")])
        assert ("base", "fast") not in seen["tooling"]

    def test_combinations_are_ordered_by_how_much_evidence_they_carry(self) -> None:
        history = [self._episode("api", "deep", "fast")]
        history += [self._episode("api", "base", "fast") for _ in range(4)]

        assert list(replay.raced_together(history)["api"]) == [
            ("base", "fast"),
            ("deep", "fast"),
        ]

    def test_the_report_states_the_scoring_rule(self, temp_dir: Path) -> None:
        """Rates without this line are an invitation to an unscorable change."""
        from lrd.runtime.audit import AuditLog

        log = AuditLog(temp_dir)
        for task in ("t-1", "t-2"):
            log.log(
                "decision",
                task,
                point="competitors",
                context={
                    "goal": "g",
                    "kind": "tooling",
                    "default_profile": "fast",
                    "requested": ["base", "deep"],
                },
                choice=["base", "deep"],
            )
            log.log(
                "tournament",
                task,
                candidates=[
                    {"profile": "base", "outcome": "success", "usage": {"cost_usd": 0.01}},
                    {"profile": "deep", "outcome": "success", "usage": {"cost_usd": 0.02}},
                ],
            )

        text = replay.report(temp_dir)
        assert "only when every" in text
        assert "{base+deep} ×2" in text


class TestRefusedCallsAreNotEvidence:
    """A provider outage must not read as the executor failing.

    Replay already drops runs the daemon abandoned, on the grounds that a
    run nobody observed cannot be scored. A call the provider refused is the
    same fact: the profile never ran, so counting it as a loss would teach
    the policy to avoid a working executor because a key expired.
    """

    def test_a_refused_run_is_dropped_from_the_options(self, temp_dir: Path) -> None:
        from lrd.runtime.audit import AuditLog

        log = AuditLog(temp_dir)
        log.log(
            "decision",
            "t-1",
            point="competitors",
            context={
                "goal": "g",
                "kind": "api",
                "default_profile": "fast",
                "requested": ["fast", "base", "deep"],
            },
            choice=["fast", "base", "deep"],
        )
        log.log(
            "tournament",
            "t-1",
            candidates=[
                {"profile": "fast", "outcome": "success", "usage": {"duration_ms": 1000}},
                {"profile": "base", "outcome": "success", "usage": {"duration_ms": 2000}},
                {
                    "profile": "deep",
                    "outcome": "failure",
                    "usage": {"duration_ms": 10, "provider_error": "401: invalid api key"},
                },
            ],
        )

        (episode,) = replay.episodes(temp_dir)
        assert episode.profiles() == ["base", "fast"]

    def test_an_episode_of_nothing_but_refusals_is_not_an_episode(self, temp_dir: Path) -> None:
        from lrd.runtime.audit import AuditLog

        log = AuditLog(temp_dir)
        log.log(
            "decision",
            "t-1",
            point="competitors",
            context={
                "goal": "g",
                "kind": "api",
                "default_profile": "fast",
                "requested": ["fast", "base"],
            },
            choice=["fast", "base"],
        )
        log.log(
            "tournament",
            "t-1",
            candidates=[
                {"profile": name, "outcome": "failure", "usage": {"provider_error": "401"}}
                for name in ("fast", "base")
            ],
        )

        assert replay.episodes(temp_dir) == []


class TestOneEpisodePerTask:
    """A requeued task must not get two votes in the gate.

    A crash or a daemon restart requeues a running task, and the daemon
    decides it again. Only the race that actually ran is recorded, so joining
    every decision to that one tournament produced two identical episodes —
    same profiles, same durations, same outcome — and any task unlucky enough
    to be interrupted counted twice in every score. A live run had three of
    them, inflating a fourteen-episode record to seventeen.
    """

    def _log(self, temp_dir: Path, decisions: int) -> None:
        from lrd.runtime.audit import AuditLog

        log = AuditLog(temp_dir)
        for _ in range(decisions):
            log.log(
                "decision",
                "t-1",
                point="competitors",
                context={
                    "goal": "g",
                    "kind": "api",
                    "default_profile": "fast",
                    "requested": ["fast", "base"],
                },
                choice=["fast", "base"],
            )
        log.log(
            "tournament",
            "t-1",
            candidates=[
                {"profile": "fast", "outcome": "success", "usage": {"duration_ms": 1000}},
                {"profile": "base", "outcome": "success", "usage": {"duration_ms": 2000}},
            ],
        )

    def test_two_decisions_one_race_is_one_episode(self, temp_dir: Path) -> None:
        self._log(temp_dir, decisions=2)
        assert len(replay.episodes(temp_dir)) == 1

    def test_the_ordinary_case_is_unchanged(self, temp_dir: Path) -> None:
        self._log(temp_dir, decisions=1)
        assert len(replay.episodes(temp_dir)) == 1

    def test_it_keeps_the_decision_the_race_followed(self, temp_dir: Path) -> None:
        """The last one: earlier decisions describe runs that never finished."""
        from lrd.runtime.audit import AuditLog

        log = AuditLog(temp_dir)
        for kind in ("stale", "current"):
            log.log(
                "decision",
                "t-1",
                point="competitors",
                context={
                    "goal": "g",
                    "kind": kind,
                    "default_profile": "fast",
                    "requested": ["fast", "base"],
                },
                choice=["fast", "base"],
            )
        log.log(
            "tournament",
            "t-1",
            candidates=[
                {"profile": "fast", "outcome": "success", "usage": {"duration_ms": 1000}},
                {"profile": "base", "outcome": "success", "usage": {"duration_ms": 2000}},
            ],
        )

        (episode,) = replay.episodes(temp_dir)
        assert episode.context["kind"] == "current"


class TestTheRecordQuotesTheGatesPrices:
    """A proposer optimising different prices from its judge wastes every try.

    `report` scored the record with the defaults while the daemon gated with
    the operator's configuration. An agent shown "an hour is worth $0.00"
    proposed racing every profile on every goal — correct at that price,
    and rejected at the $5.00 the gate actually applied.
    """

    def _record(self, temp_dir: Path) -> None:
        from lrd.runtime.audit import AuditLog

        log = AuditLog(temp_dir)
        for n in range(5):
            log.log(
                "decision",
                f"t-{n}",
                point="competitors",
                context={
                    "goal": "g",
                    "kind": "api",
                    "default_profile": "fast",
                    "requested": ["fast", "base"],
                },
                choice=["fast", "base"],
            )
            log.log(
                "tournament",
                f"t-{n}",
                candidates=[
                    {"profile": "fast", "outcome": "success", "usage": {"duration_ms": 10_000}},
                    {"profile": "base", "outcome": "success", "usage": {"duration_ms": 600_000}},
                ],
            )

    def test_the_prices_are_stated_in_the_record(self, temp_dir: Path) -> None:
        self._record(temp_dir)
        text = replay.report(temp_dir, weights=replay.Weights(hour_value=5.0))

        assert "scored against" in text
        assert "$5.00" in text

    def test_the_score_uses_those_prices(self, temp_dir: Path) -> None:
        """At $0 an hour the incumbent looks free; at $5 it does not."""
        self._record(temp_dir)

        free = replay.report(temp_dir, weights=replay.Weights(hour_value=0.0))
        priced = replay.report(temp_dir, weights=replay.Weights(hour_value=5.0))

        assert "Replay score: $1.000/episode" in free
        assert "Replay score: $1.000/episode" not in priced


class TestDelegationIsForWorkYouCannotDo:
    """The default hands over only what it is unable to run.

    `peer` used to be asked only by `lrd fleet send`, where a human had
    already decided to delegate. Once the daemon asks it for every task, a
    policy that returns the best peer unconditionally would hand the whole
    queue away — an instance that does nothing and a fleet that does it all
    twice over. Capability is the one honest, mechanical reason to delegate;
    everything else — specialisation, load, locality — is a policy's to
    argue for, which is why the seam is there.
    """

    def _peers(self) -> list[dict]:
        return [
            {
                "agent_id": "able",
                "missing": [],
                "skill_match": 0.0,
                "queue_depth": 0,
                "delivered": 0,
                "runs": 0,
            }
        ]

    def test_work_it_can_run_stays_home(self) -> None:
        assert Policy().peer({"local_missing": [], "peers": self._peers()}) == ""

    def test_work_it_cannot_run_goes_to_a_peer(self) -> None:
        choice = Policy().peer({"local_missing": ["cmd:kubectl"], "peers": self._peers()})
        assert choice == "able"

    def test_a_missing_key_means_stay_home(self) -> None:
        """An older caller that does not set it must not start delegating."""
        assert Policy().peer({"peers": self._peers()}) == ""

    def test_nobody_able_means_stay_home(self) -> None:
        unable = [
            {
                "agent_id": "nope",
                "missing": ["cmd:kubectl"],
                "skill_match": 0.0,
                "queue_depth": 0,
                "delivered": 0,
                "runs": 0,
            }
        ]
        assert Policy().peer({"local_missing": ["cmd:kubectl"], "peers": unable}) == ""


class TestPolicySourceIsCheckedBeforeItRuns:
    """Loading a policy executes it, and a voted-on policy came from a peer.

    Scoring a peer's candidate against this instance's own record — which is
    what makes a fleet vote held-out evidence rather than an opinion — means
    running a stranger's Python in the daemon. The shape is checked from the
    AST first, without executing anything.

    Not a sandbox, and the docstring says so: it stops the accidental and the
    casual, and trust plus verification is what stops the rest.
    """

    GOOD = (
        "from lrd.runtime.policy import Policy as Base\n\n"
        "_RACES = {'api': ['fast', 'base']}\n\n"
        "class Policy(Base):\n"
        "    def attempts(self, context):\n"
        "        return _RACES.get(context.get('kind')) or []\n"
    )

    def _check(self, source: str) -> tuple[bool, str]:
        from lrd.runtime.policy import validate_policy_source

        return validate_policy_source(source)

    def test_an_ordinary_policy_passes(self) -> None:
        ok, reason = self._check(self.GOOD)
        assert ok, reason

    def test_the_merged_policy_passes(self) -> None:
        """The one this instance actually adopted, verbatim."""
        ok, reason = self._check(
            "from lrd.runtime.policy import Policy as Base\n\n\n"
            "class Policy(Base):\n"
            "    def attempts(self, context: dict) -> list:\n"
            "        return ['fast', 'base']\n"
        )
        assert ok, reason

    def test_an_import_is_refused(self) -> None:
        ok, reason = self._check("import subprocess\n" + self.GOOD)
        assert not ok and "subprocess" in reason

    def test_importing_from_elsewhere_is_refused(self) -> None:
        ok, reason = self._check("from os import system\n" + self.GOOD)
        assert not ok and "os" in reason

    def test_opening_a_file_is_refused(self) -> None:
        ok, reason = self._check(
            self.GOOD.replace("return _RACES", "open('/etc/passwd')\n        return _RACES")
        )
        assert not ok and "open" in reason

    def test_walking_dunders_is_refused(self) -> None:
        """The usual route back to the interpreter from a harmless object."""
        ok, reason = self._check(
            self.GOOD.replace("return _RACES", "x = ().__class__.__bases__\n        return _RACES")
        )
        assert not ok

    def test_source_that_will_not_parse_is_refused(self) -> None:
        ok, reason = self._check("class Policy(:\n")
        assert not ok and "parse" in reason

    def test_a_refused_policy_loads_as_the_default(self, temp_dir: Path) -> None:
        """Same answer as a missing file: the instance keeps working."""
        write_policy(temp_dir, "import os\n\n\nclass Policy(Base):\n    pass\n")

        policy, source = load_policy(temp_dir)

        assert source == "default" and type(policy) is Policy
