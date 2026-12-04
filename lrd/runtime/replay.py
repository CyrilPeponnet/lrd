"""Scoring a policy against what already happened.

A tournament runs several executors on one goal and records what each one
delivered and what it cost. That record is a realised search space: for any
*subset* of those executors, we already know the outcome. So an alternative
policy can be scored without spending anything — which is what makes evolving
decisions cheap enough to iterate on.

The counterfactual is sound only inside what was actually run. A policy that
would have raced a profile nobody ran is unscorable, and this module says so
rather than guessing. Replay tells you whether a policy reaches the same
result for less; it cannot tell you about roads never taken.

Scores use mechanical facts only — did anything get delivered, what did it
cost. Nothing here consults a model, and a policy cannot influence the thing
that measures it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

# Quality when nothing better is recorded. A run either delivered, delivered
# partly, or did not — three levels, all mechanical.
QUALITY = {"success": 1.0, "partial": 0.5, "failure": 0.0}

# Replay is an estimate from a sample, and LLM runs are stochastic: the same
# profile on the same goal does not always succeed. A candidate must therefore
# clear the incumbent by a margin, over enough episodes for the margin to mean
# something — otherwise the loop promotes coin flips. Dream-RSI evaluates on
# every recorded tree and does not address sampling error; this is ours.
GATE_MIN_EPISODES = 5
GATE_MARGIN = 0.02  # dollars per episode


@dataclass
class Weights:
    """What a decision is worth, in units an operator can actually set.

    Dream-RSI scores a policy as ``max(s_v) − β₁·N + β₂·(N/k)``: quality, work
    done, and a bonus for doing that work in parallel. The shape is right and
    the units are not ours — a dimensionless β silently encodes "what is a
    delivered task worth?", and answering that with a magic 0.5 makes every
    ranking arbitrary.

    So the same three terms, priced:

        value = quality × delivery_value − cost − hours × hour_value

    Work is the money actually spent. The parallelism bonus becomes a latency
    penalty that racing *reduces* — same incentive, measured from recorded
    wall-clock rather than counted in rounds.

    Defaults price a delivery at $1 and time at nothing: with runs costing
    cents, cost is then a few percent of the decision. If that makes racing
    look worth it, that is the honest answer, not a bug — lower
    `delivery_value` only if a delivery really is worth little to you.
    """

    delivery_value: float = 1.0
    hour_value: float = 0.0
    token_price: float = 0.0  # dollars per million output tokens

    @classmethod
    def from_config(cls, daemon: dict[str, Any] | None) -> Weights:
        """Read the prices from a daemon config.

        Raises:
            ValueError: on a negative price. Nothing values a delivery below
                nothing, and a minus sign inverts every verdict the gate
                reaches — a typo that would silently promote the worst policy
                available rather than the best.
        """
        settings = daemon or {}
        prices = {
            "delivery_value": float(settings.get("delivery_value", 1.0)),
            "hour_value": float(settings.get("hour_value", 0.0)),
            "token_price": float(settings.get("token_price", 0.0)),
        }
        negative = sorted(name for name, value in prices.items() if value < 0)
        if negative:
            raise ValueError(f"price cannot be negative: {', '.join(negative)}")
        return cls(**prices)

    def describe(self) -> str:
        """The prices in words, for the CLI and any reader of a config."""
        text = f"a delivery is worth ${self.delivery_value:.2f}, an hour" f" ${self.hour_value:.2f}"
        if self.token_price:
            text += f", a million output tokens ${self.token_price:.2f}"
        return text


@dataclass
class Option:
    """One executor's recorded run in an episode.

    Facts as recorded, in their own units: dollars when the provider billed
    us, tokens when it only counted, wall-clock always. Turning those into a
    comparable number is the `Weights`' job, not this record's — a local model
    reports no price, and inventing one here is how a token count ends up
    being compared against a dollar.
    """

    delivered: bool
    cost: float  # dollars the provider reported, 0.0 when it reported none
    quality: float = 0.0
    seconds: float = 0.0
    tokens: float = 0.0  # output tokens, priced only if the operator says so

    def price(self, weights: Weights | None = None) -> float:
        """What this run cost, in dollars.

        Reported dollars plus whatever the operator says their own compute is
        worth. A local model priced at nothing costs nothing — which is the
        honest answer, and leaves quality and wall-clock to decide.
        """
        weights = weights or Weights()
        return self.cost + self.tokens * weights.token_price / 1_000_000.0


@dataclass
class Episode:
    """A decision LRD made, and the outcomes of every option it had.

    Reconstructed by joining a `decision` record to the `tournament` that
    followed it, both already in the run log.
    """

    task_id: str
    point: str
    context: dict[str, Any]
    options: dict[str, Option] = field(default_factory=dict)

    def profiles(self) -> list[str]:
        """The option names this episode recorded, sorted."""
        return sorted(self.options)

    def resolve(self, choice: list[str]) -> list[str] | None:
        """What a choice actually costs us, or None if it cannot be scored.

        An empty choice means "do not race" — the task still runs, on the
        default profile — so it is scorable exactly when that profile was one
        of the recorded options.
        """
        from lrd.runtime.policy import plan_steps

        named = [name for name, _ in plan_steps(choice)] if choice else []
        effective = named or list(choice) or [str(self.context.get("default_profile", ""))]
        if not effective or any(name not in self.options for name in effective):
            return None
        return effective

    def value(
        self,
        choice: list[str],
        weights: Weights | None = None,
        sequential: bool = False,
    ) -> float | None:
        """What this choice was worth, in dollars, or None when unscorable.

        Quality is the *best* of the chosen runs, after Dream-RSI's
        ``max(s_v)``: racing is worth something precisely because you keep the
        best answer and discard the rest.

        Latency is wall-clock, so runs in parallel cost the longest of them
        rather than their sum — which is how the paper's parallelism bonus
        earns its keep here without counting rounds.
        """
        weights = weights or Weights()
        effective = self.resolve(choice)
        if effective is None:
            return None
        if sequential:
            return self._escalating(effective, choice, weights)
        chosen = [self.options[name] for name in effective]
        quality = max(option.quality for option in chosen)
        cost = sum(option.price(weights) for option in chosen)
        hours = max(option.seconds for option in chosen) / 3600.0
        return quality * weights.delivery_value - cost - hours * weights.hour_value

    def walk(
        self, effective: list[str], plan: list[Any], weights: Weights
    ) -> tuple[float, float, float, list[str]]:
        """Run an ordered plan over the record: what it got, and what it spent.

        One walk, used by `value` for the score and by `score` for the
        aggregates it reports. Two implementations would disagree the moment a
        step carried a budget — the value would honour the cut-off and the
        reported wall-clock would not, which is exactly the bug this replaced.

        Returns:
            (quality, cost, seconds, profiles actually run).
        """
        from lrd.runtime.policy import plan_steps

        budgets = dict(plan_steps(plan))
        cost = seconds = quality = 0.0
        used: list[str] = []
        for name in effective:
            option = self.options[name]
            budget = budgets.get(name)
            spent = min(option.seconds, budget) if budget else option.seconds
            delivered = option.delivered and (budget is None or option.seconds <= budget)
            cost += option.price(weights)
            seconds += spent
            quality = max(quality, option.quality if delivered else 0.0)
            used.append(name)
            if delivered:
                break
        return quality, cost, seconds, used

    def _escalating(self, effective: list[str], plan: list[Any], weights: Weights) -> float:
        """What an ordered plan cost, stopping at the first delivery.

        A race pays every option and waits for the slowest. A plan pays only
        as far as it had to go, and waits for each in turn.

        A step may carry a budget, and it changes the answer completely. A
        cheap profile that fails *slowly* is worse than the capable one it was
        meant to save: on this instance's own history the cheap profile took
        7.7x longer on the runs it lost than on the runs it won. Cut it off at
        a budget and the recorded run counts as a failure costing exactly that
        much — which is what would have happened.
        """
        quality, cost, seconds, _ = self.walk(effective, plan, weights)
        return quality * weights.delivery_value - cost - seconds / 3600.0 * weights.hour_value


@dataclass
class Score:
    """How a policy did over a history, and what drove it."""

    value: float = 0.0  # mean dollars per episode
    scored: int = 0
    skipped: int = 0
    delivered: int = 0
    cost: float = 0.0  # mean dollars spent per episode
    cost_ratio: float = 0.0  # share of the fan-out it bought
    quality: float = 0.0  # mean of the best chosen run
    latency: float = 0.0  # mean hours of wall-clock per episode

    def better_than(self, other: Score, margin: float = GATE_MARGIN) -> bool:
        """The gate's comparison: is this score ahead of another by more than the margin?"""
        return self.value - other.value > margin

    def summary(self) -> str:
        if not self.scored:
            return "no scorable episodes"
        return (
            f"${self.value:.3f}/episode over {self.scored} "
            f"({self.delivered}/{self.scored} delivered, quality {self.quality:.2f}, "
            f"${self.cost:.3f} spent, {self.cost_ratio:.0%} of fan-out)"
        )


