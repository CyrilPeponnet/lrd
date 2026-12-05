"""Harness evolution: branch experiments, merged on a paired measurement.

What evolves is state, not the binary: persona, skills, prompts and tool policy
in the instance repo. Orchestrator code stays generic (docs/DESIGN.md,
"Evolution").

The mechanism is an experiment, not a patch review:

1. **Check** — `lrd evolution check` refuses a branch whose harness would not
   load, since a silently dropped skill reads as "no effect".
2. **Propose** — a proposal goal edits harness files in a dedicated worktree
   on an ``evolve/<name>`` branch.
3. **Pair** — every ordinary goal also runs on the experiment's harness, same
   task, same minute; only the baseline delivers.
4. **Judge** — after ``EVOLUTION_MIN_GOALS`` pairs the review reads the paired
   difference and rules merge / kill / continue.
5. **Probation** — a merge is watched against the pre-merge baseline and
   reverted by a commit if it scores worse.

Two invariants are mechanical, not judged:

- **Immutable base**: a branch whose diff touches anything outside the allowed
  harness paths is killed outright.
- **Limits**: one active branch, a 7-day age limit, and the minimum number of
  pairs. Constants, not config.
"""

import json
import shutil
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from lrd.core import git, runlog
from lrd.core.result import Result

# One. Three arms against one shared baseline, each seeing about a dozen runs,
# judged by |Δ| ≥ 15%, gives a 51.4% chance that at least one "wins" under a
# pure null — measured on this instance's own telemetry
# (docs/DESIGN.md, "Measuring a harness change"). A corpus that cannot power one arm
# cannot power three, and their agreement is not corroboration: every
# baseline goal accrues into every active experiment's window, so concurrent
# arms share one control and move together by construction.
EVOLUTION_MAX_BRANCHES = 1
EVOLUTION_MAX_AGE_DAYS = 7
#: Goals per arm before an experiment is reviewed. Was 3, which is below the
#: resolution of anything worth merging — measured, not asserted. A candidate
#: on a 20-task gated corpus read **−25% tool calls at n=4** and **−10% at
#: n=13**, against a noise floor of ±15% established by running the *same*
#: harness twice (278 calls vs 238). Reviewed at 3 it would have looked like a
#: clear win; reviewed at 13 it is indistinguishable from nothing. The gate
#: was not too strict — it was being asked before the evidence existed.
#:
#: Ten was still far too few, and now there is a number rather than an
#: intuition. Fitting a random-effects model to 94 baseline runs over 20 tasks
#: gives within-task sd 7.10 tool calls and ICC 0.165, so the minimum
#: detectable effect at n=10 is **21.7%** — the gate was structurally blind to
#: anything smaller, whatever test it used. 47 paired runs per arm buys 10% at
#: 80% power, and costs 26 minutes and 21 cents on this instance
#: (docs/DESIGN.md, "Measuring a harness change").
#:
#: Raising it is only safe **because the arms are now paired**
#: (`evolution_paired`). More samples of a biased estimator make a wrong
#: answer more precise: unpaired arms run different tasks, and the mix bias
#: measured −23% on one arm, larger than any scaffolding effect ever seen
#: here. Pairing removes that bias; it removes only a sixth of the variance,
#: which is why the sample size had to move as well.
EVOLUTION_MIN_GOALS = 47
# A merge is watched for this many goals before it is trusted, and reverted if
# the harness scores this much worse than it did before. Replay and the judge
# both reason about a fixed past; only the world can say a merge was wrong.
EVOLUTION_REGRESSION_MARGIN = 0.1
EVOLUTION_SOURCE_PREFIX = "evolution:"


def _cs_radius(sd: float, n: int, alpha: float = 0.05, n0: int = 47) -> float:
    """Radius of an anytime-valid confidence sequence for a mean.

    The normal-mixture boundary of the asymptotic confidence sequence
    (Waudby-Smith, Arbour, Sinha, Kennedy & Ramdas, "Time-uniform central
    limit theory"), tuned to be tightest at `n0`. It holds at every n at once,
    which a fixed 95% interval does not: the review re-reads this number every
    interval once a branch is ripe, and five looks at a 95% interval are not a
    95% interval. Measured here, a change read "continue" at 47 pairs and
    "merge" at 94. The price is width: 1.549x the fixed interval at n0.
    """
    import math

    rho2 = (-2 * math.log(alpha) + math.log(-2 * math.log(alpha) + 1)) / n0
    v = n * rho2 + 1
    return sd * math.sqrt(2 * v / (n * n * rho2) * math.log(math.sqrt(v) / alpha))


def _binom_two_sided(k: int, n: int) -> float:
    """Exact two-sided sign-test p-value: k successes of n at p = 1/2."""
    from math import comb

    if n == 0:
        return 1.0
    tail: float = sum(comb(n, i) for i in range(0, min(k, n - k) + 1)) / 2**n
    return min(1.0, 2 * tail)


