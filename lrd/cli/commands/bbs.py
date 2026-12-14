"""`lrd bbs` — the task board, and everything that puts work on it.

Fifteen commands across four groups: the board itself (`init`, `submit`,
`results`), the queue (`tasks`), who may write to it (`trust`), and what feeds
it from outside (`connector`). They live together because they all operate on
the same `.bbs/` directory and share its vocabulary of states.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from lrd.cli._complete import executor_profiles, peer_ids, pending_task_ids, task_ids
from lrd.cli._format import _compact_usage, _cost_cell, _format_usage, _sum_usage
from lrd.cli.registry import arg, command, group
from lrd.cli.ui import err, nothing, ok, warn
from lrd.federation.queue import REPRODUCED_KINDS

group("bbs", help="Bulletin Board System federation")
group("bbs connector", help="Manage BBS connectors")
group(
    "bbs tasks",
    help="Manage BBS tasks",
    examples=(
        "lrd bbs tasks list --state pending",
        "lrd bbs tasks show <id> --transcript",
    ),
)
group("bbs trust", help="Manage trust relationships")
group(
    "bbs connector add",
    help="Add a connector configuration",
    # This group takes a connector TYPE, not a subcommand, and saying so
    # is the difference between a usage line that reads and one that
    # invites `lrd bbs connector add <command>`.
    placeholder="<type>",
)


def _delegation_peer(data_path: Path, config_arg: str | None, task_id: str) -> str:
    """The peer a task's work was handed to, read from this instance's own record.

    Two local sources, cheapest first: the run log's `delegated` event names
    the peer, and the fleet's own ref shows an open outbox message addressed
    under the task's id. `tasks show` works without an identity and must not
    touch the network, so everything is best-effort and missing yields "".
    """
    from lrd.runtime.audit import read_task_events

    # Two paths hand work to a peer and they record it differently: capability
    # routing logs `delegated` with `to`, and the judge fallback in
    # `_reflect_on_failure` logs `asked_peer` with `peer`. Reading only one of
    # them leaves the other silently nameless.
    for e in reversed(read_task_events(data_path, task_id)):
        if e.get("event") == "delegated" and e.get("to"):
            return str(e["to"])
        if e.get("event") == "asked_peer" and e.get("peer"):
            return str(e["peer"])

    if not config_arg:
        return ""
    try:
        from lrd.core.config import load_config
        from lrd.federation.fleet import Fleet, FleetConfig
        from lrd.identity.agent import load_agent

        settings = ((load_config(config_arg) or {}).get("daemon") or {}).get("connectors", {}).get(
            "fleet"
        ) or {}
        config = FleetConfig.from_dict(settings)
        if not config.remote:
            return ""
        fleet = Fleet(data_path, config, load_agent(data_path / "agent.md").name)
        for message in fleet.outbox():
            if message.task_id == task_id:
                return message.to
    except Exception:
        pass
    return ""


@command(
    "bbs connector add webhook",
    help="Add webhook connector",
    args=[
        arg("--port", default=8080, type=int, help="Port to listen on (default: 8080)"),
        arg("--host", default="0.0.0.0", help="Host to bind to (default: 0.0.0.0)"),
        arg("--secret", help="Webhook secret for validation"),
    ],
    defaults={"connector_type": "webhook"},
)
@command(
    "bbs connector add cron",
    help="Add cron schedule",
    args=[
        arg("schedule", help="Cron expression (e.g., '0 * * * *')"),
        arg("goal", help="Goal to execute on schedule"),
        # Deliberately NOT completed from the board: this names the
        # SCHEDULE (defaulting to `cron-<hash>`), not an existing task,
        # so offering real task ids here would suggest values that mean
        # something else entirely.
        arg("--task-id", help="Optional task ID"),
        arg("--executor", help="Executor profile the task runs on"),
        arg("--verifier", help="Command that must pass for the task to count as done"),
        arg("--timezone", help="Zone the schedule is read in (e.g. UTC); default local"),
        arg("--overlap", choices=["allow", "skip"], help="skip: don't fire while the last run is unfinished"),
        arg("--max-per-day", type=int, help="At most N runs per day in the schedule's zone"),
    ],
    defaults={"connector_type": "cron"},
)
def cmd_bbs_connector_add(args: argparse.Namespace) -> int:
    """Add a connector configuration.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    import yaml

    config_path = Path(args.config)

    # Load existing config or create new
    config = yaml.safe_load(config_path.read_text()) or {} if config_path.exists() else {}

    # Ensure daemon.connectors exists
    if "daemon" not in config:
        config["daemon"] = {}
    if "connectors" not in config["daemon"]:
        config["daemon"]["connectors"] = {}

    connector_type = args.connector_type

    if connector_type == "webhook":
        config["daemon"]["connectors"]["webhook"] = {
            "port": args.port if hasattr(args, "port") and args.port else 8080,
            "host": args.host if hasattr(args, "host") and args.host else "0.0.0.0",
            "secret": args.secret if hasattr(args, "secret") and args.secret else None,
        }
        ok(f"Added webhook connector on port {args.port or 8080}")

    elif connector_type == "cron":
        if "cron" not in config["daemon"]["connectors"]:
            config["daemon"]["connectors"]["cron"] = {"schedules": []}

        schedule_entry: dict[str, Any] = {
            "schedule": args.schedule,
            "goal": args.goal,
        }
        for key in ("task_id", "executor", "verifier", "timezone", "overlap", "max_per_day"):
            if getattr(args, key, None):
                schedule_entry[key] = getattr(args, key)
        from lrd.federation.connectors.cron import schedules_from

        _, problems = schedules_from({"schedules": [schedule_entry]})
        if problems:
            err(problems[0])
            return 1

        config["daemon"]["connectors"]["cron"]["schedules"].append(schedule_entry)
        ok(f"Added cron schedule: {args.schedule} -> {args.goal}")

    else:
        err(f"Unknown connector type: {connector_type}")
        return 1

    config_path.write_text(yaml.dump(config, default_flow_style=False))
    return 0


