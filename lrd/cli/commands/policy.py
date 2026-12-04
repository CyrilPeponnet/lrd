"""`lrd policy` — the decisions this instance may evolve.

`show` says which points a policy overrides, `replay` scores a candidate
against recorded history before any judge sees it, and `episodes` shows the
tape it is scored on. The scorer stays Tier 0 precisely so a policy cannot
influence what measures it.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from lrd.cli.registry import arg, command, group
from lrd.cli.ui import err, json_out, nothing

group(
    "policy",
    help="Decisions this instance can evolve",
    examples=(
        "lrd policy show",
        "lrd policy replay --candidate <experiment-data>",
    ),
)


def _instance_weights(args: Any) -> Any:
    """The prices this instance scores by, with command-line overrides.

    These default to the instance's own configuration rather than to zero.
    They did not, and the result was a CLI that printed a different verdict
    from the daemon: `lrd evolution show` marked a branch ✓ that the daemon
    was about to kill, because the CLI priced an hour at $0 and the daemon
    priced it at the configured $5. An operator checking a gate before it
    fires has to see the gate's own answer.
    """
    from lrd.core.config import load_config
    from lrd.runtime import replay

    try:
        daemon = (load_config(getattr(args, "config", "config.yaml")) or {}).get("daemon") or {}
    except Exception:
        daemon = {}
    weights = replay.Weights.from_config(daemon)
    for field in ("delivery_value", "hour_value", "token_price"):
        override = getattr(args, field, None)
        if override is not None:
            setattr(weights, field, float(override))
    return weights


@command(
    "policy episodes",
    help="One row per recorded decision, and what each option did",
    args=[
        arg("--point", default="competitors", help="Decision point"),
        arg("--history", default="", help="Which recorded decisions supply the episodes"),
        arg("--json", action="store_true", help="Emit the table as JSON instead of rich text"),
    ],
)
def cmd_policy_episodes(args: argparse.Namespace) -> int:
    """One row per recorded decision: what every option actually did.

    The aggregates in `policy replay` say which profile is better; this says
    where. Every table in the experiment write-ups was computed by hand from
    the tape until this existed, which is a poor argument for a tool.

    Args:
        args: Parsed arguments with --point, --history and --limit.

    Returns:
        Exit code.
    """
    import re

    from lrd.core.console import console, escape
    from lrd.runtime import replay

    history = replay.episodes(Path(args.data_path), args.history or args.point)
    if not history:
        return nothing("No scorable episodes yet — replay needs tournaments to compare.")

    if getattr(args, "json", False):
        rows = []
        for episode in sorted(history, key=lambda e: str(e.context.get("goal", ""))):
            rows.append(
                {
                    "goal": str(episode.context.get("goal", "")),
                    "options": {
                        name: {"delivered": option.delivered, "seconds": option.seconds}
                        for name, option in sorted(episode.options.items())
                    },
                }
            )
        return json_out(rows)

    profiles = sorted({name for e in history for name in e.options})
    width = max((len(p) for p in profiles), default=8) + 10
    console.print(
        f"[dim]{'goal':<34}[/dim] " + " ".join(f"[dim]{p:>{width}}[/dim]" for p in profiles)
    )
    for episode in sorted(history, key=lambda e: str(e.context.get("goal", ""))):
        goal = str(episode.context.get("goal", ""))
        # Task goals name their own gate; that is the shortest honest label
        named = re.search(r"tests?/test_(\w+)\.py", goal)
        label = named.group(1) if named else goal[:34]
        cells = []
        for name in profiles:
            option = episode.options.get(name)
            if option is None:
                cells.append(f"[dim]{'·':>{width}}[/dim]")
                continue
            mark = "ok  " if option.delivered else "[failure]FAIL[/failure]"
            cells.append(f"{mark} {option.seconds:>{width - 8}.0f}s")
        console.print(f"{escape(label):<34} " + " ".join(cells))
    return 0


@command(
    "policy replay",
    help="Score a policy against recorded history",
    args=[
        arg("--candidate", help="Data directory holding a policy to compare (e.g. an experiment)"),
        arg("--point", default="competitors", help="Decision point to judge"),
        arg(
            "--history",
            default="",
            help="Which recorded decisions supply the episodes (default: the same point). Tournaments record every profile's outcome, so --history competitors scores an --point attempts plan that was never run.",
        ),
        arg(
            "--delivery-value",
            type=float,
            help="What a delivered task is worth, in dollars (default: daemon.delivery_value)",
        ),
        arg(
            "--hour-value",
            type=float,
            help="What an hour of wall-clock costs, in dollars (default: daemon.hour_value)",
        ),
        arg("--json", action="store_true", help="Emit the scores as JSON instead of rich text"),
        arg(
            "--token-price",
            type=float,
            help="Dollars per million output tokens, for executors that report no price (default: daemon.token_price)",
        ),
    ],
)
def cmd_policy_replay(args: argparse.Namespace) -> int:
    """Score the policy against what already happened.

    Args:
        args: Parsed arguments with optional --candidate and --point.

    Returns:
        Exit code — 1 when a candidate scores below the incumbent.
    """
    from lrd.core.console import console, escape, ok
    from lrd.runtime import replay
    from lrd.runtime.policy import load_policy

    data_path = Path(args.data_path)
    # Which recorded decisions supply the episodes, and which policy point is
    # being judged, are two different questions. A tournament records every
    # profile's outcome on one goal, which is exactly what is needed to score
    # an *attempts* plan that never ran — the paper's off-policy evaluation.
    history = replay.episodes(data_path, getattr(args, "history", "") or args.point)
    if not history:
        print(
            "No scorable episodes yet. Replay compares executors that actually ran,"
            " so it needs tournaments — set daemon.explore_every to race occasionally."
        )
        return 0

    weights = _instance_weights(args)
    if len(history) < replay.GATE_MIN_EPISODES:
        console.print(
            f"[warn]![/warn] {len(history)} episodes — below the {replay.GATE_MIN_EPISODES} the"
            " gate requires. Treat what follows as a sketch, not evidence."
        )
    incumbent, source = load_policy(data_path)
    before = replay.score(incumbent, history, args.point, weights)

    if getattr(args, "json", False):
        import json

        seen = replay.rates(history)
        print(
            json.dumps(
                {
                    "episodes": len(history),
                    "policy": source,
                    "incumbent": {
                        "value": round(before.value, 6),
                        "delivered": before.delivered,
                        "scored": before.scored,
                        "quality": round(before.quality, 4),
                        "seconds": round(before.latency * 3600, 1),
                    },
                    "profiles": {
                        name: {
                            "runs": rate.runs,
                            "delivered": rate.delivered,
                            "cost_per_run": round(rate.cost_per_run, 6),
                            "median_seconds": round(rate.median_seconds, 1),
                        }
                        for name, rate in seen.items()
                    },
                    "raced_together": {
                        kind: {"+".join(combo): n for combo, n in counts.items()}
                        for kind, counts in replay.raced_together(history).items()
                    },
                }
            )
        )
        return 0

    console.print(f"[dim]{weights.describe()}[/dim]")
    console.print(f"[dim]incumbent[/dim] ({escape(source)}): {before.summary()}")

    console.print("[dim]profiles seen (small samples are not evidence):[/dim]")
    seen = replay.rates(history)
    for name, rate in seen.items():
        console.print(f"  {escape(rate.line(name))}")
    if note := replay.pricing_note(seen, weights):
        console.print(f"[warn]![/warn] {escape(note)}")

    # Where a profile is better at *some* work, no constant policy can win.
    if kinds := replay.informative_kinds(history):
        console.print("[dim]by goal kind — where a constant policy cannot win:[/dim]")
        for kind, bucket in kinds.items():
            console.print(f"  [info]{escape(kind)}[/info]")
            for name, rate in bucket.items():
                console.print(f"    {escape(rate.line(name))}")

    # The rates above are the tempting half. This is the half that says which
    # of the changes they suggest can actually be measured: a choice is scored
    # on an episode only where every profile it names ran.
    if combos := replay.raced_together(history):
        console.print(
            "[dim]raced together — a pairing absent here scores as no evidence,"
            " not as an improvement:[/dim]"
        )
        for kind, counts in combos.items():
            shown = ", ".join(f"{{{'+'.join(c)}}} ×{n}" for c, n in counts.items())
            console.print(f"  [info]{escape(kind)}[/info] {escape(shown)}")

    if not args.candidate:
        return 0

    candidate, candidate_source = load_policy(Path(args.candidate))
    if candidate_source == "default":
        err(
            f"No loadable policy at {args.candidate}/policies/ "
            "(expected rules.json or policy.py)"
        )
        return 1

    after = replay.score(candidate, history, args.point, weights)
    console.print(f"[dim]candidate[/dim] ({escape(candidate_source)}): {after.summary()}")

    # Where the two cross is more useful than which is ahead today: it says
    # how much an operator's time would have to be worth to flip the answer.
    flip = replay.crossover(after, before, weights)
    if flip is not None:
        lead, trail = (
            ("candidate", "incumbent") if after.value > before.value else ("incumbent", "candidate")
        )
        console.print(
            f"[dim]they tie when an hour is worth ${flip:.2f} — below that the"
            f" {lead} wins, above it the {trail}[/dim]"
        )

    delta = after.value - before.value

    # A saving is not a saving until it has repaid what the evidence cost.
    spent, counted = replay.evidence_cost(history, weights)
    if spent > 0 and counted:
        if delta > 0:
            console.print(
                f"[dim]racing cost ${spent:.3f} over {counted} episodes to learn this;"
                f" at ${delta:.3f}/episode it repays after {spent / delta:.0f}[/dim]"
            )
        else:
            console.print(f"[dim]racing has cost ${spent:.3f} over {counted} episodes[/dim]")

    if delta >= replay.GATE_MARGIN and len(history) >= replay.GATE_MIN_EPISODES:
        ok(f"candidate is ahead by ${delta:+.3f}/episode — it would pass the replay gate")
        return 0
    err(
        f"candidate is ${delta:+.3f}/episode — inside the ${replay.GATE_MARGIN:.3f} margin"
        if abs(delta) < replay.GATE_MARGIN
        else f"candidate is behind by ${delta:+.3f}/episode — the gate would kill it"
    )
    return 1


@command(
    "policy show",
    help="Which policy is in force",
    args=[
        arg("--json", action="store_true", help="Emit the policy state as JSON"),
    ],
)
def cmd_policy_show(args: argparse.Namespace) -> int:
    """Show which policy is in force and what it overrides.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.core.console import console, escape
    from lrd.runtime.policy import POINTS, Policy, load_policy

    policy, source = load_policy(Path(args.data_path))
    # A RegoPolicy overrides every method whatever its bundle holds, so the
    # "does the class override it" test that works for a Python policy reports
    # all three as custom when only one has rules. Ask the bundle.
    from lrd.runtime.policy import RegoPolicy

    if isinstance(policy, RegoPolicy):
        has_rules = policy.bundle.points()
        overridden = [point for point in POINTS if point in has_rules]
    else:
        overridden = [
            point
            for point in POINTS
            if getattr(type(policy), point, None) is not getattr(Policy, point, None)
        ]

    if getattr(args, "json", False):

        return json_out({"source": source, "points": list(POINTS), "overridden": overridden})

    console.print(f"[dim]Policy:[/dim]  [info]{escape(source)}[/info]")
    console.print(f"[dim]Points:[/dim]  {', '.join(POINTS)}")

    # A Rego bundle answers two questions a Python policy cannot: does it
    # compile, and do its own tests pass. Both are 10ms, so there is no reason
    # not to say so here rather than leave it to the replay gate.
    from lrd.runtime.rego import Bundle, opa_path
    from lrd.runtime.rego import test as rego_test
    from lrd.runtime.rego import verify as rego_verify

    bundle = Bundle(Path(args.data_path) / "policies")
    if bundle.usable:
        compiles, why = rego_verify(bundle.rules_dir)
        console.print(
            "[dim]Bundle:[/dim]  [ok]compiles[/ok]"
            if compiles
            else f"[dim]Bundle:[/dim]  [err]{escape(why.splitlines()[0])}[/err]"
        )
        passed, output = rego_test(bundle.rules_dir)
        if output:
            console.print(
                "[dim]Tests:[/dim]   [ok]pass[/ok]"
                if passed
                else f"[dim]Tests:[/dim]   [err]{escape(output.splitlines()[0])}[/err]"
            )
    elif not opa_path():
        console.print(
            "[dim]Bundle:[/dim]  [dim]opa not installed — Rego policies unavailable[/dim]"
        )
    console.print(
        f"[dim]Custom:[/dim]  {', '.join(overridden) if overridden else 'none (default behaviour)'}"
    )
    return 0