def paired_effect(data_path: str | Path, harness: str) -> dict[str, Any] | None:
    """The within-pair effect on tool calls, and on correctness.

    The arms are paired by co-running, and until this existed **nothing used
    that**. `stats()` handed the judge two means, so a judge looking at a
    paired experiment reasoned about it as though the arms were independent —
    and said so: shown +14% against a 10% floor it answered "it *may be* a
    real effect", when the paired interval excluded zero and the answer was
    "it is". Pairing that is collected and never computed buys the bias
    correction and throws away the precision.

    The interval is an anytime-valid confidence sequence (`_cs_radius`), so
    reading it again at every review does not inflate the false-merge rate.

    Correctness is paired too: of the tasks both arms were verified on, the
    ones only one arm passed. That is the number a correctness change moves —
    the means of two verified rates near 100% hide it.

    Read from the `paired_arm` audit events rather than the experiment's
    running totals, because a pair is the unit and a total cannot be
    un-summed. It is also what survives the experiment: the totals die with
    the record when a branch is reaped.

    Returns None when there is nothing to say — fewer than three pairs, or no
    audit trail — rather than a number computed from too little.
    """
    import math
    import statistics as st

    from lrd.runtime.audit import read_events

    arms, duplicates, stale = _arms(read_events(data_path, "paired_arm"), harness)
    if not arms:
        return None
    base = {e["task_id"]: e for e in read_events(data_path, "outcome") if e.get("task_id")}

    diffs: list[float] = []
    branch_only = baseline_only = both_verified = 0
    for task_id, record in arms.items():
        outcome = base.get(task_id) or {}
        b = int((outcome.get("usage") or {}).get("tool_calls") or 0)
        a = int(record.get("tool_calls") or 0)
        if b > 0 and a > 0:
            diffs.append(math.log(a) - math.log(b))
        bv, av = outcome.get("verified"), record.get("verified")
        if bv is not None and av is not None:
            both_verified += 1
            branch_only += bool(av and not bv)
            baseline_only += bool(bv and not av)
    if len(diffs) < 3:
        return None

    mean = st.mean(diffs)
    radius = _cs_radius(st.stdev(diffs), len(diffs), n0=EVOLUTION_MIN_GOALS)
    lo, hi = mean - radius, mean + radius
    discordant = branch_only + baseline_only
    return {
        "pairs": len(diffs),
        "tool_calls_pct": round(100 * (math.exp(mean) - 1), 1),
        "cs95_pct": [round(100 * (math.exp(lo) - 1), 1), round(100 * (math.exp(hi) - 1), 1)],
        "excludes_zero": bool(lo > 0 or hi < 0),
        "direction": "worse" if mean > 0 else "better",
        "verified_pairs": both_verified,
        "verified_branch_only": branch_only,
        "verified_baseline_only": baseline_only,
        "verified_p": round(_binom_two_sided(branch_only, discordant), 4) if discordant else None,
        "duplicate_arms": duplicates,
        "stale_arms": stale,
    }


def _arms(events: list[dict[str, Any]], harness: str) -> tuple[dict[str, dict[str, Any]], int, int]:
    """One arm per task for `harness`, from the harness it is now; and what was dropped.

    Two ways a pair can claim to be something it is not, and both used to be
    silent. A second `paired_arm` event for the same task overwrote the first
    in a dict comprehension — the first is kept now, and counted. And an arm
    run on an earlier commit of the harness — a same-name experiment
    superseded, a branch changed after it took traffic — measured a harness
    that no longer exists: arms whose `harness_sha` differs from the latest
    one recorded are left out (events from before the field existed carry
    none and are kept). Harness² fingerprints every rollout the same way, and
    refuses one from another configuration.
    """
    mine = [e for e in events if e.get("harness") == harness and e.get("task_id")]
    current = next((e["harness_sha"] for e in reversed(mine) if e.get("harness_sha")), "")
    arms: dict[str, dict[str, Any]] = {}
    duplicates = stale = 0
    for event in mine:
        sha = event.get("harness_sha") or ""
        if current and sha and sha != current:
            stale += 1
            continue
        if event["task_id"] in arms:
            duplicates += 1
            continue
        arms[event["task_id"]] = event
    return arms, duplicates, stale


@dataclass
class Experiment:
    """An active harness experiment: a branch being exercised by live traffic."""

    name: str
    branch: str
    base_branch: str
    worktree: str
    data_rel: str  # data dir path relative to the instance repo root
    hypothesis: str = ""
    created: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    # Outcome aggregates: tasks routed through this harness...
    goals: int = 0
    score_sum: float = 0.0
    successes: int = 0
    # Gated tasks only: a verifier is executable ground truth, and it is the
    # one number here an LLM did not produce. `score_sum` is a judge's rubric
    # and `successes` is the executor's own claim that its process ended well
    # — a run that reported "blocked, I could not reach the service" counts a
    # success by that measure. Counted apart and reported apart, for the same
    # reason the ledger counts per kind: falling back to a weaker aggregate
    # silently swaps the evidence for something else.
    verified: int = 0
    verified_passes: int = 0
    # Work done per goal, counted not judged. Measured on a 20-task gated
    # corpus: correctness saturated at 20/20 on both arms, while tool calls
    # varied 278 vs 238 between two runs of the *same* harness. Where an
    # instance is already correct on its traffic, cost is the only axis with
    # signal left — and a gate that cannot see it cannot reward the change
    # that halves the flailing.
    tool_calls: int = 0
    turns: int = 0
    # ...vs tasks on the baseline harness in the same window
    baseline_goals: int = 0
    baseline_score_sum: float = 0.0
    baseline_successes: int = 0
    baseline_verified: int = 0
    baseline_verified_passes: int = 0
    baseline_tool_calls: int = 0
    baseline_turns: int = 0
    next_review_goals: int = EVOLUTION_MIN_GOALS
    # A judge verdict awaiting human approval (only when auto-merge is off).
    # While set, the experiment is not re-reviewed and receives no traffic.
    verdict: str = ""
    verdict_reasoning: str = ""
    verdict_at: str = ""

    @property
    def age_days(self) -> float:
        try:
            created = datetime.fromisoformat(self.created)
        except ValueError:
            return 0.0
        return (datetime.now(UTC) - created).total_seconds() / 86400

    def is_expired(self) -> bool:
        return self.age_days > EVOLUTION_MAX_AGE_DAYS

    def is_reviewable(self) -> bool:
        if self.verdict:
            return False  # already judged; waiting on a human decision
        return self.goals >= max(EVOLUTION_MIN_GOALS, self.next_review_goals)

    def is_pending_approval(self) -> bool:
        return bool(self.verdict)

    def stats(self) -> dict[str, Any]:
        """Branch vs baseline outcome evidence for the judge."""

        def _side(
            goals: int,
            score_sum: float,
            successes: int,
            gated: int,
            passes: int,
            calls: int,
            turns: int,
        ) -> dict[str, Any]:
            return {
                "goals": goals,
                # Strongest first: these two are the only ones no model authored.
                "verified_goals": gated,
                "verified_rate": round(passes / gated, 3) if gated else None,
                "tool_calls_per_goal": round(calls / goals, 1) if goals else None,
                "turns_per_goal": round(turns / goals, 1) if goals else None,
                "mean_score": round(score_sum / goals, 3) if goals else None,
                "success_rate": round(successes / goals, 3) if goals else None,
            }

        return {
            "branch": _side(
                self.goals,
                self.score_sum,
                self.successes,
                self.verified,
                self.verified_passes,
                self.tool_calls,
                self.turns,
            ),
            "baseline": _side(
                self.baseline_goals,
                self.baseline_score_sum,
                self.baseline_successes,
                self.baseline_verified,
                self.baseline_verified_passes,
                self.baseline_tool_calls,
                self.baseline_turns,
            ),
        }