@command(
    "bbs connector list",
    help="List configured connectors",
)
def cmd_bbs_connector_list(args: argparse.Namespace) -> int:
    """List configured connectors.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    import yaml

    config_path = Path(args.config)

    if not config_path.exists():
        return nothing("No connectors configured.")

    config = yaml.safe_load(config_path.read_text()) or {}
    connectors = config.get("daemon", {}).get("connectors", {})

    if not connectors:
        return nothing("No connectors configured.")

    print("Configured Connectors:")
    print("-" * 40)

    for name, conn_config in connectors.items():
        print(f"\n{name}:")
        if name == "webhook":
            print(f"  Port: {conn_config.get('port', 8080)}")
            print(f"  Host: {conn_config.get('host', '0.0.0.0')}")
            if conn_config.get("secret"):
                print("  Secret: (configured)")
        elif name == "cron":
            schedules = conn_config.get("schedules", [])
            print(f"  Schedules ({len(schedules)}):")
            for s in schedules:
                print(f"    - {s.get('schedule')}: {s.get('goal', 'N/A')}")

    return 0


@command(
    "bbs connector remove",
    help="Remove a connector",
    args=[
        arg("connector_name", help="Connector name (webhook, cron)"),
    ],
)
def cmd_bbs_connector_remove(args: argparse.Namespace) -> int:
    """Remove a connector configuration.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    import yaml

    config_path = Path(args.config)

    if not config_path.exists():
        return nothing("No config file found.")

    config = yaml.safe_load(config_path.read_text()) or {}
    connectors = config.get("daemon", {}).get("connectors", {})

    connector_name = args.connector_name

    if connector_name not in connectors:
        err(f"Connector '{connector_name}' not found.")
        return 1

    del config["daemon"]["connectors"][connector_name]
    config_path.write_text(yaml.dump(config, default_flow_style=False))
    ok(f"Removed connector: {connector_name}")
    return 0


@command(
    "bbs init",
    help="Initialize BBS and publish BotCard",
)
def cmd_bbs_init(args: argparse.Namespace) -> int:
    """Initialize BBS for this agent.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import load_agent

    data_path = Path(args.data_path)
    agent_path = data_path / "agent.md"

    if not agent_path.exists():
        err("No agent.md found. Run 'lrd create' first.")
        return 1

    agent = load_agent(agent_path)

    bbs = BBS(data_path, agent.name, agent.fingerprint)
    result = bbs.publish_botcard(
        name=agent.name,
        description=agent.specialty or agent.persona[:200] or "LRD Agent",
        capabilities=agent.capabilities,
    )

    if not result.success:
        err(f"{result.error}")
        return 1

    print(f"BBS initialized for agent: {agent.name}")
    print(f"  Fingerprint: {agent.fingerprint}")
    print(f"  BotCard published to: {data_path}/.bbs/botcard.json")
    return 0


@command(
    "bbs results",
    help="Show task results",
)
def cmd_bbs_results(args: argparse.Namespace) -> int:
    """Show BBS task results.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import load_agent

    data_path = Path(args.data_path)
    agent_path = data_path / "agent.md"

    if not agent_path.exists():
        err("No agent.md found.")
        return 1

    agent = load_agent(agent_path)
    bbs = BBS(data_path, agent.name, agent.fingerprint)

    # The board is a directory and `glob` returns it in directory order, which
    # on APFS is no order a reader can see. Oldest first, newest last — next
    # to the prompt.
    results = sorted(bbs.get_all_results(), key=lambda r: (r.created_at, r.task_id))

    if not results:
        return nothing("No results.")

    from lrd.core.console import console, escape, outcome_markup, table

    t = table("Outcome", "Task", "Executor", "Summary", "Created", title="Task Results")
    for r in results:
        summary = _clip(r.headline or r.summary, 60)
        if r.error:
            summary += f"\n[err]{escape(r.error[:60])}[/err]"
        t.add_row(
            outcome_markup(r.outcome),
            r.task_id,
            (
                f"[info]{escape(r.executor)}[/info]"
                if r.executor
                else f"[dim]{escape(r.executor_id)}[/dim]"
            ),
            summary,
            r.created_at[:19],
        )
    console.print(t)

    return 0


