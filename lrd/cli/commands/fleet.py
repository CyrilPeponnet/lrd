"""`lrd fleet` — federation with other instances over a git remote.

Reading the fleet (`peers`, `card`, `roster`, `flow`), moving work across it
(`send`, `await`, `sync`), and taking knowledge from it (`adopt`,
`import-skill`). Delegation is the agent's own decision, so these are the
commands a skill tells an executor to run inside a task, not just operator
tools.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from lrd.cli._complete import peer_ids, task_ids
from lrd.cli._format import _plural, _split_list
from lrd.cli.registry import arg, command, group
from lrd.cli.ui import err, json_out, nothing

group(
    "fleet",
    help="Federate with other LRD instances",
    examples=(
        "lrd fleet sync",
        "lrd fleet send --needs cmd:kubectl 'roll out v2'",
    ),
)
group("fleet roster", help="Fleet membership, signed by the authority")


def _instance(args: argparse.Namespace) -> Any:
    """This instance, built from config — no remote required.

    Split out of `_fleet` because not everything here needs one: a card is a
    statement about this instance, and the question it answers is asked
    *before* joining a fleet.
    """
    from lrd.core.config import load_config
    from lrd.runtime.daemon import AgentDaemon, config_from_dict

    data_path = Path(args.data_path)
    if not (data_path / "agent.md").exists():
        err("No agent.md found.")
        return None
    try:
        daemon_config = (load_config(getattr(args, "config", "config.yaml")) or {}).get(
            "daemon"
        ) or {}
    except Exception:
        daemon_config = {}
    return AgentDaemon(data_path, config_from_dict(daemon_config))


def _fleet(args: argparse.Namespace) -> Any:
    """Build this instance's fleet view from config, or explain why not."""
    daemon = _instance(args)
    if daemon is None:
        return None
    fleet = daemon.fleet()
    if fleet is None:
        err("No fleet remote configured. Add daemon.connectors.fleet.remote to config.yaml.")
        return None
    return daemon, fleet


def _fleet_connector(args: argparse.Namespace, daemon: Any, fleet: Any) -> Any:
    """A connector wired to this instance, for one-shot CLI use."""
    from lrd.federation.bbs import BBS
    from lrd.federation.connectors.fleet import FleetConnector, FleetConnectorConfig
    from lrd.identity.agent import load_agent

    agent = load_agent(Path(args.data_path) / "agent.md")
    bbs = BBS(Path(args.data_path), agent.name, agent.fingerprint)
    return FleetConnector(bbs, fleet, FleetConnectorConfig(), card=lambda: daemon.fleet_card(fleet))


@command(
    "fleet adopt",
    help="Take a peer's procedures into memory, attributed to them",
    args=[
        arg("peer", help="Peer agent id", completer=peer_ids),
        arg("procedure", nargs="?", help="Procedure file as the peer publishes it; omit to list"),
    ],
)
def cmd_fleet_adopt(args: argparse.Namespace) -> int:
    """Take a peer's procedures file into this instance's memory, attributed.

    Explicit, like importing a skill: knowledge arriving on its own because a
    stranger published it is how a fleet acquires a shared delusion.

    Args:
        args: Parsed arguments with peer and optional procedure name.

    Returns:
        Exit code.
    """
    from lrd.capabilities.memory import adopt_file
    from lrd.core.console import console, escape, ok

    built = _fleet(args)
    if built is None:
        return 1
    _, fleet = built

    from lrd.core import outbox

    # A confined run cannot fetch (the fleet repository is the daemon's):
    # it reads what the daemon's last sync fetched.
    fetched = fleet.peers() if outbox.confined() else fleet.fetch().value or []
    peers = {p.agent_id: p for p in fetched}
    peer = peers.get(args.peer)
    if peer is None:
        err(f"No such peer: {args.peer}")
        return 1
    if not peer.verified:
        err(f"{args.peer} is unverified — nothing it publishes is actionable.")
        return 1

    available = {Path(path).stem: content for path, content in sorted(peer.procedures.items())}
    if not args.procedure:
        if not available:
            err(f"{args.peer} publishes no procedures.")
            return 1
        console.print(f"[dim]Procedures published by {escape(args.peer)}:[/dim]")
        for name, content in available.items():
            lessons = sum(1 for line in content.splitlines() if line.startswith("- "))
            console.print(f"  [info]{escape(name)}[/info]  [dim]{lessons} entries[/dim]")
        return 0

    name = Path(args.procedure).stem
    content = available.get(name)
    if content is None:
        err(f"{args.peer} publishes no procedure called {name!r}.")
        return 1

    if outbox.confined():
        queued = outbox.put("memory.adopt", {"peer": args.peer, "procedure": name})
        if not queued.success:
            err(queued.error or "could not ask the daemon")
            return 1
        ok(f"Queued: the daemon adopts {name} from {args.peer} after this run.")
        return 0
    adopted = adopt_file(Path(args.data_path), args.peer, f"{name}.md", content)
    if not adopted.success:
        err(adopted.error or "could not adopt")
        return 1
    ok(f"adopted {adopted.value} from {args.peer}")
    console.print(
        "[dim]recorded with origin, and not hot — it will be retrieved, not injected[/dim]"
    )
    return 0