# --- Registry (JSON in the ephemeral workspace; git holds the branches) ---


@dataclass
class Watch:
    """A merged experiment still on probation.

    A policy can pass replay, pass the judge, and still be worse once it meets
    traffic it has never seen. This is the undo path: the harness is compared
    against its own pre-merge baseline, and a merge that made things worse is
    reverted by a commit rather than forgotten.
    """

    name: str
    branch: str
    hypothesis: str
    merge_sha: str
    baseline_mean: float  # how the harness scored *before* this merge
    baseline_goals: int
    merged_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    goals: int = 0
    score_sum: float = 0.0
    successes: int = 0
    # What probation is actually scored on. `score_sum` is a judge's rubric,
    # and on 157 gated runs of this instance its correlation with the thing
    # being optimised was **+0.031** — it carries no information here. These
    # are counted, not asserted: a verifier either passed or it did not, and
    # a tool call either happened or it did not.
    verified: int = 0
    verified_passes: int = 0
    tool_calls: int = 0
    baseline_verified: int = 0
    baseline_verified_passes: int = 0
    baseline_tool_calls: int = 0

    @property
    def mean(self) -> float:
        return self.score_sum / self.goals if self.goals else 0.0

    @property
    def verified_rate(self) -> float | None:
        return self.verified_passes / self.verified if self.verified else None

    @property
    def baseline_verified_rate(self) -> float | None:
        return (
            self.baseline_verified_passes / self.baseline_verified
            if self.baseline_verified
            else None
        )

    @property
    def calls_per_goal(self) -> float | None:
        return self.tool_calls / self.goals if self.goals and self.tool_calls else None

    @property
    def baseline_calls_per_goal(self) -> float | None:
        return (
            self.baseline_tool_calls / self.baseline_goals
            if self.baseline_goals and self.baseline_tool_calls
            else None
        )

    def is_ready(self) -> bool:
        """Enough evidence since the merge to judge it."""
        return self.goals >= EVOLUTION_MIN_GOALS

    def regressed(self) -> bool:
        """Worse than the harness was before, on numbers nobody authored.

        This read `mean_score` — the evaluator's rubric — which made the one
        gate that can be right when the others were wrong depend on the same
        self-report that produced four bad measurements in a day. Measured on
        this instance: that score correlates **+0.031** with tool calls and
        took two values across 157 runs. It cannot detect a regression because
        it cannot detect anything.

        Lexicographic, correctness first: a drop in verified rate is a
        regression whatever it cost, and only then does cost decide. Missing
        evidence on a side means no opinion from that side rather than a
        fallback to the rubric — a gate with nothing to measure should say so
        by staying quiet.
        """
        if self._verified_rate_dropped():
            return True

        calls, base_calls = self.calls_per_goal, self.baseline_calls_per_goal
        if calls is not None and base_calls is not None:
            # Same margin, read as a fraction of the baseline rather than of a
            # 0–1 score, because tool calls are a count and not a rating.
            return calls > base_calls * (1 + EVOLUTION_REGRESSION_MARGIN)
        return False

    def _verified_rate_dropped(self) -> bool:
        """A drop in verified rate the sample can actually see.

        The first version reverted on *any* drop, which at 47 goals means one
        task: 46/47 before and 45/47 after is 2.1 points, well inside what
        chance produces, and it would have reverted a measured improvement on
        noise — the mirror image of the rubric it replaced, which could revert
        nothing. A one-sided two-proportion z-test at 95% asks the question
        properly: is the post-merge rate lower than the pre-merge one by more
        than the samples can explain?
        """
        import math

        n1, x1 = self.baseline_verified, self.baseline_verified_passes
        n2, x2 = self.verified, self.verified_passes
        if not n1 or not n2:
            return False
        p1, p2 = x1 / n1, x2 / n2
        if p2 >= p1:
            return False
        pooled = (x1 + x2) / (n1 + n2)
        se = math.sqrt(pooled * (1 - pooled) * (1 / n1 + 1 / n2))
        if se == 0:
            return True  # both rates exact and different: a real drop
        return (p1 - p2) / se > 1.645

    def stats(self) -> dict[str, Any]:
        def _round(value: float | None) -> float | None:
            return round(value, 3) if value is not None else None

        return {
            "since_merge": {
                "goals": self.goals,
                "verified_rate": _round(self.verified_rate),
                "calls_per_goal": _round(self.calls_per_goal),
                "successes": self.successes,
                # Recorded, never read by `regressed` — see its docstring.
                "mean_score": round(self.mean, 3),
            },
            "before_merge": {
                "goals": self.baseline_goals,
                "verified_rate": _round(self.baseline_verified_rate),
                "calls_per_goal": _round(self.baseline_calls_per_goal),
                "mean_score": round(self.baseline_mean, 3),
            },
            "margin": EVOLUTION_REGRESSION_MARGIN,
        }