@command(
    "bbs submit",
    help="Submit a task to another agent",
    args=[
        arg("target", help="Target agent's data path"),
        arg("goal", help="Goal description"),
        arg("--context", help="Additional context"),
        arg(
            "--priority",
            default="normal",
            choices=["low", "normal", "high", "critical"],
            help="Task priority",
        ),
        arg("--verifier", help="Gate command run after execution (tests, lint, check script)"),
        arg(
            "--repro-cwd",
            help="Where to run a defect/gap verifier to confirm it fails first (default: here)",
        ),
        arg(
            "--kind",
            help="What sort of work this is. `defect` and `gap` need a --verifier that fails now; `investigate` produces a finding, not a change; anything else (deploy, triage, refactor) groups delivery rates",
        ),
        arg(
            "--needs",
            help="Capability tokens this work requires (comma-separated, e.g. cmd:kubectl,net:github.com). An instance that cannot satisfy them delegates to a peer that can",
        ),
        arg(
            "--executor",
            help="Executor profile to run this task (default: chosen by policy)",
            completer=executor_profiles,
        ),
        arg(
            "--compete",
            help="Race these profiles on this goal (comma-separated); a judge elects the winner",
        ),
    ],
)
def cmd_bbs_submit(args: argparse.Namespace) -> int:
    """Submit a task to another agent's BBS.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import load_agent

    data_path = Path(args.data_path)
    agent_path = data_path / "agent.md"

    if not agent_path.exists():
        err("No agent.md found.")
        return 1

    agent = load_agent(agent_path)
    bbs = BBS(data_path, agent.name, agent.fingerprint)

    target_path = Path(args.target)
    if not (target_path / ".bbs").exists():
        err(f"Target BBS not found at {target_path}/.bbs")
        return 1

    # A gate outranks the evaluator, so one that is quietly wrong certifies a
    # wrong answer rather than failing. Two shapes get a word here, where the
    # person who wrote it is still around to change it: one that runs outside
    # the task's worktree, and one that names the expected value (the command
    # string is fed back to the executor when it fails). Never blocks — both
    # are occasionally what was meant.
    if verifier_text := (getattr(args, "verifier", "") or ""):
        from lrd.runtime.verifier import warning

        if leak := warning(verifier_text):
            warn(leak)

    # A repair must carry its own proof. `--kind defect` means "this specific
    # failure happens"; the verifier is the demonstration, so it has to fail
    # right now and pass once the defect is gone. Checked here because it is
    # the last moment the claim is cheap to falsify — afterwards nothing can
    # tell a real repair from a description of something that is not
    # happening. This is the whole gate for defect work: no samples, no
    # matched arms, no noise floor, just one command that either reproduces
    # or does not.
    if (getattr(args, "kind", "") or "") in REPRODUCED_KINDS:
        from lrd.runtime.verifier import reproduces

        if not verifier_text:
            err(
                f"--kind {args.kind} needs a --verifier that demonstrates it:"
                " a command that fails now and passes when the work is done."
            )
            return 1
        shown, output = reproduces(verifier_text, Path(args.repro_cwd or "."))
        if not shown:
            err(
                "that verifier passes already, so it demonstrates nothing:\n"
                f"  {verifier_text}\n"
                f"  {output.strip()[-300:] or '(no output)'}\n"
                f"A --kind {args.kind} gate must fail before the work. Write one that"
                " shows what is wrong or missing, or file this as ordinary work."
            )
            return 1
        ok(f"reproduced: the gate fails as it should.\n  {output.strip()[-200:]}")

    from lrd.core import outbox

    if outbox.confined():
        return _submit_from_a_run(args, data_path, target_path)

    result = bbs.submit_task(
        target_bbs_path=target_path,
        goal=args.goal,
        context=args.context if hasattr(args, "context") and args.context else "",
        priority=args.priority if hasattr(args, "priority") else "normal",
        verifier=args.verifier if hasattr(args, "verifier") and args.verifier else "",
        kind=getattr(args, "kind", "") or "",
        executor=args.executor if hasattr(args, "executor") and args.executor else "",
        compete=(
            [p.strip() for p in args.compete.split(",") if p.strip()]
            if getattr(args, "compete", None)
            else None
        ),
        needs=(
            [n.strip() for n in args.needs.split(",") if n.strip()]
            if getattr(args, "needs", None)
            else None
        ),
    )

    if not result.success:
        err(f"{result.error}")
        return 1

    task = result.value
    print(f"Task submitted: {task.task_id if task else 'unknown'}")
    print(f"  Target: {target_path}")
    print(f"  Goal: {args.goal[:60]}...")
    return 0


def _submit_from_a_run(args: argparse.Namespace, data_path: Path, target: Path) -> int:
    """A confined run cannot write the board: the daemon files the task, on
    this instance's own board only, after its own checks (a `defect` or
    `gap` must still reproduce)."""
    import os

    from lrd.core import outbox

    if os.path.realpath(target) != os.path.realpath(data_path):
        err("A run files work on its own instance's board only.")
        return 1

    def split(value: str | None) -> list[str]:
        return [v.strip() for v in (value or "").split(",") if v.strip()]

    queued = outbox.put(
        "bbs.submit",
        {
            "goal": args.goal,
            "context": getattr(args, "context", "") or "",
            "priority": getattr(args, "priority", "normal") or "normal",
            "verifier": getattr(args, "verifier", "") or "",
            "kind": getattr(args, "kind", "") or "",
            "executor": getattr(args, "executor", "") or "",
            "compete": split(getattr(args, "compete", None)),
            "needs": split(getattr(args, "needs", None)),
            "repro_cwd": str(Path(getattr(args, "repro_cwd", None) or ".").resolve()),
        },
    )
    if not queued.success:
        err(queued.error or "could not ask the daemon")
        return 1
    ok("Queued: the daemon files it on this board after its own checks.")
    print("  It waits for a person's approval, as work a run asks for always does.")
    return 0


@command(
    "bbs tasks approve",
    operator_only=True,
    help="Approve a pending task",
    args=[
        arg("task_id", help="Task ID to approve", completer=pending_task_ids),
    ],
)
def cmd_bbs_tasks_approve(args: argparse.Namespace) -> int:
    """Approve a pending task.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import load_agent

    data_path = Path(args.data_path)
    agent_path = data_path / "agent.md"

    if not agent_path.exists():
        err("No agent.md found.")
        return 1

    agent = load_agent(agent_path)
    bbs = BBS(data_path, agent.name, agent.fingerprint)

    # Inside an operator's task, the operator it acts for; at a terminal, a human
    result = bbs.approve_task(args.task_id, approved_by=getattr(args, "_person", "") or "human")

    if not result.success:
        err(f"{result.error}")
        return 1

    print(f"Task approved: {args.task_id}")
    return 0