def _options(candidates: list[dict[str, Any]]) -> dict[str, Option]:
    """Per-profile outcomes, each keeping the units it was actually recorded in.

    Runs that never reached a model are dropped rather than scored.

    An earlier version picked one basis per episode — dollars if every
    candidate reported them, else tokens, else a flat 1.0 per run. Every
    branch of that was wrong somewhere: one unpriced local peer silently
    de-priced the cloud runs beside it, and a token basis put a four-figure
    cost against a delivery worth $1, so a *failed* cheap run outscored a
    successful one. Record what happened; let `Weights` price it.
    """
    options = {}
    for candidate in candidates:
        profile = str(candidate.get("profile") or "")
        if not profile:
            continue
        usage = candidate.get("usage") or {}
        # A call the provider refused is not evidence about the profile that
        # would have served it. Scoring it as a failure teaches the policy to
        # avoid a perfectly good executor because a key expired — the same
        # reason the daemon keeps abandoned runs out of this record.
        if usage.get("provider_error"):
            continue
        outcome = str(candidate.get("outcome") or "")
        # A judged score may refine quality, but the gate floors it: a run that
        # did not deliver scores zero however well it describes itself. That is
        # the lesson of DGM's node 114 — never let the judged number rescue a
        # mechanical failure.
        quality = QUALITY.get(outcome, 0.0)
        scored = candidate.get("score")
        if scored is not None and outcome == "success":
            quality = max(0.0, min(1.0, float(scored)))
        options[profile] = Option(
            delivered=outcome == "success",
            cost=float(usage.get("cost_usd") or 0.0),
            quality=quality,
            seconds=float(usage.get("duration_ms") or 0.0) / 1000.0,
            tokens=float(usage.get("output_tokens") or 0.0),
        )
    return options


