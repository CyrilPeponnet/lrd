"""Doing what confined runs asked for (`core.outbox`).

A mixin of `AgentDaemon`. A confined run can write its work directory and its
outbox and nothing else of the instance. What it asks for — a lesson, a task,
a message to a peer, a peer's procedures — the daemon does here, as itself
and with its own checks. The task is known from the outbox it came out of,
never from what a request says: `_outbox_owner` maps each outbox to the task
whose run was given it (`_confine_git`).

A request whose outbox belongs to no running task (one left over from before
a restart) is dropped, said once in the log.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lrd.core import outbox

if TYPE_CHECKING:
    from lrd.runtime.daemon import AgentDaemon


class OutboxMixin:
    def _own_outbox(self: AgentDaemon, work_dir: Path, task_id: str) -> None:
        """Record that the run in `work_dir` works for `task_id`."""
        self._outbox_owner[Path(work_dir).name] = task_id

    async def _close_outbox(self: AgentDaemon, work_dir: Path) -> None:
        """Do what the run in `work_dir` asked for, and close its outbox."""
        box = outbox.for_work_dir(self.data_path, work_dir)
        task_id = self._outbox_owner.get(box.name, "")
        if task_id:
            await self._answer(box, task_id)
        self._outbox_owner.pop(box.name, None)
        with suppress(OSError):
            box.rmdir()

    async def _drain_outboxes(self: AgentDaemon) -> None:
        """Every tick: what running tasks asked for, done while they run
        (a run that sent work to a peer may be waiting on the answer)."""
        for box in outbox.boxes(self.data_path):
            task_id = self._outbox_owner.get(box.name, "")
            if task_id:
                await self._answer(box, task_id)
                continue
            dropped = outbox.drain(box)
            if dropped:
                self._audit.log("outbox_dropped", "", outbox=box.name, requests=len(dropped))
            with suppress(OSError):
                box.rmdir()

    async def _answer(self: AgentDaemon, box: Path, task_id: str) -> None:
        requests = await asyncio.to_thread(outbox.drain, box)
        if len(requests) > MAX_REQUESTS:
            self._audit.log("outbox_refused", task_id, kind="*", reason=f"{len(requests) - MAX_REQUESTS} over {MAX_REQUESTS}")
            requests = requests[:MAX_REQUESTS]
        for kind, request in requests:
            handler = _HANDLERS.get(kind)
            if handler is None:
                self._audit.log("outbox_refused", task_id, kind=kind, reason="unknown kind")
                continue
            try:
                why = await handler(self, request, task_id, box)
            except Exception as error:  # one bad request must not stop the rest
                why = f"{type(error).__name__}: {error}"
            if why:
                self._audit.log("outbox_refused", task_id, kind=kind, reason=why[:300])
            else:
                self._audit.log("outbox_done", task_id, kind=kind)

    # --- what a run may ask for ---------------------------------------------

    async def _outbox_memory_add(
        self: AgentDaemon, request: dict[str, Any], task_id: str, _box: Path
    ) -> str:
        from lrd.capabilities import memory

        async with self._memory_lock:
            added = await asyncio.to_thread(memory.record_request, self.data_path, request, task_id)
        return "" if added.success else added.error or "refused"

    async def _outbox_memory_adopt(
        self: AgentDaemon, request: dict[str, Any], _task_id: str, _box: Path
    ) -> str:
        """A peer's procedures, read from the peer's own published tree here:
        nothing of the content comes from the request."""
        from lrd.capabilities.memory import adopt_file

        if self._fleet is None:
            return "no fleet"
        name = Path(str(request.get("procedure", ""))).stem
        peer = next(
            (p for p in self._fleet.peers() if p.agent_id == str(request.get("peer", ""))), None
        )
        if peer is None or not peer.verified or not self._trusts(peer):
            return "no such verified peer this instance trusts"
        content = {Path(k).stem: v for k, v in peer.procedures.items()}.get(name)
        if content is None:
            return f"{peer.agent_id} publishes no procedure {name!r}"
        async with self._memory_lock:
            adopted = await asyncio.to_thread(
                adopt_file, self.data_path, peer.agent_id, f"{name}.md", content
            )
        return "" if adopted.success else adopted.error or "refused"

    async def _outbox_bbs_submit(
        self: AgentDaemon, request: dict[str, Any], task_id: str, box: Path
    ) -> str:
        """A task for this instance's own board, filed and signed here.

        It waits for a person like anything a run asks for (source `agent`).
        A `defect` or `gap` must reproduce now, checked here and confined,
        whatever the run's own check said.
        """
        from lrd.federation.queue import REPRODUCED_KINDS
        from lrd.runtime.verifier import reproduces

        if self._bbs is None:
            return "no board"
        goal = str(request.get("goal", "")).strip()
        if not goal:
            return "no goal"
        kind = str(request.get("kind", "") or "")
        verifier = str(request.get("verifier", "") or "")
        if kind in REPRODUCED_KINDS:
            # Each reproduction runs up to the gate timeout, in the tick
            spent = self._reproductions.get(task_id, 0)
            if spent >= MAX_REPRODUCTIONS:
                return f"--kind {kind}: {MAX_REPRODUCTIONS} reproductions per task at most"
            self._reproductions[task_id] = spent + 1
            where = Path(str(request.get("repro_cwd") or ""))
            if not where.is_absolute() or not where.is_dir():
                where = self.data_path / "workspace" / "tasks" / box.name
            shown, _ = await asyncio.to_thread(
                reproduces, verifier, where, wrapper=self._pool.sandbox
            )
            if not shown:
                return f"--kind {kind}: its verifier does not fail now"

        def strings(key: str) -> list[str] | None:
            value = request.get(key)
            return [str(v) for v in value] if isinstance(value, list) and value else None

        context = str(request.get("context", "") or "")
        submitted = self._bbs.submit_task(
            target_bbs_path=self.data_path,
            goal=goal,
            context=f"{context}\n\n(filed by task:{task_id})".strip(),
            priority=str(request.get("priority", "normal") or "normal"),
            verifier=verifier,
            kind=kind,
            executor=str(request.get("executor", "") or ""),
            compete=strings("compete"),
            needs=strings("needs"),
        )
        return "" if submitted.success else submitted.error or "refused"

    async def _outbox_fleet_send(
        self: AgentDaemon, request: dict[str, Any], task_id: str, _box: Path
    ) -> str:
        """Work addressed to a peer, under the asking task's id, as this
        instance. The recipient must be a verified peer; work that needs this
        host's environment is never sent (`env:` needs)."""
        from lrd.federation.fleet import FleetMessage, check_meta

        if self._fleet is None or self._agent is None:
            return "no fleet"
        needs = [str(n) for n in request.get("needs") or [] if str(n).strip()]
        if any(n.startswith("env:") for n in needs):
            return "work that needs this host's environment is never delegated"
        to = str(request.get("to", ""))
        peer = next((p for p in self._fleet.peers() if p.agent_id == to), None)
        if peer is None or not peer.verified or not self._trusts(peer):
            return f"no such verified peer this instance trusts: {to}"
        meta = request.get("meta") or {}
        bad = check_meta(meta)
        if bad:
            return bad
        deadline = str(request.get("deadline", "") or "")
        if deadline and not _is_time(deadline):
            return f"deadline is not an ISO time: {deadline}"
        message_id = self._exchange_id(task_id)
        message = FleetMessage(
            task_id=message_id,
            on_task=task_id if message_id != task_id else "",
            intent="ask" if request.get("intent") == "ask" else "delegate",
            to=to,
            goal=str(request.get("goal", "")),
            context=str(request.get("context", "") or ""),
            verifier=str(request.get("verifier", "") or ""),
            priority=str(request.get("priority", "normal") or "normal"),
            needs=needs,
            kind=str(request.get("kind", "") or ""),
            from_id=self._agent.name,
            from_fingerprint=self._agent.fingerprint,
            meta={str(k): str(v) for k, v in meta.items()},
            deadline=deadline,
        )
        found = self._bbs.get_task(task_id) if self._bbs else None
        depth = found.value.depth if found is not None and found.success and found.value else 0
        sent = await asyncio.to_thread(
            self._fleet.send, message, depth, self._used_ids(task_id)
        )
        if sent.success and self._bbs:
            # Under the id the write settled on, so `settle` waits for it.
            self._bbs.note_sent(task_id, str(sent.value), message.intent)
        return "" if sent.success else sent.error or "could not send"

    def _trusts(self: AgentDaemon, peer: Any) -> bool:
        """A peer an operator trusted (`lrd bbs trust`), with the key the trust
        record pins, not merely one whose card is consistent with its own key:
        a confined run's message carries whatever the run could read, past the
        sandbox's network allow-list."""
        from lrd.federation.bbs import TrustLevel

        if self._bbs is None:
            return False
        record = self._bbs._load_trust().get(peer.agent_id)
        return (
            record is not None
            and record.level in (TrustLevel.TRUSTED, TrustLevel.DELEGATED)
            and bool(record.fingerprint)
            and record.fingerprint == peer.fingerprint
        )

    def _used_ids(self: AgentDaemon, task_id: str) -> set[str]:
        """Message ids the board says `task_id` has used."""
        with suppress(Exception):
            found = self._bbs.get_task(task_id) if self._bbs else None
            if found is not None and found.success and found.value is not None:
                return set(found.value.used_ids())
        return set()

    def _exchange_id(self: AgentDaemon, task_id: str) -> str:
        """The id for a new exchange on `task_id`: the task's own id the
        first time, then `<task>~2`, `<task>~3`, … (a peer keys what it
        accepted by that id). A first guess: `Fleet.send` settles it."""
        taken = {m.task_id for m in self._fleet.outbox()} if self._fleet else set()
        taken |= self._used_ids(task_id)
        candidate, n = task_id, 1
        while candidate in taken:
            n += 1
            candidate = f"{task_id}~{n}"
        return candidate


#: What one outbox is answered for at a time; the rest is dropped, said in the log.
MAX_REQUESTS = 32
#: `bbs submit --kind defect|gap` from one task: each runs its reproduction.
MAX_REPRODUCTIONS = 3

_HANDLERS: dict[str, Any] = {
    "memory.add": OutboxMixin._outbox_memory_add,
    "memory.adopt": OutboxMixin._outbox_memory_adopt,
    "bbs.submit": OutboxMixin._outbox_bbs_submit,
    "fleet.send": OutboxMixin._outbox_fleet_send,
}


def _is_time(text: str) -> bool:
    """Whether `text` reads as an ISO time."""
    from datetime import datetime

    try:
        datetime.fromisoformat(text)
    except ValueError:
        return False
    return True
