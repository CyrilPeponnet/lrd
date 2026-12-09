"""Fleet connector — imports peers' work, publishes this agent's state.

The whole transport is `git fetch` and `git push`, so nothing listens and
nothing is exposed. An imported message becomes an ordinary BBS task, which
means approval, gating, execution, evaluation and memory all behave exactly as
they do for a webhook or a cron task; this connector is a translation layer,
like every other one.

Its state lives in git rather than in the workspace: a task is imported iff
this agent has not published an acceptance for it, so a wiped workspace cannot
cause double execution.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from lrd.federation.connectors import BaseConnector, ConnectorConfig
from lrd.federation.fleet import (
    EXPIRED,
    OUTBOX,
    Fleet,
    FleetResult,
    _now,
    check_meta,
    past_deadline,
)
from lrd.federation.routing import unmet_needs

if TYPE_CHECKING:
    from lrd.federation.bbs import BBS


@dataclass
class FleetConnectorConfig(ConnectorConfig):
    """Configuration for the fleet connector."""

    poll: float = 30.0
    # How long work may sit with a peer that neither accepts nor refuses it
    # before it is offered to somebody else. Generous on purpose: silence is
    # not a refusal, and re-addressing too eagerly duplicates a run that is
    # already happening. 0 disables it, leaving only explicit refusals.
    readdress_after: float = 1800.0
    # Command run on each peer message before it is imported (`federation/import_hook.py`).
    import_hook: str = ""
    import_hook_timeout: float = 30.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FleetConnectorConfig:
        """From the `daemon.connectors.fleet` section."""
        return cls(
            poll=float(data.get("poll", 30.0)),
            readdress_after=float(data.get("readdress_after", 1800.0)),
            import_hook=str(data.get("import_hook", "") or ""),
            import_hook_timeout=float(data.get("import_hook_timeout", 30.0)),
        )


#: How long an expired ask is watched for a late answer.
LATE_WINDOW = 86400.0

#: Task states nothing resumes from.
_ENDED = ("completed", "failed", "rejected")


@dataclass
class Closing:
    """What one cycle's `_close_delegated` did, and what it needs published."""

    closed: int = 0
    late: int = 0
    drop: list[str] = field(default_factory=list)
    extra: dict[str, str] = field(default_factory=dict)