@dataclass
class Rate:
    """What one profile did across a whole history.

    An aggregate, unlike `Score`, which is about a policy: this is the
    evidence a policy gets to reason over. Latency is a median because one
    stalled run should not make an executor look slow.
    """

    runs: int = 0
    delivered: int = 0
    cost: float = 0.0  # total dollars the provider reported
    tokens: float = 0.0  # total output tokens
    # Split by outcome, because the difference is the whole story. A profile
    # that fails *slowly* costs more than the one it was meant to save, and a
    # single median hides that completely — it was found by hand, not by
    # anything that read this, which is why the split is reported now.
    won_seconds: list[float] = field(default_factory=list)
    lost_seconds: list[float] = field(default_factory=list)

    @property
    def cost_per_run(self) -> float:
        """Dollars per run, or 0.0 when nothing ran."""
        return self.cost / self.runs if self.runs else 0.0

    @property
    def seconds(self) -> list[float]:
        return self.won_seconds + self.lost_seconds

    @property
    def thin(self) -> bool:
        return self.runs < GATE_MIN_EPISODES

    @staticmethod
    def _median(values: list[float]) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        middle = len(ordered) // 2
        if len(ordered) % 2:
            return ordered[middle]
        return (ordered[middle - 1] + ordered[middle]) / 2.0

    @property
    def median_seconds(self) -> float:
        return self._median(self.seconds)

    @property
    def median_won(self) -> float:
        return self._median(self.won_seconds)

    @property
    def median_lost(self) -> float:
        return self._median(self.lost_seconds)

    def line(self, name: str) -> str:
        """One line of evidence about this profile.

        Shows what the runs actually reported: dollars from a billed provider,
        raw tokens from a local one. Never a dollar sign over a token count.
        """
        parts = [f"{name}: delivered {self.delivered}/{self.runs}"]
        if self.runs and self.cost:
            parts.append(f"${self.cost / self.runs:.3f}/run")
        elif self.runs and self.tokens:
            parts.append(f"{self.tokens / self.runs:,.0f} out-tok/run, unpriced")
        if self.lost_seconds and self.won_seconds:
            parts.append(
                f"{self.median_won:.0f}s median when it delivers,"
                f" {self.median_lost:.0f}s when it does not"
            )
        elif any(self.seconds):
            parts.append(f"{self.median_seconds:.0f}s median")
        return ", ".join(parts) + ("  ← thin sample" if self.thin else "")


