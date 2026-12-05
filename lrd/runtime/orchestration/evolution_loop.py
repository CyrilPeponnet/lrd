"""The harness evolution loop: proposals, paired arms, review and probation.

A mixin of `AgentDaemon`, split out of `runtime/daemon.py` unchanged: its
methods are typed `self: AgentDaemon` and see the whole daemon.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lrd.engine.base import verified

if TYPE_CHECKING:
    from lrd.engine.base import ExecutorResult
    from lrd.engine.evaluator import Evaluation
    from lrd.federation.bbs import Task

if TYPE_CHECKING:
    from lrd.runtime.daemon import AgentDaemon

# Seconds between reviews of ripe experiments while the queue is empty.
EVOLUTION_REVIEW_INTERVAL = 60.0


def _head(path: Path) -> str:
    """The commit checked out where `path` lives, or "" outside a repository."""
    from lrd.core import git

    out = git._run_git("rev-parse", "HEAD", cwd=path, check=False)
    return out.stdout.strip() if out.returncode == 0 else ""


class EvolutionLoopMixin:
    """The harness evolution loop: proposals, paired arms, review and probation."""

    def _paired_arms_wanted(self: AgentDaemon, task: Task, competitors: list[str]) -> bool:
        """Should this goal run on the baseline and the experiment together?

        Only for ordinary work, only when there is an experiment to pair
        against, and never alongside a profile tournament — that races
        executors and this compares harnesses, and one task cannot be the
        evidence for both without confounding them.

        `evolution_paired: false` restores the old alternating route. It is
        there for an instance that cannot afford to run every goal twice, and
        it should be understood as choosing a measurement that cannot work:
        unpaired arms estimate task difficulty, and no sample size fixes that.
        """
        if len(competitors) > 1 or task.source.startswith(("evolution:", "maintenance:")):
            return False

        from lrd.capabilities.maintenance import load_trial

        # A dream under trial pairs regardless of evolution: it has no other
        # way to be decided, and it is not a harness change
        if load_trial(self.data_path) is not None:
            return True
        if not (self.config.enable_evolution and self.config.evolution_paired):
            return False

        from lrd.capabilities.evolution import load_experiments

        return any(
            not exp.is_pending_approval() and (Path(exp.worktree) / exp.data_rel).exists()
            for exp in load_experiments(self.data_path).values()
        )

    async def _run_paired(
        self: AgentDaemon,
        task: Task,
        add_dirs: list[str],
        profile: str,
        skills_src: Path | None,
    ) -> tuple[ExecutorResult, Path, str, str, dict[str, ExecutorResult]]:
        """Run this goal on the baseline harness **and** on the experiment.

        The same goal, the same minute, the same executor — one worktree each.
        This is the whole of the fix to the failure that produced four bad
        campaign results: `_pick_experiment` routed every Nth goal to a
        branch, so the arms ran **different tasks**, and the statistic
        estimated the difference in task difficulty between two samples plus
        whatever the change did, with no way to tell them apart. Re-analysed
        paired, three experiments that appeared to converge on −14…−17% have
        effects of −1.4%, −2.9% and **+10.2%**, every interval straddling zero
        (docs/DESIGN.md, "Measuring a harness change").

        Co-running also blocks the confound that produced the rate-limited
        campaign: a slow endpoint or a loaded machine hits both arms in the
        same minute, and a within-pair difference removes it.

        There is no judge here and no winner. The **baseline** arm is what the
        task delivers, always — an experiment must never decide what an
        ordinary goal produced — and the experiment arm exists only to be
        counted. Its branch is kept, like a tournament's losers, because it is
        what the evidence was made from.

        Returns the baseline's (result, work_dir, branch, base_sha) and the
        experiment results by name.
        """
        from lrd.capabilities.evolution import load_experiments
        from lrd.capabilities.maintenance import load_trial
        from lrd.core.console import console

        experiments = (
            {
                name: exp
                for name, exp in load_experiments(self.data_path).items()
                if not exp.is_pending_approval() and (Path(exp.worktree) / exp.data_rel).exists()
            }
            if self.config.enable_evolution and self.config.evolution_paired
            else {}
        )
        trial = load_trial(self.data_path)

        async def run_arm(
            label: str, harness_data: Path | None, memory_dir: Path | None = None
        ) -> dict[str, Any]:
            # `memory:<task>` has a colon; a branch and a directory want neither
            work_dir, branch, base_sha = self._task_workspace(task, suffix=label.replace(":", "-"))
            prompt = await asyncio.to_thread(
                self._build_system_prompt,
                task,
                harness_data=harness_data,
                profile=profile,
                memory_dir=memory_dir,
            )
            if branch and self._has_shell(task, harness_data, profile):
                prompt += self._branch_instruction(branch)
            skills = (harness_data or self.data_path) / "skills"
            result = await self._execute_with_gate(
                task,
                work_dir,
                prompt,
                add_dirs,
                profile,
                skills_src=skills if skills.exists() else skills_src,
                harness_data=harness_data,
            )
            if branch:
                self._check_deliverable(task, result, work_dir, branch, base_sha)
            steps = self._pool.get(profile).parse_transcript(result.output or "")
            self._record_step_counts(result, steps)
            # Which commit of which harness this arm ran: the pair is only the
            # pair it claims if both halves say what produced them.
            result.metadata["harness_sha"] = _head(memory_dir or harness_data or self.data_path)
            return {
                "label": label,
                "result": result,
                "work_dir": work_dir,
                "branch": branch,
                "base_sha": base_sha,
            }

        arms: list[tuple[str, Path | None, Path | None]] = [("baseline", None, None)]
        arms += [
            (name, Path(exp.worktree) / exp.data_rel, None) for name, exp in experiments.items()
        ]
        if trial is not None:
            arms.append((trial.name, None, trial.worktree))
        console.print(f"  [accent]⑂ paired: {', '.join(label for label, _, _ in arms)}[/accent]")
        runs = await asyncio.gather(*(run_arm(*arm) for arm in arms))

        by_label = {r["label"]: r for r in runs}
        base = by_label["baseline"]
        return (
            base["result"],
            base["work_dir"],
            base["branch"],
            base["base_sha"],
            {label: r["result"] for label, r in by_label.items() if label != "baseline"},
        )

    def _pick_experiment(self: AgentDaemon) -> tuple[str | None, Path | None]:
        """Route every Nth normal task through an active experiment's harness.

        Returns (experiment name, its data dir) or (None, None) for baseline.
        """
        every = self.config.evolution_traffic_every
        if not (self.config.enable_evolution and every):
            return (None, None)
        if self._goals_processed - self._last_routed_goal < every:
            return (None, None)

        from lrd.capabilities.evolution import load_experiments

        experiments = load_experiments(self.data_path)
        if not experiments:
            return (None, None)

        # An experiment awaiting a human decision is frozen — no more traffic
        names = sorted(n for n, e in experiments.items() if not e.is_pending_approval())
        if not names:
            return (None, None)
        exp = experiments[names[self._goals_processed % len(names)]]
        harness_data = Path(exp.worktree) / exp.data_rel
        if not harness_data.exists():
            return (None, None)
        # Only a goal that actually reaches a branch counts against the gap;
        # marking it spent on an experiment with no worktree would skip the
        # branches' turn as well as the baseline's.
        self._last_routed_goal = self._goals_processed
        return (exp.name, harness_data)

    def _survey_for_proposal(self: AgentDaemon) -> str:
        """Where the live harness's recent runs went, for the proposer.

        Proposers reconstructed this themselves from raw transcripts, with
        their own scripts, every time — slowly, and once wrongly: a proposal
        counted runs from the baseline arm as if they were the merged harness
        and built a branch on "40 of 46 runs still quote one at a time" when
        the merged runs averaged eleven calls. This is the same arithmetic,
        done once, over the live harness's own runs only.
        """
        try:
            from lrd.runtime.survey import render, survey

            since = self._harness_changed_at()
            data = survey(self.data_path, limit=60, since=since)
            if not data["runs"]:
                return ""
            note = (
                f"(Runs since the harness last changed, {since[:16]}Z. Earlier runs used "
                "a harness that no longer exists and are left out.)\n"
                if since
                else ""
            )
            return note + render(data)
        except Exception as error:  # a survey is evidence, never a blocker
            self._degraded("survey recent runs for the proposer", error)
            return ""

    def _harness_changed_at(self: AgentDaemon) -> str:
        """When the live harness last changed on the instance's main, ISO UTC."""
        from datetime import UTC, datetime

        from lrd.capabilities.evolution import allowed_harness_paths, instance_root
        from lrd.core import git

        root = instance_root(self.data_path)
        if root is None:
            return ""
        out = git._run_git(
            "log",
            "-1",
            "--first-parent",
            "--format=%ct",
            "HEAD",
            "--",
            *allowed_harness_paths(root, self.data_path),
            cwd=root,
            check=False,
        ).stdout.strip()
        return datetime.fromtimestamp(int(out), UTC).isoformat() if out.isdigit() else ""

    def _settle_proposal(self: AgentDaemon, name: str, result: ExecutorResult) -> None:
        """A finished proposal either becomes an experiment or is retired.

        Retired when its harness check still fails after the gate's retries:
        a harness the executor would not load takes traffic and measures
        nothing. Otherwise the commit subject becomes the hypothesis. Caller
        holds the harness lock.

        The proposer wrote its worktree. Git there is pinned to the instance
        repository's record of it (`core.git.locate`), and a worktree no
        longer on its own branch is retired: the experiment is that branch.
        """
        from lrd.capabilities.evolution import kill_experiment, load_experiments
        from lrd.core import git
        from lrd.core.console import console

        exp = load_experiments(self.data_path).get(name)
        if exp is None:
            return
        if git.get_current_branch(cwd=Path(exp.worktree)) != exp.branch:
            kill_experiment(self.data_path, exp, f"its worktree is no longer on {exp.branch}")
            console.print(f"  [warn]⌁ retired {name}: its worktree left {exp.branch}[/warn]")
            return
        gate = result.metadata.get("gate") or {}
        if gate.get("passed") is not False:
            self._adopt_hypothesis(name)
            return
        kill_experiment(
            self.data_path, exp, "harness check failed: " + str(gate.get("output") or "")[-300:]
        )
        console.print(f"  [warn]⌁ retired {name}: the harness check still fails[/warn]")

    def _adopt_hypothesis(self: AgentDaemon, name: str) -> None:
        """Record the proposal commit's subject as the experiment hypothesis."""
        from lrd.capabilities.evolution import load_experiments, save_experiments
        from lrd.core import git

        experiments = load_experiments(self.data_path)
        exp = experiments.get(name)
        if not exp:
            return
        result = git._run_git("log", "-1", "--format=%s", cwd=exp.worktree, check=False)
        subject = result.stdout.strip()
        # Whether the proposal wrote anything is a count, not a prefix. A
        # proposer that copied the house style of the log it was reading —
        # `harness: check_slot moves validity math out of the model`, tested
        # against the live service — was retired as having "committed
        # nothing". The `evolve:` subject is the requested shape; commits on
        # the branch are the fact.
        ahead = git._run_git(
            "rev-list", "--count", f"{exp.base_branch}..HEAD", cwd=exp.worktree, check=False
        ).stdout.strip()
        if not subject.startswith("evolve:") and ahead.isdigit() and int(ahead) > 0:
            subject = "evolve: " + subject
        # Only a commit the proposal actually wrote. A branch cut from main
        # carries main's last subject, and taking that as the hypothesis does
        # not merely read oddly in `lrd evolution list`: the hypothesis is
        # handed to the judge as the claim under test, so an experiment that
        # had not yet proposed anything would be judged against whatever the
        # operator last committed. Seen live — a branch reported its
        # hypothesis as "instance: persona and skills", which was a setup
        # commit of mine.
        if subject.startswith("evolve:") and not exp.hypothesis:
            exp.hypothesis = subject.removeprefix("evolve:").strip()
            save_experiments(self.data_path, experiments)
            return

        # No `evolve:` commit means the proposal produced nothing — the task
        # can still report success, and did: two branches in a campaign run
        # carried only the genesis history while their experiments sat live
        # and took traffic. An experiment identical to its base cannot show an
        # effect, so every goal routed to it is a goal the real experiments do
        # not get, and its "baseline" arm dilutes theirs. Retire it now rather
        # than at the age limit.
        if not exp.hypothesis:
            from lrd.capabilities.evolution import kill_experiment

            kill_experiment(self.data_path, exp, "proposal produced no commit on the branch")
            from lrd.core.console import console

            console.print(f"  [warn]⌁ retired {name}: the proposal committed nothing[/warn]")

    def _next_scope(self: AgentDaemon) -> str:
        """`inv` and `dom` in turn when `evolution_scopes` is on, else ""."""
        if not self.config.evolution_scopes:
            return ""
        from lrd.core import runlog

        proposed = len(runlog.read(self.data_path, "proposal_scope"))
        scope = ("inv", "dom")[proposed % 2]
        runlog.append(self.data_path, "proposal_scope", "", scope=scope)
        return scope

    async def _record_arm(
        self: AgentDaemon,
        task: Task,
        harness: str,
        result: ExecutorResult,
        evaluation: Evaluation | None,
    ) -> None:
        """Count one experiment arm of a paired run.

        Deliberately thin. It accrues evidence and does nothing else: no
        learnings, no follow-up goals, no memory writes. An experiment arm is
        a measurement of the harness, not a second attempt at the work, and
        letting it write to memory would let a branch under test change the
        instance that is testing it.

        `quality` is carried from the baseline's evaluation so both sides of
        the pair are scored by the same call; it is recorded and not read —
        see `Watch.regressed`.
        """
        from lrd.capabilities.evolution import record_goal_outcome

        gate = result.metadata.get("gate") or {}
        # A dream's arm is counted in the run log only: the experiments'
        # aggregates read any unknown name as a baseline goal
        async with self._harness_lock:
            if not harness.startswith("memory:"):
                record_goal_outcome(
                    self.data_path,
                    harness,
                    score=evaluation.quality if evaluation else 0.0,
                    success=result.is_success(),
                    verified=verified(result),
                    usage=result.metadata.get("usage") or {},
                )
        self._audit.log(
            "paired_arm",
            task.task_id,
            harness=harness,
            verified=bool(gate.get("passed")),
            tool_calls=int((result.metadata.get("usage") or {}).get("tool_calls") or 0),
            harness_sha=result.metadata.get("harness_sha", ""),
        )

    async def _maybe_close_trial(self: AgentDaemon) -> None:
        """Merge or discard the dream under trial once its pairs are in.

        The same paired statistic the harness gate reads, and a rule fixed in
        advance (`maintenance.decide_trial`) — no judge. A dream is a change to
        what every run is told, which is exactly what a harness change is, and
        it gets the same kind of evidence.
        """
        from lrd.capabilities.evolution import paired_effect
        from lrd.capabilities.maintenance import close_trial, decide_trial, load_trial
        from lrd.core.console import console

        trial = load_trial(self.data_path)
        if trial is None:
            return
        decision = decide_trial(paired_effect(self.data_path, trial.name), trial.pairs)
        if decision is None:
            return
        verdict, reason = decision
        async with self._memory_lock:
            closed = close_trial(self.data_path, verdict, reason)
        if closed.success:
            mark = "ok" if closed.value == "merged" else "warn"
            console.print(f"  [{mark}]⇡ dream {closed.value}: {reason}[/{mark}]")
        else:
            self._degraded("close the memory trial", RuntimeError(closed.error or ""))

    def _maybe_queue_evolution(self: AgentDaemon) -> None:
        """Queue an evolution proposal as an ordinary goal on its cadence.

        This is the only path that changes the harness (persona, skills,
        config): a proposal branch, exercised by live traffic, judged for
        merge. Nothing edits the harness on main directly.
        """
        if not (self.config.enable_evolution and self._bbs and self._agent):
            return
        processed = self._goals_processed
        every = self.config.evolution_every
        due = bool(every) and processed - self._last_evolution_goal >= every
        if not processed or not every or not (due or self._slot_freed):
            return
        self._last_evolution_goal = processed
        self._slot_freed = False

        from datetime import UTC, datetime

        from lrd.capabilities.evolution import (
            EVOLUTION_MAX_BRANCHES,
            EVOLUTION_SOURCE_PREFIX,
            build_proposal_goal,
            harness_is_tracked,
            load_experiments,
        )
        from lrd.runtime import replay

        if not harness_is_tracked(self.data_path):
            # Said once. Evolution is configured on, the cadence is firing and
            # nothing is happening — an operator watching goals go by has no
            # way to tell that from a proposer that keeps deciding there is
            # nothing to propose.
            if not self._warned_untracked:
                self._warned_untracked = True
                from lrd.core.console import warn

                warn(
                    "evolution is enabled but this instance is not a git repo with "
                    f"agent.md and skills/ tracked ({self.data_path}) — no proposal "
                    "can be made. `git init` the instance and commit them, or set "
                    "daemon.enable_evolution: false."
                )
            return
        if len(load_experiments(self.data_path)) >= EVOLUTION_MAX_BRANCHES:
            return  # at the branch limit; wait for merges/kills

        name = f"auto-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}"
        try:
            self._bbs.publish_task(
                goal=build_proposal_goal(
                    self.data_path,
                    name,
                    decisions=replay.report(self.data_path, weights=self._weights()),
                    survey=self._survey_for_proposal(),
                    scope=self._next_scope(),
                ),
                submitter_id=self._agent.name,
                submitter_fingerprint=self._agent.fingerprint,
                # Not "low". A proposal is rare, bounded by the branch limit,
                # and *about* the work currently being done — arriving after
                # the backlog it was meant to improve makes it worthless. It
                # was queued low, and with thirty tickets ahead it never ran.
                priority="high",
                source=f"{EVOLUTION_SOURCE_PREFIX}{name}",
                executor=self.config.evolution_executor,
                # The cheapest gate there is, ahead of replay: a harness the
                # executor would not load — a skill dropped for a missing
                # description, a persona that does not parse — passes every
                # later gate as "no effect". As the verifier, its complaint
                # goes back to the proposer and buys it a retry.
                verifier=f"lrd evolution check {name}",
            )
            from lrd.core.console import console

            console.print(f"  [accent]⑂ evolution proposal queued: {name}[/accent]")
        except Exception as e:
            # Swallowed so a bad prompt cannot stop the daemon — but recorded,
            # because the only symptom otherwise is evolution quietly never
            # happening, which looks exactly like "no proposal was worth making"
            self._audit.log("evolution_proposal_failed", name, error=f"{type(e).__name__}: {e}")
            print(f"  Warning: Could not queue evolution proposal: {e}")

    async def _maybe_review_evolution(self: AgentDaemon) -> None:
        """Review ripe experiments: expire, gate mechanically, then judge.

        Verdicts: merge (into the harness, under locks), kill (with the
        reasoning preserved as an evolve: decision event), or continue
        (re-review after EVOLUTION_MIN_GOALS more routed goals).
        """
        if not self.config.enable_evolution:
            return

        from lrd.capabilities import evolution as evo
        from lrd.core.console import console

        # A merge is not final until traffic agrees: undo the ones that made
        # the harness worse before considering anything new
        async with self._harness_lock, self._memory_lock:
            retired = evo.review_watches(self.data_path)
        for name, verdict, detail in retired:
            self._audit.log("evolution_watch", name, verdict=verdict, detail=detail)
            if verdict == "reverted":
                console.print(
                    f"  [failure]↩ evolution reverted: {name}[/failure] [dim]({detail})[/dim]"
                )
            elif verdict == "confirmed":
                console.print(f"  [ok]✓ evolution confirmed: {name}[/ok] [dim]({detail})[/dim]")
            else:
                from lrd.core.console import warn

                warn(f"could not revert {name}: {detail}")

        experiments = evo.load_experiments(self.data_path)
        if not experiments:
            return
        root = evo.instance_root(self.data_path)
        if root is None:
            return
        try:
            await self._review_each(experiments, root)
        finally:
            # A slot that frees up is filled now, not at the next cadence
            # tick: waiting fifteen goals after a verdict was up to half an
            # hour per cycle of an instance with nothing under test.
            if set(experiments) - set(evo.load_experiments(self.data_path)):
                self._slot_freed = True

    async def _retire(self: AgentDaemon, exp: Any, reason: str, line: str) -> None:
        """Kill an experiment under the harness and memory locks, and say so.

        Every way out of review that is not a merge ends here — expiry, the
        framework boundary, replay, an empty diff, futility, the judge — so
        the locking and the record are written once.
        """
        from lrd.capabilities import evolution as evo
        from lrd.core.console import console

        async with self._harness_lock, self._memory_lock:
            evo.kill_experiment(self.data_path, exp, reason)
        if line:
            console.print(f"  {line}")

    async def _review_each(self: AgentDaemon, experiments: dict[str, Any], root: Path) -> None:
        """One review pass over the live experiments (see `_maybe_review_evolution`)."""
        from lrd.capabilities import evolution as evo
        from lrd.core.console import console
        from lrd.runtime import replay

        for exp in list(experiments.values()):
            try:
                if exp.is_expired():
                    await self._retire(
                        exp,
                        f"expired: exceeded {evo.EVOLUTION_MAX_AGE_DAYS}-day limit "
                        f"({exp.goals} goals exercised)",
                        f"[warn]⌛ evolution expired: {exp.name}[/warn]",
                    )
                    continue

                # Mechanical gates run as soon as there is a diff to judge,
                # not once the canary has filled. They cost arithmetic, and
                # routing live traffic through a branch they can already
                # reject is the expensive mistake: on one run a third of every
                # canary goal went to policies replay killed the moment it was
                # finally asked. Canary traffic is the scarcest thing in the
                # loop — it is what the judge needs — so spending it on a
                # branch that cannot be merged starves the ones that can.
                #
                # An empty diff is not an empty experiment yet: the proposal
                # runs as an ordinary goal and has not necessarily finished.
                # That check stays behind `is_reviewable`, where having seen
                # traffic means the proposal has had its chance.
                changed = evo.changed_paths(root, exp)
                detail = ""
                if changed:
                    violations = evo.immutable_base_violations(
                        changed, evo.allowed_harness_paths(root, self.data_path)
                    )
                    if violations:
                        await self._retire(
                            exp,
                            f"immutable base violated: touched {', '.join(violations[:5])}",
                            f"[failure]⛔ evolution killed (immutable base): {exp.name}[/failure]",
                        )
                        continue

                    passed, detail = replay.gate_policy(
                        Path(exp.worktree) / self.data_path.name,
                        self.data_path,
                        weights=self._weights(),
                    )
                    if not passed:
                        self._audit.log("policy_replay", exp.name, passed=False, detail=detail)
                        await self._retire(
                            exp,
                            f"replay gate: {detail}",
                            f"[failure]⛔ evolution killed (replay): {exp.name}[/failure]",
                        )
                        continue

                if not exp.is_reviewable():
                    continue

                if not changed:
                    await self._retire(
                        exp,
                        "empty experiment: no changes proposed",
                        f"[dim]∅ evolution killed (empty): {exp.name}[/dim]",
                    )
                    continue

                # Settled without a judge when more pairs cannot change the
                # answer: holding the only slot is the expensive outcome.
                reason = evo.futile(evo.paired_effect(self.data_path, exp.name))
                if reason:
                    self._audit.log("evolution_futile", exp.name, detail=reason)
                    await self._retire(
                        exp, reason, f"[warn]⌁ evolution stopped (futile): {exp.name}[/warn]"
                    )
                    continue

                replay_detail = ""
                if detail != "no policy change":
                    self._audit.log("policy_replay", exp.name, passed=True, detail=detail)
                    console.print(f"  [dim]↺ {detail}[/dim]")
                    replay_detail = detail

                # LLM-judged merge decision, with the replay verdict in hand:
                # it is the strongest evidence available and it used to be
                # computed here and then dropped on the floor.
                answer = await self._run_judge(
                    evo.build_review_prompt(
                        root, exp, replay=replay_detail, data_path=self.data_path
                    ),
                    exp.name,
                )
                verdict, reasoning, confidence = evo.parse_verdict(answer)
                if reasoning == "judge output unparseable":
                    from lrd.core.console import warn as _warn

                    _warn(f"evolution judge output unparseable for {exp.name}: {answer[:160]!r}")
                verdict_style = {"merge": "ok", "kill": "failure"}.get(verdict, "warn")
                console.print(
                    f"  [accent]⚖ {exp.name}:[/accent] [{verdict_style}]{verdict}[/{verdict_style}]"
                    f" [dim]({confidence:.2f})[/dim]"
                )
                self._audit.log(
                    "evolution_verdict",
                    "",
                    experiment=exp.name,
                    verdict=verdict,
                    confidence=confidence,
                    reasoning=reasoning[:300],
                    stats=exp.stats(),
                )

                if verdict == "merge" and not self.config.evolution_auto_merge:
                    # Human gate: record the verdict, change nothing
                    async with self._harness_lock, self._memory_lock:
                        evo.set_pending_verdict(self.data_path, exp.name, "merge", reasoning)
                        evo.record_decision(
                            self.data_path,
                            exp.name,
                            exp.branch,
                            exp.hypothesis,
                            "pending",
                            reasoning,
                            exp.stats(),
                        )
                    console.print(
                        f"  [warn]⏸ merge awaiting approval: {exp.name}[/warn] "
                        f"[dim](lrd evolution merge {exp.name})[/dim]"
                    )
                elif verdict == "merge":
                    async with self._harness_lock, self._memory_lock:
                        merge_result = evo.merge_experiment(self.data_path, exp, reasoning)
                        if not merge_result.success:
                            evo.kill_experiment(
                                self.data_path, exp, f"merge failed: {merge_result.error}"
                            )
                    if merge_result.success:
                        self._reload_agent()
                        console.print(f"  [ok]⇡ evolution merged: {exp.name}[/ok]")
                elif verdict == "kill":
                    await self._retire(exp, reasoning or "judged not beneficial", "")
                else:  # continue — still a recorded decision (why not yet)
                    async with self._harness_lock, self._memory_lock:
                        evo.record_decision(
                            self.data_path,
                            exp.name,
                            exp.branch,
                            exp.hypothesis,
                            "continue",
                            reasoning or "insufficient evidence",
                            exp.stats(),
                        )
                        current = evo.load_experiments(self.data_path)
                        if exp.name in current:
                            current[exp.name].next_review_goals = (
                                exp.goals + evo.EVOLUTION_MIN_GOALS
                            )
                            evo.save_experiments(self.data_path, current)
            except Exception as error:
                self._degraded(f"review experiment {exp.name}", error)