@command(
    "bbs tasks list",
    help="List tasks",
    args=[
        arg(
            "--state",
            choices=["pending", "approved", "running", "completed"],
            help="Filter by state",
        ),
        arg("--source", help="Filter by origin channel: fleet, webhook, cron, agent, followup"),
        arg(
            "--from",
            help="Filter by who asked — a peer's agent id for fleet work",
            metavar="AGENT",
            dest="sender",
        ),
        arg(
            "--last",
            type=int,
            metavar="N",
            help="Only the last N rows as listed (after the filters)",
        ),
        arg("--json", action="store_true", help="Print tasks as a JSON array instead of a table"),
    ],
)
def cmd_bbs_tasks_list(args: argparse.Namespace) -> int:
    """List BBS tasks.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import load_agent

    data_path = Path(args.data_path)
    agent_path = data_path / "agent.md"

    if not agent_path.exists():
        err("No agent.md found.")
        return 1

    agent = load_agent(agent_path)
    bbs = BBS(data_path, agent.name, agent.fingerprint)

    state_filter = args.state if hasattr(args, "state") and args.state else None

    if state_filter == "pending":
        tasks = bbs.get_pending_tasks()
    elif state_filter == "approved":
        tasks = bbs.get_approved_tasks()
    elif state_filter == "running":
        tasks = bbs.get_running_tasks()
    elif state_filter == "completed":
        tasks = bbs.get_completed_tasks()
    else:
        tasks = bbs.get_all_tasks()

    # Approved work is listed in the order it will run. Everything else came
    # back in directory order, which on APFS is no order at all, so: oldest
    # first, newest last — next to the prompt.
    if state_filter != "approved":
        tasks.sort(key=lambda t: (t.created_at, t.task_id))

    # Origin filters. `source` is the channel the work came in on (fleet,
    # webhook, cron, followup:N); `sender` is who asked, which for fleet work
    # is the peer's agent id. Matched on the prefix before ":" so
    # `--source followup` catches every depth.
    source_filter = getattr(args, "source", None)
    if source_filter:
        tasks = [t for t in tasks if t.source.split(":", 1)[0] == source_filter]
    sender_filter = getattr(args, "sender", None)
    if sender_filter:
        tasks = [t for t in tasks if t.submitter_id == sender_filter]
    last = getattr(args, "last", None)
    if last is not None:
        if last < 1:
            err("--last needs a positive number")
            return 1
        tasks = tasks[-last:]

    if getattr(args, "json", False):
        import json

        print(
            json.dumps(
                [
                    {
                        "task_id": task.task_id,
                        "state": task.state.value,
                        "goal": task.goal,
                        "source": task.source,
                        # Who asked. Set to the peer's agent id for fleet work,
                        # so "what has that instance sent me?" is answerable
                        # from outside the daemon.
                        "submitter_id": task.submitter_id,
                        # Submitted with --kind/--needs and otherwise unreadable:
                        # `kind` is what groups delivery rates for a conditional
                        # policy and what the fleet ledger counts against, so a
                        # listing that drops it cannot answer "how am I doing at
                        # this sort of work?" from the outside.
                        "kind": task.kind,
                        "needs": task.needs,
                        "verifier": task.verifier,
                        # Whether a peer's answer already brought this task
                        # back. Without it the only way to tell a resumed task
                        # from one that never left is to read the board file.
                        "peer_result": task.peer_result,
                        "executor": task.executor,
                        "compete": task.compete,
                        # What came of it, in one line, so a consumer of the
                        # JSON need not fetch every result to say.
                        "headline": task.headline,
                        "reason": task.reason,
                        "created_at": task.created_at,
                        # Where peer work came from, as its sender gave it.
                        "meta": task.meta,
                        "depth": task.depth,
                    }
                    for task in tasks
                ],
                indent=2,
            )
        )
        return 0

    if not tasks:
        return nothing(f"No tasks{f' with state={state_filter}' if state_filter else ''}.")

    from lrd.core.console import console, escape, state_markup, table
    from lrd.runtime.audit import read_events

    # What actually ran and what it used lives in the run log, not on the task
    runs: dict[str, dict[str, Any]] = {}
    for event in read_events(data_path, "outcome"):
        runs[str(event.get("task_id", ""))] = event
    races: dict[str, dict[str, Any]] = {}
    for event in read_events(data_path, "tournament"):
        races[str(event.get("task_id", ""))] = event

    t = table(
        "State",
        "Task",
        "From",
        "Goal",
        "Executor",
        "Usage",
        "Created",
        title=f"Tasks{f' ({state_filter})' if state_filter else ''}",
    )
    for task in tasks:
        run = runs.get(task.task_id, {})
        executor = escape(str(run.get("executor", ""))) or "[dim]—[/dim]"
        usage = run.get("usage") or {}
        if race := races.get(task.task_id):
            # A race spent on every candidate — bill the task for all of them
            candidates = race.get("candidates") or []
            won: dict[str, Any] = next(
                (c for c in candidates if c.get("profile") == race.get("winner")), {}
            )
            name = str(won.get("executor") or race.get("winner") or "?")
            executor = f"{escape(name)} [dim]won {len(candidates)}-way[/dim]"
            usage = _sum_usage([c.get("usage") or {} for c in candidates])
        # Who asked, and over what channel. `agent` is this instance or an
        # operator at a CLI and needs no adornment; anything else is worth
        # seeing at a glance, which is the whole point of the column.
        origin = task.source.split(":", 1)[0]
        sender = task.submitter_id or "—"
        if origin == "fleet":
            came_from = f"[accent]{escape(sender)}[/accent]"
        elif origin in ("agent", ""):
            came_from = f"[dim]{escape(sender)}[/dim]"
        else:
            came_from = f"[dim]{escape(origin)}:[/dim]{escape(sender.split(':', 1)[-1])}"
        t.add_row(
            state_markup(task.state.value),
            task.task_id,
            came_from,
            _asked_and_answered(task),
            executor,
            _compact_usage(usage),
            task.created_at[:16],
        )
    console.print(t)

    return 0


def _clip(text: str, width: int) -> str:
    """Escaped and cut to width, with an ellipsis when it was cut."""
    from lrd.core.console import escape

    return escape(text[:width]) + ("…" if len(text) > width else "")


def _asked_and_answered(task: Any, width: int = 44) -> str:
    """The goal, and under it what came of it.

    A board listing that shows only the goal makes the reader open each row to
    find out what happened — and the goal is the one thing they already knew,
    having written it.
    """
    cell = _clip(task.goal, width)
    if task.headline or task.reason:
        cell += f"\n[dim]↳ {_clip(task.headline or task.reason, width)}[/dim]"
    return cell


@command(
    "bbs tasks reject",
    operator_only=True,
    help="Reject a pending task",
    args=[
        arg("task_id", help="Task ID to reject", completer=pending_task_ids),
        arg("--reason", help="Rejection reason"),
    ],
)
def cmd_bbs_tasks_reject(args: argparse.Namespace) -> int:
    """Reject a pending task.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import load_agent

    data_path = Path(args.data_path)
    agent_path = data_path / "agent.md"

    if not agent_path.exists():
        err("No agent.md found.")
        return 1

    agent = load_agent(agent_path)
    bbs = BBS(data_path, agent.name, agent.fingerprint)

    reason = args.reason if hasattr(args, "reason") and args.reason else ""
    result = bbs.reject_task(args.task_id, reason=reason)

    if not result.success:
        err(f"{result.error}")
        return 1

    print(f"Task rejected: {args.task_id}")
    return 0