UNLABELLED = "unlabelled"


def kind_rates(history: list[Episode]) -> dict[str, dict[str, Rate]]:
    """Per goal-kind, per profile — evidence a conditional policy could use.

    `rates()` asks "how good is this profile?". This asks "at what?", which is
    the question no constant policy can act on. One sample per episode is an
    outcome, not a rate; only the aggregate is evidence.

    The kind is the one the submitter *declared*, never one inferred from the
    goal text. Inference was tried and is in the spec: bucketing 15 goals by
    their keywords produced 15 buckets of one run each, which is precisely the
    problem this exists to fix. And the property run 3 actually turned on —
    that a profile was quick on easy work and fell apart on hard work — is not
    in the goal text at all, so no reader of it could have found it.

    Args:
        history: Episodes from `episodes()`.

    Returns:
        kind -> profile -> what it did. Kinds are ordered by how much
        evidence each has — most episodes first — with the name breaking ties;
        profiles within a kind stay in name order. Tasks with no kind
        aggregate under `UNLABELLED`.
    """
    found: dict[str, dict[str, Rate]] = {}
    for episode in history:
        kind = str(episode.context.get("kind") or "") or UNLABELLED
        bucket = found.setdefault(kind, {})
        for name, option in episode.options.items():
            rate = bucket.setdefault(name, Rate())
            rate.runs += 1
            rate.delivered += int(option.delivered)
            rate.cost += option.cost
            rate.tokens += option.tokens
            (rate.won_seconds if option.delivered else rate.lost_seconds).append(option.seconds)
    ordered = sorted(
        found.items(), key=lambda item: (-sum(r.runs for r in item[1].values()), item[0])
    )
    return {kind: dict(sorted(bucket.items())) for kind, bucket in ordered}


class EvidenceCost(NamedTuple):
    """What a replay tape cost: value forgone, and how far it reaches."""

    spent: float
    episodes: int


def evidence_cost(history: list[Episode], weights: Weights | None = None) -> EvidenceCost:
    """What the tape cost to produce, against never having raced.

    Replay is free; the *evidence* is not. Every tournament pays for options
    the default profile would not have run, and a candidate's saving is only
    real once it has repaid that. Reporting the saving alone flatters the loop.

    Measured in the same units as everything else — value forgone, so a race
    that raised quality is credited for it and a race that changed nothing is
    charged in full.

    Args:
        history: Episodes from `episodes()`.
        weights: What a delivery and an hour are worth.

    Returns:
        (value forgone, episodes it could be measured over).
    """
    spent, counted = 0.0, 0
    for episode in history:
        alone = episode.value([], weights)  # empty choice = the default profile
        raced = episode.value(list(episode.options), weights)
        if alone is None or raced is None:
            continue
        spent += alone - raced
        counted += 1
    return EvidenceCost(spent, counted)


