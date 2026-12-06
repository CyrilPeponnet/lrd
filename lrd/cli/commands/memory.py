"""`lrd memory` — an index, one-line lessons with sources, and dreaming.

`index` prints exactly what every run is given; `search` is what a run is
given beside it. Writing during work is for what cannot wait — something a
person said to remember — and everything else is dreaming's job.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from lrd.cli._complete import memory_files
from lrd.cli.registry import arg, command, group
from lrd.cli.ui import err, json_out, nothing

group(
    "memory",
    help="Manage knowledge memory",
    examples=(
        "lrd memory index",
        'lrd memory search "deploy rollback"',
        'lrd memory add "Always use bun, never npm" --file procedures/tooling --pin',
    ),
)


@command(
    "memory index",
    help="Print MEMORY.md — what every run is given",
    args=[arg("--json", action="store_true", help="Machine-readable output")],
)
def cmd_memory_index(args: argparse.Namespace) -> int:
    from lrd.capabilities.memory import INDEX_BUDGET, read_index
    from lrd.core.console import console, escape

    text = read_index(Path(args.data_path))
    if args.json:
        return json_out({"index": text, "chars": len(text), "budget": INDEX_BUDGET})
    if not text.strip():
        return nothing("Memory is empty.", hint='lrd memory add "<lesson>"')
    console.print(escape(text.rstrip()))
    console.print(f"\n[dim]{len(text)}/{INDEX_BUDGET} characters[/dim]")
    return 0


@command(
    "memory search",
    help="Search memory entries",
    args=[
        arg("query", nargs="+", help="Words to look for"),
        arg("--limit", default=10, type=int, help="Max results"),
        arg("--json", action="store_true", help="Machine-readable output"),
    ],
)
def cmd_memory_search(args: argparse.Namespace) -> int:
    from lrd.capabilities.memory import search
    from lrd.core.console import console, escape

    query = " ".join(args.query)
    found = search(Path(args.data_path), query, limit=args.limit)
    if args.json:
        return json_out(
            [
                {"file": e.file, "text": e.text, "sources": e.sources, "score": round(s, 3)}
                for e, s in found
            ]
        )
    if not found:
        return nothing(f"No entries match: {query}")
    for entry, _score in found:
        console.print(f"[info]{escape(entry.file)}[/info]  {escape(entry.text)}")
    return 0


@command(
    "memory show",
    help="Show one memory file",
    args=[arg("file", help="File, e.g. procedures/git", completer=memory_files)],
)
def cmd_memory_show(args: argparse.Namespace) -> int:
    from lrd.capabilities.memory import backlinks, refresh, root
    from lrd.core.console import console, escape

    data_path = Path(args.data_path)
    refresh(data_path)
    name = args.file if args.file.endswith(".md") else f"{args.file}.md"
    path = root(data_path) / name
    if not path.is_file() or ".." in Path(name).parts:
        err(f"No memory file: {name}")
        return 1
    console.print(f"[heading]{escape(name)}[/heading]")
    if inbound := backlinks(data_path, name):
        console.print(f"[dim]Linked from:[/dim] {escape(', '.join(inbound))}")
    console.print()
    console.print(escape(path.read_text().rstrip()))
    return 0


@command(
    "memory add",
    help="Record one lesson (for what a person asked to remember)",
    args=[
        arg("text", help="The lesson, one line ('-' reads stdin)"),
        arg(
            "--file", default="MEMORY.md", help="Where it lives: procedures/<topic>, world/<topic>"
        ),
        arg("--pin", action="store_true", help="An instruction or preference: never forgotten"),
        arg("--source", help="Where it came from (default: this task, else operator)"),
        arg("--force", action="store_true", help="Write it even if a similar entry exists"),
    ],
)
def cmd_memory_add(args: argparse.Namespace) -> int:
    from lrd.capabilities.memory import add_entry
    from lrd.core.console import escape, ok

    text = sys.stdin.read() if args.text == "-" else args.text
    task = os.environ.get("LRD_TASK_ID", "")
    source = args.source or (f"task:{task}" if task else "operator")
    added = add_entry(
        Path(args.data_path), text, file=args.file, source=source, pin=args.pin, force=args.force
    )
    if not added.success or added.value is None:
        err(added.error or "could not add")
        return 1
    entry = added.value
    again = f" (seen {entry.meta['seen']}x)" if "seen" in entry.meta else ""
    if entry.meta.get("spooled"):
        again = " (recorded by the daemon after this run)"
    ok(f"{escape(entry.file)}: {escape(entry.text[:80])}{again}")
    return 0


@command(
    "memory remove",
    help="Remove one entry",
    args=[
        arg("file", help="File holding it", completer=memory_files),
        arg("text", help="Words from the entry"),
        arg("--reason", required=True, help="Why — recorded in the commit"),
    ],
)
def cmd_memory_remove(args: argparse.Namespace) -> int:
    from lrd.capabilities.memory import remove_entry
    from lrd.core.console import escape, ok

    removed = remove_entry(Path(args.data_path), args.file, args.text, args.reason)
    if not removed.success or removed.value is None:
        err(removed.error or "could not remove")
        return 1
    ok(f"removed from {escape(removed.value.file)}: {escape(removed.value.text[:80])}")
    return 0


@command(
    "memory check",
    help="Check memory's shape: budget, links, sources",
    args=[
        arg("--json", action="store_true", help="Machine-readable output"),
        arg("--dir", default="", help="Check this memory tree (a dream's worktree) instead"),
    ],
)
def cmd_memory_check(args: argparse.Namespace) -> int:
    from lrd.capabilities.memory import entries, entries_in, files, problems, problems_in
    from lrd.core.console import console, escape, ok

    data_path = Path(args.data_path)
    tree = Path(args.dir) if getattr(args, "dir", "") else None
    found = problems_in(tree) if tree else problems(data_path)
    if args.json:
        json_out({"problems": found})
        return 1 if found else 0
    for line in found:
        console.print(f"[warn]•[/warn] {escape(line)}")
    if found:
        return 1
    if tree:
        ok(f"{len(entries_in(tree))} entries, no problems")
        return 0
    ok(f"{len(entries(data_path))} entries in {len(files(data_path))} files, no problems")
    return 0


@command(
    "memory migrate",
    help="Convert node-format memory (entities/patterns/events) once",
)
def cmd_memory_migrate(args: argparse.Namespace) -> int:
    from lrd.capabilities.memory import migrate_legacy, problems
    from lrd.core.console import ok, warn

    data_path = Path(args.data_path)
    migrated = migrate_legacy(data_path)
    if not migrated.success or migrated.value is None:
        err(migrated.error or "could not migrate")
        return 1
    c = migrated.value
    ok(
        f"{c['procedures']} procedures, {c['world']} world files, "
        f"{c['hot']} into the index; {c['events_dropped']} events dropped (git keeps them)"
    )
    for line in problems(data_path):
        warn(line)
    return 0


@command(
    "memory dream",
    help="Queue a dream now (memory maintenance, admitted by checks)",
)
def cmd_memory_dream(args: argparse.Namespace) -> int:
    from lrd.capabilities.maintenance import build_maintenance_goal
    from lrd.core.console import ok
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import load_agent

    data_path = Path(args.data_path)
    if not (data_path / "agent.md").exists():
        err("No agent.md found.")
        return 1
    agent = load_agent(data_path / "agent.md")
    published = BBS(data_path, agent.name, agent.fingerprint).publish_task(
        goal=build_maintenance_goal("dream", data_path),
        submitter_id=agent.name,
        submitter_fingerprint=agent.fingerprint,
        priority="low",
        source="maintenance:dream",
    )
    if not published.success or published.value is None:
        err(published.error or "could not queue")
        return 1
    ok(f"dream queued: {published.value.task_id}")
    return 0


@command(
    "memory trial",
    help="Show the dream under trial, and how its pairs stand",
    args=[arg("--json", action="store_true", help="Machine-readable output")],
)
def cmd_memory_trial(args: argparse.Namespace) -> int:
    from lrd.capabilities.evolution import paired_effect
    from lrd.capabilities.maintenance import decide_trial, load_trial
    from lrd.core.console import console, escape

    data_path = Path(args.data_path)
    trial = load_trial(data_path)
    if trial is None:
        return nothing("No dream is under trial.")
    effect = paired_effect(data_path, trial.name)
    decision = decide_trial(effect, trial.pairs)
    if args.json:
        return json_out({**trial.to_dict(), "effect": effect, "decision": decision})
    have = effect["pairs"] if effect else 0
    console.print(f"[heading]{escape(trial.name)}[/heading]  {have}/{trial.pairs} pairs")
    if effect:
        console.print(
            f"verified +{effect['verified_branch_only']}/-{effect['verified_baseline_only']}, "
            f"tool calls {effect['tool_calls_pct']:+.1f}%"
        )
    if decision:
        console.print(f"[dim]due:[/dim] {decision[0]} — {escape(decision[1])}")
    return 0