class FleetConnector(BaseConnector):
    """Polls the fleet for work addressed to this agent."""

    config: FleetConnectorConfig

    def __init__(
        self,
        bbs: BBS,
        fleet: Fleet,
        config: FleetConnectorConfig | None = None,
        card: Callable[[], dict[str, Any]] | None = None,
        reroute: Callable[[Any, list[str]], str] | None = None,
        procedures: Callable[[], dict[str, str]] | None = None,
        ledger: Callable[[], dict[str, Any]] | None = None,
    ):
        """Initialize.

        Args:
            bbs: Board that imported tasks are published to.
            fleet: This agent's fleet view.
            config: Poll interval and trust defaults.
            card: Builds this agent's card. Called **every cycle**, not once:
                capability drifts as tools appear, skills are imported and the
                queue drains, and a card captured at startup would freeze the
                agent's advertised self for the life of the daemon.
            reroute: Given a refused message and the peers that refused it,
                returns the agent id to try next, or "" to leave it. Injected
                because the choice is a policy decision and policies live with
                the daemon; the connector only moves the git.
            procedures: Reusable knowledge this instance offers the fleet, as
                id -> markdown. Called every cycle like `card`, because
                memory is the thing here that changes most.
            ledger: What this instance has delivered, per kind of work. Kept
                apart from `card` because the two move at different speeds:
                a card is what the instance *is* and must stay stable enough
                for a byte comparison to mean something, while this changes
                every time a task finishes.
        """
        super().__init__(bbs, config or FleetConnectorConfig())
        self.fleet = fleet
        self.card = card
        self.reroute = reroute
        self.procedures = procedures
        self.ledger = ledger
        self._task: asyncio.Task[None] | None = None

    @property
    def name(self) -> str:
        return "fleet"

    async def start(self) -> None:
        """Begin polling."""
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        """Stop polling."""
        self._running = False
        if self._task:
            self._task.cancel()
            with contextlib.suppress(BaseException):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        poll = getattr(self.config, "poll", 30.0)
        # Said once per change, not once per poll. The report was discarded
        # here entirely, so a peer whose work was being dropped every cycle
        # for want of trust was invisible in the one mode that runs all day —
        # `lrd fleet sync` said so, and nobody runs that on a live daemon.
        announced: set[str] = set()
        while self._running:
            try:
                report = await asyncio.to_thread(self.sync)
                self._announce(report, announced)
            except Exception as e:  # a bad cycle must not kill the daemon
                from lrd.core.console import warn

                warn(f"fleet sync failed: {e}")
            await asyncio.sleep(poll)

    @staticmethod
    def _announce(report: dict[str, Any], announced: set[str]) -> None:
        """Say who is being ignored, the first time each peer is."""
        from lrd.core.console import console, warn

        for error in report.get("errors", []):
            if (mark := f"error:{error}") not in announced:
                announced.add(mark)
                warn(f"fleet: {error}")
        for kind, hint in (
            ("untrusted", "grant trust with 'lrd bbs trust add <id> <fingerprint>'"),
            (
                "unverified",
                "its card or its files are not signed by its key — see 'lrd fleet peers'",
            ),
        ):
            for agent_id in report.get(f"{kind}_from", []):
                if (mark := f"{kind}:{agent_id}") in announced:
                    continue
                announced.add(mark)
                console.print(
                    f"  [warn]! work from {agent_id} is being dropped ({kind})[/warn]"
                    f" [dim]— {hint}[/dim]"
                )

    # --- one cycle --------------------------------------------------------

    def sync(self) -> dict[str, Any]:
        """Fetch, import what is addressed here, publish state and results.

        Returns:
            Counts for one cycle: peers, imported, approved, unverified,
            untrusted, results.
        """
        from lrd.federation.bbs import TrustLevel

        report: dict[str, Any] = {
            "peers": 0,
            "imported": 0,
            "approved": 0,
            "unverified": 0,
            "untrusted": 0,
            # Who, not just how many. "1 message from untrusted peers" leaves
            # the operator to guess which agent to trust, and the answer is
            # already in hand here.
            "untrusted_from": [],
            "unverified_from": [],
            "results": 0,
            "members": 0,
            "card": False,
            "declined": 0,
            "readdressed": 0,
            "closed": 0,
            "procedures": 0,
            "errors": [],
        }

        fetched = self.fleet.fetch()
        if not fetched.success:
            report["errors"].append(fetched.error or "fetch failed")
            return report

        peers = fetched.value or []
        report["peers"] = len(peers)
        already = self.fleet.accepted_ids()
        acceptances: list[dict[str, Any]] = []
        refusals: list[dict[str, Any]] = []
        refused = self._refused_ids()
        roster, kin = self.membership(peers)
        report["members"] = len(roster.members) if roster else 0

        for peer in peers:
            if not peer.verified:
                # An unsigned card, or one signed by a key that is not the
                # identity it claims: nothing from it is actionable
                report["unverified"] += 1
                if peer.agent_id not in report["unverified_from"]:
                    report["unverified_from"].append(peer.agent_id)
                continue

            level = self.trust(peer, roster, kin).level
            for message in peer.outbox:
                if message.to != self.fleet.agent_id or message.task_id in already:
                    continue
                if level not in (TrustLevel.TRUSTED, TrustLevel.DELEGATED):
                    # Recorded by not accepting: granting trust later picks it up
                    report["untrusted"] += 1
                    if peer.agent_id not in report["untrusted_from"]:
                        report["untrusted_from"].append(peer.agent_id)
                    continue

                missing = unmet_needs(message.needs, self._declared())
                if missing:
                    # The one thing only this agent knows: it cannot run this.
                    # Declining costs a cycle; accepting costs a wasted run and
                    # a bad score on work that was never ours to do.
                    #
                    # Say so out loud. A refusal kept to itself is
                    # indistinguishable from a peer that is slow, offline or
                    # uninterested, so the sender has nothing to act on and the
                    # work waits out a timeout for a decision already made.
                    report["declined"] += 1
                    if message.task_id not in refused:
                        refusals.append(
                            {
                                "task_id": message.task_id,
                                "from": peer.agent_id,
                                "reason": f"missing {', '.join(missing)}",
                                "at": _now(),
                            }
                        )
                    continue

                refusal = self._refusal(message)
                verdict = None
                if not refusal and self.config.import_hook and message.task_id in refused:
                    report["declined"] += 1
                    continue  # refused already: the hook is not asked twice
                if not refusal and self.config.import_hook:
                    verdict = self._hook(peer, level, message)
                    if verdict.action == "error":
                        report["errors"].append(f"{message.task_id}: {verdict.reason}")
                        continue  # offered again next cycle, never refused for a broken hook
                    if verdict.action == "refuse":
                        refusal = verdict.reason
                if refusal:
                    report["declined"] += 1
                    if message.task_id not in refused:
                        refusals.append(
                            {
                                "task_id": message.task_id,
                                "from": peer.agent_id,
                                "reason": refusal,
                                "at": _now(),
                            }
                        )
                    continue

                published = self.bbs.publish_task(
                    goal=(verdict.goal if verdict and verdict.goal else message.goal),
                    submitter_id=peer.agent_id,
                    submitter_fingerprint=peer.fingerprint,
                    context=(
                        verdict.context
                        if verdict and verdict.context is not None
                        else message.context
                    ),
                    priority=message.priority,
                    source="fleet",
                    verifier=message.verifier,
                    executor=(verdict.executor if verdict and verdict.executor else ""),
                    kind=message.kind,
                    needs=list(message.needs or []),
                    meta=dict(message.meta or {}),
                    depth=message.depth,
                )
                if not published.success or published.value is None:
                    report["errors"].append(f"{message.task_id}: {published.error}")
                    continue

                local = published.value
                if level is TrustLevel.DELEGATED:
                    self.bbs.approve_task(local.task_id, approved_by=f"fleet:{peer.agent_id}")
                    report["approved"] += 1
                report["imported"] += 1
                acceptances.append(
                    {
                        "task_id": message.task_id,
                        "local_task_id": local.task_id,
                        "from": peer.agent_id,
                        "goal": message.goal,
                        "accepted_at": local.created_at,
                    }
                )

        refusals += self._rejected_here(refused)
        report["rejected"] = sum(1 for r in refusals if r.get("rejected"))

        results = self._results_for_finished_work()
        report["results"] = len(results)

        # Rebuild the card every cycle, publish it only when it says something
        # new — otherwise every poll would add a commit to the ref forever
        card = self.card() if self.card else None
        if card is not None and not self.fleet.card_changed(card):
            card = None
        report["card"] = card is not None

        # Evidence moves with every finished task, so it is rebuilt every
        # cycle and pushed only when a number changed — the same gate the card
        # gets, applied to the half that actually churns.
        ledger = self.ledger() if self.ledger else None
        if ledger is not None and not self.fleet.ledger_changed(ledger):
            ledger = None
        report["ledger"] = ledger is not None

        moved = self._readdress(peers, report)
        report["readdressed"] = len(moved)
        closing = self._close_delegated(peers, {m.task_id for m in moved})
        report["closed"] = closing.closed
        report["late"] = closing.late
        shared = self.procedures() if self.procedures else None
        if shared is not None:
            report["procedures"] = len(shared)
        if (
            acceptances
            or refusals
            or moved
            or results
            or shared is not None
            or card is not None
            or ledger is not None
            or closing.drop
            or closing.extra
        ):
            from lrd.federation.fleet import LEDGER_FILE

            extra = dict(closing.extra)
            if ledger is not None:
                extra[LEDGER_FILE] = json.dumps(ledger, indent=2, sort_keys=True)
            pushed = self.fleet.publish(
                card=card,
                outbox=moved or None,
                accepted=acceptances,
                declined=refusals,
                results=results,
                procedures=shared,
                drop=closing.drop or None,
                extra=extra or None,
            )
            if not pushed.success:
                report["errors"].append(pushed.error or "publish failed")
        return report

    def _outbox(self) -> list[Any]:
        """Work this agent has addressed to peers and not yet pruned."""
        return self.fleet.outbox()

    def _readdress(self, peers: list[Any], report: dict[str, Any]) -> list[Any]:
        """Move refused work to the next peer the policy picks.

        A refusal is information the sender could not have had: only the
        recipient knows it lacks `cmd:kubectl`. Acting on it is what makes
        `peer` a decision with state behind it — the second ask is not the
        first ask repeated, it is made knowing who has already said no. That
        is the same shape as `attempts`, which is the only decision point that
        has produced a policy worth merging.

        Args:
            peers: Verified peers from this cycle's fetch.
            report: This cycle's report, for surfacing router failures.

        Returns:
            Messages whose recipient changed, to be republished.
        """
        if not self.reroute:
            return []

        refused_by: dict[str, set[str]] = {}
        for peer in peers:
            if not peer.verified:
                continue
            for record in peer.declines:
                if str(record.get("from")) != self.fleet.agent_id:
                    continue
                refused_by.setdefault(str(record.get("task_id")), set()).add(peer.agent_id)

        # Work somebody has taken on is being done, however quiet they are.
        taken = {
            str(record.get("task_id"))
            for peer in peers
            if peer.verified
            for record in peer.accepted
            if str(record.get("from")) == self.fleet.agent_id
        }

        moved = []
        for message in self._outbox():
            if message.task_id in taken or past_deadline(message.deadline):
                continue
            refused = set(refused_by.get(message.task_id) or ())
            # Only act while the message still sits with a peer that said no;
            # a refusal from a peer it was already moved off is stale.
            declined_here = message.to in refused
            timed_out = self._overdue(message)
            if not declined_here and not timed_out:
                continue
            # A peer that let the clock run out has had its turn on this goal,
            # the same as one that said no out loud.
            refused.add(message.to)
            try:
                chosen = self.reroute(message, sorted(refused))
            except Exception as error:
                # A bad router must not stall the fleet loop — but it must not
                # be silent either. An exception swallowed here looks exactly
                # like "no peer available", which is a different fact.
                report["errors"].append(f"reroute of {message.task_id} failed: {error}")
                continue
            if chosen and chosen != message.to and chosen not in refused:
                message.to = chosen
                message.addressed_at = _now()
                moved.append(message)
        return moved

    def _close_delegated(self, peers: list[Any], moved: set[str] | None = None) -> Closing:
        """Carry peers' answers back to the local tasks that asked.

        Each outbox message resolves once: a result (answered or failed), a
        refusal nobody re-addressed it from (declined), or its deadline
        passing (timeout). A `delegate` resolves its task at once, as before.
        `ask`s are joined: their task resumes once, when every ask it has
        open is resolved, with all the answers. An ask still unanswered at
        the join is kept under `expired/`, so a late answer is recorded on
        the task and resumes nothing.

        Args:
            peers: Peers from this cycle's fetch.
            moved: Messages re-addressed this cycle, which are not resolved yet.

        Returns:
            Tasks moved on, late answers recorded, and what to publish.
        """
        moved = moved or set()
        closing = Closing()
        verified = [p for p in peers if p.verified]
        answers: dict[str, tuple[str, FleetResult]] = {}
        for peer in verified:
            for outcome in peer.results:
                answers.setdefault(outcome.task_id, (peer.agent_id, outcome))
        declines: dict[str, dict[str, str]] = {}
        for peer in verified:
            for record in peer.declines:
                if str(record.get("from")) == self.fleet.agent_id:
                    declines.setdefault(str(record.get("task_id")), {})[peer.agent_id] = str(
                        record.get("reason") or "declined"
                    )

        groups: dict[str, list[Any]] = {}
        for message in self._outbox():
            local_id = message.local_task
            found = self.bbs.get_task(local_id)
            task = found.value if found.success else None
            resolution = self._resolution(message, answers, declines, moved)
            if message.intent == "ask":
                if task is None:
                    if resolution:  # no task to resume; the answer stays in the peer's results/
                        closing.drop.append(f"{OUTBOX}/{message.task_id}.json")
                    continue
                if message.task_id not in task.fleet_asks and task.state.value not in _ENDED:
                    self.bbs.note_fleet_ask(local_id, message.task_id)
                held = task.answers.get(message.task_id, {})
                fresh = not held or (
                    held.get("status") == "timeout" and resolution and resolution[1] != "timeout"
                )
                if resolution and fresh:
                    self.bbs.record_peer_answer(
                        local_id, message.task_id, *resolution, question=message.goal
                    )
                groups.setdefault(local_id, []).append(message)
                continue
            if message.task_id in answers:
                peer_id, outcome = answers[message.task_id]
                if self._close_on_result(message, task, peer_id, outcome):
                    closing.drop.append(f"{OUTBOX}/{message.task_id}.json")
                    closing.closed += 1
            elif resolution and task is not None:
                if self._close_unanswered(message, task, *resolution):
                    closing.drop.append(f"{OUTBOX}/{message.task_id}.json")
                    closing.closed += 1

        for local_id, messages in groups.items():
            joined = self.bbs.join_peer_answers(local_id, [m.task_id for m in messages])
            if not joined.success or joined.value is None:
                found = self.bbs.get_task(local_id)
                task = found.value if found.success else None
                if (
                    task is None
                    or task.state.value in _ENDED
                    or all(m.task_id in task.exchanges for m in messages)
                ):
                    # Already resumed, or the task is over: nothing waits for these.
                    closing.drop += [f"{OUTBOX}/{m.task_id}.json" for m in messages]
                continue
            closing.closed += 1
            for message in messages:
                closing.drop.append(f"{OUTBOX}/{message.task_id}.json")
                held = joined.value.answers.get(message.task_id, {})
                if held.get("status") == "timeout":
                    closing.extra[f"{EXPIRED}/{message.task_id}.json"] = json.dumps(
                        {
                            "task_id": message.task_id,
                            "local_task": local_id,
                            "to": message.to,
                            "at": _now(),
                        },
                        indent=2,
                    )
        closing.late = self._late_answers(answers, closing)
        return closing

    def _resolution(
        self,
        message: Any,
        answers: dict[str, tuple[str, FleetResult]],
        declines: dict[str, dict[str, str]],
        moved: set[str],
    ) -> tuple[str, str, str] | None:
        """(peer, status, text) once this message is resolved, else None."""
        if message.task_id in answers:
            peer_id, outcome = answers[message.task_id]
            status = "answered" if outcome.outcome == "success" else "failed"
            text = (
                outcome.summary if status == "answered" else f"{outcome.outcome}: {outcome.summary}"
            )
            return peer_id, status, text
        if message.task_id in moved:
            return None
        refused = declines.get(message.task_id, {})
        if message.to in refused:
            return message.to, "declined", refused[message.to]
        if past_deadline(message.deadline):
            return message.to, "timeout", f"deadline {message.deadline} passed"
        return None

    def _close_on_result(self, message: Any, task: Any, peer_id: str, outcome: FleetResult) -> bool:
        """A `delegate` answered: resume a gated task with it, or close on it."""
        # A gated goal must exist here: the answer feeds a second attempt.
        resumable = (
            task is not None
            and bool(task.verifier)
            and outcome.task_id not in task.exchanges
            and not (task.peer_result and not task.exchanges)
            and outcome.outcome == "success"
        )
        if resumable:
            resumed = self.bbs.resume_with_peer_answer(
                message.local_task, outcome.summary, outcome.task_id, question=message.goal
            )
            return bool(resumed.success)
        done = self.bbs.complete_task(
            message.local_task,
            outcome=outcome.outcome,
            summary=outcome.summary,
            executor=f"fleet:{peer_id}",
        )
        return bool(done.success)

    def _close_unanswered(
        self, message: Any, task: Any, peer_id: str, status: str, text: str
    ) -> bool:
        """A `delegate` refused with nowhere else to go, or past its deadline."""
        from lrd.federation.queue import TaskState

        if task.state is not TaskState.AWAITING_PEER:
            return False  # a run still going may yet do the work itself; wait for it to park
        why = f"no answer from {peer_id} ({status}: {text})"
        if task.verifier:
            # Its own gate decides whether this instance can finish it after all.
            return bool(
                self.bbs.resume_with_peer_answer(
                    message.local_task, why, message.task_id, question=message.goal
                ).success
            )
        return bool(
            self.bbs.complete_task(
                message.local_task, outcome="failure", summary=why, executor=f"fleet:{peer_id}"
            ).success
        )

    def _late_answers(self, answers: dict[str, tuple[str, FleetResult]], closing: Closing) -> int:
        """Answers to asks that expired before the join: recorded, never resumed."""
        from datetime import datetime

        late = 0
        for path, raw in self.fleet.state().items():
            if not path.startswith(f"{EXPIRED}/"):
                continue
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                closing.drop.append(path)
                continue
            message_id = str(record.get("task_id", ""))
            if message_id in answers:
                peer_id, outcome = answers[message_id]
                status = "answered" if outcome.outcome == "success" else "failed"
                self.bbs.record_peer_answer(
                    str(record.get("local_task", "")), message_id, peer_id, status, outcome.summary
                )
                closing.drop.append(path)
                late += 1
                continue
            try:
                age = (
                    datetime.now().astimezone() - datetime.fromisoformat(str(record.get("at")))
                ).total_seconds()
            except (TypeError, ValueError):
                age = LATE_WINDOW
            if age >= LATE_WINDOW:
                closing.drop.append(path)
        return late

    def _refusal(self, message: Any) -> str:
        """Why this instance will not import a message, before any hook: "" if it will."""
        cap = self.fleet.config.max_depth
        if message.depth > cap:
            return f"delegation depth {message.depth} is over this instance's max_depth {cap}"
        if past_deadline(message.deadline):
            return f"deadline {message.deadline} passed before it was imported"
        bad = check_meta(message.meta)
        if bad:
            return bad
        return ""

    def _hook(self, peer: Any, level: Any, message: Any) -> Any:
        """Run the import hook on a message trust has already let in."""
        from lrd.federation.import_hook import run_hook

        payload = {
            "from": peer.agent_id,
            "fingerprint": peer.fingerprint,
            "trust": getattr(level, "value", str(level)),
            "message": {
                name: getattr(message, name)
                for name in (
                    "task_id",
                    "goal",
                    "context",
                    "meta",
                    "kind",
                    "needs",
                    "intent",
                    "depth",
                    "deadline",
                    "verifier",
                    "priority",
                )
            },
        }
        return run_hook(
            self.config.import_hook,
            payload,
            timeout=self.config.import_hook_timeout,
            env={"LRD_DATA_PATH": str(self.fleet.data_path)},
        )

    def _overdue(self, message: Any) -> bool:
        """Has this message sat with its recipient past the patience limit?

        Silence is not a refusal: a peer may be slow, busy, or fetching on a
        long poll. So the limit is generous and only applies to work nobody
        has accepted — the alternative, re-addressing on a hunch, duplicates
        a run that is already happening somewhere.
        """
        from datetime import datetime

        limit = getattr(self.config, "readdress_after", 0.0)
        if not limit:
            return False
        stamp = getattr(message, "addressed_at", "") or getattr(message, "created_at", "")
        try:
            sent = datetime.fromisoformat(str(stamp))
        except ValueError:
            return False
        if sent.tzinfo is None:
            return False
        return (datetime.now(sent.tzinfo) - sent).total_seconds() > limit

    def _rejected_here(self, refused: set[str]) -> list[dict[str, Any]]:
        """Refusals for accepted work a person here rejected before it ran.

        Declining used to happen only on unmet needs, at import. Work that was
        imported and then rejected by a human sat in the sender's outbox with
        no answer — the sender could not tell "no" from "not yet" and waited
        out `readdress_after` for a decision already made. The reason travels
        with the refusal, so the sender reroutes on it or stops.
        """
        from lrd.federation.queue import TaskState

        out: list[dict[str, Any]] = []
        for path, raw in self.fleet.state().items():
            if not path.startswith("accepted/"):
                continue
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                continue
            peer_task_id = str(record.get("task_id", ""))
            local_id = str(record.get("local_task_id", ""))
            if not peer_task_id or not local_id or peer_task_id in refused:
                continue
            found = self.bbs.get_task(local_id)
            if not found.success or found.value is None:
                continue
            task = found.value
            if task.state is not TaskState.REJECTED:
                continue
            out.append(
                {
                    "task_id": peer_task_id,
                    "from": str(record.get("from", "")),
                    "reason": f"rejected: {task.reason or 'no reason given'}",
                    "rejected": True,
                    "at": _now(),
                }
            )
        return out

    def _refused_ids(self) -> set[str]:
        """Peer task ids this agent has already published a refusal for.

        Read from the published ref rather than from memory, so a restarted
        daemon does not refuse the same work twice — the record is the same
        git tree that `accepted_ids` reads, for the same reason.
        """
        from lrd.federation.fleet import DECLINED

        return {
            path.split("/", 1)[1][: -len(".json")]
            for path in self.fleet.state()
            if path.startswith(f"{DECLINED}/") and path.endswith(".json")
        }

    def _declared(self) -> list[str]:
        """Operator-asserted capability tokens, read from this agent's card."""
        from lrd.federation.fleet import card_extension

        card = self.card() if self.card else None
        return [str(t) for t in card_extension(card).get("capability_tokens") or []]

    def membership(self, peers: list[Any]) -> tuple[Any, dict[str, str]]:
        """The roster this agent honours, and its own kin.

        An authority reads its own roster from its own ref, so the agent that
        maintains membership also benefits from it.

        Args:
            peers: Peers already fetched and verified.

        Returns:
            (roster or None, kin as id → fingerprint).
        """
        from lrd.federation.bbs import TrustLevel
        from lrd.federation.membership import Roster, lineage_kin, read_roster

        config = self.fleet.config
        kin = (
            lineage_kin(self.fleet.data_path)
            if config.lineage_level() is not TrustLevel.NONE
            else {}
        )

        roster = None
        if config.authority == self.fleet.agent_id:
            own = self.fleet.own_roster()
            if own:
                try:
                    roster = Roster.from_dict(json.loads(own))
                except json.JSONDecodeError:
                    roster = None
        elif config.authority:
            authority = next((p for p in peers if p.agent_id == config.authority), None)
            if authority is not None:
                roster = read_roster(authority, config.authority_fingerprint)
        return roster, kin

    def trust(self, peer: Any, roster: Any = None, kin: dict[str, str] | None = None) -> Any:
        """How far to trust a peer, and why — explicit, then roster, then kin."""
        from lrd.federation.membership import resolve

        return resolve(
            peer.agent_id,
            peer.fingerprint,
            self.bbs,
            roster=roster,
            kin=kin,
            lineage_level=self.fleet.config.lineage_level(),
        )

    def _results_for_finished_work(self) -> list[FleetResult]:
        """Outcomes for accepted work that has since completed.

        Derived by comparing acceptances against the board rather than hooked
        into execution: a missed cycle simply publishes next time.
        """
        state = self.fleet.state()
        published = {
            path.split("/", 1)[1].removesuffix(".json")
            for path in state
            if path.startswith("results/")
        }
        results = []
        for path, raw in state.items():
            if not path.startswith("accepted/"):
                continue
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                continue
            peer_task_id = str(record.get("task_id", ""))
            if not peer_task_id or peer_task_id in published:
                continue

            local_id = str(record.get("local_task_id", ""))
            if not local_id:
                continue
            found = self.bbs.get_result(f"result-{local_id}")
            if not found.success or found.value is None:
                continue  # still running, or failed before producing a result
            outcome = found.value
            results.append(
                FleetResult(
                    task_id=peer_task_id,
                    outcome=outcome.outcome,
                    summary=outcome.summary,
                    executor=outcome.executor,
                    from_id=self.fleet.agent_id,
                )
            )
        return results
