"""Working with peers: delegation, rerouting, reflection on failure, and what this instance publishes.

A mixin of `AgentDaemon`, split out of `runtime/daemon.py` unchanged: its
methods are typed `self: AgentDaemon` and see the whole daemon.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lrd.engine.base import ExecutorResult
    from lrd.engine.evaluator import Evaluation
    from lrd.federation.bbs import Task

if TYPE_CHECKING:
    from lrd.runtime.daemon import AgentDaemon


def _as_bool(value: Any, *, default: bool) -> bool:
    """A model's yes/no, however it spelled it.

    A judge asked for a JSON boolean sometimes answers `"false"` — a string,
    and a non-empty string is truthy, so the wrong branch ran and said
    nothing. Here that silently disabled peer escalation: the judge said the
    failure was not fixable locally and the work stayed anyway.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "yes", "1"):
            return True
        if text in ("false", "no", "0"):
            return False
    return default


class FleetMixin:
    """Working with peers: delegation, rerouting, reflection on failure, and what this instance publishes."""

    def _reroute(self: AgentDaemon, fleet: Any, message: Any, refused: list[str]) -> str:
        """Who should take work a peer just refused — through the seam.

        The connector owns the git and calls this; the choice stays a policy
        decision with an audit record, exactly like choosing which profiles
        race. It is the same question asked a second time, and the difference
        is the `declined` list: this is the one fleet decision that carries
        state, which is why it is worth evolving at all.

        Args:
            fleet: This agent's fleet view, for the current peer cards.
            message: The refused `FleetMessage`.
            refused: Agent ids that have already said no to this goal.

        Returns:
            The next recipient's agent id, or "" to leave the work where it is.
        """
        from lrd.federation.routing import rank

        fetched = fleet.fetch()
        if not fetched.success:
            return ""
        needs = list(message.needs or [])
        return self._choose_peer(
            rank(fetched.value or [], message.goal, needs, kind=message.kind),
            goal=message.goal,
            kind=message.kind,
            needs=needs,
            declined=list(refused),
            task_id=message.task_id,
        )

    def _choose_peer(
        self: AgentDaemon,
        candidates: list[Any],
        goal: str,
        kind: str,
        needs: list[str],
        declined: list[str],
        task_id: str,
        local_missing: list[str] | None = None,
    ) -> str:
        """Ask the policy which peer takes this work, from an already-ranked list.

        The one place every peer decision is asked — first delegation,
        rerouting a refusal, and handing over after a failure. They used to
        ask it separately, and rerouting left out `local_missing` — the fact
        the default policy reads first and returns "" without — so under the
        default policy a refused task was never offered to anyone else.

        `local_missing` defaults to the task's needs this instance cannot
        meet; failure reflection passes the cause the judge named instead.
        """
        from lrd.core.capability import unmet

        eligible = {c.peer.agent_id for c in candidates if c.eligible}
        if not eligible:
            return ""
        if local_missing is None:
            local_missing = unmet(needs, self._declared_tokens())
        chosen: str = self._policy.decide(
            "peer",
            {
                "goal": goal,
                "kind": kind,
                "needs": needs,
                "local_missing": local_missing,
                "peers": [c.facts() for c in candidates],
                "declined": declined,
            },
            validate=lambda choice: str(choice) if str(choice) in eligible else None,
            task_id=task_id,
        )
        return chosen

    async def _reflect_on_failure(
        self: AgentDaemon, task: Task, result: ExecutorResult, evaluation: Evaluation | None = None
    ) -> bool:
        """Work out why this failed, and whether a peer could do it instead.

        This is the *fallback*. An agent that knows it lacks something asks the
        peer that has it directly — that is the ordinary path, it needs no
        judge, and it is what the core prompt tells it to do. This runs for the
        failures where nobody asked: a model that declined rather than
        reporting a gap, a run that timed out, an artifact that turned out not
        to be what was wanted. Those have in common that the executor did not
        say it was stuck, so something else has to work out whether it was.

        `_delegate` asks before execution, from capabilities the submitter
        declared. That only covers obstacles known in advance. The obstacles
        that matter in practice are the ones discovered by hitting them: an
        instance that cannot produce what was asked however it is asked, and
        finds out by trying.

        So this runs after a failure, and it is deliberately two steps. The
        judge says *why* and proposes; the `peer` seam decides. A judge alone
        is the weakest gate here — on this instance's own record a three-goal
        canary was blind to a real effect four times in five — so its answer
        is a hypothesis, recorded as one, and the choice that acts on it stays
        auditable and evolvable like every other decision.

        First contact with a peer cannot be replay-gated: scoring a choice
        needs recorded outcomes and nothing has been recorded about asking
        this peer for this kind of work. That is exploration, and it is the
        same argument as racing the whole pool — you must occasionally try the
        untried option or it can never be scored at all.

        Returns:
            True when the work was handed to a peer.
        """
        if not (self._fleet and self._agent):
            return False
        # Handed over once already: what is left of the job belongs here.
        found = self._bbs.get_task(task.task_id) if self._bbs else None
        board = found.value if found is not None and found.success else None
        if board is not None and "delegate" in board.fleet_sent.values():
            return False

        # A run that produced *something* is still a failure if the something
        # was not what was asked for. The interesting case is exactly that:
        # the executor answers, reports success, and the gate rejects it. Ask
        # the gate first, and only fall back to the run's own opinion of
        # itself when there is no gate to ask.
        gate = result.metadata.get("gate") or {}
        if task.verifier:
            met = bool(gate.get("passed"))
        elif evaluation is not None and evaluation.goal_met is not None:
            # No gate command, so the generic question stands in for one: did
            # this run produce what the goal asked for? The evaluator is
            # already asked it on every run and its answer used to be recorded
            # and dropped, which left "the executor committed something and
            # said it went well" as the only test — and an instance that
            # cannot do the work commits a clear account of why, reports
            # success, and passes. A verifier that can tell the difference has
            # to know the answer in advance, so it exists only where somebody
            # wrote one; this works everywhere.
            met = bool(evaluation.goal_met)
        else:
            met = result.is_success() and result.metadata.get("deliverable") != "no_commits"
        if met:
            return False

        # The agent may already have asked, which is the path we prefer. Asking
        # again produces a second copy of the same question, and the peer
        # answers both — the failure that put nine copies of one goal on a
        # peer's queue. Matched on the goal because the agent addresses work
        # under its own id, not this task's.
        if self._fleet is not None:
            try:
                already = any(m.goal == task.goal for m in self._fleet.outbox())
            except Exception:
                already = False
            if already:
                self._audit.log(
                    "failure_reflection",
                    task.task_id,
                    cause="",
                    fixable_here=False,
                    proposed="",
                    reason="the executor had already addressed this to a peer",
                )
                return False

        from lrd.federation.fleet import FleetMessage
        from lrd.federation.routing import rank

        fetched = await asyncio.to_thread(self._fleet.fetch)
        if not fetched.success:
            return False
        candidates = rank(fetched.value or [], task.goal, [], eligible_only=False, kind=task.kind)
        # Never hand work back to whoever asked us for it. Both sides reflect
        # on their own failures, so without this the same goal bounces between
        # two instances that have each already failed it — and the second hop
        # looks like progress, because it is a peer this instance has no
        # record of failing.
        if task.source == "fleet" and task.submitter_id:
            candidates = [c for c in candidates if c.peer.agent_id != task.submitter_id]
        if not candidates:
            return False

        verdict = await self._judge_failure(task, result, candidates)
        if verdict is None:
            return False
        cause, fixable, proposed = verdict
        if fixable or not proposed:
            return False

        # The judge's finding goes in the one field the default policy reads:
        # it says this instance cannot do it, so the default stops keeping the
        # work at home.
        chosen = self._choose_peer(
            candidates,
            goal=task.goal,
            kind=task.kind,
            needs=list(task.needs),
            declined=[],
            task_id=task.task_id,
            local_missing=[cause] if cause else ["unmet goal"],
        )
        if not chosen:
            return False

        message_id = self._exchange_id(task.task_id)
        sent = self._fleet.send(
            FleetMessage(
                # The answer is matched back to this task by the message id.
                task_id=message_id,
                on_task=task.task_id if message_id != task.task_id else "",
                to=chosen,
                goal=task.goal,
                context=f"{task.context}\n\nAsked by {self._agent.name}, which could not: {cause}".strip(),
                verifier=task.verifier,
                priority=task.priority,
                kind=task.kind,
                needs=list(task.needs),
            ),
            task.depth,
            self._used_ids(task.task_id),
        )
        if not sent.success:
            return False
        if self._bbs is not None:
            # Parked like every hand-off: it holds no slot, and `settle` moves it on.
            self._bbs.note_sent(task.task_id, str(sent.value), "delegate")
            self._bbs.park_for_peer(task.task_id)
        from lrd.core.console import console, escape

        console.print(
            f"  [accent]→ asked {escape(chosen)}[/accent] [dim]({escape(cause[:80])})[/dim]"
        )
        self._audit.log("asked_peer", task.task_id, peer=chosen, cause=cause)
        return True

    async def _judge_failure(
        self: AgentDaemon, task: Task, result: ExecutorResult, candidates: list[Any]
    ) -> tuple[str, bool, str] | None:
        """Ask a judge why this run failed and whether a listed peer could do it.

        Returns (cause, fixable_here, proposed peer), or None when the judge
        gave nothing parseable. Recorded either way. `fixable_here` is parsed
        once, through `_as_bool`, and the same value is both recorded and
        acted on: the record used `bool()`, under which the string "false" is
        true, so a hand-over could be logged as "fixable here".
        """
        from lrd.core.console import console, escape
        from lrd.core.utils import extract_json
        from lrd.federation.routing import describe_for_judge
        from lrd.templates import load_prompt

        answer = await self._run_judge(
            load_prompt(
                "failure_reflection",
                _data_path=self.data_path,
                goal=task.goal,
                verifier=task.verifier or "(no gate command; judged on the deliverable)",
                outcome=(result.summary or "(nothing)")[:1200],
                profiles=", ".join(self._pool.names()),
                capabilities=", ".join(self._declared_tokens()) or "none declared",
                peers=describe_for_judge(candidates),
            ),
            f"reflect-{task.task_id}",
        )
        verdict = extract_json(answer)
        if not verdict:
            self._audit.log(
                "failure_reflection",
                task.task_id,
                cause="",
                fixable_here=True,
                proposed="",
                reason="no verdict: the judge returned nothing parseable",
            )
            console.print("  [warn]? why: no verdict — the judge did not answer[/warn]")
            return None
        cause = str(verdict.get("cause", ""))[:300]
        fixable = _as_bool(verdict.get("fixable_here"), default=True)
        proposed = str(verdict.get("peer", "") or "")
        self._audit.log(
            "failure_reflection",
            task.task_id,
            cause=cause,
            fixable_here=fixable,
            proposed=proposed,
            reason=str(verdict.get("reason", ""))[:300],
        )
        console.print(f"  [dim]? why: {escape(cause)}[/dim]")
        return cause, fixable, proposed

    async def _delegate(self: AgentDaemon, task: Task) -> bool:
        """Hand this task to a peer, if the policy says somebody else should.

        Delegation used to be a human action — `lrd fleet send` — so a fleet
        could only pass work around while somebody watched it. This is the
        same decision made by the daemon, through the same seam, with the
        same audit record.

        The mechanical half is `local_missing`: capability tokens this
        instance cannot satisfy, computed the same way a recipient computes
        them before accepting a peer's work. The default policy delegates
        only when that is non-empty, so an instance never gives away work it
        could have done. Everything else a policy might weigh — specialisation,
        queue depth, locality — is its own argument to make.

        Returns:
            True when the work has been handed over and must not run here.
        """
        if not (self._fleet and task.needs):
            return False
        # A peer has already answered this one. Its needs are still unmet here
        # — that is why it was delegated — so the capability check would hand
        # it away a second time, discard the answer it is carrying, and leave
        # the deliverable unwritten. Being helped once is the point at which
        # the rest of the job belongs here.
        if task.peer_result:
            return False
        from lrd.core.capability import unmet
        from lrd.federation.fleet import FleetMessage

        missing = unmet(list(task.needs), self._declared_tokens())
        fetched = await asyncio.to_thread(self._fleet.fetch)
        if not fetched.success:
            return False
        from lrd.federation.routing import rank

        chosen = self._choose_peer(
            rank(
                fetched.value or [],
                task.goal,
                list(task.needs),
                eligible_only=False,
                kind=task.kind,
            ),
            goal=task.goal,
            kind=task.kind,
            needs=list(task.needs),
            declined=[],
            task_id=task.task_id,
        )
        if not chosen:
            return False

        sent = self._fleet.send(
            FleetMessage(
                task_id=task.task_id,
                to=chosen,
                goal=task.goal,
                context=task.context,
                verifier=task.verifier,
                priority=task.priority,
                needs=list(task.needs),
                kind=task.kind,
            ),
            task.depth,
            self._used_ids(task.task_id),
        )
        if not sent.success:
            return False

        from lrd.core.console import console, escape

        # Park it. This path returns before the task is ever executed here, so
        # without this the task sits in `running` until the peer answers —
        # holding no slot, but lying about what it is, and re-claimable by
        # `requeue_running_tasks` on the next daemon start. The same reasoning
        # as the post-execution park; this is just the other way work leaves.
        if self._bbs is not None:
            self._bbs.note_sent(task.task_id, str(sent.value), "delegate")
            self._bbs.park_for_peer(task.task_id)
        console.print(
            f"  [accent]→ delegated to {escape(chosen)}[/accent] [dim](missing {', '.join(missing)})[/dim]"
        )
        self._audit.log(
            "delegated", task.task_id, to=chosen, needs=list(task.needs), missing=missing
        )
        return True

    def _handed_to_peer(self: AgentDaemon, task_id: str) -> bool:
        """Did this task send a peer anything it has not been resumed with?

        A message in the outbox is proof the turn ended with work somewhere
        else: the ref is a fact, the executor's summary a claim. The task
        parks either way; `settle` moves it on, at once if the answer is back.
        """
        if self._fleet is None:
            return False
        try:
            found = self._bbs.get_task(task_id) if self._bbs else None
            resumed = (
                set(found.value.exchanges) if found and found.success and found.value else set()
            )
            mine = [
                m
                for m in self._fleet.outbox()
                if m.local_task == task_id and m.task_id not in resumed
            ]
            return bool(mine)
        except Exception as error:  # the task completes here instead of parking
            self._degraded("read the fleet outbox; not parking", error, task_id)
            return False

    def fleet(self: AgentDaemon, conn_config: dict[str, Any] | None = None) -> Any:
        """This instance's fleet view, or None when federation is unconfigured.

        Args:
            conn_config: The ``daemon.connectors.fleet`` section; read from
                config when omitted.

        Returns:
            A `Fleet`, or None without an identity or a remote.
        """
        from lrd.federation.fleet import Fleet, FleetConfig
        from lrd.identity.signing import signing_key

        settings = (
            conn_config if conn_config is not None else self.config.connectors.get("fleet", {})
        )
        config = FleetConfig.from_dict(settings or {})
        if not config.remote or self._agent is None:
            return None
        return Fleet(
            self.data_path,
            config,
            self._agent.name,
            key_path=signing_key(self.data_path, self._agent.name),
        )

    def _advertised(self: AgentDaemon) -> Any:
        """`agent.md` as it is on disk NOW, for the card only.

        `self._agent` is this process's *identity* — the key it signs tasks
        with — and is deliberately not swapped under a running daemon. But the
        card advertises what the instance *does*, and that is Tier 2 state an
        evolution merge may change from another process entirely
        (`lrd evolution merge`, the human-approved path). Cached, a merged
        `offers:` sat on disk and never reached the wire until a restart, so
        an instance could grow its advertised scope through the gates and
        stay unroutable for it.

        Name and fingerprint come from the running identity regardless:
        **evolution may change what this instance says it does, never who it
        is.** A card whose fingerprint disagreed with the key signing its work
        is worse than a stale one.
        """
        import dataclasses

        from lrd.identity.agent import load_agent

        cached = self._agent
        if cached is None:
            return None
        try:
            fresh = load_agent(self.data_path / "agent.md")
        except Exception:
            return cached
        # `load_agent` does not raise on a malformed file — it returns a
        # record with the broken text as the persona, no fingerprint and NO
        # OFFERS. This file is read on every poll while other processes write
        # it, so without this check a torn read publishes an empty offer list
        # to the fleet. A record that parsed names itself and carries a key.
        if not fresh.fingerprint or fresh.name == "unknown":
            return cached  # half-written: last good wins
        return dataclasses.replace(
            fresh,
            name=cached.name,
            fingerprint=cached.fingerprint,
            public_key=cached.public_key,
        )

    def fleet_offers(self: AgentDaemon) -> list[dict[str, Any]]:
        """What this instance advertises it will be *sent*.

        Declared in `agent.md` as `offers:`, in A2A `AgentSkill` shape. When
        nothing is declared, one offer is synthesised from the specialty the
        instance was created with, so `lrd create --role ...` is discoverable
        without further ceremony; an instance with neither publishes an empty
        list, which is the honest card for something that takes no outside
        work at all.

        What is emphatically *not* here is this instance's SKILL.md files.
        They are context loaded into its own executor and multiply as it
        learns — that is what learning looks like — while a card has to stay
        coarse to be routable. Mapping one onto the other made every
        successful evolution degrade the card, which is the bug this replaces.
        Know-how a peer actually wants is copied (`fleet adopt`); a card is
        for work a peer cannot do itself.
        """
        from lrd.federation.fleet import agent_skill

        agent = self._advertised()
        if agent is None:
            return []
        offers = [agent_skill(offer) for offer in agent.offers]
        published = [skill for skill in offers if skill]
        if published or not agent.specialty:
            return published
        return [
            {
                "id": agent.specialty.strip().lower().replace(" ", "-")[:64],
                "name": agent.specialty.strip(),
                "description": (agent.persona or agent.specialty).strip()[:400],
                "tags": [t for t in agent.specialty.lower().split() if len(t) > 2][:8],
            }
        ]

    def fleet_ledger(self: AgentDaemon) -> dict[str, Any]:
        """Evidence for what this instance has delivered, per kind of work.

        Published beside the card, never inside it: the card must stay stable
        enough that a byte comparison answers "did anything change?", and this
        moves whenever a task finishes. See `federation.ledger` for why only
        externally-sourced work counts.
        """
        from lrd.federation import ledger

        if self._bbs is None:
            return ledger.build([], {})
        outcomes = {r.task_id: r.outcome for r in self._bbs.get_all_results()}
        return ledger.build(self._bbs.get_completed_tasks(), outcomes)

    def fleet_card(self: AgentDaemon, fleet: Any = None) -> dict[str, Any]:
        """Build the card this instance publishes to the fleet.

        `fleet` may be None. The card is a statement about this instance and
        only borrows two things from the transport — the remote it is reached
        over and its own ref — so "what do I advertise?" is answerable before
        any federation exists. That is the order the question actually gets
        asked in, and the evolution prompt now invites an instance to change
        its offers whether or not it has peers yet.

        Called every cycle, because its inputs drift: a tool gets installed, a
        skill is imported or withheld, the queue fills and drains. The card
        advertises the capability tokens this instance is known to have —
        declared ones plus those its own skills need and satisfy — which is
        what makes a peer's "who can reach that?" answerable without asking
        anyone, and the offers it is willing to take on, which answers "who
        should I send this to?".
        """
        from lrd.capabilities.skills import load_skills, usable_skills
        from lrd.core.capability import satisfied
        from lrd.federation.fleet import GIT_BINDING, build_card, offer_reach

        agent = self._advertised() or self._agent
        usable, _ = usable_skills(load_skills(self.data_path / "skills", level=1), self._declared)
        declared = set(self._declared)
        for skill in usable:
            declared.update(token for token in skill.needs if satisfied(token, self._declared))

        # Work already waiting here, so a peer can prefer an idle agent
        depth = 0
        if self._bbs is not None:
            depth = len(
                self._bbs.get_pending_tasks()
                + self._bbs.get_approved_tasks()
                + self._bbs.get_running_tasks()
            )

        # Where this agent is actually reached. A2A requires an interface and
        # calls the binding an open-form string, so a fleet whose substrate is
        # a git remote says so rather than inventing an HTTPS endpoint.
        remote = getattr(getattr(fleet, "config", None), "remote", "") or ""
        ref = getattr(fleet, "address", "") or ""
        transport = getattr(fleet, "transport", None)
        return build_card(
            agent_id=agent.name,
            description=(agent.persona or agent.specialty or "").strip()[:400],
            fingerprint=agent.fingerprint,
            public_key=agent.public_key,
            skills=self.fleet_offers(),
            capability_tokens=sorted(declared),
            executors=sorted(self._pool.names()),
            queue_depth=depth,
            ref=ref,
            url=f"{remote}#{ref}" if remote else ref,
            binding=getattr(transport, "binding", "") or GIT_BINDING,
            # What each offer depends on being able to reach. Declared by the
            # instance that knows, so a router need not hope the submitter did.
            offer_needs=offer_reach(agent.offers),
        )

    def shared_procedures(self: AgentDaemon) -> dict[str, str]:
        """Procedures this instance offers the fleet, as `procedures/<file>` -> markdown.

        `procedures/` only: `world/` is facts about *this* instance's world,
        which mean nothing on another machine. Nor what it adopted from peers
        (`procedures/from-<peer>/`) — re-offering a peer's knowledge as this
        instance's own would launder its provenance.

        Rebuilt every cycle: memory is the thing here that changes most, and
        a set captured at startup would freeze what this agent knows for the
        life of the daemon.
        """
        from lrd.capabilities.memory import SHAREABLE, shared_files

        return {
            name: content
            for name, content in shared_files(self.data_path).items()
            if not name.startswith(f"{SHAREABLE}/from-")
        }
