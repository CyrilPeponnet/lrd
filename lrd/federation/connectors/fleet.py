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
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from lrd.federation.connectors import BaseConnector, ConnectorConfig
from lrd.federation.fleet import Fleet, FleetResult, _now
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


class FleetConnector(BaseConnector):
    """Polls a git remote for work addressed to this agent."""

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
        from lrd.core.console import console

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

                published = self.bbs.publish_task(
                    goal=message.goal,
                    submitter_id=peer.agent_id,
                    submitter_fingerprint=peer.fingerprint,
                    context=message.context,
                    priority=message.priority,
                    source="fleet",
                    verifier=message.verifier,
                    kind=message.kind,
                    needs=list(message.needs or []),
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

        report["closed"] = self._close_delegated(peers)
        moved = self._readdress(peers, report)
        report["readdressed"] = len(moved)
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
        ):
            from lrd.federation.fleet import LEDGER_FILE

            pushed = self.fleet.publish(
                card=card,
                outbox=moved or None,
                accepted=acceptances,
                declined=refusals,
                results=results,
                procedures=shared,
                extra=(
                    {LEDGER_FILE: json.dumps(ledger, indent=2, sort_keys=True)}
                    if ledger is not None
                    else None
                ),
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
            if message.task_id in taken:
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

    def _close_delegated(self, peers: list[Any]) -> int:
        """Finish local tasks that a peer has since completed for us.

        Results were read only to rank peers; nothing carried them back to
        the task that was handed over. So a delegated task stayed `running`
        for ever — the work was done, on somebody else's machine, and this
        side never noticed. An unattended fleet cannot pass work around until
        the round trip closes.

        The peer's outcome is recorded verbatim, attributed to the peer.
        Whether it was any good is the verifier's business, the same as for
        work run here.

        Returns:
            How many local tasks this cycle moved on — closed outright, or
            re-queued to finish here with the peer's answer in hand.
        """
        from lrd.federation.fleet import OUTBOX

        mine = {m.task_id: m for m in self._outbox()}
        closed = 0
        for peer in peers:
            if not peer.verified:
                continue
            for outcome in peer.results:
                message = mine.get(outcome.task_id)
                if message is None:
                    continue
                local_id = getattr(message, "local_task", outcome.task_id)
                local = self.bbs.get_task(local_id)
                task = local.value if local.success else None
                # An `ask` wants to continue whatever the answer: it was a
                # question asked so the task could go on, and closing the task
                # on it — which a verifier-less delegation does — ended a run
                # that had only paused to ask.
                if getattr(message, "intent", "delegate") == "ask":
                    if task is None:
                        continue
                    answer = outcome.summary
                    if outcome.outcome != "success":
                        answer = f"{peer.agent_id} could not answer ({outcome.outcome}): {answer}"
                    resumed = self.bbs.resume_with_peer_answer(
                        local_id, answer, outcome.task_id, question=message.goal
                    )
                    if resumed.success:
                        self.fleet.publish(drop=[f"{OUTBOX}/{outcome.task_id}.json"])
                        closed += 1
                    continue
                # A peer answered the *question*. Whether that finishes the
                # task depends on what the task wanted: a goal with a verifier
                # names something that must exist *here*, so the answer is an
                # input to a second attempt rather than the end of the work.
                # Closing those on the peer's word marked them delivered with
                # an empty repo and the local gate never run.
                resumable = (
                    task is not None
                    and bool(task.verifier)
                    and outcome.task_id not in task.exchanges
                    and not (task.peer_result and not task.exchanges)
                    and outcome.outcome == "success"
                )
                if resumable:
                    resumed = self.bbs.resume_with_peer_answer(
                        local_id, outcome.summary, outcome.task_id, question=message.goal
                    )
                    if resumed.success:
                        self.fleet.publish(drop=[f"{OUTBOX}/{outcome.task_id}.json"])
                        closed += 1
                    continue

                done = self.bbs.complete_task(
                    local_id,
                    outcome=outcome.outcome,
                    summary=outcome.summary,
                    executor=f"fleet:{peer.agent_id}",
                )
                if not done.success:
                    # Already closed, or never ours: either way not an error
                    # worth reporting every cycle.
                    continue
                # Drop the message: the work is finished, and leaving it in
                # the outbox invites a re-address of something already done.
                self.fleet.publish(drop=[f"{OUTBOX}/{outcome.task_id}.json"])
                closed += 1
        return closed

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