@command(
    "bbs tasks move",
    operator_only=True,
    help="Move a queued task up, down, to the top or the bottom of the queue",
    args=[
        arg("task_id", help="A pending or approved task", completer=task_ids),
        arg("move", choices=["up", "down", "top", "bottom"]),
    ],
)
def cmd_bbs_tasks_move(args: argparse.Namespace) -> int:
    """Set the board's order. The daemon claims in this order from now on."""
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import load_agent

    data_path = Path(args.data_path)
    agent = load_agent(data_path / "agent.md")
    moved = BBS(data_path, agent.name, agent.fingerprint).reorder(args.task_id, args.move)
    if not moved.success or moved.value is None:
        err(moved.error or "could not move")
        return 1
    for place, task in enumerate(moved.value, 1):
        mark = "→" if task.task_id == args.task_id else " "
        print(f"{mark} {place:>2}. {task.task_id}  {task.state.value:<8} {task.goal[:60]}")
    return 0


@command(
    "bbs tasks show",
    help="Inspect a task: record, result, evaluation, timeline, transcript",
    args=[
        arg("task_id", help="Task ID", completer=task_ids),
        arg("--transcript", action="store_true", help="Include the normalized executor transcript"),
        arg("--full", action="store_true", help="Don't truncate long content"),
    ],
)
def cmd_bbs_tasks_show(args: argparse.Namespace) -> int:
    """Inspect a task end to end: record, result, evaluation, timeline, transcript.

    Works without agent identity — inspection needs only the BBS files.

    Args:
        args: Parsed arguments (task_id, --transcript, --full).

    Returns:
        Exit code.
    """
    import json

    from lrd.core.console import (
        console,
        err,
        escape,
        header,
        outcome_markup,
        state_markup,
        table,
    )
    from lrd.federation.bbs import BBSObjectType, GitBBSProvider, Task, TaskState
    from lrd.runtime.audit import read_task_events, read_transcript_events

    data_path = Path(args.data_path)
    task_id = args.task_id
    full = getattr(args, "full", False)
    clip = None if full else 600
    provider = GitBBSProvider(data_path)

    found = provider.get(BBSObjectType.TASK, task_id)
    if not found.success or found.value is None:
        err(f"Task not found: {task_id}")
        return 1
    task = Task.from_dict(found.value)
    peer_id = _delegation_peer(data_path, getattr(args, "config", None), task_id)
    events = read_task_events(data_path, task_id)
    evaluation = next((e for e in reversed(events) if e.get("event") == "evaluation"), None)
    result = provider.get(BBSObjectType.RESULT, f"result-{task_id}")
    result_data = result.value if (result.success and result.value) else {}

    lines = [
        f"[dim]Goal:[/dim]      {escape(task.goal)}",
        f"[dim]State:[/dim]     {state_markup(task.state.value)}",
    ]
    if task.headline:
        lines.append(f"[dim]Result:[/dim]    {escape(task.headline)}")
    if task.reason:
        lines.append(f"[dim]Reason:[/dim]    {escape(task.reason)}")
    lines += [
        f"[dim]From:[/dim]      {escape(task.submitter_id)} [dim]via {escape(task.source)} · {task.priority}[/dim]",
    ]
    if task.depth:
        lines.append(f"[dim]Depth:[/dim]     {task.depth} [dim](delegation hops behind it)[/dim]")
    for key, value in sorted(task.meta.items()):
        lines.append(f"[dim]Meta:[/dim]      {escape(key)} = {escape(value)}")
    for mid, held in sorted(task.answers.items()):
        late = " [dim](late answer recorded)[/dim]" if held.get("late") else ""
        lines.append(
            f"[dim]Answer:[/dim]    {escape(str(held.get('peer', '?')))}"
            f" [dim]{escape(mid)}[/dim] {escape(str(held.get('status', '')))}{late}"
        )
    executor_name = result_data.get("executor")
    if executor_name:
        evaluator_name = evaluation.get("evaluator") if evaluation else None
        judged = (
            f" [dim]· evaluated by {escape(str(evaluator_name))}[/dim]" if evaluator_name else ""
        )
        lines.append(f"[dim]Executor:[/dim]  [info]{escape(str(executor_name))}[/info]{judged}")
    if task.verifier:
        from lrd.runtime.verifier import discloses_answer, escapes_workdir

        marks = []
        if escapes_workdir(task.verifier):
            marks.append("grades another tree")
        if discloses_answer(task.verifier):
            marks.append("shown to the executor on failure")
        mark = f" [warn]({'; '.join(marks)})[/warn]" if marks else ""
        lines.append(f"[dim]Verifier:[/dim]  {escape(task.verifier)}{mark}")
    if task.state == TaskState.AWAITING_PEER:
        who = f" [dim]({escape(peer_id)})[/dim]" if peer_id else ""
        lines.append(f"[dim]Delegation:[/dim] [accent]⇢ waiting on a peer[/accent]{who}")
    timing = " → ".join(
        t[:19] for t in (task.created_at, task.started_at or "", task.completed_at or "") if t
    )
    lines.append(f"[dim]Timing:[/dim]    {timing}")
    header(task.task_id, "\n".join(lines))

    # Result record
    if result_data:
        r = result_data
        console.print(f"\n[heading]Result[/heading] {outcome_markup(str(r.get('outcome', '')))}")
        console.print(escape(str(r.get("summary", ""))[:clip]))
        if r.get("error"):
            console.print(f"[err]{escape(str(r['error']))}[/err]")

    # The peer's answer, when it brought the task back: the input to the
    # second attempt, not the deliverable — say so, and show it.
    if task.peer_result:
        who = f" [dim]from {escape(peer_id)}[/dim]" if peer_id else ""
        console.print(f"\n[heading]Peer answer[/heading]{who} [dim]brought this task back[/dim]")
        answer = task.peer_result
        # `s[:None]` is the whole string, which is how the rest of this
        # function handles `--full`; comparing against `clip` directly does not
        # typecheck, because mypy cannot see that it is only None when `full`.
        console.print(escape(answer[:clip] + ("…" if clip and len(answer) > clip else "")))

    # Evaluation — the run log's record of the evaluator's verdict
    if evaluation:
        extra = ""
        if evaluation.get("harness"):
            extra = f" [dim]· harness[/dim] {escape(str(evaluation['harness']))}"
        console.print(
            f"\n[heading]Evaluation[/heading] [dim]score[/dim] {evaluation.get('score')}{extra}"
        )
        console.print(escape(str(evaluation.get("assessment", ""))[:clip]))

    # Usage: normalized across executors — from the run log's outcome event
    usage = next(
        (
            e.get("usage")
            for e in reversed(events)
            if e.get("event") == "outcome" and e.get("usage")
        ),
        None,
    )
    if usage:
        console.print(f"\n[heading]Usage[/heading] {escape(_format_usage(usage))}")

    # Timeline from the structured run log
    if events:
        t = table("Time", "Event", "Detail", title="Timeline")
        for e in events:
            detail = {k: v for k, v in e.items() if k not in ("ts", "event", "task_id")}
            detail_text = json.dumps(detail, ensure_ascii=False, default=str)
            if not full and len(detail_text) > 140:
                detail_text = detail_text[:140] + "…"
            t.add_row(
                str(e.get("ts", ""))[11:19],
                f"[info]{escape(str(e.get('event', '')))}[/info]",
                escape(detail_text),
            )
        console.print()
        console.print(t)

    # Normalized transcript (executor-agnostic)
    if getattr(args, "transcript", False):
        steps = read_transcript_events(data_path, task_id)
        if not steps:
            console.print("\n[dim]No normalized transcript recorded for this task.[/dim]")
        else:
            glyphs = {
                "message": ("💬", "bold"),
                "thinking": ("💭", "dim"),
                "tool_call": ("🔧", "accent"),
                "tool_result": ("↩", "dim"),
                "result": ("■", "ok"),
                "error": ("✗", "err"),
            }
            t = table("#", "Step", "Tool", "Content", title=f"Transcript ({len(steps)} steps)")
            for i, step in enumerate(steps, 1):
                glyph, style = glyphs.get(step.kind, ("·", "dim"))
                text = (
                    step.text if full else step.text[:160] + ("…" if len(step.text) > 160 else "")
                )
                t.add_row(
                    str(i),
                    f"[{style}]{glyph} {step.kind}[/{style}]",
                    escape(step.tool),
                    escape(text),
                )
            console.print()
            console.print(t)

    return 0