@command(
    "fleet await",
    help="Wait for a peer's answer to work this agent addressed",
    args=[
        arg("task_id", help="The id the work was addressed under", completer=task_ids),
        arg("--timeout", default=300.0, type=float, help="Seconds to wait (default: 300)"),
        arg("--interval", default=10.0, type=float, help="Seconds between checks (default: 10)"),
    ],
)
def cmd_fleet_await(args: argparse.Namespace) -> int:
    """Wait for a peer to answer work this agent addressed, then print it.

    An agent that delegates mid-task has to know when the answer lands. With
    no verb for it, every agent wrote its own poll loop against the git remote
    and picked its own patience — one gave up after ninety seconds and
    reported its peer unresponsive, while that peer had already answered.

    Args:
        args: Parsed arguments with `task_id`, `--timeout`, `--interval`.

    Returns:
        0 when an answer arrived, 1 on timeout or a failed peer run.
    """
    import time

    from lrd.core.console import console, err, escape, ok

    built = _fleet(args)
    if built is None:
        return 1
    _, fleet = built

    task_id = args.task_id
    deadline = time.monotonic() + max(float(args.timeout), 0.0)
    interval = max(float(args.interval), 1.0)

    while True:
        answer = fleet.answer_for(task_id)
        if answer is not None:
            who = answer.from_id or "a peer"
            if answer.outcome == "success":
                ok(f"{escape(who)} answered {escape(task_id)}")
            else:
                err(f"{escape(who)} could not do it ({escape(answer.outcome)})")
            console.print(answer.summary or "[dim](no summary)[/dim]")
            return 0 if answer.outcome == "success" else 1
        if time.monotonic() >= deadline:
            err(f"No answer for {escape(task_id)} within {args.timeout}s.")
            # Not necessarily lost: silence is not a refusal, and the daemon
            # re-addresses work nobody accepted after `readdress_after`.
            console.print(
                "[dim]The peer may still be working; try again or check `lrd fleet flow`.[/dim]"
            )
            return 1
        time.sleep(min(interval, max(deadline - time.monotonic(), 0.0) or interval))


@command(
    "fleet card",
    help="Show the card this instance publishes",
)
def cmd_fleet_card(args: argparse.Namespace) -> int:
    """Show the card this instance publishes.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """

    # Deliberately not `_fleet(args)`: a card is a statement about this
    # instance, and refusing to show it until a remote is configured answers
    # "what do I advertise?" with "configure federation first" — backwards,
    # since that is the question you ask before joining a fleet.
    daemon = _instance(args)
    if daemon is None:
        return 1
    return json_out(daemon.fleet_card())


