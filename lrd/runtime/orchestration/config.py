"""Daemon configuration: `DaemonConfig` and loading it from a dict."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    pass


@dataclass
class DaemonConfig:
    """Configuration for daemon operation."""

    # BBS connector configs
    connectors: dict[str, dict[str, Any]] = field(default_factory=dict)

    # BBS settings
    bbs_poll_interval: float = 1.0  # Seconds between BBS polls

    max_goals_per_run: int | None = None
    shutdown_timeout: int = 60

    # Executor configuration. `executors` defines named profiles; `executor`
    # then names the default profile. Without `executors`, the older single
    # form applies: `executor` names an adapter configured by executor_config.
    executors: dict[str, Any] = field(default_factory=dict)
    executor: str = "claude_code"
    executor_config: dict[str, Any] = field(default_factory=dict)
    # Which profile scores and judges (empty = the default profile)
    evaluator: str = ""
    # How a task's executor is chosen when it doesn't name one:
    # default | detect (repo conventions) | llm (ask a model)
    executor_policy: str = "default"

    # Confinement for every executor this instance spawns. Opt-in: absent
    # (the default), nothing is confined. Either a mapping rendered for
    # `@anthropic-ai/sandbox-runtime` (`engine/sandbox.py` adds the
    # allow-list)::
    #
    #     sandbox:
    #       enabled: true
    #       settings:
    #         network: {allowedDomains: [api.anthropic.com], deniedDomains: []}
    #         filesystem: {denyRead: [~/.ssh]}
    #
    # or a raw argv string/list for any other wrapper. One setting for the
    # whole instance: confinement attached to a profile is confinement lost
    # when that profile changes adapter. LRD implements none of it — it puts
    # somebody else's sandbox in front of the command, and says at startup
    # when there is none.
    sandbox: Any = field(default_factory=dict)

    # Evaluator configuration
    enable_evaluation: bool = True  # Run evaluator after execution
    max_gate_retries: int = 2  # Re-executions allowed when a task's verifier fails

    # Hard wall-clock limit per executor run (seconds); a hung CLI is killed
    # and reported as a failure instead of blocking the daemon
    task_timeout: int = 1800

    # Wall-clock limit for a task's verifier. It was hardcoded at 300, which
    # is generous for a unit test and short for an integration suite — and a
    # gate killed at the wall is reported to the executor as something to fix,
    # so the one number an operator most needs to raise was the one they
    # could not see.
    gate_timeout: int = 300

    # Where this instance's repository is pushed (docs/DESIGN.md,
    # "Portability"). Empty: nowhere. It must be private, and it is never the
    # fleet remote, which peers read.
    instance_remote: str = ""
    # How many recent transcripts travel with it, besides those of tasks in
    # flight. 0 pushes none.
    push_transcripts: int = 200
    # Start even though the remote has commits this host lacks (`lrd daemon
    # --force`). Set from the command line for one start, never in a file.
    start_behind_remote: bool = False

    # Dreaming (worktree-isolated scheduled goal, admitted by checks)
    enable_maintenance: bool = True
    # Off by default: measured on two lab runs, unchecked dreams taught the
    # agent defensive habits that cost 14-30% more tool calls for no gain in
    # correctness (docs/DESIGN.md, "Memory"). Set it to dream on a
    # cadence; `lrd memory dream` runs one on demand either way.
    dream_every: int = 0  # Queue a dream every N processed goals (0: never)
    forget_after: int = 100  # An entry unused for N runs may be forgotten
    # An admitted dream is tried on this many paired tasks before it merges:
    # an extra arm runs each ordinary task with the dream's memory, and the
    # dream merges only if it is not worse (`maintenance.decide_trial`).
    # 0 merges on admission alone, which is what measured worse.
    dream_trial_pairs: int = 20
    # Before a dream writes a lesson it tabulates the evidence, one row per
    # run that bears on it — helped / hurt / no observed effect / confounded,
    # preferring confounded — and writes a lesson only where a row is not
    # confounded (after Harness²'s reflector). On since it was measured:
    # against the same framework without it, 94/120 verified vs 80
    # (p=0.001) with half the memory.
    dream_rows: bool = True

    # What happens when a task fails its verifier. `retry` (the default)
    # runs it again with the check's output, up to `max_gate_retries`
    # times. `contrast` runs two candidates at once in their own worktrees,
    # one told to change how it works and one to look for what it does not
    # know, both shown the failure; `best_of` runs two fresh candidates with
    # nothing added. Either way the verifier — not a judge — picks, fewest
    # tool calls among those that pass (after Harness²). Measured:
    # retry 46/60, contrast 24, best-of 17 — the
    # candidates never see what the failed attempt tried. Not recommended.
    gate_strategy: str = "retry"

    # Harness evolution (branch experiments with LLM-judged merges)
    enable_evolution: bool = True
    evolution_every: int = 50  # Queue an evolution proposal every N processed goals
    # Which profile writes the proposals. A proposal is rare, slow, and the
    # highest-leverage thing this agent does — and it ran on the default
    # profile, which is normally the cheapest one, because nothing said
    # otherwise. The first autonomous proposal came back "No result".
    # Empty keeps the old behaviour: whatever the policy picks.
    evolution_executor: str = ""
    evolution_traffic_every: int = 3  # Route every Nth task through an experiment
    # True: a 'merge' verdict is applied by the judge alone (autonomous).
    # False: the verdict is parked for a human — `lrd evolution merge|kill`.
    # Kills and expiries always apply automatically: they only remove branches.
    evolution_auto_merge: bool = True

    # A task may race several executors; the judge elects the winner.
    # A tournament still occupies one task slot, so cap the fan-out.
    max_compete: int = 3

    # Repo management: when set, normal tasks run in per-task git worktrees
    # of this repo on lrd/<task-id> branches — the branch is the deliverable
    target_repo: str = ""

    # Where a repair lands when the instance finds a defect in its own
    # harness. Defaults to the framework subtree an instance carries
    # (`<instance>/lrd`), which is what `lrd contribute` pushes upstream.
    # Empty and absent means the instance reports defects and repairs none —
    # the honest state for an instance with no checkout to work in.
    framework_repo: str = ""
    # Run every ordinary goal on the baseline *and* on each active
    # experiment, same task, same minute. Off, arms run different tasks and
    # the comparison estimates task difficulty — the defect behind four bad
    # campaign results (docs/DESIGN.md, "Measuring a harness change"). It costs one extra
    # run per goal per experiment, which is why `EVOLUTION_MAX_BRANCHES` is 1.
    evolution_paired: bool = True
    # Proposals alternate between two scopes, each told to stay out of the
    # other's: how the agent works (procedure, tools, checking its output)
    # and what it knows about this world (rules, facts, skills' content).
    # After Harness²'s INV/DOM editors. Off until measured.
    evolution_scopes: bool = False
    enable_self_repair: bool = True
    # A successful run is triaged only when it cost this multiple of the
    # instance's recent median tool calls — the signal that the work was done
    # the long way round because something is missing.
    self_repair_call_threshold: float = 2.0
    # Investigations are the cheapest verdict on the triage menu — they need
    # no reproduction, because they change nothing — so the cap is what keeps
    # them from becoming the only verdict ever returned.
    max_open_investigations: int = 1
    # Capability tokens this instance has that probing cannot see — cluster
    # access, a GPU, a credential held elsewhere. A skill whose `lrd-needs`
    # go unsatisfied is withheld from the run (see core.capability).
    capabilities: list[str] = field(default_factory=list)
    # Race an unasked goal every Nth task, so replay has alternatives to
    # compare. 0 = never; a fleet that never races learns nothing about racing.
    explore_every: int = 0
    # What the replay score is denominated in. A delivered task is worth
    # `delivery_value` dollars and an hour of wall-clock costs `hour_value`,
    # so a policy's score is money. These set how much cheap-but-worse is
    # worth trading for: with runs at cents and a delivery at $1, cost is a
    # few percent of the decision and racing is usually right.
    delivery_value: float = 1.0
    hour_value: float = 0.0
    # Stop a tournament as soon as one competitor clears the gate, and kill
    # the rest. Off by default, and deliberately so: a race pays sum(cost) and
    # max(seconds), so first-delivery is cheaper and quicker for the task at
    # hand — but the runs it cancels are never observed, and unobserved runs
    # are exactly the evidence replay exists to consume. Turn it on for
    # production traffic; leave it off while the loop is still learning.
    # Ignored without a verifier: with no mechanical bar, "first" and "best"
    # are not the same thing and only the judge can tell them apart.
    race_to_first: bool = False
    # Local and self-hosted executors bill nothing, so they report no price.
    # This is what a million output tokens of your own compute is worth; leave
    # it at 0 and such runs cost nothing, leaving quality and wall-clock to
    # decide — which is the honest answer when the hardware is already paid for.
    token_price: float = 0.0
    # Evaluator follow-up chains stop at this depth (guards runaway loops
    # when task approval is delegated)
    max_followup_depth: int = 3

    # Parallel execution
    max_concurrent: int = 3  # Maximum concurrent task executions

    # Federation (optional)


def config_from_dict(data: dict[str, Any]) -> DaemonConfig:
    """Build a DaemonConfig from a config.yaml ``daemon:`` section.

    Generic by construction: every DaemonConfig field is settable from the
    file and unknown keys are ignored — no hand-mirrored per-key plumbing
    that silently drops newly added knobs.
    """
    from dataclasses import fields

    known = {f.name for f in fields(DaemonConfig)}
    # `sandbox:` is left exactly as written — mapping, string or list.
    # `engine.sandbox.wrapper_argv` is the one place that knows the three
    # spellings, so there is nowhere for a second interpretation to drift.
    return DaemonConfig(**{k: v for k, v in data.items() if k in known})