def informative_kinds(history: list[Episode]) -> dict[str, dict[str, Rate]]:
    """The per-kind breakdown, when there is anything to compare.

    One kind says nothing a plain profile rate does not, and a kind only one
    profile ever ran cannot be compared. Reporting either would dress a single
    number up as a finding.

    Args:
        history: Episodes from `episodes()`.

    Returns:
        kind -> profile -> Rate, or {} when the breakdown carries no signal.
    """
    kinds = {
        kind: b for kind, b in kind_rates(history).items() if kind != UNLABELLED and len(b) > 1
    }
    return kinds if len(kinds) > 1 else {}


def raced_together(history: list[Episode]) -> dict[str, dict[tuple[str, ...], int]]:
    """Per kind, which profile *sets* actually ran against each other.

    The per-profile and per-kind rates answer "how good is this profile?",
    aggregating a profile's runs across every race it happened to be in. That
    is not the question replay can settle. A choice is scored on an episode
    only when every profile it names ran *there*, so what a candidate policy
    may propose is bounded by the combinations on this list, not by the rates.

    Reporting the rates without this is what sank a live proposal: the record
    showed deep losing to base on tooling, the agent duly moved tooling to
    base-with-fast, and no episode had ever raced those two on a tooling goal,
    so the gate scored the change at exactly zero and killed it.

    Returns:
        kind -> sorted profile tuple -> how many episodes raced it.
    """
    found: dict[str, dict[tuple[str, ...], int]] = {}
    for episode in history:
        kind = str(episode.context.get("kind") or "") or UNLABELLED
        combo = tuple(episode.profiles())
        bucket = found.setdefault(kind, {})
        bucket[combo] = bucket.get(combo, 0) + 1
    return {
        kind: dict(sorted(bucket.items(), key=lambda item: (-item[1], item[0])))
        for kind, bucket in found.items()
    }


def rates(history: list[Episode]) -> dict[str, Rate]:
    """Per-profile outcomes across the history, best-known evidence first.

    Args:
        history: Episodes from `episodes()`.

    Returns:
        Profile name → what it did, in name order so output is reproducible.
    """
    tally: dict[str, Rate] = {}
    for episode in history:
        for name, option in episode.options.items():
            rate = tally.setdefault(name, Rate())
            rate.runs += 1
            rate.delivered += int(option.delivered)
            rate.cost += option.cost
            rate.tokens += option.tokens
            (rate.won_seconds if option.delivered else rate.lost_seconds).append(option.seconds)
    return dict(sorted(tally.items()))


def pricing_note(seen: dict[str, Rate], weights: Weights | None = None) -> str:
    """A warning when some profile in this history carries no price, or "".

    A local model bills nothing, so it scores as free — which is right when
    the hardware is already paid for, and badly wrong when it is sitting
    beside a billed executor it will now always undercut. That is the trap the
    old per-episode cost basis was trying to avoid; it avoided it by throwing
    the billed executor's real price away too. Naming the unpriced profiles
    costs a line and leaves the judgement where it belongs.
    """
    weights = weights or Weights()
    if weights.token_price:
        return ""
    free = [name for name, rate in seen.items() if rate.runs and not rate.cost]
    if not free:
        return ""
    if not any(seen[name].tokens for name in free):
        return (
            f"{', '.join(free)} reported neither price nor tokens — they score as free,"
            " leaving quality and wall-clock to decide."
        )
    consequence = (
        "they undercut every billed profile"
        if len(free) < len(seen)
        else "scoring rests on quality and wall-clock"
    )
    return (
        f"{', '.join(free)} reported no price, so {consequence} — set daemon.token_price"
        " (dollars per million output tokens) to weigh compute."
    )