@command(
    "fleet flow",
    help="Work crossing the fleet boundary, both directions",
    args=[
        arg("--peer", help="Narrow to one agent id", completer=peer_ids),
    ],
)
def cmd_fleet_flow(args: argparse.Namespace) -> int:
    """Show work crossing the fleet boundary, both directions.

    Delegation leaves its trace in three places on a git ref — `outbox/` for
    what this agent asked, `accepted/` for what a peer took on, `results/` for
    what came back — and until now reading it meant walking those trees by
    hand. Which is fine once and useless when a round trip goes wrong.

    Args:
        args: Parsed arguments, optionally `--peer` to narrow to one agent.

    Returns:
        Exit code.
    """
    from lrd.core.console import console, escape, table

    built = _fleet(args)
    if built is None:
        return 1
    _, fleet = built
    only = getattr(args, "peer", None)

    fetched = fleet.fetch()
    peers = fetched.value if fetched.success else fleet.peers()

    # Outbound: what this agent asked of others, and whether an answer landed.
    answers: dict[str, Any] = {}
    accepted: dict[str, str] = {}
    for peer in peers or []:
        for record in peer.accepted:
            accepted[str(record.get("task_id", ""))] = peer.agent_id
        for outcome in peer.results:
            answers[outcome.task_id] = (peer.agent_id, outcome)

    out = table("Task", "To", "Status", "Answer", title="Work this agent asked of peers")
    outbound = [m for m in fleet.outbox() if not only or m.to == only]
    for message in sorted(outbound, key=lambda m: m.task_id):
        who, outcome = answers.get(message.task_id, ("", None))
        if outcome is not None:
            status = f"[ok]answered[/ok] by {escape(who)}"
            answer = escape((outcome.summary or "").strip().replace("\n", " ")[:46])
        elif message.task_id in accepted:
            status = f"[info]accepted[/info] by {escape(accepted[message.task_id])}"
            answer = "[dim]—[/dim]"
        else:
            status = "[warn]waiting[/warn]"
            answer = "[dim]—[/dim]"
        out.add_row(message.task_id, escape(message.to), status, answer)
    if outbound:
        console.print(out)
    else:
        console.print("[dim]Nothing addressed to a peer.[/dim]")

    # Inbound: what peers asked of this agent, from its own board.
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import load_agent

    agent = load_agent(Path(args.data_path) / "agent.md")
    bbs = BBS(Path(args.data_path), agent.name, agent.fingerprint)
    incoming = [t for t in bbs.get_all_tasks() if t.source == "fleet"]
    if only:
        incoming = [t for t in incoming if t.submitter_id == only]

    inbox = table("Task", "From", "State", "Goal", title="Work peers asked of this agent")
    for task in sorted(incoming, key=lambda t: t.created_at):
        from lrd.core.console import state_markup

        inbox.add_row(
            task.task_id,
            f"[accent]{escape(task.submitter_id)}[/accent]",
            state_markup(task.state.value),
            escape(task.goal[:44] + ("…" if len(task.goal) > 44 else "")),
        )
    if incoming:
        console.print(inbox)
    else:
        console.print("[dim]No peer has asked this agent for anything.[/dim]")
    return 0


@command(
    "fleet import-skill",
    help="Take a peer's skill onto an evolution branch",
    args=[
        arg("peer", help="Peer agent id", completer=peer_ids),
        arg("path", nargs="?", help="Skill path as the peer publishes it; omit to list"),
    ],
)
def cmd_fleet_import(args: argparse.Namespace) -> int:
    """Take a skill from a peer, onto an evolution branch.

    Args:
        args: Parsed arguments with peer and skill path.

    Returns:
        Exit code.
    """
    from lrd.capabilities.evolution import import_skill
    from lrd.core.console import console, escape, ok

    built = _fleet(args)
    if built is None:
        return 1
    _, fleet = built

    peers = {p.agent_id: p for p in (fleet.fetch().value or [])}
    peer = peers.get(args.peer)
    if peer is None:
        err(f"No such peer: {args.peer}")
        return 1

    available = sorted(peer.skills)
    if not args.path:
        if not available:
            err(f"{args.peer} publishes no skills.")
            return 1
        console.print(f"[dim]Skills published by {escape(args.peer)}:[/dim]")
        for path in available:
            console.print(f"  {escape(path)}")
        return 0

    content = peer.skills.get(args.path)
    if content is None:
        err(f"{args.peer} does not publish {args.path}")
        return 1

    result = import_skill(Path(args.data_path), args.peer, args.path, content)
    if not result.success or result.value is None:
        err(result.error or "could not import")
        return 1

    ok(f"Imported onto {result.value.branch}")
    print(
        "It is not live. The skill reaches main the way any other state change does:\n"
        "canary traffic, a judge against the baseline, then probation."
    )
    return 0


