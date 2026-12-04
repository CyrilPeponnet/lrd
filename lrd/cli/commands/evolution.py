"""`lrd evolution` — harness experiments, and the human gate on them.

Branch experiments are created by the daemon; these commands are how a person
inspects one (`list`, `show`) and decides its fate (`merge`, `kill`). The base
stays immutable — a merge goes through `capabilities.evolution`, never by
editing `agent.md` on main.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from lrd.cli._complete import experiment_names
from lrd.cli._constants import POLICY_POINTS
from lrd.cli.commands.policy import _instance_weights
from lrd.cli.registry import arg, command, group
from lrd.cli.ui import json_out, nothing

group(
    "evolution",
    help="Harness evolution experiments",
    examples=(
        "lrd evolution show auto-20260825-1812",
        "lrd evolution kill <name> --reason '...'",
    ),
)


@command(
    "evolution kill",
    operator_only=True,
    help="Kill an experiment, recording why",
    args=[
        arg("name", help="Experiment name", completer=experiment_names),
        arg("--reason", help="Why it was rejected"),
    ],
)
def cmd_evolution_kill(args: argparse.Namespace) -> int:
    """Kill a harness experiment, recording why.

    Args:
        args: Parsed arguments (name, --reason).

    Returns:
        Exit code.
    """
    from lrd.capabilities import evolution as evo
    from lrd.core.console import err, ok

    data_path = Path(args.data_path)
    exp = evo.load_experiments(data_path).get(args.name)
    if exp is None:
        err(f"No active experiment named '{args.name}'.")
        return 1

    reason = args.reason or "rejected by operator"
    result = evo.kill_experiment(data_path, exp, reason)
    if not result.success:
        err(f"Could not kill experiment: {result.error}")
        return 1

    ok(f"Killed {exp.name} — {reason}")
    return 0


@command(
    "evolution list",
    help="List active experiments",
    args=[
        arg("--json", action="store_true", help="Emit the experiments as JSON"),
    ],
)
def cmd_evolution_list(args: argparse.Namespace) -> int:
    """List active harness evolution experiments.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.capabilities.evolution import (
        EVOLUTION_MAX_AGE_DAYS,
        EVOLUTION_MIN_GOALS,
        load_experiments,
        load_watches,
    )
    from lrd.core.console import console, escape, table

    data_path = Path(args.data_path)
    experiments = load_experiments(data_path)
    watches = load_watches(data_path)

    if getattr(args, "json", False):

        rows = [
            {
                "name": exp.name,
                "branch": exp.branch,
                "hypothesis": exp.hypothesis,
            }
            for exp in experiments.values()
        ]
        return json_out(rows)

    # A merge is not finished when it lands — say so while it is on probation
    if watches:
        probation = table("Merged", "Since merge", "Before merge", title="On probation")
        for watch in watches.values():
            probation.add_row(
                f"[accent]{escape(watch.name)}[/accent]",
                f"n={watch.goals}[dim]/{EVOLUTION_MIN_GOALS}[/dim] score={watch.mean:.2f}",
                f"n={watch.baseline_goals} score={watch.baseline_mean:.2f}",
            )
        console.print(probation)
        console.print("[dim]A merge that scores worse than its baseline is reverted.[/dim]\n")

    if not experiments:
        if not watches:
            return nothing("No active evolution experiments.")
        return 0

    def _side(side: dict[str, Any]) -> str:
        if not side["goals"]:
            return "[dim]no goals yet[/dim]"
        return f"n={side['goals']} score={side['mean_score']} ok={side['success_rate']}"

    t = table(
        "Experiment",
        "Hypothesis",
        "Age",
        "Branch",
        "Baseline",
        title="Active evolution experiments",
    )
    pending = False
    for exp in experiments.values():
        stats = exp.stats()
        name_cell = f"[accent]{escape(exp.name)}[/accent]\n[dim]{escape(exp.branch)}[/dim]"
        if exp.is_pending_approval():
            pending = True
            name_cell += f"\n[warn]⏸ {escape(exp.verdict)} awaiting approval[/warn]"
        t.add_row(
            name_cell,
            escape(exp.hypothesis) if exp.hypothesis else "[dim](pending proposal)[/dim]",
            f"{exp.age_days:.1f}d[dim]/{EVOLUTION_MAX_AGE_DAYS}d[/dim]",
            _side(stats["branch"]),
            _side(stats["baseline"]),
        )
    console.print(t)
    if pending:
        console.print(
            "[dim]Apply with[/dim] lrd evolution merge <name> [dim]or[/dim] "
            "lrd evolution kill <name> --reason '...'"
        )
    return 0