def _watches_path(data_path: Path) -> Path:
    return Path(data_path) / ".bbs" / "evolution" / "watches.json"


def load_watches(data_path: str | Path) -> dict[str, Watch]:
    """Merges still on probation."""
    path = _watches_path(Path(data_path))
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
    watches = {}
    for name, entry in raw.items():
        try:
            watches[name] = Watch(**entry)
        except TypeError:
            continue
    return watches


def save_watches(data_path: str | Path, watches: dict[str, Watch]) -> None:
    """Persist the probation list."""
    path = _watches_path(Path(data_path))
    path.parent.mkdir(parents=True, exist_ok=True)
    from lrd.core.staterepo import write_atomic

    write_atomic(path, json.dumps({n: asdict(w) for n, w in watches.items()}, indent=2))


def _registry_path(data_path: Path) -> Path:
    return data_path / ".bbs" / "evolution" / "experiments.json"


def _worktrees_root(data_path: Path) -> Path:
    return data_path / "workspace" / "evolution" / "worktrees"


def load_experiments(data_path: str | Path) -> dict[str, Experiment]:
    """Load active experiments, dropping entries whose branch no longer exists."""
    data_path = Path(data_path)
    path = _registry_path(data_path)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return {}

    root = instance_root(data_path)
    experiments: dict[str, Experiment] = {}
    for name, entry in raw.items():
        try:
            exp = Experiment(**entry)
        except TypeError:
            continue
        if root and not _branch_exists(root, exp.branch):
            continue  # branch gone (merged/killed elsewhere) — drop
        if root and not Path(exp.worktree).is_dir():
            # Found again in memory only: a load is not a write, and its
            # callers do not all hold the harness lock. The next save
            # records the new path.
            _reopen_worktree(root, data_path, exp)
        experiments[name] = exp
    return experiments


def _reopen_worktree(root: Path, data_path: Path, exp: Experiment) -> bool:
    """Check a live experiment's branch out again where this host keeps worktrees.

    The registry travels with the instance (on `state`) and the branch does
    too, but a worktree is host-local: after `lrd clone` the experiment named a
    directory on the old host, took no traffic, and held the only experiment
    slot until it aged out. After a move (`mv` of the whole instance) the
    worktree is still there and still linked, relatively, at its new place:
    it is adopted rather than checked out again over itself.
    """
    worktree = _worktrees_root(data_path) / exp.name
    if worktree.is_dir():
        # Links written absolute name the old place; `repair` from the new
        # one rewrites both ends from the repository's side.
        git._run_git("worktree", "repair", str(worktree), cwd=root, check=False)
        if git.get_current_branch(cwd=worktree) != exp.branch:
            return False
        exp.worktree = str(worktree)
        return True
    git._run_git("worktree", "prune", cwd=root, check=False)
    worktree.parent.mkdir(parents=True, exist_ok=True)
    if not git.worktree_add(worktree, exp.branch, cwd=root):
        return False
    exp.worktree = str(worktree)
    return True


def save_experiments(data_path: str | Path, experiments: dict[str, Experiment]) -> None:
    path = _registry_path(Path(data_path))
    path.parent.mkdir(parents=True, exist_ok=True)
    from lrd.core.staterepo import write_atomic

    write_atomic(path, json.dumps({n: asdict(e) for n, e in experiments.items()}, indent=2))


# --- Instance repo discovery and the immutable-base boundary ---


def instance_root(data_path: str | Path) -> Path | None:
    """Root of the git repo enclosing the data dir (the instance repo)."""
    from lrd.core.instance_repo import enclosing

    return enclosing(data_path)


def allowed_harness_paths(root: Path, data_path: Path) -> tuple[str, ...]:
    """Repo-relative path prefixes evolution is allowed to change."""
    rel = data_path.resolve().relative_to(root.resolve()).as_posix()
    prefix = "" if rel == "." else f"{rel}/"
    return (
        f"{prefix}skills/",
        f"{prefix}agent.md",
        f"{prefix}prompts/",
        # Tool code the harness ships and agent.md's `tools:` loads through
        # `{harness}`. The proposal prompt names it as the strongest lever,
        # and the gate killed every branch that pulled it.
        f"{prefix}tools/",
        # Decisions the instance may evolve. Code, but instance code: it only
        # returns choices, and the framework that gates and reverts it stays
        # outside this list (see runtime/policy.py).
        f"{prefix}policies/",
        "config.yaml",
    )


def harness_is_tracked(data_path: str | Path) -> bool:
    """True if the harness files are tracked by an instance repo."""
    data_path = Path(data_path)
    root = instance_root(data_path)
    if root is None:
        return False
    tracked = git._run_git(
        "ls-files", *allowed_harness_paths(root, data_path), cwd=root, check=False
    )
    return bool(tracked.stdout.strip())


def _branch_exists(root: Path, branch: str) -> bool:
    result = git._run_git("branch", "--list", branch, cwd=root, check=False)
    return branch in result.stdout


def changed_paths(root: Path, exp: Experiment) -> list[str]:
    """Repo-relative paths the experiment's branch changed vs its base."""
    result = git._run_git(
        "diff", "--name-only", f"{exp.base_branch}...{exp.branch}", cwd=root, check=False
    )
    return [line for line in result.stdout.splitlines() if line.strip()]


def immutable_base_violations(paths: list[str], allowed: tuple[str, ...]) -> list[str]:
    """Changed paths outside the allowed harness prefixes (must be empty to merge)."""
    return [p for p in paths if not any(p == a.rstrip("/") or p.startswith(a) for a in allowed)]


def diff_text(root: Path, exp: Experiment, limit: int = 8000) -> str:
    result = git._run_git("diff", f"{exp.base_branch}...{exp.branch}", cwd=root, check=False)
    return result.stdout[:limit]