@command(
    "fleet peers",
    help="List discovered peers",
    args=[
        arg("--fetch", action="store_true", help="Fetch from the remote before listing"),
    ],
)
def cmd_fleet_peers(args: argparse.Namespace) -> int:
    """List peers discovered on the fleet remote.

    Args:
        args: Parsed arguments; --fetch refreshes first.

    Returns:
        Exit code.
    """
    from lrd.core.console import console, escape, table

    built = _fleet(args)
    if built is None:
        return 1
    daemon, fleet = built

    if getattr(args, "fetch", False):
        fetched = fleet.fetch()
        if not fetched.success:
            err(fetched.error or "fetch failed")
            return 1
        peers = fetched.value or []
    else:
        peers = fleet.peers()

    if not peers:
        return nothing("No peers yet. Run 'lrd fleet sync' to fetch.")

    connector = _fleet_connector(args, daemon, fleet)
    roster, kin = connector.membership(peers)

    # "Can reach" is what a peer declares it has; "Offers" is what it will be
    # sent; "Delivered" is what it has actually finished. Shown apart because
    # they are three different kinds of claim and only the last one is evidence.
    t = table(
        "Agent",
        "Trust",
        "Why",
        "Verified",
        "Can reach",
        "Offers",
        "Delivered",
        title=_plural(len(peers), "peer"),
    )
    for peer in peers:
        verdict = connector.trust(peer, roster, kin)
        level = verdict.level.value
        totals = (peer.ledger or {}).get("totals") or {}
        runs = int(totals.get("runs") or 0)
        delivered = f"{int(totals.get('delivered') or 0)}/{runs}" if runs else "—"
        t.add_row(
            f"[info]{escape(peer.agent_id)}[/info]",
            f"[ok]{level}[/ok]" if verdict.grants_work() else f"[dim]{level}[/dim]",
            f"[dim]{verdict.source}[/dim]",
            "[ok]yes[/ok]" if peer.verified else "[err]no[/err]",
            escape(", ".join(peer.capability_tokens) or "—"),
            escape(", ".join(s.get("id", "") for s in peer.advertised_skills) or "—"),
            escape(delivered),
        )
    console.print(t)
    if roster is not None:
        console.print(
            f"[dim]Roster: {_plural(len(roster.members), 'member')} per"
            f" {escape(roster.authority or 'unknown')}[/dim]"
        )
    for peer in peers:
        if not peer.verified:
            console.print(
                f"[warn]![/warn] [info]{escape(peer.agent_id)}[/info]: not verified"
                f" ({peer.unverified_reason}) — nothing from it is queued"
            )
    return 0