@command(
    "bbs tasks stats",
    help="Usage and outcome totals across tasks, per executor",
    args=[
        arg("--json", action="store_true", help="Emit usage as JSON instead of a table"),
    ],
)
def cmd_bbs_tasks_stats(args: argparse.Namespace) -> int:
    """Usage and outcome totals across tasks, per executor, from the run log.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from collections import defaultdict

    from lrd.core.console import console, escape, table
    from lrd.runtime.audit import read_events

    data_path = Path(args.data_path)
    outcomes = read_events(data_path, "outcome")
    tournaments = read_events(data_path, "tournament")
    if not outcomes and not tournaments:
        return nothing("No task outcomes in the run log yet.")

    rows: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"runs": 0, "success": 0, "in": 0, "out": 0, "cost": 0.0, "tools": 0, "priced": 0}
    )

    def add(executor: str, usage: dict[str, Any], succeeded: bool) -> None:
        r = rows[executor or "unknown"]
        r["runs"] += 1
        r["success"] += int(succeeded)
        r["in"] += int(usage.get("input_tokens") or 0)
        r["out"] += int(usage.get("output_tokens") or 0)
        r["tools"] += int(usage.get("tool_calls") or 0)
        # Cost is executor-reported; a local model reports none. Count how
        # many runs actually priced themselves so the total isn't misread.
        if usage.get("cost_usd") is not None:
            r["cost"] += float(usage["cost_usd"])
            r["priced"] += 1

    # A tournament ran every candidate, not just the winner — count them all,
    # then skip those tasks' single outcome event so the winner isn't doubled
    raced: set[str] = set()
    for e in tournaments:
        raced.add(str(e.get("task_id", "")))
        for c in e.get("candidates") or []:
            add(
                str(c.get("executor") or c.get("profile") or "unknown"),
                c.get("usage") or {},
                c.get("outcome") == "success",
            )

    for e in outcomes:
        if str(e.get("task_id", "")) in raced:
            continue
        add(str(e.get("executor", "unknown")), e.get("usage") or {}, e.get("outcome") == "success")

    total = {"runs": 0, "success": 0, "in": 0, "out": 0, "cost": 0.0, "tools": 0, "priced": 0}
    for _name, r in sorted(rows.items()):
        for k in total:
            total[k] += r[k]

    if getattr(args, "json", False):
        import json as _json

        print(
            _json.dumps(
                {
                    "total": {
                        "runs": total["runs"],
                        "successes": total["success"],
                        "input_tokens": total["in"],
                        "output_tokens": total["out"],
                        "cost_usd": total["cost"],
                        "tool_calls": total["tools"],
                        "priced_runs": total["priced"],
                    },
                    "executors": {
                        name: {
                            "runs": r["runs"],
                            "successes": r["success"],
                            "input_tokens": r["in"],
                            "output_tokens": r["out"],
                            "cost_usd": r["cost"],
                            "tool_calls": r["tools"],
                            "priced_runs": r["priced"],
                        }
                        for name, r in sorted(rows.items())
                    },
                }
            )
        )
        return 0

    t = table(
        "Executor",
        "Runs",
        "Success",
        "Tokens in",
        "Tokens out",
        "Cost",
        "Tool calls",
        title="Executor usage (every run, including tournament losers)",
    )
    for name, r in sorted(rows.items()):
        t.add_row(
            escape(name),
            str(r["runs"]),
            f"{r['success'] / r['runs']:.0%}",
            f"{r['in']:,}",
            f"{r['out']:,}",
            _cost_cell(r),
            str(r["tools"]),
        )
    if len(rows) > 1:
        t.add_row(
            "[bold]total[/bold]",
            str(total["runs"]),
            f"{total['success'] / total['runs']:.0%}",
            f"{total['in']:,}",
            f"{total['out']:,}",
            _cost_cell(total),
            str(total["tools"]),
        )
    console.print(t)
    return 0


@command(
    "bbs trust add",
    operator_only=True,
    help="Add trust for an agent",
    args=[
        arg("agent_id", help="Agent ID to trust", completer=peer_ids),
        arg("fingerprint", help="Agent's fingerprint (SHA256:...)"),
        arg(
            "--level",
            default="trusted",
            choices=["trusted", "delegated", "pending"],
            help="Trust level (default: trusted)",
        ),
        arg("--note", help="Optional note"),
    ],
)
def cmd_bbs_trust_add(args: argparse.Namespace) -> int:
    """Add trust for an agent.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.federation.bbs import BBS, TrustLevel
    from lrd.identity.agent import load_agent

    data_path = Path(args.data_path)
    agent_path = data_path / "agent.md"

    if not agent_path.exists():
        err("No agent.md found.")
        return 1

    agent = load_agent(agent_path)
    bbs = BBS(data_path, agent.name, agent.fingerprint)

    # Parse trust level
    level_map = {
        "trusted": TrustLevel.TRUSTED,
        "delegated": TrustLevel.DELEGATED,
        "pending": TrustLevel.PENDING,
    }
    level = level_map.get(args.level, TrustLevel.TRUSTED)

    result = bbs.set_trust(
        agent_id=args.agent_id,
        fingerprint=args.fingerprint,
        level=level,
        granted_by=getattr(args, "_person", "") or "human",
        note=args.note if hasattr(args, "note") and args.note else "",
    )

    if not result.success:
        err(f"{result.error}")
        return 1

    print(f"Trust added: {args.agent_id} ({level.value})")
    return 0


