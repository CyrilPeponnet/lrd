"""Running one task: its workspace, the executor behind its gate, and what it delivered.

A mixin of `AgentDaemon`, split out of `runtime/daemon.py` unchanged: its
methods are typed `self: AgentDaemon` and see the whole daemon.
"""

from __future__ import annotations

import asyncio
import shlex
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lrd.engine.base import verified

if TYPE_CHECKING:
    from lrd.engine.base import ExecutorResult, TranscriptEvent
    from lrd.engine.evaluator import Evaluation
    from lrd.federation.bbs import Task

if TYPE_CHECKING:
    from lrd.runtime.daemon import AgentDaemon

# Pause after an executor fails without taking a turn: doubles per failure in
# a row, capped. Short enough that a blip costs one task's worth of waiting.
EXECUTOR_BACKOFF_BASE = 30.0

EXECUTOR_BACKOFF_MAX = 1800.0


#: Usage keys that add up across attempts. `tool_calls` is counted from the
#: transcript, so it is added here from each earlier attempt's own output.
_ADDITIVE_USAGE = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost_usd",
    "duration_ms",
)


def _charge_earlier(
    result: ExecutorResult, earlier: dict[str, float], steps: list[TranscriptEvent]
) -> None:
    """Add one finished, superseded attempt's cost to `earlier`."""
    usage = result.metadata.get("usage") or {}
    for key in _ADDITIVE_USAGE:
        value = usage.get(key)
        if isinstance(value, (int, float)):
            earlier[key] = earlier.get(key, 0) + value
    earlier["tool_calls"] = earlier.get("tool_calls", 0) + sum(
        1 for step in steps if step.kind == "tool_call"
    )


#: Gate strategies that answer a failed check with a second round of candidates.
SECOND_ROUNDS = ("contrast", "best_of")

#: What each contrast candidate is told, beside the failure.
BRIEFS = {
    "inv": (
        "Change how you work, not what you assume. Before acting, write down "
        "every requirement the goal states and how you will check each one; "
        "check your result against all of them before you commit to it."
    ),
    "dom": (
        "Look for what you do not know. The failure may come from a rule, "
        "convention or fact this goal depends on but does not state. Name the "
        "likeliest candidates, and choose the action that respects them."
    ),
}