# `defaults` is what tells these three apart — the handler branches on
# `roster_action` and nothing else sets it. Without them all three ran the
# `list` branch: `fleet roster add` printed "No roster published yet. Add a
# member to create one." and exited 0, so the roster an authority uses to
# admit agents to a fleet was inert and said so in the voice of success.
@command(
    "fleet roster list",
    help="Show the roster in force",
    defaults={"roster_action": "list"},
)
@command(
    "fleet roster add",
    operator_only=True,
    help="Admit an agent to the fleet",
    defaults={"roster_action": "add"},
    args=[
        arg("agent_id", help="Agent id", completer=peer_ids),
        arg("fingerprint", help="Its fingerprint (SHA256:...)"),
        arg(
            "--level",
            default="trusted",
            choices=["trusted", "delegated"],
            help="trusted: work waits for approval; delegated: it runs unattended",
        ),
        arg("--note", help="Why this agent is a member"),
    ],
)
@command(
    "fleet roster remove",
    operator_only=True,
    help="Remove a member",
    defaults={"roster_action": "remove"},
    args=[
        arg("agent_id", help="Agent id", completer=peer_ids),
    ],
)
def cmd_fleet_roster(args: argparse.Namespace) -> int:
    """Show, extend or trim the fleet's membership roster.

    An authority publishes one signed document that admits agents to the whole
    fleet, so trust does not have to be granted pair by pair.

    Args:
        args: Parsed arguments with roster_action and its operands.

    Returns:
        Exit code.
    """
    import json

    from lrd.core.console import console, escape, ok, table
    from lrd.federation.membership import Roster, RosterEntry, read_roster

    built = _fleet(args)
    if built is None:
        return 1
    daemon, fleet = built
    action = getattr(args, "roster_action", "list")
    authority = fleet.config.authority

    if action == "list":
        if authority and authority != fleet.agent_id:
            # Someone else's roster: show it only if it actually verifies
            peers = fleet.peers()
            peer = next((p for p in peers if p.agent_id == authority), None)
            if peer is None:
                err(f"Authority '{authority}' not seen yet. Run 'lrd fleet sync'.")
                return 1
            roster = read_roster(peer, fleet.config.authority_fingerprint)
            if roster is None:
                err(
                    f"Roster from '{authority}' does not verify — unsigned, tampered,"
                    " or not the pinned fingerprint. Ignoring it."
                )
                return 1
        else:
            raw = fleet.own_roster()
            if not raw:
                return nothing("No roster published yet. Add a member to create one.")
            roster = Roster.from_dict(json.loads(raw))

        t = table(
            "Agent", "Level", "Fingerprint", "Note", title=_plural(len(roster.members), "member")
        )
        for entry in sorted(roster.members.values(), key=lambda m: m.agent_id):
            t.add_row(
                f"[info]{escape(entry.agent_id)}[/info]",
                entry.level,
                f"[dim]{escape(entry.fingerprint[:24])}…[/dim]",
                escape(entry.note),
            )
        console.print(t)
        console.print(
            f"[dim]issued by {escape(roster.authority)} at {escape(roster.issued_at)}[/dim]"
        )
        return 0

    # Mutations are only meaningful for the agent that *is* the authority
    if authority and authority != fleet.agent_id:
        err(
            f"This instance is not the fleet authority ('{authority}' is)."
            " Only the authority publishes the roster."
        )
        return 1

    raw = fleet.own_roster()
    roster = Roster.from_dict(json.loads(raw)) if raw else Roster(authority=fleet.agent_id)
    roster.authority = fleet.agent_id

    if action == "add":
        roster.members[args.agent_id] = RosterEntry(
            agent_id=args.agent_id,
            fingerprint=args.fingerprint,
            level=args.level,
            note=args.note or "",
        )
    elif action == "remove":
        if args.agent_id not in roster.members:
            err(f"Not a member: {args.agent_id}")
            return 1
        del roster.members[args.agent_id]

    roster.stamp()
    published = fleet.publish_roster(roster.json())
    if not published.success:
        err(published.error or "could not publish the roster")
        return 1
    # Republish the card too, so a fresh fleet has both in one place
    fleet.publish(card=daemon.fleet_card(fleet))
    ok(f"Roster published: {_plural(len(roster.members), 'member')}")
    return 0


