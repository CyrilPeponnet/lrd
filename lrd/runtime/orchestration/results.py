"""What happens after a run: the record, follow-ups, and the maintenance cadence.

A mixin of `AgentDaemon`, split out of `runtime/daemon.py` unchanged: its
methods are typed `self: AgentDaemon` and see the whole daemon.
"""

from __future__ import annotations

import contextlib
import sys
from typing import TYPE_CHECKING

from lrd.engine.base import verified

if TYPE_CHECKING:
    from lrd.engine.base import ExecutorResult
    from lrd.engine.evaluator import Evaluation
    from lrd.federation.bbs import Task

if TYPE_CHECKING:
    from lrd.runtime.daemon import AgentDaemon


class ResultsMixin:
    """What happens after a run: the record, follow-ups, and the maintenance cadence."""

    async def _process_result(
        self: AgentDaemon,
        task: Task,
        result: ExecutorResult,
        evaluation: Evaluation | None,
        harness: str | None = None,
        profile: str | None = None,
    ) -> None:
        """Process execution result: record the evaluation, queue follow-ups.

        Nothing here writes memory. A run's history is the run log, its
        transcript and its result; lessons are dreaming's to extract, in a
        batch, with the sources in front of it (docs/DESIGN.md, "Memory").
        """
        from lrd.core.console import console

        task_id = task.task_id

        if evaluation:
            self._audit.log(
                "evaluation",
                task_id,
                score=evaluation.quality,
                # Without a gate command this decides whether the work is
                # escalated, so it has to be visible. `null` means the
                # evaluator did not answer — which is not the same as "no",
                # and the difference is only readable if it is recorded.
                goal_met=evaluation.goal_met,
                assessment=evaluation.outcome_assessment[:300],
                follow_ups=len(evaluation.follow_up_goals),
                harness=harness or "",
                evaluator=self._init_evaluator().name,
            )

        # Queue follow-up goals (depth-capped so evaluator chains can't run
        # unbounded when approval is delegated). System jobs (maintenance,
        # evolution proposals) never spawn follow-ups — their cadence is the
        # retry; a follow-up about a failed dream would run as a
        # normal task on the target repo, which is nonsense.
        from lrd.capabilities.evolution import parse_evolution_source
        from lrd.capabilities.maintenance import parse_maintenance_source

        is_system_job = bool(
            parse_maintenance_source(task.source) or parse_evolution_source(task.source)
        )
        if evaluation and not is_system_job:
            self._queue_follow_ups(task, evaluation)

        # Two questions get asked of a failure, and they are independent.
        #
        # First: did the harness cause this? That one needs no fleet, no
        # peers and no sample — a defect is demonstrated by a command that
        # fails, and filing it does not close this task or change its
        # outcome. It runs first because a framework defect is the answer
        # that keeps being true for every instance, not just this one.
        if self.config.enable_self_repair and self._worth_triaging(result):
            with contextlib.suppress(Exception):
                await self._maybe_file_repair(task, result)

        # Second: is this work for somebody else? Asked *before* the task is
        # closed, because a task completed as a failure cannot be reopened by
        # a peer's answer — and leaving it running is what lets the round
        # trip close it when the answer arrives.
        if await self._reflect_on_failure(task, result, evaluation):
            return

        # Work the executor handed to a peer mid-task is not finished, and it
        # is not this instance's failure either. Parking it holds no execution
        # slot and claims nothing; `_close_delegated` picks it up when the
        # answer lands. The outbox is the signal rather than the executor's
        # own `LRD-VERDICT: delegated`, because a message on the ref is a fact
        # and a line of prose is a claim.
        board = self._bbs.get_task(task_id).value if self._bbs else None
        asked = board is not None and bool(board.open_asks() or board.answered_asks())
        if self._bbs and (asked or self._handed_to_peer(task_id)):
            session = (
                str(result.metadata.get("session_id") or "")
                if result.metadata.get("session_resumable")
                else ""
            )
            parked = self._bbs.park_for_peer(task_id, session=session)
            # Answered while the run that asked was still going: resume now,
            # there is nothing left to wait for.
            answered = board.answered_asks() if parked.success and board else []
            for mid in answered:
                ask = board.asks[mid] if board else {}
                self._bbs.resume_with_peer_answer(
                    task_id, str(ask.get("answer", "")), mid, question=ask.get("question", "")
                )
            if parked.success:
                console.print(f"  [accent]⇢ waiting on a peer[/accent] [dim]({task_id})[/dim]")
                self._audit.log("awaiting_peer", task_id)
                return

        # Complete BBS task
        if self._bbs:
            # A note no attempt saw is never dropped silently: the result
            # says so, and the person can reopen the task with it.
            unseen = board.unseen_notes() if board else []
            if unseen:
                self._audit.log("notes_unseen", task_id, notes=[n.get("id") for n in unseen])
            summary = result.summary + "".join(
                f"\n\nNot seen by this run — {n.get('by', '?')}: {n.get('text', '')}"
                for n in unseen
            )
            self._bbs.complete_task(
                task_id=task_id,
                outcome="success" if result.is_success() else "failure",
                summary=summary,
                output=result.output[:5000] if result.output else "",
                error=None if result.is_success() else result.summary,
                executor=self._pool.get(profile).name,
                # Gate record (verifier, attempts, pass/fail) and usage live
                # in the executor's metadata — carry them onto the board, or
                # the outcome is unauditable without re-running the verifier.
                metadata=result.metadata,
            )

        # Accrue A/B evidence for active experiments (normal tasks only —
        # system jobs measure nothing about the harness)
        from lrd.capabilities.evolution import record_goal_outcome

        if evaluation and not is_system_job:
            try:
                async with self._harness_lock:
                    record_goal_outcome(
                        self.data_path,
                        harness,
                        score=evaluation.quality,
                        success=result.is_success(),
                        # The one signal in this call no model produced
                        verified=verified(result),
                        usage=result.metadata.get("usage") or {},
                    )
            except Exception as error:  # the experiment loses this goal's evidence
                self._degraded("record this goal against the experiment", error, task_id)

        # Queue a dream on its cadence
        self._maybe_queue_maintenance()

        # Queue evolution proposals on their cadence; review ripe experiments.
        # Persona evolution flows through this gate now — never directly.
        self._maybe_queue_evolution()
        await self._maybe_review_evolution()

    def _queue_follow_ups(self: AgentDaemon, task: Task, evaluation: Evaluation) -> None:
        """Queue the evaluator's follow-up goals, depth-capped.

        Capped so evaluator chains cannot run unbounded when approval is
        delegated. System jobs never get here — their cadence is the retry.
        """
        if not (evaluation.has_follow_ups() and self._bbs and self._agent):
            return
        from lrd.core.console import console, escape, warn

        depth = self._followup_depth(task.source) + 1
        if depth > self.config.max_followup_depth:
            warn(
                f"follow-up depth limit ({self.config.max_followup_depth}) "
                "reached — not queueing further goals"
            )
        else:
            for follow_up in evaluation.follow_up_goals:
                self._bbs.publish_task(
                    goal=follow_up,
                    submitter_id=self._agent.name,
                    submitter_fingerprint=self._agent.fingerprint,
                    priority="normal",
                    source=f"followup:{depth}",
                )
                console.print(f"  [info]↳ follow-up queued: {escape(follow_up[:60])}…[/info]")

    @staticmethod
    def _followup_depth(source: str) -> int:
        """Chain depth encoded in a follow-up task's source ('followup:2' → 2)."""
        if source.startswith("followup:"):
            try:
                return int(source.split(":", 1)[1])
            except ValueError:
                return 0
        return 0

    def _maybe_queue_maintenance(self: AgentDaemon) -> None:
        """Queue a dream as an ordinary goal on its cadence.

        They execute through the normal executor path; the worktree protocol
        in capabilities/maintenance.py is what makes them safe.
        """
        if not (self.config.enable_maintenance and self._bbs and self._agent):
            return
        # _goals_processed is 0 while the first task is in flight — don't
        # queue maintenance before any real work has happened
        processed = self._goals_processed
        if not processed:
            return

        due = []
        if self.config.dream_every and processed % self.config.dream_every == 0:
            from lrd.capabilities.maintenance import load_trial

            # A dream under trial is waiting for its verdict; the next one waits too
            if load_trial(self.data_path) is None:
                due.append("dream")

        if not due:
            return

        from lrd.capabilities.maintenance import build_maintenance_goal

        for name in due:
            try:
                self._bbs.publish_task(
                    goal=build_maintenance_goal(name, self.data_path, rows=self.config.dream_rows),
                    submitter_id=self._agent.name,
                    submitter_fingerprint=self._agent.fingerprint,
                    priority="low",
                    source=f"maintenance:{name}",
                    # The check admission will run, run first in the job's
                    # worktree, so the gate's retry is the dream fixing its
                    # own shape instead of losing the whole dream to it.
                    verifier=f"{sys.executable} -m lrd memory check --dir .",
                )
                from lrd.core.console import console

                console.print(f"  [info]↺ maintenance queued: {name}[/info]")
            except Exception as error:
                self._degraded(f"queue maintenance job {name}", error)