def episodes(
    data_path: str | Path,
    point: str = "competitors",
    limit: int | None = None,
) -> list[Episode]:
    """Rebuild scorable episodes from the run log.

    Args:
        data_path: Instance data directory.
        point: Decision point to reconstruct.
        limit: When set, keep only the most recent N episodes.

    Returns:
        Episodes with at least two recorded options — fewer is nothing to
        choose between.
    """
    from lrd.runtime.audit import read_events

    races = {
        str(event.get("task_id", "")): event.get("candidates") or []
        for event in read_events(data_path, "tournament")
    }

    # One episode per task, not per decision. A task requeued after a crash or
    # a daemon restart is decided again, but only the race that actually ran is
    # recorded — so joining every decision to that one tournament counted the
    # same evidence twice, and a task unlucky enough to be interrupted got a
    # double vote in every gate. The last decision is the one the recorded
    # race followed; the earlier ones describe runs whose outcomes do not exist.
    latest: dict[str, dict[str, Any]] = {}
    for event in read_events(data_path, "decision"):
        if event.get("point") == point:
            latest[str(event.get("task_id", ""))] = event

    found = []
    for task_id, event in latest.items():
        options = _options(races.get(task_id) or [])
        if len(options) < 2:
            continue
        found.append(
            Episode(
                task_id=task_id,
                point=point,
                context=dict(event.get("context") or {}),
                options=options,
            )
        )
    if limit is not None:
        # `found[-0:]` is the whole list, so asking for none would return all
        return found[-limit:] if limit > 0 else []
    return found


def score(
    policy: Any,
    history: list[Episode],
    point: str = "competitors",
    weights: Weights | None = None,
) -> Score:
    """Run a policy over recorded episodes and score its choices.

    A policy that raises is not disqualified silently — the episode is skipped
    and counted, so a candidate that crashes on half the history cannot look
    good on the other half.

    Args:
        policy: Anything with the decision point as a method.
        history: Episodes from `episodes()`.
        point: Decision point being scored.
        weights: What a delivery and an hour are worth.

    Returns:
        The aggregate score, in dollars per episode.
    """
    weights = weights or Weights()
    # An ordered plan stops at the first delivery; a race pays for everything
    sequential = point == "attempts"
    result = Score()
    values, ratios, costs, qualities, hours = [], [], [], [], []

    for episode in history:
        try:
            choice = getattr(policy, point)(episode.context)
        except Exception:
            result.skipped += 1
            continue
        if not isinstance(choice, list):
            result.skipped += 1
            continue

        # A plan's steps may be mappings carrying a budget, so they are passed
        # through as they came; only a race is a plain list of names.
        picked: list[Any] = choice if sequential else [str(name) for name in choice]
        value = episode.value(picked, weights, sequential)
        if value is None:
            result.skipped += 1
            continue

        effective = episode.resolve(picked) or []
        total = sum(option.price(weights) for option in episode.options.values())
        if sequential:
            # The same walk `value` used, so a budgeted step cannot be honoured
            # in the score and ignored in the wall-clock this reports
            quality, spent, seconds, used = episode.walk(effective, picked, weights)
            delivered = quality > 0
        else:
            chosen = [episode.options[name] for name in effective]
            quality = max(option.quality for option in chosen)
            spent = sum(option.price(weights) for option in chosen)
            seconds = max(option.seconds for option in chosen)
            delivered = any(option.delivered for option in chosen)
            used = effective
        values.append(value)
        costs.append(spent)
        ratios.append(spent / total if total else len(used) / len(episode.options))
        qualities.append(quality)
        hours.append(seconds / 3600.0)
        result.delivered += int(delivered)

    def mean(numbers: list[float]) -> float:
        return sum(numbers) / len(numbers) if numbers else 0.0

    result.scored = len(values)
    result.value = mean(values)
    result.cost = mean(costs)
    result.cost_ratio = mean(ratios)
    result.quality = mean(qualities)
    result.latency = mean(hours)
    return result


def crossover(a: Score, b: Score, at: Weights | None = None) -> float | None:
    """The price of an hour at which two policies tie, or None if never.

    Value is linear in `hour_value` — ``value(h) = value(h₀) − (h − h₀)·latency``
    — so the point where a cheaper-but-slower policy stops winning is
    arithmetic on two scores already computed, not a sweep. It is the number
    an operator actually needs: not "which is better?" but "how much would my
    time have to be worth for the answer to change?".

    Args:
        a: One score.
        b: The other, computed over the same history at the same weights.
        at: The weights both were scored at.

    Returns:
        Dollars per hour, or None when the two never cross at a sane price.
    """
    gap = a.latency - b.latency
    if not a.scored or not b.scored or abs(gap) < 1e-12:
        return None
    weights = at or Weights()
    price = weights.hour_value + (a.value - b.value) / gap
    return price if price > 0 else None