@command(
    "fleet send",
    help="Address a goal to a peer (or let capability choose one)",
    args=[
        arg(
            "--peer",
            help="Peer agent id; omit to choose the best-suited trusted peer",
            completer=peer_ids,
        ),
        arg("goal", nargs="+", help="Goal description"),
        arg("--needs", help="Capabilities the work requires, e.g. 'cmd:kubectl,cluster:prod'"),
        arg("--context", help="Additional context"),
        arg("--verifier", help="Gate command the peer should run"),
        arg("--kind", help="What sort of work this is — recorded with the routing decision"),
        arg("--priority", default="normal", choices=["low", "normal", "high", "critical"]),
        arg(
            "--intent",
            default="delegate",
            choices=["delegate", "ask"],
            help="delegate: the answer may complete the task; ask: the answer resumes it",
        ),
        arg(
            "--deadline",
            help="Stop waiting after this long (300, 90s, 5m, 2h): it resolves as no answer",
        ),
        arg(
            "--meta",
            action="append",
            metavar="KEY=VALUE",
            help="Structured context carried to the peer's task (repeatable)",
        ),
    ],
)
def cmd_fleet_send(args: argparse.Namespace) -> int:
    """Address a goal to a peer.

    Args:
        args: Parsed arguments with peer, goal, --context, --verifier.

    Returns:
        Exit code.
    """
    from datetime import UTC, datetime

    from lrd.core import outbox
    from lrd.core.console import console, escape, ok
    from lrd.federation.fleet import FleetMessage, deadline_in
    from lrd.federation.routing import rank
    from lrd.identity.agent import load_agent

    built = _fleet(args)
    if built is None:
        return 1
    daemon, fleet = built
    agent = load_agent(Path(args.data_path) / "agent.md")
    goal = " ".join(args.goal)
    needs = _split_list(args.needs)
    meta, bad = _parse_meta(getattr(args, "meta", None) or [])
    if bad:
        err(bad)
        return 1
    try:
        deadline = deadline_in(getattr(args, "deadline", "") or "")
    except ValueError as error:
        err(f"--deadline: {error}")
        return 1

    recipient = args.peer
    if not recipient:
        # No peer named: pick one that can actually run this
        connector = _fleet_connector(args, daemon, fleet)
        # Confined, the fleet repository is the daemon's to fetch into.
        peers = fleet.peers() if outbox.confined() else fleet.fetch().value or []
        roster, kin = connector.membership(peers)
        trusted = [p for p in peers if connector.trust(p, roster, kin).grants_work()]
        ordered = rank(
            trusted,
            goal=goal,
            needs=needs,
            eligible_only=False,
            kind=getattr(args, "kind", "") or "",
        )
        eligible = [c for c in ordered if c.eligible]
        if not eligible:
            err("No trusted peer can run this.")
            for candidate in ordered:
                console.print(
                    f"  [dim]{escape(candidate.peer.agent_id)}: {candidate.reason()}[/dim]"
                )
            if not ordered:
                console.print("  [dim]no trusted peers — see 'lrd fleet peers'[/dim]")
            return 1

        # Through the seam, so choosing a peer is an evolvable decision with a
        # tape, exactly like choosing which profiles race. Same question.
        allowed = {c.peer.agent_id: c for c in eligible}
        recipient = daemon._policy.decide(
            "peer",
            {
                "goal": goal,
                "kind": getattr(args, "kind", "") or "",
                "needs": needs,
                "peers": [c.facts() for c in ordered],
            },
            validate=lambda choice: str(choice) if str(choice) in allowed else None,
        )
        console.print(f"[dim]› {escape(recipient)} chosen: {allowed[recipient].reason()}[/dim]")

    if outbox.confined():
        # The daemon sends it as itself, under this task's id, to a verified
        # peer (`orchestration/outbox.py`).
        queued = outbox.put(
            "fleet.send",
            {
                "to": recipient,
                "goal": goal,
                "context": args.context or "",
                "verifier": args.verifier or "",
                "priority": args.priority,
                "needs": needs,
                "kind": getattr(args, "kind", "") or "",
                "intent": getattr(args, "intent", "delegate") or "delegate",
                "meta": meta,
                "deadline": deadline,
            },
        )
        if not queued.success:
            err(queued.error or "could not ask the daemon")
            return 1
        on_task = os.environ.get("LRD_TASK_ID", "")
        ok(f"Queued for {recipient}: the daemon sends it within seconds, under {on_task}.")
        print(f"Wait for the answer with: lrd fleet await {on_task}")
        return 0

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    # Sent from inside a task, the work is addressed under that task's id, so
    # the peer's answer closes the task that asked for it. `_close_delegated`
    # matches outbox ids against local task ids; an id of this agent's own
    # making matches nothing, and an agent that delegated mid-task then waited
    # for an answer that could never arrive reported its peer as unresponsive
    # while that peer had already answered.
    on_task = os.environ.get("LRD_TASK_ID", "")
    message_id = _exchange_id(args, fleet, on_task) if on_task else f"{agent.name}-{stamp}"
    message = FleetMessage(
        task_id=message_id,
        on_task=on_task if message_id != on_task else "",
        intent=getattr(args, "intent", "delegate") or "delegate",
        to=recipient,
        goal=goal,
        context=args.context or "",
        verifier=args.verifier or "",
        priority=args.priority,
        needs=needs,
        kind=getattr(args, "kind", "") or "",
        from_id=agent.name,
        from_fingerprint=agent.fingerprint,
        meta=meta,
        deadline=deadline,
    )
    sent = fleet.send(message, origin_depth=_task_depth(args, on_task))
    if not sent.success:
        err(sent.error or "could not send")
        return 1
    ok(f"Sent {message.task_id} to {recipient}")
    print("It is queued in your ref; the peer picks it up on its next sync.")
    return 0