#: Paths a branch may change but an experiment arm never runs. Executors are
#: built once from the live `config.yaml`, so a change there is compared
#: against an identical harness: an A/A in disguise, read by a judge who
#: believes it tested something. Tool policy that *is* exercised lives in
#: agent.md `tools:`.
UNMEASURED_PATHS = ("config.yaml",)


def unmeasured_changes(root: Path, exp: Experiment) -> list[str]:
    """Files this branch changed that the canary cannot see."""
    result = git._run_git(
        "diff", "--name-only", f"{exp.base_branch}...{exp.branch}", cwd=root, check=False
    )
    return [
        f
        for f in result.stdout.splitlines()
        if any(f == p or f.endswith("/" + p) for p in UNMEASURED_PATHS)
    ]


def _scope_note(root: Path, exp: Experiment) -> str:
    unseen = unmeasured_changes(root, exp)
    if not unseen:
        return ""
    return (
        "**This diff changes files the experiment arm does not run:** "
        + ", ".join(f"`{f}`" for f in unseen)
        + ". Executors are built from the live configuration, so the canary "
        "evidence below says nothing about those changes — both arms ran them "
        "identically. Judge those parts as unmeasured, which under the rules "
        "below means they cannot be the reason to merge."
    )


# --- Lifecycle ---


def propose_experiment(
    data_path: str | Path,
    name: str,
    hypothesis: str = "",
) -> Result[Experiment]:
    """Open an experiment: fresh worktree on evolve/<name>, limits enforced.

    Call under the harness lock. A stale same-name branch from a previous
    run is superseded; a 4th concurrent experiment is refused.
    """
    data_path = Path(data_path)
    root = instance_root(data_path)
    if root is None:
        return Result.fail("data dir is not inside a git repository")
    if not harness_is_tracked(data_path):
        return Result.fail(
            "harness files are not tracked by the instance repo — evolution unavailable"
        )

    experiments = load_experiments(data_path)
    if name not in experiments and len(experiments) >= EVOLUTION_MAX_BRANCHES:
        return Result.fail(
            f"evolution limit reached ({EVOLUTION_MAX_BRANCHES} active branches); "
            "merge or kill one first"
        )

    branch = f"evolve/{name}"
    worktree = _worktrees_root(data_path) / name

    # Supersede stale state for this name
    if worktree.exists():
        git.worktree_remove(worktree, cwd=root, force=True)
        shutil.rmtree(worktree, ignore_errors=True)
    git.branch_delete(branch, force=True, cwd=root)
    experiments.pop(name, None)

    worktree.parent.mkdir(parents=True, exist_ok=True)
    if not git.worktree_add(worktree, branch, cwd=root, new_branch=True):
        return Result.fail(f"could not create worktree for experiment '{name}'")

    exp = Experiment(
        name=name,
        branch=branch,
        base_branch=git.get_current_branch(cwd=root) or "main",
        worktree=str(worktree),
        data_rel=data_path.resolve().relative_to(root.resolve()).as_posix(),
        hypothesis=hypothesis,
    )
    experiments[name] = exp
    save_experiments(data_path, experiments)
    return Result.ok(exp)


def import_skill(
    data_path: str | Path,
    origin: str,
    path: str,
    content: str,
) -> Result[Experiment]:
    """Land a skill from elsewhere on a branch, never on main.

    A skill is instance state, and state arriving from another instance has
    exactly the standing of state this one proposed for itself: plausible,
    unproven, and gated. Writing it straight into `data/skills/` would let any
    peer edit what this agent reads on its next task, which is both a trust
    hole and a change nobody measured.

    So an import opens an ordinary experiment. The skill reaches live traffic
    through the canary, the judge compares it against the baseline, and
    probation can revert it — the same path a locally invented skill takes,
    for the same reason.

    Args:
        data_path: Instance data directory.
        origin: Who it came from, recorded in the commit.
        path: The skill's path as the peer published it, e.g.
            ``skills/domain/k8s/SKILL.md``.
        content: The SKILL.md body.

    Returns:
        The experiment carrying it, or why it was refused.
    """
    relative = PurePosixPath(path)
    if relative.is_absolute() or ".." in relative.parts:
        return Result.fail(f"refusing a skill path outside the tree: {path}")
    if relative.parts[:1] != ("skills",) or relative.name != "SKILL.md":
        return Result.fail(f"not a skill: {path}")
    if not content.strip():
        return Result.fail(f"empty skill: {path}")

    name = f"skill-{relative.parts[-2]}" if len(relative.parts) > 1 else "skill"
    proposed = propose_experiment(
        data_path,
        name,
        hypothesis=f"Skill {relative.parts[-2]} imported from {origin or 'a peer'}.",
    )
    if not proposed.success or proposed.value is None:
        return proposed

    exp = proposed.value
    target = Path(exp.worktree) / exp.data_rel / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    git.commit(
        f"skill({relative.parts[-2]}): imported from {origin or 'a peer'}\n\n"
        "Gated like any other state change — it reaches main only if the judge "
        "and the canary agree it helps.",
        cwd=exp.worktree,
    )
    return Result.ok(exp)


def set_pending_verdict(
    data_path: str | Path,
    name: str,
    verdict: str,
    reasoning: str,
) -> Result[Experiment]:
    """Park a judge verdict for human approval instead of applying it.

    Used when ``evolution_auto_merge`` is off: the judge still rules, but a
    person applies the decision with ``lrd evolution merge|kill``. Call under
    the harness lock.
    """
    experiments = load_experiments(data_path)
    exp = experiments.get(name)
    if exp is None:
        return Result.fail(f"no active experiment named '{name}'")
    exp.verdict = verdict
    exp.verdict_reasoning = reasoning
    exp.verdict_at = datetime.now(UTC).isoformat()
    save_experiments(data_path, experiments)
    return Result.ok(exp)