@command(
    "evolution merge",
    operator_only=True,
    help="Merge an experiment into the harness (applies a parked verdict)",
    args=[
        arg("name", help="Experiment name", completer=experiment_names),
        arg("--force", action="store_true", help="Merge even without a judge verdict"),
    ],
)
def cmd_evolution_merge(args: argparse.Namespace) -> int:
    """Merge a harness experiment into the instance (the human decision).

    Applies a judge verdict parked by `evolution_auto_merge: false`, or an
    operator's own decision with --force. The immutable-base check runs
    either way — evolution may only touch harness paths.

    Args:
        args: Parsed arguments (name, --force).

    Returns:
        Exit code.
    """
    from lrd.capabilities import evolution as evo
    from lrd.core.console import console, err, ok

    data_path = Path(args.data_path)
    exp = evo.load_experiments(data_path).get(args.name)
    if exp is None:
        err(f"No active experiment named '{args.name}'.")
        return 1

    if not exp.is_pending_approval() and not args.force:
        err(
            f"'{args.name}' has no verdict awaiting approval "
            f"(judge said: {exp.verdict or 'nothing yet'}). Use --force to merge anyway."
        )
        return 1

    root = evo.instance_root(data_path)
    if root is None:
        err("Instance repo not found.")
        return 1

    violations = evo.immutable_base_violations(
        evo.changed_paths(root, exp), evo.allowed_harness_paths(root, data_path)
    )
    if violations:
        err(f"Immutable base violated — refusing to merge: {', '.join(violations[:5])}")
        return 1

    reasoning = exp.verdict_reasoning or "merged by operator"
    result = evo.merge_experiment(data_path, exp, f"approved by operator: {reasoning}")
    if not result.success:
        err(f"Merge failed: {result.error}")
        return 1

    ok(f"Merged {exp.name} into the harness")
    console.print(f"[dim]{exp.hypothesis or '(no hypothesis)'}[/dim]")
    return 0