def _parse_meta(pairs: list[str]) -> tuple[dict[str, str], str]:
    """`--meta k=v` pairs as a map, or the reason they are refused."""
    from lrd.federation.fleet import check_meta

    meta: dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key.strip():
            return {}, f"--meta wants KEY=VALUE, got {pair!r}"
        meta[key.strip()] = value
    bad = check_meta(meta)
    return (meta, f"--meta: {bad}") if bad else (meta, "")


def _task_depth(args: argparse.Namespace, task_id: str) -> int:
    """How many hops the asking task has travelled: 0 outside a task or when unreadable."""
    if not task_id:
        return 0
    from contextlib import suppress

    from lrd.federation.bbs import BBS
    from lrd.identity.agent import load_agent

    with suppress(Exception):
        agent = load_agent(Path(args.data_path) / "agent.md")
        found = BBS(Path(args.data_path), agent.name, agent.fingerprint).get_task(task_id)
        if found.success and found.value is not None:
            return int(found.value.depth)
    return 0


def _exchange_id(args: argparse.Namespace, fleet: Any, task_id: str) -> str:
    """The id for a new exchange on `task_id`: the task's own id the first time.

    A peer keys what it accepted by that id, so asking a second question
    under the first one's id would be read as the same work and never
    imported. Later exchanges get `<task>~2`, `<task>~3`, …
    """
    from contextlib import suppress

    from lrd.federation.bbs import BBS
    from lrd.identity.agent import load_agent

    taken = {m.task_id for m in fleet.outbox()}
    with suppress(Exception):  # a board we cannot read: the outbox alone decides
        agent = load_agent(Path(args.data_path) / "agent.md")
        found = BBS(Path(args.data_path), agent.name, agent.fingerprint).get_task(task_id)
        if found.success and found.value is not None:
            taken |= set(found.value.exchanges) | set(found.value.asks)
            taken |= set(found.value.fleet_asks)
            if found.value.peer_result:
                taken.add(task_id)
    candidate, n = task_id, 1
    while candidate in taken:
        n += 1
        candidate = f"{task_id}~{n}"
    return candidate


@command(
    "fleet sync",
    help="One cycle: fetch, import peers' work, publish state",
)
def cmd_fleet_sync(args: argparse.Namespace) -> int:
    """Run one fleet cycle: fetch, import, publish.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.core.console import console, escape, ok

    built = _fleet(args)
    if built is None:
        return 1
    daemon, fleet = built
    report = _fleet_connector(args, daemon, fleet).sync()

    for problem in report.get("errors") or []:
        err(str(problem))
    ok(
        f"{_plural(report['peers'], 'peer')} · {report['imported']} imported"
        f" ({report['approved']} auto-approved) · {report['results']} results published"
    )
    if report.get("unverified"):
        who = ", ".join(escape(a) for a in report.get("unverified_from", [])) or "unknown"
        console.print(
            f"[warn]![/warn] {_plural(report['unverified'], 'peer')} not verified"
            f" ({who}) — see 'lrd fleet peers'"
        )
    if report.get("untrusted"):
        who = ", ".join(escape(a) for a in report.get("untrusted_from", [])) or "unknown"
        console.print(
            f"[warn]![/warn] {_plural(report['untrusted'], 'message')} dropped from {who}"
            " — grant trust with 'lrd bbs trust add <id> <fingerprint>'"
        )
    return 1 if report.get("errors") else 0
