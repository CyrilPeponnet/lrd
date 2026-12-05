"""Self-repair: triaging runs, filing demonstrated defects, and noticing framework drift.

A mixin of `AgentDaemon`, split out of `runtime/daemon.py` unchanged: its
methods are typed `self: AgentDaemon` and see the whole daemon.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lrd.engine.base import ExecutorResult
    from lrd.federation.bbs import Task

if TYPE_CHECKING:
    from lrd.runtime.daemon import AgentDaemon


class RepairMixin:
    """Self-repair: triaging runs, filing demonstrated defects, and noticing framework drift."""

    def _worth_triaging(self: AgentDaemon, result: ExecutorResult) -> bool:
        """Is this run worth a judge call about the harness itself?

        Failures, obviously. But also **expensive successes** — a missing
        capability does not announce itself by failing, it announces itself by
        the work being done the long way round, twenty tool calls at a time,
        on every task of the same shape. Triaging only failures can therefore
        never find one, which is the hole this closes.

        Bounded by cost, because triage is a judge call per run and most runs
        are ordinary. `self_repair_call_threshold` is a multiple of this
        instance's own recent median, so it adapts to the executor rather than
        encoding a number that is right for one model and wrong for the next.

        **With no median, the floor decides.** Requiring one meant a fresh
        instance could never triage a success until it had five runs behind
        it — and the first few runs are exactly when the harness is least
        adapted to the work. Measured: an instance whose memory skill
        documented a flag `argparse` rejects hit the error, read the usage,
        recovered, and succeeded in eleven calls. Nothing was filed, because
        there was no median to be twice of. The clearest possible case, in
        the window where the rule guaranteed silence.
        """
        usage = result.metadata.get("usage") or {}

        # The executor never ran, so nothing it did or did not do is evidence
        # about the harness. Without this the first thing a flaky endpoint
        # produces is a judge call about a run that never happened — and the
        # judge, shown a failure and an empty trace, has every reason to find
        # the harness at fault. Caught live: the endpoint disappeared
        # mid-run, pi retried four times, and a bogus defect was one step away.
        if usage.get("provider_error"):
            return False

        if not result.is_success():
            return True

        # A success that had to **recover** is the other signal, and it does
        # not depend on cost at all. "The documented command was rejected and
        # I found the real one" is a five-call run and a harness defect; a
        # threshold on the count rates it ordinary and says nothing. Whether
        # the error was the harness's fault or the agent's is exactly the
        # judgement the judge is for, and the trace now lets it tell.
        if int(usage.get("tool_errors") or 0):
            return True

        calls = int(usage.get("tool_calls") or 0)
        if calls < 8:
            return False  # nothing laborious happened; nothing to notice
        median = self._recent_median_calls()
        if not median:
            return True  # no baseline yet: the floor is the whole opinion
        return calls >= median * self.config.self_repair_call_threshold

    def _recent_median_calls(self: AgentDaemon, window: int = 25) -> float:
        """Median tool calls over recent runs, from the run log."""
        import statistics

        try:
            from lrd.runtime.audit import read_events

            counts = [
                int((e.get("usage") or {}).get("tool_calls") or 0)
                for e in read_events(self.data_path, "outcome")
            ][-window:]
        except Exception as error:
            self._degraded("read recent tool-call counts; triage uses the floor only", error)
            return 0.0
        counts = [c for c in counts if c]
        return statistics.median(counts) if len(counts) >= 5 else 0.0

    async def _maybe_file_repair(self: AgentDaemon, task: Task, result: ExecutorResult) -> bool:
        """Turn a failure the harness caused into a repair task that proves it.

        This is the half of self-improvement that does not need a canary. A
        defect makes one falsifiable claim — *this named failure stops
        happening* — and `reproduces()` settles it before anything is filed,
        so there is no sample size to reach and no arm to match.

        The judge is asked, but it cannot file on its own say-so: the
        reproduction has to fail when run. A judge that is confident and
        wrong produces a command that passes, and the report is dropped.
        """
        from lrd.core.utils import extract_json
        from lrd.runtime.verifier import (
            critique,
            grades_another_tree,
            names_a_missing_path,
            reproduces,
        )
        from lrd.templates import load_prompt

        framework = self._framework_checkout()
        if framework is None or self._bbs is None:
            return False

        from lrd.runtime.audit import read_transcript_events, trace_for_triage

        gate = result.metadata.get("gate") or {}
        # The trace is the evidence that matters on a *success*: the final
        # message is the model's account of its own work, and a run that hit a
        # broken documented command, read the error and recovered describes
        # itself as having simply done the job.
        trace = trace_for_triage(read_transcript_events(self.data_path, task.task_id))
        evidence = "\n".join(
            part
            for part in (
                f"verifier: {task.verifier}" if task.verifier else "",
                f"gate output: {str(gate.get('output', ''))[-1500:]}" if gate else "",
                f"what was run:\n{trace}" if trace else "",
                f"final message: {result.summary[-1200:]}",
            )
            if part
        )
        answer = await self._run_judge(
            load_prompt(
                "defect_triage",
                goal=task.goal,
                outcome=result.outcome,
                evidence=evidence,
                framework=str(framework),
            ),
            "defect-triage",
        )
        verdict = extract_json(answer) or {}

        kind = str(verdict.get("kind") or "none").strip().lower()
        if kind == "investigate":
            return self._file_investigation(task, verdict)
        if kind not in ("defect", "gap"):
            self._audit.log(
                "defect_triage",
                task.task_id,
                filed=False,
                reason=str(verdict.get("reasoning", ""))[:300],
            )
            return False

        command = str(verdict.get("reproduction") or "").strip()
        from lrd.core.console import console

        # A gate built with `;` grades only its last command, and a judge
        # wrote exactly that here — the interesting command sat in the middle
        # and its result reached nothing. Refused before it is run, because a
        # reproduction that tests the wrong thing goes red just as convincingly.
        faults = critique(command) + grades_another_tree(command, framework)
        if kind == "defect":
            # Only for a defect. A `gap` claims something is absent, so its
            # reproduction is *supposed* to name a path that is not there.
            faults += names_a_missing_path(command, framework)
        if faults:
            self._audit.log(
                "defect_triage",
                task.task_id,
                filed=False,
                kind=kind,
                reproduction=command,
                reason="; ".join(faults),
            )
            console.print(f"  [warn]⌁ a {kind} was claimed with an unsound gate:[/warn]")
            for fault in faults:
                console.print(f"    [dim]{fault}[/dim]")
            return False

        shown, output = await asyncio.to_thread(
            reproduces, command, framework, wrapper=self._pool.sandbox
        )

        if not shown:
            # The judge said defect and could not show one. That is the whole
            # reason the check exists, and it costs one command to run.
            self._audit.log(
                "defect_triage",
                task.task_id,
                filed=False,
                reproduction=command,
                reason="did not reproduce",
            )
            console.print(f"  [warn]⌁ a {kind} was claimed but not demonstrated — not filed[/warn]")
            return False

        summary = str(verdict.get("summary") or "").strip() or f"a harness {kind}"
        verb = "Repair a defect in" if kind == "defect" else "Add what is missing from"
        filed = self._bbs.publish_task(
            goal=(
                f"{verb} this instance's own framework: {summary}\n\n"
                f"It is demonstrated by `{command}`. That command fails now and must "
                "pass when the work is done. Change the framework, not the command.\n\n"
                "**You are already in a worktree of the framework.** The directory "
                "you start in is a checkout of it on your own branch, and the gate "
                "runs that branch. Do not go looking for another copy of the "
                "framework on this machine: editing one is invisible to the gate, "
                "and whatever you change there is outside the branch a human will "
                "review. Naming the path here is what sent the first one wandering, "
                "so it is not named.\n\n"
                f"Found while running: {task.goal}\n\n{verdict.get('reasoning', '')}"
            ),
            submitter_id=self._agent.name if self._agent else "",
            submitter_fingerprint=self._agent.fingerprint if self._agent else "",
            kind=kind,
            verifier=command,
            source="repair:self",
            priority="high",
        )
        if not filed.success or filed.value is None:
            return False
        self._audit.log(
            "defect_triage",
            task.task_id,
            filed=True,
            kind=kind,
            repair_task=filed.value.task_id,
            reproduction=command,
        )
        console.print(
            f"  [ok]⌁ {kind} demonstrated and filed:[/ok] {summary} "
            f"[dim]({filed.value.task_id})[/dim]"
        )
        return True

    def _file_investigation(self: AgentDaemon, task: Task, verdict: dict[str, Any]) -> bool:
        """File the question when the problem is real and the fix is a guess.

        A defect and a gap both make a demonstrable claim, which is exactly
        what lets them merge with no human and no sample size. Not everything
        worth changing arrives in that shape. "This took thirty tool calls"
        is a fact; "a different executor would take ten" is a question, and
        the way to settle a question is to go and measure it rather than to
        file the answer you would like.

        So an investigation produces a **finding**, never a change — and
        because it changes nothing, it needs no gate. It needs a budget. That
        is the whole of the discipline: the reproduction check is the price of
        merging without review, and an investigation does not merge, so it
        pays a different price, which is that only `max_open_investigations`
        may be outstanding at once. An instance that investigates instead of
        working has found a way to look busy, and the cap is what stops the
        cheapest verdict on the menu from becoming the only one ever returned.

        What comes back is a finding in `findings/`, and a finding is an input
        to the other two kinds, not a substitute for them: if it turns up
        something demonstrable, that is then filed as a defect or a gap and
        goes through the gate like anything else.
        """
        import re

        from lrd.core.console import console

        if self._bbs is None or self._agent is None:
            return False

        question = str(verdict.get("question") or "").strip()
        decides = str(verdict.get("decides") or "").strip()
        if not question or not decides:
            # A question that names nothing it would change is curiosity, and
            # the prompt says so. Refusing it here as well means a model that
            # skips the field cannot spend the budget by omission.
            self._audit.log(
                "defect_triage",
                task.task_id,
                filed=False,
                kind="investigate",
                reason="no question, or nothing it would decide",
            )
            return False

        open_now = [
            t
            for t in (
                *self._bbs.get_pending_tasks(),
                *self._bbs.get_approved_tasks(),
                *self._bbs.get_running_tasks(),
            )
            if t.source.startswith("investigate:")
        ]
        if len(open_now) >= self.config.max_open_investigations:
            self._audit.log(
                "defect_triage",
                task.task_id,
                filed=False,
                kind="investigate",
                reason=f"{len(open_now)} already open",
                question=question[:200],
            )
            console.print(
                f"  [dim]⌁ a question was raised and not filed — "
                f"{len(open_now)} investigation(s) already open[/dim]"
            )
            return False

        slug = re.sub(r"[^a-z0-9]+", "-", question.lower()).strip("-")[:48] or "finding"
        findings = self.data_path / "findings"
        findings.mkdir(parents=True, exist_ok=True)
        report = findings / f"{slug}.md"

        filed = self._bbs.publish_task(
            goal=(
                f"Find out, and write down what you find: {question}\n\n"
                f"This decides: {decides}\n\n"
                f"Write your finding to {report}. It must say what you measured or "
                "read, what the answer is, and — plainly — if the evidence does not "
                "settle it, that it does not. A finding that could only have come "
                "out one way is not a finding.\n\n"
                "You are answering a question, not making a change. Do not modify "
                "the framework. If what you find is something demonstrable — a "
                "command that fails and should pass — say so in the finding and "
                "submit it with `lrd bbs submit --kind defect` or `--kind gap`, "
                "which is where a change gets gated.\n\n"
                f"The question came up while running: {task.goal}\n\n"
                f"{verdict.get('reasoning', '')}"
            ),
            submitter_id=self._agent.name,
            submitter_fingerprint=self._agent.fingerprint,
            kind="investigate",
            # The finding must exist and not be empty. That is the whole bar:
            # a gate that checked what it *said* would be a gate that knew the
            # answer, and an investigation whose answer is known is not one.
            verifier=f"test -s {report}",
            source="investigate:self",
            priority="low",
        )
        if not filed.success or filed.value is None:
            return False
        self._audit.log(
            "defect_triage",
            task.task_id,
            filed=True,
            kind="investigate",
            investigation=filed.value.task_id,
            question=question[:200],
        )
        console.print(f"  [ok]⌁ question filed:[/ok] {question} [dim]({filed.value.task_id})[/dim]")
        return True

    def _framework_head(self: AgentDaemon) -> str:
        """The framework checkout's current commit, or "" if there is none."""
        from lrd.core import git

        framework = self._framework_checkout()
        return git.head(framework) if framework else ""

    def _report_framework_drift(self: AgentDaemon, task: Task, before: str) -> None:
        """Did this task change the framework outside its own branch?

        It does happen, and the premise of the repair loop is that it does
        not. That premise says an executor which hits a broken harness
        reports it, so a judge can triage and a gated branch can carry the
        fix. Measured instead: given a goal whose documented command crashed,
        the executor diagnosed the bug correctly, **edited the framework,
        committed it on `main`, re-ran the command and finished the task**.
        Triage then looked at a working command and filed nothing — correctly,
        on its evidence. The loop had nothing to find because the wall was
        already gone.

        Worse than an ungated change: the commit was `git add -A` in the
        framework root, which on an instance that carries its data there
        swept up the **live task board** — a previous task's result deleted,
        lock files and the agent card committed.

        Nothing here prevents any of it; only `daemon.sandbox` can, and the
        banner already says whether that is on. What this does is refuse to
        let it be silent, which is the whole of the difference between a
        known limitation and an invisible one.
        """
        from lrd.core.console import console

        after = self._framework_head()
        if not before or not after or before == after:
            return
        if task.source.startswith("repair:"):
            return  # its worktree IS the framework; a commit there is the job

        self._audit.log(
            "framework_drift",
            task.task_id,
            before=before[:12],
            after=after[:12],
            source=task.source,
        )
        console.print(
            f"  [failure]⚠ the framework moved during this task: "
            f"{before[:12]} → {after[:12]}[/failure]\n"
            "[dim]    an ordinary task committed to the framework outside its own "
            "branch — the change is ungated and unreviewed, and a `git add -A` "
            "there may have swept in this instance's task board[/dim]"
        )
