"""Decisions the orchestrator makes, as an artifact the instance can evolve.

LRD rents the agent loop, so its own code splits in two: *plumbing* (queues,
locks, worktrees, git) where evolution buys nothing and a mistake stops
everything, and *decisions* (what to race, how long to retry) where evolution
pays. This module is the seam between them.

A policy lives in ``data/policies/`` — instance state that happens to
be Python, exactly as a skill is instance state that happens to be Markdown —
so it evolves through the machinery that already exists: a branch, a gate, a
judge. The framework stays immutable.

**Policies decide; they never act.** Every method takes a JSON-shaped context
and returns a choice. That one rule bounds the blast radius: the worst a bad
policy can do is choose badly, which is observed, scored and revertible — it
cannot corrupt state or wedge the daemon.

The context dict is also the audit record and the replay input: one shape,
three uses (`runtime/replay.py`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

POLICY_DIR = "policies"
POLICY_FILE = "policy.py"

# Decision points a policy may override. Adding one means: a method here, a
# call through PolicyRunner.decide, and a scorer in replay.py.
POINTS = ("competitors", "peer", "attempts")

#: What each point means by "do nothing". An empty plan or race is prior
#: behaviour — the daemon's own default — and an empty peer is "keep the work
#: here". Used when the guard rejects both the policy's answer and the
#: default's, which is the only case where there is nothing safe to say.
NEUTRAL: dict[str, Any] = {"competitors": [], "attempts": [], "peer": ""}


class Policy:
    """The default policy: exactly what LRD did before policies existed.

    Subclass it in ``data/policies/policy.py`` to override a decision point in
    Python, or — preferred — write ``data/policies/rules.json`` and let the
    shipped Rego contract read it. The bundle wins where both exist, because
    loading the Python one executes it.
    Anything not overridden keeps this behaviour, so a policy is a diff
    against the status quo rather than a rewrite of it.

    **Exploration is not a decision point, and must not become one.** Every
    episode a policy is scored on exists because the agent once raced profiles
    it had no immediate reason to race. A policy that stops doing that scores
    better immediately — it stops paying for the runs it discards — and then
    no further evidence is ever recorded, so no later policy can be evaluated
    at all. The best-scoring policy available is the one that ends the loop.

    So the daemon owns the exploration cadence (`explore_every`) and races the
    full pool on its own schedule, whatever the policy says. The policy is
    still asked what it *would* have chosen, and that counterfactual is what
    replay scores — which is also why every policy's choice stays scorable on
    those episodes: the whole pool ran, so every subset of it is known.
    """

    def competitors(self, context: dict[str, Any]) -> list[str]:
        """Which executor profiles should race this goal.

        Racing is the most expensive thing LRD does — N full executor runs for
        one deliverable — so it is the decision most worth getting right.

        Exploration is *not* asked of a policy, and that is deliberate — see
        the class docstring. This answers only "who should do this work".

        Args:
            context: ``goal`` (str), ``kind`` (the submitter's label for
                this sort of work, "" when none), ``profiles`` (all
                configured profile names), ``requested`` (what the task
                asked to race), ``default_profile`` and ``max_compete``
                (how many the daemon will actually run).

        Returns:
            Profile names to race. One runs alone; empty keeps the default
            profile, which is what LRD did before policies existed.
        """
        return [str(name) for name in context.get("requested") or []]

    def attempts(self, context: dict[str, Any]) -> list[str]:
        """Which profiles to try, in order, stopping at the first that delivers.

        The one decision here that cannot have a constant answer. `competitors`
        and `peer` are asked once, from a context that does not change, so if
        one profile is better the answer is that profile every time — which is
        what four experiments found, and what a stateless decision was always
        going to find.

        This one is asked with state: an attempt already failed, and the plan
        says what to do about it. "Cheap, then capable" beats *both* constants
        whenever the cheap profile fails sometimes and the capable one costs
        more — it pays the capable price only on the tasks that needed it. No
        single profile can express that, at any price.

        Args:
            context: ``goal``, ``kind``, ``profiles``, ``default_profile``,
                and ``max_attempts`` (how many the daemon will allow).

        Returns:
            Profiles in the order to try them. Empty keeps prior behaviour —
            the chosen profile, retried with the verifier's own output as
            feedback.
        """
        del context  # the default plan is "carry on as before", whatever the task
        return []

    def peer(self, context: dict[str, Any]) -> str:
        """Which fleet peer should be asked to do this goal.

        The same question as `competitors` — who does this work — over a
        population that is genuinely heterogeneous rather than three settings
        of one model. A peer with a cluster can do work a peer without one
        simply cannot, which is the kind of difference a conditional policy
        has something to learn from.

        Nothing here compels anyone: this produces an address, and the
        recipient still decides whether to accept. That is how a peer's
        private knowledge of its own state stays authoritative.

        Asked again when a peer refuses, with ``declined`` naming who already
        said no — so unlike `competitors`, this question does not always
        arrive in the same state, and its best answer need not be a constant.

        Args:
            context: ``goal`` (str), ``kind`` (the submitter's label),
                ``needs`` (capability tokens the work requires),
                ``peers`` (one dict per trusted peer, as
                `federation.routing.Candidate.facts` builds them),
                ``local_missing`` (capability tokens *this* instance lacks for
                the work — empty means it can run it itself), and ``declined``
                (agent ids that have already refused this goal).

        Returns:
            The chosen peer's agent id, or "" when nobody qualifies.
        """
        from lrd.federation.routing import preference

        # Work this instance can do, it does. Delegating what you are able to
        # run costs a round trip, a second queue and somebody else's capacity,
        # and buys nothing a policy can measure — so the default only hands
        # over work it is *unable* to run. A policy may override this, which
        # is the point of the seam: specialisation, load and locality are all
        # reasons to delegate, and none of them are knowable from here.
        if not context.get("local_missing"):
            return ""

        facts = [f for f in (context.get("peers") or []) if isinstance(f, dict)]
        refused = {str(name) for name in context.get("declined") or []}
        # A peer that has refused this exact goal is not a candidate for it.
        # Re-offering costs a round trip to be told the same thing, and the
        # reason it gave — a capability it does not have — will not have
        # changed by the next cycle.
        eligible = [
            f for f in facts if not f.get("missing") and str(f.get("agent_id")) not in refused
        ]
        if not eligible:
            return ""
        return str(min(eligible, key=preference).get("agent_id") or "")


def plan_steps(plan: Any) -> list[tuple[str, float | None]]:
    """Normalise an attempt plan into (profile, budget) steps.

    A step is a profile name, or a mapping with a `budget` in seconds. The
    budget is what makes escalation pay: a cheap profile that fails *slowly*
    costs more than the capable one it was meant to save, so the plan has to
    be able to say "give it a minute, then move on".

    Shared by the daemon, which enforces the budget as a timeout, and by
    replay, which charges it against the recorded duration — so the plan
    that gets scored is the plan that would have run.

    Args:
        plan: What a policy returned for the `attempts` point.

    Returns:
        Steps in order. Anything unrecognised is dropped rather than guessed.
    """
    steps: list[tuple[str, float | None]] = []
    seen: set[str] = set()
    for entry in plan if isinstance(plan, list) else []:
        if isinstance(entry, str):
            name, budget = entry, None
        elif isinstance(entry, dict) and entry.get("profile"):
            raw = entry.get("budget")
            name, budget = str(entry["profile"]), (float(raw) if raw else None)
        else:
            continue
        # A profile named twice would run twice on the same failed task, with
        # the same result — the first mention, and its budget, is the plan.
        if name in seen:
            continue
        seen.add(name)
        steps.append((name, budget))
    return steps


@dataclass
class Decision:
    """One policy call: what was asked, what came back, and whether it held.

    Written to the audit log verbatim, and read back by replay — the record
    *is* the call, so the two can never drift.
    """

    point: str
    context: dict[str, Any]
    choice: Any
    fallback: bool = False  # the policy erred or answered nonsense
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        record = {"point": self.point, "context": self.context, "choice": self.choice}
        if self.fallback:
            record["fallback"] = True
            record["detail"] = self.detail
        return record


# Names that turn a decision into an action. A policy needs none of them:
# it reads a dict and returns a choice. Any of these in the source is either
# a mistake or an attempt, and both are worth refusing before the module is
# executed rather than after.
FORBIDDEN_NAMES = frozenset(
    {
        "open",
        "exec",
        "eval",
        "compile",
        "__import__",
        "input",
        "breakpoint",
        "globals",
        "locals",
        "vars",
        "getattr",
        "setattr",
        "delattr",
        "memoryview",
    }
)


def validate_policy_source(text: str) -> tuple[bool, str]:
    """Would loading this policy do anything other than decide?

    Loading a policy executes it. That is tolerable for a file this instance
    wrote itself, and not for one that arrived from a peer — voting on a
    peer's candidate means running a stranger's Python inside the daemon.

    So the shape is checked first, from the AST, without executing anything:
    a module that imports only the policy base, defines a class and some
    constants, and whose methods compute a return value. That is the whole
    vocabulary a policy has ever needed, and the three that have merged used
    far less.

    This is **not a sandbox.** It stops the accidental and the casual — an
    `open()`, an `import subprocess`, a dunder walk to the interpreter — and
    a determined author will get past it. What actually protects an instance
    is that a peer must be both trusted and verified before its proposals are
    read at all; this is the second lock, not the first.

    It doubles as the capacity bound that keeps the policy family learnable:
    a decision surface that can express anything cannot be validated on any
    finite amount of evidence.

    Args:
        text: The policy module's source.

    Returns:
        (ok, reason) — reason is empty when ok.
    """
    import ast

    try:
        tree = ast.parse(text)
    except SyntaxError as error:
        return False, f"will not parse: {error.msg}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            return False, f"imports {node.names[0].name!r}; a policy imports only its base"
        if isinstance(node, ast.ImportFrom):
            if node.module != "lrd.runtime.policy":
                return False, f"imports from {node.module!r}; only lrd.runtime.policy is allowed"
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            return False, f"names {node.id!r}, which a decision has no use for"
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            return False, f"reaches for {node.attr!r}"
    return True, ""


class RegoPolicy(Policy):
    """A policy whose decisions come from a Rego bundle.

    A `Policy` subclass rather than a parallel mechanism, so everything that
    already takes a policy — `PolicyRunner`, `replay.score`, `lrd policy
    show` — works unchanged and cannot tell the difference.

    Each point degrades to the base class on any failure: OPA missing, bundle
    broken, query undefined, wrong type back. That is the same answer a
    missing file already gets, and it means adopting Rego cannot make an
    instance stop working.
    """

    def __init__(self, bundle: Any, source: str) -> None:
        self.bundle = bundle
        self.source = source

    def _ask(self, point: str, context: dict[str, Any], expect: type) -> Any:
        value, error = self.bundle.decide(point, context)
        if error or not isinstance(value, expect):
            return None
        return value

    def competitors(self, context: dict[str, Any]) -> list[str]:
        chosen = self._ask("competitors", context, list)
        if chosen is None:
            return super().competitors(context)
        return [str(name) for name in chosen]

    def attempts(self, context: dict[str, Any]) -> list[str]:
        chosen = self._ask("attempts", context, list)
        if chosen is None:
            return super().attempts(context)
        # A step is a profile name or a mapping with a budget; `plan_steps`
        # normalises both, so this passes them through as they came. The cast
        # is honest: the list came back from JSON and its members are not
        # all `str`, which is exactly what an attempts plan is allowed to be.
        return cast("list[str]", chosen)

    def peer(self, context: dict[str, Any]) -> str:
        chosen = self._ask("peer", context, str)
        if chosen is None:
            return super().peer(context)
        return str(chosen)


def load_policy(data_path: str | Path) -> tuple[Policy, str]:
    """Load this instance's policy, falling back to the default.

    Args:
        data_path: Instance (or experiment) data directory.

    Returns:
        (policy, source) where source is the file it came from, or "default".
    """
    # A Rego bundle wins where one exists: it is hermetic, where loading the
    # Python one executes it. An instance holding both is mid-migration, and
    # the safer of the two is the right answer.
    from lrd.runtime.rego import Bundle

    rules = Path(data_path) / POLICY_DIR
    bundle = Bundle(rules)
    if bundle.usable:
        return RegoPolicy(bundle, str(rules)), str(rules)

    path = Path(data_path) / POLICY_DIR / POLICY_FILE
    if not path.exists():
        return Policy(), "default"

    import importlib.util

    try:
        ok, reason = validate_policy_source(path.read_text())
        if not ok:
            # Falling back to the default is the same answer a policy that
            # raises would get, and the same one a missing file gets: the
            # instance keeps working, on the behaviour it had before.
            return Policy(), "default"
        spec = importlib.util.spec_from_file_location("lrd_instance_policy", path)
        if spec is None or spec.loader is None:
            return Policy(), "default"
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        candidate = getattr(module, "Policy", None)
        if candidate is None or not isinstance(instance := candidate(), Policy):
            return Policy(), "default"
        return instance, str(path)
    except Exception:
        # A policy that cannot even be imported is not a reason to stop working
        return Policy(), "default"


@dataclass
class PolicyRunner:
    """Calls a policy safely, and records what it decided.

    Guarding happens here rather than at each call site so every decision gets
    the same treatment: the default's answer is always computable, so any
    failure — an exception, an unknown profile, the wrong type — degrades to
    the behaviour LRD had before, with the reason recorded as evidence.
    """

    policy: Policy = field(default_factory=Policy)
    source: str = "default"
    audit: Any = None  # AuditLog; decisions go unrecorded without one
    decisions: list[Decision] = field(default_factory=list)
    #: Tier 0 invariants, checked on every answer whoever produced it — the
    #: default's included. The guard's job is to bound what the daemon acts
    #: on, not to mark one author's homework. Absent (no OPA, no bundle) it
    #: simply never fires, and the per-call-site `validate` remains the first
    #: lock it was before.
    guard: Any = None

    def decide(
        self,
        point: str,
        context: dict[str, Any],
        validate: Callable[[Any], Any] | None = None,
        task_id: str = "",
    ) -> Any:
        """Ask the policy, guard the answer, record the decision.

        Args:
            point: Decision point name (see POINTS).
            context: JSON-shaped inputs — also the replay input.
            validate: Coerces the answer, returning None to reject it.
            task_id: Task this decision belongs to, for the audit trail.

        Returns:
            The policy's choice, or the default's when it could not be used.
        """
        default = getattr(Policy(), point)(context)
        choice, fallback, detail = default, False, ""

        if self.source != "default":
            try:
                choice = getattr(self.policy, point)(context)
            except Exception as error:
                choice, fallback, detail = default, True, f"{type(error).__name__}: {error}"

        if not fallback and validate is not None:
            checked = validate(choice)
            if checked is None:
                choice, fallback, detail = default, True, f"rejected {choice!r}"
            else:
                choice = checked

        if self.guard is not None:
            broken = self.guard.check(point, context, choice)
            if broken:
                # Falling back to the default is not enough on its own. The
                # guard's objection may apply to ANY choice — "do not delegate
                # work needing a credential" is about the work, not about who
                # was picked — and the default would make the same call. So
                # the default is re-checked, and when it fails too the answer
                # becomes the neutral one: an empty plan means "carry on as
                # before", an empty peer means "do not delegate".
                choice, fallback = default, True
                detail = "guard: " + "; ".join(broken)
                if self.guard.check(point, context, choice):
                    choice = NEUTRAL.get(point, default)
                    detail += " (and the default too — falling back to nothing)"

        decision = Decision(
            point=point, context=context, choice=choice, fallback=fallback, detail=detail
        )
        self.decisions.append(decision)
        if self.audit is not None:
            self.audit.log("decision", task_id, **decision.to_dict())
        return choice