def record_goal_outcome(
    data_path: str | Path,
    harness: str | None,
    score: float,
    success: bool,
    verified: bool | None = None,
    usage: dict[str, Any] | None = None,
) -> None:
    """Accrue one evaluated goal into the A/B aggregates.

    A goal routed through experiment `harness` counts for that branch;
    a baseline goal counts into every active experiment's baseline window.
    Call under the harness lock.

    `verified` is the task's verifier result, or None when it had no verifier.
    It is kept apart from `success` on purpose. Every other number here was
    produced by a model asked about its own work — `score` is a judge's rubric
    and `success` is the executor's claim that its process ended well, which a
    run reporting "blocked, I could not reach the service" satisfies. A
    verifier is a command that either passed or did not.

    This matters more than a bookkeeping detail. The two systems that have
    demonstrably improved themselves — the Darwin Gödel Machine (SWE-bench
    20%→50%, arXiv:2505.22954) and AlphaEvolve (restricted by design to
    problems that can be "automatically verified") — both score candidates
    with a programmatic evaluator. Optimising against a model's own judgement
    instead is the configuration Goodhart's law is measured in: true reward
    rises, then falls, the harder you push (arXiv:2210.10760). LRD has had a
    verifiable signal all along and was not feeding it to the gate.
    """
    if (usage or {}).get("provider_error"):
        # A call the provider refused is not evidence about the harness that
        # would have served it — `runtime/replay.py` has said so since it was
        # written, and these aggregates did not. A timeout lands here as a
        # goal with zero tool calls and makes whichever side drew it look
        # cheap; 61 of 65 runs in one campaign carried one. Measured again on
        # 2026-09-29, when the endpoint vanished mid-run and four attempts
        # recorded a failure the executor had no part in.
        return

    if harness is None:
        # Post-merge, there is no experimental branch: ordinary goals are the
        # evidence that says whether the merge helped
        watches = load_watches(data_path)
        for watch in watches.values():
            watch.goals += 1
            watch.score_sum += score
            watch.successes += int(success)
            if verified is not None:
                watch.verified += 1
                watch.verified_passes += int(verified)
            watch.tool_calls += int((usage or {}).get("tool_calls") or 0)
        if watches:
            save_watches(data_path, watches)

    experiments = load_experiments(data_path)
    if not experiments:
        return
    if harness and harness in experiments:
        exp = experiments[harness]
        exp.goals += 1
        exp.score_sum += score
        exp.successes += int(success)
        if verified is not None:
            exp.verified += 1
            exp.verified_passes += int(verified)
        exp.tool_calls += int((usage or {}).get("tool_calls") or 0)
        exp.turns += int((usage or {}).get("turns") or 0)
    elif harness is None:
        for exp in experiments.values():
            exp.baseline_goals += 1
            exp.baseline_score_sum += score
            exp.baseline_successes += int(success)
            if verified is not None:
                exp.baseline_verified += 1
                exp.baseline_verified_passes += int(verified)
            exp.baseline_tool_calls += int((usage or {}).get("tool_calls") or 0)
            exp.baseline_turns += int((usage or {}).get("turns") or 0)
    save_experiments(data_path, experiments)


def record_decision(
    data_path: Path,
    name: str,
    branch: str,
    hypothesis: str,
    verdict: str,
    reasoning: str,
    stats: dict[str, Any],
) -> None:
    """Record an evolution decision in the run log.

    Takes the pieces rather than an Experiment so a post-merge revert — which
    happens after the experiment is gone — records its reasoning the same way.
    The reasoning outlives the branch. History, not a lesson: a lesson drawn
    from it is dreaming's to write.
    """
    runlog.append(
        data_path,
        "evolution_decision",
        experiment=name,
        branch=branch,
        hypothesis=hypothesis,
        verdict=verdict,
        reasoning=reasoning,
        stats=stats,
    )


def merge_experiment(
    data_path: str | Path,
    exp: Experiment,
    reasoning: str,
) -> Result[str]:
    """Merge a judged-good experiment into the harness. Caller holds locks.

    Retries the merge once from re-read main; a second conflict fails the
    merge (caller should kill). Records the decision event either way it
    resolves here.
    """
    data_path = Path(data_path)
    root = instance_root(data_path)
    if root is None:
        return Result.fail("instance repo not found")

    msg = f"evolve: merge {exp.name}\n\nHypothesis: {exp.hypothesis}\nEvidence: {reasoning[:300]}"
    merged = False
    for _ in range(2):
        if git.merge(exp.branch, message=msg, no_ff=True, cwd=root):
            merged = True
            break
        git.merge_abort(cwd=root)

    if not merged:
        return Result.fail(f"merge of {exp.branch} conflicted twice")

    record_decision(
        data_path, exp.name, exp.branch, exp.hypothesis, "merge", reasoning, exp.stats()
    )

    # On probation until live traffic agrees. The baseline it will be judged
    # against is the harness's own record from before this merge.
    merge_sha = git.head(root)
    watches = load_watches(data_path)
    watches[exp.name] = Watch(
        name=exp.name,
        branch=exp.branch,
        hypothesis=exp.hypothesis,
        merge_sha=merge_sha,
        baseline_mean=(exp.baseline_score_sum / exp.baseline_goals) if exp.baseline_goals else 0.0,
        baseline_goals=exp.baseline_goals,
        # The numbers probation is scored on, carried over from the
        # experiment's own baseline window so the comparison is against what
        # this harness did before the merge, not against nothing.
        baseline_verified=exp.baseline_verified,
        baseline_verified_passes=exp.baseline_verified_passes,
        baseline_tool_calls=exp.baseline_tool_calls,
    )
    save_watches(data_path, watches)

    _cleanup(data_path, exp, root)
    return Result.ok(merge_sha)