class TasksMixin:
    """Running one task: its workspace, the executor behind its gate, and what it delivered."""

    async def _execute_task(self: AgentDaemon, task: Task) -> None:
        """Execute a single task with concurrency limit.

        This is the core of the three-actor architecture:
        1. Build context (Orchestrator)
        2. Execute via executor (Executor)
        3. Evaluate result (Evaluator)
        4. Process learnings (Orchestrator)
        """
        async with self._semaphore:
            from lrd.core.console import console, escape

            console.print(f"\n[bold]▶ {escape(task.goal[:80])}[/bold] [dim]({task.task_id})[/dim]")
            self._audit.log("task_start", task.task_id, goal=task.goal, source=task.source)

            # Before doing it here, ask whether it should be done here at all.
            if await self._delegate(task):
                return

            from lrd.capabilities.evolution import parse_evolution_source, propose_experiment
            from lrd.capabilities.maintenance import (
                merge_memory_job,
                parse_maintenance_source,
                start_memory_job,
            )
            from lrd.runtime.verifier import gate_values

            # 1. Create isolated work directory. Maintenance jobs run inside
            # a memory-repo worktree; evolution proposals inside an
            # instance-repo worktree on an evolve/<name> branch; normal
            # tasks may be routed through an active experiment's harness.
            job = None
            competitors: list[str] = []  # profiles racing this goal, if any
            harness: str | None = None  # experiment serving this task, if any
            harness_data: Path | None = None  # experiment's data dir
            paired = False  # this goal runs on baseline AND each experiment
            arm_results: dict[str, ExecutorResult] = {}  # the experiments' runs
            task_branch = ""  # target-repo branch this task delivers on, if any
            base_sha = ""  # that branch's starting commit (deliverable check)
            work_dir = self.data_path / "workspace" / "tasks" / task.task_id
            job_name = parse_maintenance_source(task.source)
            evolution_name = parse_evolution_source(task.source)

            if job_name:
                async with self._memory_lock:
                    job_result = start_memory_job(self.data_path, job_name)
                if not job_result.success or job_result.value is None:
                    self._fail_task(task, f"Could not start {job_name}: {job_result.error}")
                    return
                job = job_result.value
                work_dir = job.worktree
            elif evolution_name:
                async with self._harness_lock:
                    exp_result = propose_experiment(self.data_path, evolution_name)
                if not exp_result.success or exp_result.value is None:
                    self._fail_task(
                        task, f"Could not open experiment {evolution_name}: {exp_result.error}"
                    )
                    return
                work_dir = Path(exp_result.value.worktree)
            else:
                # Decided once, here: this choice picks the workspace shape and
                # the execution path, and a decision asked twice is a decision
                # that can disagree with itself
                competitors = self._competitors(task)
                # A tournament creates one workspace per competitor instead
                if len(competitors) < 2:
                    work_dir, task_branch, base_sha = self._task_workspace(task)
                paired = self._paired_arms_wanted(task, competitors)
                if not paired:
                    harness, harness_data = self._pick_experiment()
                    if harness:
                        console.print(f"  [accent]⑂ routed through experiment: {harness}[/accent]")

            # What the framework was at before this task ran. Compared after,
            # because an executor that fixes the harness in place rather than
            # reporting it is not hypothetical — see `_report_framework_drift`.
            framework_before = self._framework_head()

            # 2. Build system prompt from LRD context (experimental harness
            # supplies persona + skills when the task is routed)
            system_prompt = await asyncio.to_thread(
                self._build_system_prompt, task, harness_data=harness_data
            )
            if task_branch and self._has_shell(task, harness_data):
                system_prompt += self._branch_instruction(task_branch)

            # 3. Build list of accessible directories. Worktree jobs edit
            # their worktree only, so they get transcripts instead of the
            # main memory checkout.
            add_dirs = []
            memory_path = self.data_path / "memory"
            skills_path = (harness_data or self.data_path) / "skills"
            transcripts_path = self.data_path / "workspace" / "transcripts"
            if job or evolution_name:
                if transcripts_path.exists():
                    add_dirs.append(str(transcripts_path))
            elif memory_path.exists():
                add_dirs.append(str(memory_path))
            if skills_path.exists():
                add_dirs.append(str(skills_path))

            # 4. Execute. When the policy elected competitors, each runs the
            # same goal on its own branch and a judge picks the winner; the
            # winner's run continues through the rest of this method.
            if paired:
                profile = competitors[0] if competitors else await self._select_executor(task)
                (
                    result,
                    work_dir,
                    task_branch,
                    base_sha,
                    arm_results,
                ) = await self._run_paired(task, add_dirs, profile, skills_path)
            elif len(competitors) > 1:
                result, work_dir, task_branch, base_sha, profile = await self._run_tournament(
                    task, system_prompt, add_dirs, competitors, skills_src=skills_path
                )
            else:
                # One named profile runs it; none means the policy had no
                # opinion and the executor policy chooses
                profile = competitors[0] if competitors else await self._select_executor(task)
                if len(self._pool) > 1:
                    console.print(f"  [dim]▷ executor: {profile}[/dim]")
                result = await self._execute_with_gate(
                    task,
                    work_dir,
                    system_prompt,
                    add_dirs,
                    profile,
                    skills_src=skills_path,
                    plan=self._attempt_plan(task, profile),
                    harness_data=harness_data,
                    deliver_notes=True,
                    max_attempts=(
                        max(2, self.config.max_gate_retries + 1)
                        if job
                        else 1
                        if self.config.gate_strategy in SECOND_ROUNDS
                        else None
                    ),
                )
                passed = (result.metadata.get("gate") or {}).get("passed")
                if self.config.gate_strategy in SECOND_ROUNDS and task.verifier and not passed:
                    won = await self._second_round(
                        task, system_prompt, add_dirs, profile, skills_path, result
                    )
                    result = won[0]
                    if won[1] is not None:
                        work_dir, task_branch, base_sha = won[1], won[2], won[3]

            # Called first so it always records; only a plain task is given back
            standalone = not (job or evolution_name)
            if self._executor_never_ran(task, result, requeue=standalone) and standalone:
                return

            # Merge a maintenance job's branch back into main (writer lock)
            if job:
                async with self._memory_lock:
                    merge_result = merge_memory_job(
                        self.data_path,
                        job,
                        trigger=f"task:{task.task_id}",
                        forget_after=self.config.forget_after,
                        trial_pairs=self.config.dream_trial_pairs,
                        gate_values=gate_values(self.data_path),
                        report=result.summary,
                    )
                if merge_result.success and merge_result.value is not None:
                    counts = merge_result.value.summary()
                    verb = "under trial" if merge_result.value.trial else "merged"
                    console.print(
                        f"  [ok]⇡ {job.name} {verb}: +{counts['added']} "
                        f"-{counts['removed']} entries[/ok]"
                    )
                else:
                    from lrd.core.console import warn

                    warn(f"{merge_result.error}")
                    result.metadata["maintenance_merge_error"] = merge_result.error
                    if result.is_success():
                        result.outcome = "partial"

            # An evolution proposal is NOT merged here — the branch now
            # enters its experiment phase. Adopt the executor's commit
            # subject as the recorded hypothesis.
            if evolution_name:
                async with self._harness_lock:
                    self._settle_proposal(evolution_name, result)

            # Deliverable check: on a target repo, the branch IS the
            # deliverable (competitors were already checked before judging).
            if task_branch and not competitors:
                self._check_deliverable(task, result, work_dir, task_branch, base_sha)

            self._report_framework_drift(task, framework_before)

            self._persist_transcript(task, result, profile)

            # 5. Evaluate result (if enabled)
            evaluation = await self._evaluate(task, result, work_dir, task_branch, base_sha)

            # 6. Count it, THEN process it. `_process_result` drives the
            # maintenance and evolution cadences off `_goals_processed`, and
            # incrementing afterwards meant both saw the count BEFORE this
            # goal — so `evolution_every: N` fired on goal N+1, and
            # `evolution_every: 1` never meant "after every goal" at all.
            # Invisible at the default of 50; obvious the moment a lab sets it
            # to 4 and waits for a proposal that never comes.
            self._goals_processed += 1

            await self._process_result(task, result, evaluation, harness=harness, profile=profile)

            # The pair. The baseline's outcome went in above as this task's
            # result; each experiment arm is counted here against the **same
            # task**, which is the entire point — unpaired arms run different
            # goals and the difference between them is task difficulty.
            #
            # No evaluator call per arm: the judge's quality score correlated
            # +0.031 with the thing being optimised over 157 runs, and the
            # numbers that decide anything (`verified`, tool calls) are
            # counted from this arm's own gate and transcript.
            for arm_name, arm_result in arm_results.items():
                await self._record_arm(task, arm_name, arm_result, evaluation)
            from lrd.core.console import outcome_markup

            self._audit.log(
                "outcome",
                task.task_id,
                outcome=result.outcome,
                summary=result.summary[:300],
                # Same definition as an arm's, so a pair compares like with
                # like; `None` where there was no verifier to ask.
                verified=verified(result),
                usage=result.metadata.get("usage", {}),
                executor=self._pool.get(profile).name,
                profile=profile,
                harness_sha=result.metadata.get("harness_sha", ""),
            )
            console.print(f"[bold]■[/bold] {outcome_markup(result.outcome)}", end="")
            if result.summary:
                console.print(f" [dim]— {escape(result.summary[:100])}[/dim]")
            else:
                console.print()
            # After the outcome is logged: the pair is only complete once both
            # halves are in the run log, which is what the decision reads.
            if any(name.startswith("memory:") for name in arm_results):
                await self._maybe_close_trial()

    def _persist_transcript(
        self: AgentDaemon, task: Task, result: ExecutorResult, profile: str
    ) -> None:
        """Keep the run's raw transcript and its normalized events.

        The raw material for dreaming, the survey and
        `lrd bbs tasks show`. Done here so every adapter gets it for free.
        """
        if result.output and not result.transcript_path:
            try:
                transcripts = self.data_path / "workspace" / "transcripts"
                transcripts.mkdir(parents=True, exist_ok=True)
                transcript_file = transcripts / f"{task.task_id}.json"
                transcript_file.write_text(result.output)
                result.transcript_path = str(transcript_file)
                # Normalized, executor-agnostic view for `lrd bbs tasks show`
                from lrd.runtime.audit import write_transcript_events

                steps = self._pool.get(profile).parse_transcript(result.output)
                write_transcript_events(self.data_path, task.task_id, steps)
                self._record_step_counts(result, steps)
                self._record_memory_reads(task, steps)
            except OSError as e:
                print(f"  Warning: Could not persist transcript: {e}")

    async def _evaluate(
        self: AgentDaemon,
        task: Task,
        result: ExecutorResult,
        work_dir: Path,
        task_branch: str,
        base_sha: str,
    ) -> Evaluation | None:
        """Ask the evaluator about this run, with the verifier's word above its own.

        Returns None when evaluation is off. Mutates `result` in one case: a
        goal that asked for an answer and got one is not failed for having
        committed nothing — but only where no verifier decided.
        """
        evaluation: Evaluation | None = None
        if self.config.enable_evaluation:
            evaluator = self._init_evaluator()
            # On a target repo the branch is the deliverable — give the
            # evaluator its git evidence, not just the executor's closing words
            deliverable = self._deliverable_evidence(work_dir, base_sha) if task_branch else ""
            gate = result.metadata.get("gate") or {}
            evaluation = await evaluator.evaluate(
                goal=task.goal,
                result=result,
                context={
                    "agent": self._agent.name if self._agent else "unknown",
                    "deliverable": deliverable,
                    "verifier": gate,
                },
            )
            # A verifier is the submitter's own definition of done, and it
            # outranks the judge. It did not: shown a run that booked a
            # slot and said so, the evaluator scored five gate failures in
            # fifteen as goal met, the waiver below turned each into a
            # success, and the instance — reading its own record — wrote
            # a proposal for a harness with "no remaining error to fix".
            if gate and evaluation is not None and evaluation.goal_met != gate.get("passed"):
                self._audit.log(
                    "evaluator_overruled",
                    task.task_id,
                    evaluator_goal_met=evaluation.goal_met,
                    gate_passed=bool(gate.get("passed")),
                )
                evaluation.goal_met = bool(gate.get("passed"))

        # Not every goal asks for an artifact. "Read issue 42 and report
        # its contents back" is answered by the answer, and a peer asked
        # for a read-only lookup — which is most of what peers are asked
        # for — has nothing it could honestly commit. The deliverable
        # check cannot tell that apart from an executor describing work it
        # never did, so it fails both and the evaluator, shown a run
        # already marked failed, agrees. Missing commits stay recorded as
        # evidence; they stop being the verdict when the evaluator, which
        # can read the goal, says the goal was met.
        # Only where nothing mechanical decided: a failed gate is a
        # failure, and no reading of the goal makes it an answer.
        if (
            evaluation is not None
            and evaluation.goal_met
            and not result.metadata.get("gate")
            and result.metadata.get("deliverable") == "no_commits"
            and not result.is_success()
        ):
            result.outcome = "success"
            result.metadata["deliverable"] = "answered_without_commits"
            self._audit.log(
                "deliverable_waived",
                task.task_id,
                reason="the goal asked for an answer, not an artifact",
            )
        return evaluation

    def _fail_task(self: AgentDaemon, task: Task, message: str) -> None:
        """Complete a task as failed before execution (setup error)."""
        print(f"  {message}")
        if self._bbs:
            self._bbs.complete_task(
                task_id=task.task_id,
                outcome="failure",
                summary=message,
                output="",
                error=message,
            )

    def _task_repo(self: AgentDaemon, task: Task) -> Path | None:
        """Which repository this task's worktree is cut from.

        Ordinarily `target_repo` — the work the instance was set up to do. A
        task the instance filed **against its own framework** is the
        exception, and it was not handled: `framework_repo` was read in one
        place, `_maybe_file_repair`, to decide where the *reproduction* ran,
        and nowhere else. The task it filed was then an ordinary task, so it
        got a worktree of the target repo, was told that branch was the
        deliverable, and had its gate — a command about the framework — run
        in a checkout of something else entirely.

        The loop could file a repair and could never execute one. Observed
        end to end before it was noticed, because the executor worked around
        it: it went and fixed the framework in place, wherever it could
        actually find one, and wrote a report into the target branch.

        `source` is the marker rather than `kind`, because the daemon owns
        both ends of this: it writes `repair:self` and it knows the framework
        path. A human filing `--kind defect` may well mean a defect in the
        *target* application, and guessing otherwise would silently move
        their work.
        """
        if task.source.startswith("repair:"):
            framework = self._framework_checkout()
            if framework is not None:
                return framework
        return Path(self.config.target_repo).expanduser() if self.config.target_repo else None

    async def _second_round(
        self: AgentDaemon,
        task: Task,
        system_prompt: str,
        add_dirs: list[str],
        profile: str | None,
        skills_src: Path | None,
        failed: ExecutorResult,
    ) -> tuple[ExecutorResult, Path | None, str, str]:
        """Two candidates after a failed check, each in its own worktree; the
        verifier picks. Returns the winner and its workspace, or the failure.

        Every rollout's cost is charged to the task, winner or not: a
        strategy that wins by spending three runs has to show that it did.
        """
        import asyncio
        import dataclasses

        strategy = self.config.gate_strategy
        said = ((failed.metadata.get("gate") or {}).get("output") or "").strip()
        names = list(BRIEFS) if strategy == "contrast" else ["b2", "b3"]

        def goal_for(name: str) -> str:
            if strategy != "contrast":
                return task.goal
            return (
                f"{task.goal}\n\nA first attempt at this failed its check, which said:\n"
                f"{said or '(nothing)'}\n\n{BRIEFS[name]}"
            )

        async def one(name: str) -> tuple[str, ExecutorResult, Path, str, str, int]:
            work_dir, branch, base = self._task_workspace(task, suffix=name)
            variant = dataclasses.replace(task, goal=goal_for(name))
            result = await self._execute_with_gate(
                variant,
                work_dir,
                system_prompt,
                add_dirs,
                profile,
                skills_src=skills_src,
                max_attempts=1,
            )
            steps = self._pool.get(profile or self._pool.default).parse_transcript(
                result.output or ""
            )
            return name, result, work_dir, branch, base, sum(s.kind == "tool_call" for s in steps)

        runs = await asyncio.gather(*(one(n) for n in names))
        passed = [r for r in runs if (r[1].metadata.get("gate") or {}).get("passed")]
        winner = min(passed, key=lambda r: r[5]) if passed else None
        self._audit.log(
            "second_round",
            task.task_id,
            strategy=strategy,
            candidates={r[0]: {"passed": r in passed, "tool_calls": r[5]} for r in runs},
            winner=winner[0] if winner else "",
        )

        earlier: dict[str, float] = dict(failed.metadata.get("earlier_attempts") or {})
        first_steps = self._pool.get(profile or self._pool.default).parse_transcript(
            failed.output or ""
        )
        chosen = winner[1] if winner else failed
        if winner:
            _charge_earlier(failed, earlier, first_steps)
        for name, result, *_rest in runs:
            if winner is None or name != winner[0]:
                _charge_earlier(result, earlier, [])
                earlier["tool_calls"] = earlier.get("tool_calls", 0) + next(
                    r[5] for r in runs if r[0] == name
                )
        chosen.metadata["earlier_attempts"] = earlier
        chosen.metadata["second_round"] = {
            "strategy": strategy,
            "winner": winner[0] if winner else "",
            "candidates": {r[0]: (r[1].metadata.get("gate") or {}).get("passed") for r in runs},
        }
        if winner:
            return chosen, winner[2], winner[3], winner[4]
        return chosen, None, "", ""

    def _resume_plan(self: AgentDaemon, task: Task, executor: Any) -> tuple[str, str] | None:
        """How a task that was answered picks up: `(session, prompt)`, or None.

        A parked run whose adapter kept its session continues that session,
        told only the answer — it already holds the goal and everything it
        did. Otherwise a fresh run gets the goal, the question and answer
        (already in the task's context) and the steps it took before asking,
        which is the part a fresh run has no other way to know.
        """
        if not task.exchanges or not task.peer_result:
            return None
        if task.session and getattr(executor, "resumes_sessions", False):
            return task.session, (
                f"The answers to what you sent:\n\n{task.peer_result}\n\n"
                "Continue the task from where you stopped."
            )
        from lrd.runtime.audit import read_transcript_events, trace_for_triage

        steps = trace_for_triage(read_transcript_events(self.data_path, task.task_id), 1500)
        goal = task.goal if not task.context else f"{task.goal}\n\nContext: {task.context}"
        if steps:
            goal += f"\n\nWhat you had done before asking (recent steps):\n{steps}"
        return "", goal

    def _task_workspace(self: AgentDaemon, task: Task, suffix: str = "") -> tuple[Path, str, str]:
        """Work dir for a task: scratch dir, or a worktree of its repository.

        Each task gets its own git worktree on an ``lrd/<task-id>`` branch of
        whichever repo `_task_repo` names — `target_repo` normally, the
        framework for a self-filed repair. The branch is the deliverable, left
        in place after the task (PR-ready) and never auto-merged. With no repo
        at all: a plain scratch directory.

        Returns:
            (work_dir, branch, base_sha) — branch and base_sha are empty for
            scratch dirs. base_sha is the branch's starting commit, used by
            the deliverable check.
        """
        import shutil

        from lrd.core import git
        from lrd.core.console import warn

        slug = f"{task.task_id}-{suffix}" if suffix else task.task_id
        scratch = self.data_path / "workspace" / "tasks" / slug
        target = self._task_repo(task)
        if target is None:
            scratch.mkdir(parents=True, exist_ok=True)
            return scratch, "", ""

        if not (target / ".git").exists():
            warn(f"not a git repository: {target} — using scratch dir")
            scratch.mkdir(parents=True, exist_ok=True)
            return scratch, "", ""

        branch = f"lrd/{slug}"
        # A task resumed with an answer is the same work continued: whatever
        # it did before it asked is on this branch, and a resumed session
        # runs in this directory. Superseding it threw the work away.
        if task.exchanges and not suffix and scratch.is_dir() and git.head(scratch):
            base = git._run_git(
                "merge-base", "HEAD", git.head(target) or "HEAD", cwd=scratch, check=False
            ).stdout.strip()
            return scratch, branch, base or git.head(scratch)
        # Supersede stale state from a previous run of this task
        if scratch.exists():
            git.worktree_remove(scratch, cwd=target, force=True)
            shutil.rmtree(scratch, ignore_errors=True)
        git.branch_delete(branch, force=True, cwd=target)

        scratch.parent.mkdir(parents=True, exist_ok=True)
        if not git.worktree_add(scratch, branch, cwd=target, new_branch=True):
            warn(f"could not create worktree of {target} — using scratch dir")
            scratch.mkdir(parents=True, exist_ok=True)
            return scratch, "", ""
        return scratch, branch, git.head(scratch)

    def _check_deliverable(
        self: AgentDaemon,
        task: Task,
        result: ExecutorResult,
        work_dir: Path,
        branch: str,
        base_sha: str,
    ) -> None:
        """Fail a run whose branch gained no commits, whatever it claims.

        Runs for every competitor *before* judging, so a candidate that
        delivered nothing cannot be presented to the judge as a success.

        **Unless the verifier already passed.** A `--verifier` is the
        submitter saying, mechanically, what done means for this goal, and
        `LRD → executor` puts it above the evaluator for exactly that reason.
        It was below the commit count: a task whose gate went green was still
        marked failed for having committed nothing, and the only way back was
        the evaluator agreeing — an LLM's read of the run outranking a command
        the submitter wrote. Measured on a live run here: `gate.passed: true`,
        `deliverable: no_commits`, `outcome: failure`, for a goal whose
        deliverable was a memory file and never was a commit.
        """
        from lrd.core import git as gitmod
        from lrd.core.console import console

        if gitmod.head(work_dir) != base_sha:
            console.print(f"  [info]⌥ branch ready: {branch}[/info]")
            self._audit.log("branch_ready", task.task_id, branch=branch)
            return

        if (result.metadata.get("gate") or {}).get("passed"):
            result.metadata["deliverable"] = "gate_passed_without_commits"
            console.print(
                f"  [info]⌥ no commits on {branch}, and the gate passed "
                "— the verifier is the deliverable[/info]"
            )
            self._audit.log(
                "deliverable_waived",
                task.task_id,
                branch=branch,
                reason="the verifier the submitter wrote passed",
            )
            return

        result.metadata["deliverable"] = "no_commits"
        if result.is_success():
            result.outcome = "failure"
            result.summary = (
                "No commits on the task branch — deliverable missing. "
                f"Executor reported: {result.summary[:300]}"
            )
        console.print(
            f"  [failure]⌥ no commits on {branch} — deliverable missing[/failure]"
            "\n    [dim]if the executor described the work instead of doing it, check its"
            " permission settings — it may be unable to run commands or commit[/dim]"
        )
        self._audit.log("deliverable_missing", task.task_id, branch=branch)

    @staticmethod
    def _branch_instruction(branch: str) -> str:
        """Tell the executor its branch is the deliverable."""
        return (
            f"\n\nYou are working in a dedicated git worktree of the managed "
            f"repository, on branch `{branch}`. Commit your changes — the "
            f"branch is the deliverable (it becomes the PR). Do not push or merge. "
            f"If the task turns out to require NO repository changes, record that "
            f"explicitly: `git commit --allow-empty -m 'chore: no changes needed — "
            f"<reason>'` — a task that commits nothing is treated as failed."
        )

    @staticmethod
    def _deliverable_evidence(work_dir: Path, base_sha: str) -> str:
        """Commits and diffstat the task added to its branch (for the evaluator)."""
        from lrd.core import git

        log = git._run_git("log", "--oneline", f"{base_sha}..HEAD", cwd=work_dir, check=False)
        stat = git._run_git("diff", "--stat", f"{base_sha}..HEAD", cwd=work_dir, check=False)
        commits = log.stdout.strip() or "(no commits)"
        return f"Commits:\n{commits}\n\nDiffstat:\n{stat.stdout.strip() or '(no changes)'}"[:4000]

    async def _execute_with_gate(
        self: AgentDaemon, task: Task, work_dir: Path, *args: Any, **kwargs: Any
    ) -> ExecutorResult:
        """`_run_gated`, then what the run asked the daemon to do: before its
        result is read, so work it sent to a peer is on its way (and parks the
        task) and what it filed is on the board (`orchestration/outbox.py`)."""
        try:
            return await self._run_gated(task, work_dir, *args, **kwargs)
        finally:
            await self._close_outbox(work_dir)

    async def _run_gated(
        self: AgentDaemon,
        task: Task,
        work_dir: Path,
        system_prompt: str,
        add_dirs: list[str],
        profile: str | None = None,
        skills_src: Path | None = None,
        plan: list[str] | None = None,
        harness_data: Path | None = None,
        deliver_notes: bool = False,
        max_attempts: int | None = None,
    ) -> ExecutorResult:
        """Execute a task, gated by its verifier command (Evaluator step 1).

        With `deliver_notes` (the run that delivers, never an experiment arm
        or a race), notes people added since the last attempt are put in
        front of this one and marked as seen by it.

        If the task defines a verifier (tests, lint, check script), it runs in
        the work directory after execution. On failure the task is re-executed
        with the verifier's output as bounded feedback (max_gate_retries),
        after which the result is marked a failure.

        Execution policy (permissions, turn/cost limits) lives in the
        adapter's defaults / executor_config — not here.
        """
        from lrd.core.process import run_command

        # An escalation plan changes *who* retries, not just what they are
        # told. Retrying the same profile with the verifier's output is the
        # default and is often right; sending a failed task to a deeper
        # profile is the thing no single-profile choice can express.
        ladder = [p for p in (plan or []) if p in self._pool] or [self._pool.resolve(profile)]
        from lrd.runtime.verifier import discloses_answer, escapes_workdir

        goal = task.goal if not task.context else f"{task.goal}\n\nContext: {task.context}"
        attempts = max_attempts or max(len(ladder), self.config.max_gate_retries + 1)
        feedback = ""
        resume = self._resume_plan(task, self._pool.get(ladder[0]))
        # What this task may write in git follows from where it works
        # (`_sandbox_for`); the gate runs under the same confinement.
        confinement = self._sandbox_for(task, work_dir)
        executor = self._pool.get(ladder[0], sandbox=confinement)

        # Skills the harness may discover for itself, outside the repo it is
        # working in so the task never sees untracked files in its tree
        stage = self._stage_skills(
            executor, f"{task.task_id}-{profile}" if profile else task.task_id, skills_src
        )
        if stage:
            add_dirs = [*add_dirs, str(stage)]

        # What the attempts before the last one cost. A retry is a whole
        # second run, and only the last run's transcript reaches
        # `_record_step_counts`: a task that failed its gate twice and passed
        # on the third reported the cost of one run, so an arm that needs
        # retries looked exactly as cheap as one that does not.
        earlier: dict[str, float] = {}
        previous: ExecutorResult | None = None
        from lrd.core.console import console

        for attempt in range(attempts):
            if previous is not None:
                _charge_earlier(previous, earlier, executor.parse_transcript(previous.output or ""))
            running = ladder[min(attempt, len(ladder) - 1)]
            executor = self._pool.get(running, sandbox=confinement)
            rejected: list[str] = []
            if confinement:
                self._confine_git(executor, work_dir, rejected)
            first_resumed = attempt == 0 and resume is not None
            notes = ""
            if deliver_notes and self._bbs is not None:
                taken = self._bbs.take_notes(task.task_id, attempt + 1)
                if taken:
                    notes = "\n\nNotes added while you worked:\n" + "\n".join(
                        f"- {n.get('by', '?')}: {n.get('text', '')}" for n in taken
                    )
            result = await executor.execute(
                goal=(resume[1] if resume is not None and first_resumed else goal)
                + notes
                + feedback,
                **(
                    {"resume_session": resume[0]}
                    if resume is not None and first_resumed and resume[0]
                    else {}
                ),
                work_dir=work_dir,
                task_id=task.task_id if attempt == 0 else f"{task.task_id}-r{attempt}",
                board_task_id=task.task_id,  # what LRD_TASK_ID names: a retry id is no board task
                system_prompt=system_prompt,
                add_dirs=add_dirs,
                skills_stage=str(stage) if stage else "",
                timeout=self.config.task_timeout,
                # The harness's tool policy for this adapter: the live
                # instance's, or the experiment arm's when one is running —
                # for the work only. See `_tool_policy_applies`.
                extra_args=(
                    self._harness_tool_args(running, harness_data)
                    if self._tool_policy_applies(task)
                    else []
                ),
            )

            if confinement:
                executor.settle(work_dir)  # an adapter that never did
                if rejected:
                    result.outcome = "failure"
                    result.summary = f"its branch was refused: {rejected[0]}"
                    result.metadata["git_refused"] = rejected[0]
                    return result

            if not task.verifier:
                return result

            # A gate that leaves the work dir grades a different tree than the
            # task changed, and it is worse when it PASSES: it certifies work
            # it never looked at. Said once per task, on the first attempt,
            # because a warning nobody sees is the state this was already in.
            escapes = escapes_workdir(task.verifier)
            if escapes and attempt == 0:
                console.print(
                    f"  [warn]⚠ gate leaves the worktree:[/warn] {escapes[0]}"
                    " [dim]— it is grading another tree[/dim]"
                )

            # Confined like the run it grades: the gate executes what the task
            # wrote (a `conftest.py`, a test file, a Makefile), and run
            # unconfined it would be the task's code outside the sandbox.
            gate = run_command(
                shlex.join([*confinement, "bash", "-c", task.verifier])
                if confinement
                else task.verifier,
                cwd=work_dir,
                timeout=self.config.gate_timeout,
                # And with the run's environment (`LRD_CONFINED`, its signing
                # settings), less its object directory, already taken in.
                env=(
                    {
                        k: v
                        for k, v in executor.subprocess_env().items()
                        if k not in executor.task_env
                    }
                    if confinement
                    else None
                ),
            )
            if confinement:
                # The gate ran with the run's grants: its `HEAD` is put back
                # on its branch before anything reads the deliverable.
                executor.settle(work_dir)
                if rejected:
                    result.outcome = "failure"
                    result.summary = f"its branch was refused: {rejected[0]}"
                    result.metadata["git_refused"] = rejected[0]
                    return result
            previous = result
            if earlier:
                result.metadata["earlier_attempts"] = dict(earlier)
            if gate.success:
                result.metadata["gate"] = {
                    "passed": True,
                    "attempts": attempt + 1,
                    "profile": running,
                    "verifier": task.verifier,
                    # Recorded on a PASS too: the reason to know is that this
                    # verdict may be about a tree the task never touched.
                    "escapes_workdir": escapes,
                }
                return result

            nxt = ladder[min(attempt + 1, len(ladder) - 1)]
            console.print(
                f"  [failure]⛔ gate {'timed out' if gate.timed_out else 'failed'}"
                f" ({attempt + 1}/{attempts}) on {running}:[/failure]"
                f" {task.verifier}"
                + (f" [dim]→ escalating to {nxt}[/dim]" if nxt != running else "")
            )
            # What this retry is about to hand the executor. Recorded rather
            # than prevented: the feedback is what makes a retry worth doing,
            # and a run whose success came out of its own gate should be
            # readable as such afterwards instead of looking like a fix.
            self._audit.log(
                "gate_failed",
                task.task_id,
                attempt=attempt + 1,
                profile=running,
                verifier=task.verifier,
                output=gate.output[-500:],
                timed_out=gate.timed_out,
                discloses=discloses_answer(task.verifier),
                escapes_workdir=escapes,
            )
            # A timeout is not a failing assertion, and saying "fix the
            # problem" about "Command timed out after 300s" asks the executor
            # to debug a sentence. It is still worth retrying — the usual
            # cause is code that does not terminate, which IS the executor's
            # to fix — but only if it is told which of the two it is looking
            # at.
            if gate.timed_out:
                feedback = (
                    f"\n\nThe verifier (`{task.verifier}`) did not finish within its "
                    "time limit — it was killed, not failed. Nothing asserted. The usual "
                    "cause is code under test that does not terminate: a loop without an "
                    "exit, an unbounded read, a wait on something that never arrives. "
                    "Look for that before changing what the test checks."
                )
            else:
                feedback = (
                    f"\n\nA previous attempt failed verification (`{task.verifier}`):\n"
                    f"{gate.output[-2000:]}\n\nFix the problem so the verifier passes."
                )

        result.outcome = "failure"
        result.metadata["gate"] = {
            "passed": False,
            "escapes_workdir": escapes_workdir(task.verifier),
            "attempts": attempts,
            "verifier": task.verifier,
            # What it said, for the evaluator: a judge shown only the run
            # reads a confident booking as a correct one.
            "output": (gate.output or "")[-1000:],
        }
        return result

    @staticmethod
    def _record_step_counts(result: ExecutorResult, steps: list[TranscriptEvent]) -> None:
        """What the transcript says the run cost, and where it went wrong.

        Both are read by `_worth_triaging`, and `tool_errors` is the half that
        does not depend on cost: a call the harness itself rejected is a
        harness defect signal on a five-call run, which no threshold on the
        count would ever rate as worth a look.
        """
        usage = result.metadata.setdefault("usage", {})
        usage["tool_calls"] = sum(1 for s in steps if s.kind == "tool_call")
        usage["tool_errors"] = sum(
            1 for s in steps if s.kind in ("tool_result", "error") and s.meta.get("is_error")
        )
        # Retries are part of what the task cost (see `_execute_with_gate`)
        earlier = result.metadata.get("earlier_attempts") or {}
        if earlier and not usage.get("includes_earlier_attempts"):
            for key, value in earlier.items():
                usage[key] = usage.get(key, 0) + value
            usage["includes_earlier_attempts"] = True

    def _record_memory_reads(self: AgentDaemon, task: Task, steps: list[TranscriptEvent]) -> None:
        """Log what the run read from memory, beside what it was given.

        The other half of `memory_used`: the injected entries are logged when
        the prompt is built, the reads only exist in the transcript.
        """
        from lrd.capabilities.memory import reads_in

        seen = reads_in([s.text for s in steps if s.kind == "tool_call"])
        if seen["read"] or seen["searched"]:
            self._audit.log("memory_used", task.task_id, **seen)

    def _executor_never_ran(
        self: AgentDaemon, task: Task, result: ExecutorResult, requeue: bool
    ) -> bool:
        """Back off, and give the task back, when the executor never started.

        A run in which the model took no turn says nothing about the task, so
        spending the task on it is wrong twice: the work is lost, and the
        failure lands in the record as evidence about a harness that never
        ran. The task goes back to `approved` and claiming pauses, doubling
        while it keeps happening — an unattended daemon must not work through
        its queue at two seconds a task. Maintenance and evolution jobs own a
        worktree that a re-run would collide with, so those still fail
        normally; the pause stops the next one being claimed.

        Returns:
            True if the executor never ran.
        """
        from lrd.engine.base import never_ran

        if not never_ran(result):
            self._never_ran_streak = 0
            return False

        from lrd.core.console import warn

        self._never_ran_streak += 1
        pause = min(EXECUTOR_BACKOFF_MAX, EXECUTOR_BACKOFF_BASE * 2 ** (self._never_ran_streak - 1))
        self._claims_paused_until = time.monotonic() + pause
        if requeue and self._bbs:
            self._bbs.requeue_task(task)
        self._audit.log(
            "executor_never_ran",
            task.task_id,
            streak=self._never_ran_streak,
            pause_s=pause,
            requeued=requeue,
            headline=result.headline(200),
        )
        warn(
            f"executor never started ({self._never_ran_streak} in a row): "
            f"{result.headline(160)} — "
            f"{'task re-queued, ' if requeue else ''}pausing {pause:.0f}s"
        )
        return True