# Points replay can score. A tournament records what several profiles did on
# one goal, so anything choosing *among profiles* is scorable from it; `peer`
# is not, because no peer's counterfactual was ever run.
SCORABLE_POINTS = ("competitors", "attempts")


def comparable(
    a: Any, b: Any, history: list[Episode], point: str, weights: Weights | None = None
) -> list[Episode]:
    """Episodes *both* policies can be scored on.

    A policy is unscorable on an episode whose recorded options do not include
    what it would have chosen, and `score` skips those. So two policies scored
    over the same history can be scored over different *subsets* of it, and
    comparing their means then compares answers to different questions.

    On a real 48-episode tape the incumbent was scorable on 36, the candidate
    on 40, and both on 33 — and the measured delta differed by 3.3x depending
    on whether the comparison was restricted to the shared episodes. The
    verdict happened to survive; the sign is not guaranteed to.

    Args:
        a: One policy.
        b: The other.
        history: Episodes to filter.
        point: Decision point both are asked.
        weights: What a delivery and an hour are worth.

    Returns:
        The episodes on which a comparison is meaningful.
    """
    sequential = point == "attempts"
    shared = []
    for episode in history:
        try:
            first = episode.value(getattr(a, point)(episode.context), weights, sequential)
            second = episode.value(getattr(b, point)(episode.context), weights, sequential)
        except Exception:
            continue
        if first is not None and second is not None:
            shared.append(episode)
    return shared


def gate_policy(
    experiment_data: str | Path,
    data_path: str | Path,
    point: str = "",
    weights: Weights | None = None,
    min_episodes: int = GATE_MIN_EPISODES,
    margin: float = GATE_MARGIN,
    recorded_as: str = "",
) -> tuple[bool, str]:
    """Would this experiment's policy have done better than the one in force?

    The cheap gate in front of the expensive one: a candidate that loses on
    history never reaches live traffic or the judge. Because the incumbent is
    always among the compared, a policy can only be promoted by beating what
    it replaces — Dream-RSI's monotonicity, for the price of arithmetic.

    **Every point the candidate overrides is scored**, not one named by the
    caller. A policy that changes `attempts` while the gate looks at
    `competitors` sees no change and passes for free, which is how a gate
    stops being one.

    Episodes come from tournaments whatever point is being judged: a race is
    the only decision that records what the alternatives would have done, and
    that counterfactual is the whole mechanism.

    Silence is not failure. With no policy in the experiment, or no history to
    replay, this abstains and lets the canary and the judge decide; refusing
    to promote anything until evidence exists would stall the loop forever.

    Args:
        experiment_data: The experiment worktree's data directory.
        data_path: The live instance, whose run log supplies the history.
        point: Judge only this point, instead of every overridden one.
        recorded_as: Which recorded decisions supply the episodes.

    Returns:
        (ok, detail) — detail is recorded either way.
    """
    from lrd.runtime.policy import POINTS, POLICY_DIR, POLICY_FILE, Policy, load_policy

    if not (Path(experiment_data) / POLICY_DIR / POLICY_FILE).exists():
        return True, "no policy change"

    incumbent, _ = load_policy(data_path)
    candidate, source = load_policy(experiment_data)
    if source == "default":
        return False, "policy present but could not be loaded"

    changed = [
        name
        for name in ((point,) if point else POINTS)
        if getattr(type(candidate), name, None) is not getattr(Policy, name, None)
    ]
    if not changed:
        return True, "policy overrides nothing"
    judged = [name for name in changed if name in SCORABLE_POINTS]
    if not judged:
        return True, f"{', '.join(changed)} cannot be replayed — left to the canary"

    history = episodes(data_path, recorded_as or "competitors")
    if len(history) < min_episodes:
        # Too thin to be evidence. Abstain rather than block: the canary and
        # the judge still stand behind this, and refusing everything until a
        # history exists would stall the loop permanently.
        return True, f"only {len(history)} episodes recorded (need {min_episodes}) — not replayed"

    notes = []
    for name in judged:
        # Whether the candidate works at all is asked of the whole history:
        # a policy that raises everywhere has no shared episodes, and must be
        # killed rather than abstained on for lack of evidence.
        attempted = score(candidate, history, name, weights)
        if attempted.skipped > attempted.scored:
            return False, f"{name}: {attempted.summary()} — candidate failed on most episodes"

        # Then both are scored on the same episodes, or the means answer
        # different questions and the difference between them means nothing
        shared = comparable(incumbent, candidate, history, name, weights)
        if len(shared) < min_episodes:
            return True, (
                f"{name}: only {len(shared)} episodes score both policies "
                f"(need {min_episodes}) — not replayed"
            )
        before = score(incumbent, shared, name, weights)
        after = score(candidate, shared, name, weights)
        delta = after.value - before.value
        detail = f"{name}: {after.summary()} vs incumbent {before.summary()} [{delta:+.3f}/episode]"
        if delta < margin:
            return False, f"{detail} — inside the {margin:+.3f} margin, not evidence"
        notes.append(detail)
    return True, " | ".join(notes)