def kill_experiment(
    data_path: str | Path,
    exp: Experiment,
    reasoning: str,
) -> Result[bool]:
    """Kill an experiment: record the decision, delete branch and worktree.

    Caller holds locks.
    """
    data_path = Path(data_path)
    root = instance_root(data_path)
    if root is None:
        return Result.fail("instance repo not found")

    record_decision(data_path, exp.name, exp.branch, exp.hypothesis, "kill", reasoning, exp.stats())
    _cleanup(data_path, exp, root)
    return Result.ok(True)


def review_watches(data_path: str | Path) -> list[tuple[str, str, str]]:
    """Retire merges that have served their probation, undoing the bad ones.

    Caller holds the harness and memory locks.

    Returns:
        (name, verdict, detail) for each watch retired — verdict is
        ``confirmed``, ``reverted`` or ``revert-failed``.
    """
    data_path = Path(data_path)
    watches = load_watches(data_path)
    if not watches:
        return []

    root = instance_root(data_path)
    outcomes: list[tuple[str, str, str]] = []
    remaining: dict[str, Watch] = {}

    for name, watch in watches.items():
        if not watch.is_ready():
            remaining[name] = watch
            continue

        def _pct(value: float | None) -> str:
            return f"{value:.0%}" if value is not None else "—"

        def _num(value: float | None) -> str:
            return f"{value:.1f}" if value is not None else "—"

        detail = (
            f"{watch.goals} goals since merge: verified "
            f"{_pct(watch.verified_rate)} vs {_pct(watch.baseline_verified_rate)}, "
            f"{_num(watch.calls_per_goal)} vs {_num(watch.baseline_calls_per_goal)} "
            "tool calls per goal"
        )
        if not watch.regressed():
            outcomes.append((name, "confirmed", detail))
            record_decision(
                data_path,
                name,
                watch.branch,
                watch.hypothesis,
                "confirm",
                detail,
                watch.stats(),
            )
            continue

        if root is None:
            outcomes.append((name, "revert-failed", "instance repo not found"))
            continue
        reverted, error = git.revert(watch.merge_sha, cwd=root, mainline=1)
        if not reverted:
            # Keep watching: a conflicted revert needs a human, and dropping
            # the watch would quietly leave the regression in place
            remaining[name] = watch
            outcomes.append((name, "revert-failed", error or "revert conflicted"))
            continue

        outcomes.append((name, "reverted", detail))
        record_decision(
            data_path,
            name,
            watch.branch,
            watch.hypothesis,
            "revert",
            detail,
            watch.stats(),
        )

    save_watches(data_path, remaining)
    return outcomes


def _cleanup(data_path: Path, exp: Experiment, root: Path) -> None:
    """Retire an experiment: drop its worktree, archive its branch.

    The branch is kept, renamed out of the active namespace. What was tried
    and rejected is evidence — a policy that loses against today's workload
    may win against next month's, and re-deriving it costs a whole cycle.
    """
    git.worktree_remove(exp.worktree, cwd=root, force=True)
    shutil.rmtree(exp.worktree, ignore_errors=True)
    if not git.rename_branch(exp.branch, f"archive/{exp.name}", cwd=root):
        git.branch_delete(exp.branch, force=True, cwd=root)
    experiments = load_experiments(data_path)
    experiments.pop(exp.name, None)
    save_experiments(data_path, experiments)


# --- Judge I/O (pure; the daemon supplies the LLM call) ---


#: The smallest improvement in tool calls worth keeping a branch alive for.
#: Below the one real gain that ever merged here (-2.6%, a terminating
#: submit, confirmed in probation) so that kind of change still can.
EVOLUTION_WORTHWHILE_PCT = 3.0


def futile(effect: dict[str, Any] | None) -> str | None:
    """Why an experiment can no longer earn a merge, or None if it still can.

    The other half of sequential testing. Merge needs the interval to exclude
    zero on the good side; kill needs it to exclude zero on the bad side. A
    branch whose interval sits on zero does neither, and with one branch
    allowed at a time it holds the slot until it expires. Measured: a
    self-written slot checker ran 225 pairs at +7.3% [-0.0, +15.1] on calls and
    10 vs 6 on correctness, judged `continue` every time, while the instance
    proposed nothing else all night.

    Futile when, with enough pairs to have looked properly, the interval's
    best case is not a worthwhile improvement AND the branch is not
    significantly more correct. The interval is anytime-valid, so stopping on
    it is as sound as merging on it.
    """
    if not effect or effect.get("pairs", 0) < EVOLUTION_MIN_GOALS:
        return None
    p = effect.get("verified_p")
    if (
        p is not None
        and p < 0.05
        and effect["verified_branch_only"] > effect["verified_baseline_only"]
    ):
        return None
    correctness = (
        f"correctness is {effect.get('verified_branch_only', 0)} vs "
        f"{effect.get('verified_baseline_only', 0)}"
    )
    best = effect["cs95_pct"][0]  # most favourable end: fewest calls
    if best > -EVOLUTION_WORTHWHILE_PCT:
        return (
            f"futile: over {effect['pairs']} pairs the best case is {best:+.1f}% on tool "
            f"calls (worthwhile is {-EVOLUTION_WORTHWHILE_PCT:+.0f}% or better) and "
            f"{correctness} — more pairs cannot make this a merge"
        )
    # The interval only tightens slowly, so a branch estimating zero can hold
    # the slot for hundreds of pairs before its best case clears the bar: one
    # read -0.6% at 62 pairs with an interval still reaching -9.8%. Two full
    # samples in, an estimate under half the worthwhile improvement is not
    # going to become one. Checked against every experiment run here: the one
    # small real gain (-2.6% at 94, confirmed) survives; the three nulls stop.
    estimate = effect["tool_calls_pct"]
    if effect["pairs"] >= 2 * EVOLUTION_MIN_GOALS and estimate > -EVOLUTION_WORTHWHILE_PCT / 2:
        return (
            f"futile: after {effect['pairs']} pairs the estimate is {estimate:+.1f}% on tool "
            f"calls, under half the worthwhile {-EVOLUTION_WORTHWHILE_PCT:+.0f}%, and "
            f"{correctness}"
        )
    return None