@command(
    "evolution show",
    help="Show one experiment's hypothesis, stats, and diff",
    args=[
        arg("name", help="Experiment name", completer=experiment_names),
        arg("--point", default="", help="Only replay this decision point"),
        arg("--history", default="", help="Which recorded decisions supply the episodes"),
    ],
)
def cmd_evolution_show(args: argparse.Namespace) -> int:
    """Show one evolution experiment's hypothesis, stats, and diff vs base.

    Args:
        args: Parsed arguments with name.

    Returns:
        Exit code.
    """
    from lrd.capabilities.evolution import (
        EVOLUTION_MAX_AGE_DAYS,
        diff_text,
        instance_root,
        load_experiments,
    )
    from lrd.core.console import console, err, escape

    data_path = Path(args.data_path)
    experiments = load_experiments(data_path)
    exp = experiments.get(args.name)
    if exp is None:
        err(f"No active experiment named '{args.name}'.")
        return 1

    def _side(side: dict[str, Any]) -> str:
        if not side["goals"]:
            return "[dim]no goals yet[/dim]"
        return f"n={side['goals']} score={side['mean_score']} ok={side['success_rate']}"

    stats = exp.stats()
    hypothesis = escape(exp.hypothesis) if exp.hypothesis else "[dim](pending proposal)[/dim]"

    console.print(f"[heading]{escape(exp.name)}[/heading] [dim]{escape(exp.branch)}[/dim]")
    console.print(f"[dim]Hypothesis:[/dim] {hypothesis}")
    console.print(
        f"[dim]Age:[/dim]        {exp.age_days:.1f}d[dim]/{EVOLUTION_MAX_AGE_DAYS}d[/dim]"
    )
    console.print(f"[dim]Branch:[/dim]     {_side(stats['branch'])}")
    console.print(f"[dim]Baseline:[/dim]   {_side(stats['baseline'])}")

    # The gate's verdict belongs next to the experiment it judges. It is free
    # to compute — replay reads recorded history and spends nothing — so
    # leaving it to a separate command with an awkward worktree path just made
    # the cheapest gate the least visible one.
    from lrd.runtime import replay

    only = getattr(args, "point", "")
    for point in (only,) if only else POLICY_POINTS:
        ok, detail = replay.gate_policy(
            Path(exp.worktree) / exp.data_rel,
            data_path,
            point=point,
            weights=_instance_weights(args),
            recorded_as=getattr(args, "history", "") or "",
        )
        if detail == "no policy change":
            break
        mark = "[ok]✓[/ok]" if ok else "[failure]✗[/failure]"
        console.print(f"[dim]Replay:[/dim]     {mark} [dim]{escape(point)}:[/dim] {escape(detail)}")

    console.print()
    console.print("[heading]Diff vs base[/heading]")
    root = instance_root(data_path)
    if root is None:
        console.print("[dim](instance repo not found — cannot render diff)[/dim]")
    else:
        diff = diff_text(root, exp)
        console.print(escape(diff) if diff else "[dim](empty diff)[/dim]")

    return 0


@command(
    "evolution check",
    help="Check that a harness will load: skills, persona, code, size, leaks",
    args=[
        arg(
            "name",
            nargs="?",
            default="",
            help="Experiment to check against its base (default: the live harness)",
            completer=experiment_names,
        ),
    ],
)
def cmd_evolution_check(args: argparse.Namespace) -> int:
    """Check a harness before it takes traffic; exit 1 listing every problem.

    An evolution proposal carries this as its verifier, so a failure goes back
    to the proposer as the gate's feedback and it gets a retry. Plain lines
    on stdout, because that is what the gate hands over.

    Args:
        args: Parsed arguments (optional experiment name).

    Returns:
        0 when the harness is clean, 1 otherwise.
    """
    from lrd.capabilities import evolution as evo
    from lrd.capabilities.harness_check import introduced
    from lrd.core import git
    from lrd.runtime.verifier import gate_values

    data_path = Path(args.data_path)
    values = gate_values(data_path)
    if not args.name:
        found = introduced(data_path, None, values)
    else:
        exp = evo.load_experiments(data_path).get(args.name)
        if exp is None:
            print(f"No active experiment named '{args.name}'.")
            return 1
        branch_data = Path(exp.worktree) / exp.data_rel
        found = introduced(branch_data, data_path, values)
        # Gates and arms read the branch, not the worktree's scratch: an edit
        # left uncommitted is a fix the experiment will never run.
        root = evo.instance_root(data_path)
        if root is not None:
            dirty = git._run_git(
                "status",
                "--porcelain",
                "--",
                *evo.allowed_harness_paths(root, data_path),
                cwd=exp.worktree,
                check=False,
            ).stdout.strip()
            if dirty:
                found.append(
                    "uncommitted changes — commit them, or the experiment runs without "
                    "them:\n" + "\n".join(f"  {line}" for line in dirty.splitlines()[:10])
                )
    if not found:
        print("harness check: clean")
        return 0
    print(f"harness check: {len(found)} problem(s)")
    for problem in found:
        print(f"- {problem}")
    return 1