def report(
    data_path: str | Path,
    point: str = "competitors",
    limit: int = 8,
    weights: Weights | None = None,
) -> str:
    """What the decision record says, for an agent about to propose a change.

    The policy-development half of the loop: an agent cannot improve a
    decision it cannot see being made. This renders the incumbent's score and
    a sample of real decisions with their outcomes — evidence, not advice.

    The prices must be the ones the gate will use. They were not: this scored
    the record with the defaults while the daemon gated with the operator's
    configuration, so an agent reading "an hour is worth $0.00" proposed
    racing every profile on every goal — correct at that price, and rejected
    at the $5.00 the gate actually applied. A proposer optimising a different
    objective from its judge will keep producing reasonable, doomed work.

    Args:
        data_path: Instance data directory.
        point: Decision point to report on.
        limit: How many episodes to show.
        weights: What a delivery, an hour and a token are worth — the same
            prices the gate will score against.

    Returns:
        A prompt-ready block, or "" when there is nothing recorded yet.
    """
    from lrd.runtime.policy import load_policy

    history = episodes(data_path, point)
    if not history:
        return ""

    weights = weights or Weights()
    policy, source = load_policy(data_path)
    current = score(policy, history, point, weights)

    lines = [
        f"Current policy: {source}",
        f"Prices your change will be scored against: {weights.describe()}",
        f"Replay score: {current.summary()}",
        "",
        "Per profile, across the whole history (small samples are not evidence):",
    ]
    seen = rates(history)
    lines += [f"- {rate.line(name)}" for name, rate in seen.items()]
    if note := pricing_note(seen, weights):
        lines += ["", note]
    if kinds := informative_kinds(history):
        lines += [
            "",
            "By goal kind — where a profile is better at *some* work, a conditional",
            "policy can beat any constant one (a kind with one run is not evidence):",
        ]
        for kind, bucket in kinds.items():
            lines.append(
                f"- {kind}: " + "; ".join(rate.line(name) for name, rate in bucket.items())
            )
    lines += [
        "",
        "What is scorable: replay scores a choice on an episode only when every",
        "profile it names was run there. A pairing nobody has raced together scores",
        "as no evidence, not as an improvement — whatever the rates above suggest.",
        "Raced together so far (kind: profiles ×episodes):",
    ]
    for kind, combos in raced_together(history).items():
        shown = ", ".join(f"{{{'+'.join(combo)}}} ×{n}" for combo, n in combos.items())
        lines.append(f"- {kind}: {shown}")
    lines += [
        "",
        "Recent decisions (goal → chosen, and what each option actually did):",
    ]
    for episode in history[-limit:]:
        goal = str(episode.context.get("goal", ""))[:60]
        chosen = getattr(policy, point)(episode.context)
        outcomes = ", ".join(
            f"{name}={'ok' if option.delivered else 'failed'}@{option.cost:g}"
            for name, option in sorted(episode.options.items())
        )
        lines.append(f"- {goal!r} → {chosen or 'no race'} [{outcomes}]")
    return "\n".join(lines)