@command(
    "bbs trust list",
    help="List trusted agents",
)
def cmd_bbs_trust_list(args: argparse.Namespace) -> int:
    """List trusted agents.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import load_agent

    data_path = Path(args.data_path)
    agent_path = data_path / "agent.md"

    if not agent_path.exists():
        err("No agent.md found.")
        return 1

    agent = load_agent(agent_path)
    bbs = BBS(data_path, agent.name, agent.fingerprint)

    entries = bbs.list_trust()

    if not entries:
        return nothing("No trusted agents.")

    from lrd.core.console import console, escape, table

    t = table("Agent", "Level", "Fingerprint", "Granted", "Note", title="Trusted Agents")
    for entry in entries:
        level_style = "ok" if entry.level.value == "delegated" else "info"
        t.add_row(
            escape(entry.agent_id),
            f"[{level_style}]{entry.level.value}[/{level_style}]",
            (
                f"[dim]{escape(entry.fingerprint[:24])}…[/dim]"
                if len(entry.fingerprint) > 24
                else f"[dim]{escape(entry.fingerprint)}[/dim]"
            ),
            f"{entry.granted_at[:10]} [dim]by {escape(entry.granted_by)}[/dim]",
            escape(entry.note or ""),
        )
    console.print(t)

    return 0


@command(
    "bbs trust remove",
    operator_only=True,
    help="Remove trust for an agent",
    args=[
        arg("agent_id", help="Agent ID to untrust", completer=peer_ids),
    ],
)
def cmd_bbs_trust_remove(args: argparse.Namespace) -> int:
    """Remove trust for an agent.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import load_agent

    data_path = Path(args.data_path)
    agent_path = data_path / "agent.md"

    if not agent_path.exists():
        err("No agent.md found.")
        return 1

    agent = load_agent(agent_path)
    bbs = BBS(data_path, agent.name, agent.fingerprint)

    result = bbs.remove_trust(args.agent_id)

    if not result.success:
        err(f"{result.error}")
        return 1

    print(f"Trust removed: {args.agent_id}")
    return 0