#: What a scoped proposal may change, and what it must leave alone.
SCOPES = {
    "inv": (
        "how this agent works: its procedure, the tools it uses and how, and how "
        "it checks its own result before it reports. Leave what it knows about "
        "this world — rules, facts, domain content — to the other scope."
    ),
    "dom": (
        "what this agent knows about this world: rules, facts, conventions and "
        "the domain content of its skills. Leave how it works — procedure, "
        "tools, self-checking — to the other scope."
    ),
}


def build_proposal_goal(
    data_path: str | Path, name: str, decisions: str = "", survey: str = "", scope: str = ""
) -> str:
    """Render the goal text for an evolution proposal task.

    Args:
        data_path: Instance data directory.
        name: Experiment name.
        decisions: Decision record from `runtime.replay.report`, passed in by
            the daemon — capabilities must not import runtime.
        survey: Where the live harness's recent runs spent their effort, from
            `runtime.survey.render`, also passed in by the daemon.
        scope: `inv` or `dom` to confine the proposal to one scope (`SCOPES`).
    """
    from lrd.templates import load_prompt

    data_path = Path(data_path)
    root = instance_root(data_path)
    data_rel = data_path.resolve().relative_to(root.resolve()).as_posix() if root else "data"
    return load_prompt(
        "evolution_proposal",
        _data_path=data_path,
        data_rel=data_rel,
        decisions=decisions,
        survey=survey,
        trigger=f"{EVOLUTION_SOURCE_PREFIX}{name}",
        name=name,
        scope=SCOPES.get(scope, ""),
    )


def build_review_prompt(
    root: Path, exp: Experiment, replay: str = "", data_path: Path | None = None
) -> str:
    """The judge's prompt: canary outcomes, the diff, and the replay verdict.

    The replay verdict was missing, and it is the strongest evidence there is.
    The judge decided on a handful of canary goals and the diff while the
    number that had already measured the change over the entire recorded
    history — every episode, mechanically, unfakeable — was computed moments
    earlier and thrown away. Two policies that replay scored at +0.047 and
    +0.080 per episode were both held at "continue" on canaries of three goals
    that, for a change acting on one goal in twelve, were four-fifths likely to
    contain nothing about them at all.

    Args:
        root: The instance repository root.
        exp: The experiment under review.
        replay: What the replay gate said, verbatim. Empty when the experiment
            changes no policy, in which case there is nothing to report.
    """
    from lrd.templates import load_prompt

    return load_prompt(
        "evolution_review",
        name=exp.name,
        hypothesis=exp.hypothesis or "(none stated)",
        age_days=round(exp.age_days, 1),
        max_age_days=EVOLUTION_MAX_AGE_DAYS,
        stats=json.dumps(exp.stats(), indent=2),
        paired=_paired_text(data_path, exp.name),
        scope=_scope_note(root, exp),
        diff=diff_text(root, exp) or "(empty diff)",
        replay=replay,
    )


def _paired_text(data_path: Path | None, name: str) -> str:
    """The paired effect, or an honest sentence saying there is none.

    Two means are what the judge used to get, and a judge given two means
    reasons about independent samples however the arms actually ran. Measured:
    shown +14% against a 10% floor on a *paired* experiment it answered "it
    may be a real effect" and returned `continue`, while the paired interval
    excluded zero and the answer was "it is, and it is worse".
    """
    if data_path is None:
        return "(not computed)"
    effect = paired_effect(data_path, name)
    if effect is None:
        return (
            "(no paired record — fewer than three pairs, or this experiment "
            "predates paired running. Treat the two means above as independent "
            "samples, which is weaker evidence than it looks.)"
        )
    lo, hi = effect["cs95_pct"]
    verdict = (
        "**excludes zero** — this is a real difference, and it stays one however "
        "many times this review has looked"
        if effect["excludes_zero"]
        else "crosses zero — no result yet, whatever the means suggest"
    )
    text = (
        f"Over {effect['pairs']} pairs, the branch is "
        f"**{effect['tool_calls_pct']:+.1f}%** on tool calls "
        f"(anytime-valid 95% interval [{lo:+.1f}%, {hi:+.1f}%]) — {effect['direction']}.\n"
        f"The interval {verdict}. It is valid at every review, so it is wider than "
        "a one-look interval; do not re-derive a narrower one from the means."
    )
    if effect.get("verified_pairs"):
        b_only, base_only = effect["verified_branch_only"], effect["verified_baseline_only"]
        p = effect.get("verified_p")
        text += (
            f"\n\n**Correctness, paired** ({effect['verified_pairs']} tasks verified on both "
            f"arms): the branch alone passed **{b_only}**, the baseline alone passed "
            f"**{base_only}**"
            + (f" (exact sign test p = {p})." if p is not None else "; no task split them.")
            + " A correctness difference outranks any cost difference."
        )
    return text


def parse_verdict(text: str) -> tuple[str, str, float]:
    """Parse the judge's JSON into (verdict, reasoning, confidence).

    Defaults to 'continue' — the safe verdict — when parsing fails or the
    verdict is unrecognized.
    """
    from lrd.core.utils import extract_json

    data = extract_json(text)
    if not data:
        return ("continue", "judge output unparseable", 0.0)
    verdict = str(data.get("verdict", "")).lower()
    if verdict not in ("merge", "kill", "continue"):
        verdict = "continue"
    return (
        verdict,
        str(data.get("reasoning", ""))[:500],
        float(data.get("confidence", 0.5) or 0.0),
    )


def parse_evolution_source(source: str) -> str | None:
    """Experiment name from a task source ('evolution:x' → 'x'), or None."""
    if source.startswith(EVOLUTION_SOURCE_PREFIX):
        return source[len(EVOLUTION_SOURCE_PREFIX) :]
    return None
