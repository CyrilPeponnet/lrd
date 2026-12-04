"""Which executor runs a task, under what confinement, with which tools — and the judge.

A mixin of `AgentDaemon`, split out of `runtime/daemon.py` unchanged: its
methods are typed `self: AgentDaemon` and see the whole daemon.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lrd.engine.base import Executor
    from lrd.engine.evaluator import Evaluator
    from lrd.federation.bbs import Task

if TYPE_CHECKING:
    from lrd.runtime.daemon import AgentDaemon


class ExecutorsMixin:
    """Which executor runs a task, under what confinement, with which tools — and the judge."""

    @staticmethod
    def _tool_policy_applies(task: Task) -> bool:
        """Does the harness's tool policy govern this run?

        It describes how the instance does its *work*. Its own system work —
        writing an evolution proposal, dreaming, repairing the
        framework — needs to read and write files whatever the work's tools
        are. Applied to everything, an instance whose work tools were "the
        service's operations only" would have no file tools at the one moment
        it tries to improve itself: it could diagnose a defect and never write
        the branch that fixes it.
        """
        from lrd.capabilities.evolution import parse_evolution_source
        from lrd.capabilities.maintenance import parse_maintenance_source

        return not (
            parse_evolution_source(task.source)
            or parse_maintenance_source(task.source)
            or task.source.startswith(("repair:", "investigate:"))
        )

    def _harness_tool_args(self: AgentDaemon, profile: str, harness_data: Path | None) -> list[str]:
        """The tool policy a harness asks for, for the adapter behind `profile`."""
        from lrd.identity.agent import harness_tool_args

        spec = self._pool.profiles.get(self._pool.resolve(profile))
        adapter = getattr(spec, "adapter", "") or ""
        return harness_tool_args(harness_data or self.data_path, adapter) if adapter else []

    def _has_shell(
        self: AgentDaemon, task: Task, harness_data: Path | None, profile: str | None = None
    ) -> bool:
        """Whether this run's executor can run a command at all.

        Decides what the prompt asks for. A run whose tool policy removes the
        shell cannot commit or save a note, and telling it to anyway is not
        harmless: it keeps reaching for tools after the work is done.
        """
        from lrd.identity.agent import harness_has_shell

        if not self._tool_policy_applies(task):
            return True
        spec = self._pool.profiles.get(self._pool.resolve(profile))
        adapter = getattr(spec, "adapter", "") or ""
        return harness_has_shell(self._harness_tool_args(profile or "", harness_data), adapter)

    def _sandbox_for(self: AgentDaemon, task: Task) -> list[str] | None:
        """Which confinement this task's executor runs under.

        A repair task's worktree has to write the framework's `.git` to commit
        its branch; nothing else does, and the distinction is load-bearing.
        With one wrapper for both, the sandbox correctly refused every edit to
        the framework's files — the executor tried `chmod +w` and `xattr` and
        got nowhere — and then committed to the framework's `main` anyway,
        because `git commit` reads the index and writes `.git`, and never
        touches the working tree at all. Files protected, history not.

        `None` means "this pool's default wrapper", which is also what an
        unconfined instance gets, so the ordinary path is unchanged.
        """
        from lrd.capabilities.evolution import parse_evolution_source

        if task.source.startswith("repair:"):
            return getattr(self._pool, "sandbox_repair", None) or None
        if parse_evolution_source(task.source):
            return getattr(self._pool, "sandbox_evolution", None) or None
        return None

    def _executor_writables(
        self: AgentDaemon, for_repair: bool = False, for_evolution: bool = False
    ) -> list[str]:
        """Paths the executors themselves need to write, from their profiles.

        pi takes a lock inside `PI_CODING_AGENT_DIR` and Claude Code insists on
        `/tmp/claude-<uid>`; denying either kills the run before it starts.
        Reading them off the profiles keeps that off the operator's checklist.

        `for_repair` adds the framework's `.git`, which a repair task's
        worktree needs to commit its branch and which nothing else does.
        `for_evolution` adds the instance repository's, for the same reason:
        an evolution proposal commits its branch from a worktree of it.
        """

        paths = [str(Path(self.config.target_repo))] if self.config.target_repo else []
        for profile in self._pool.profiles.values():
            env = profile.config.get("env") or {}
            for key in ("PI_CODING_AGENT_DIR", "CLAUDE_CONFIG_DIR"):
                if value := env.get(key):
                    paths.append(str(value))
            if profile.adapter == "claude_code":
                paths += [str(Path("~/.claude").expanduser()), f"/tmp/claude-{os.getuid()}"]

        # A repair task's worktree lives under the data path, which is
        # writable — but `git commit` inside a worktree writes objects, refs
        # and worktree metadata into the **framework's** `.git`, which is
        # not. Without this a confined repair reaches the end of the work and
        # cannot record it, and the failure reads like an executor that did
        # nothing.
        #
        # Only `.git`. The checkout itself stays read-only, which is the whole
        # reason to confine a self-repairing instance: an executor that can
        # edit the framework in place does, instead of reporting it, and then
        # there is nothing left for triage to find.
        if for_repair and self.config.enable_self_repair:
            framework = self._framework_checkout()
            if framework is not None:
                paths.append(str(framework / ".git"))
        # Same shape, other repository. An ordinary task must not have it: a
        # commit to the instance's main changes the harness with no gate.
        if for_evolution and self.config.enable_evolution:
            from lrd.capabilities.evolution import instance_root

            root = instance_root(self.data_path)
            if root is not None:
                paths.append(str(root / ".git"))
        return paths

    async def _select_executor(self: AgentDaemon, task: Task) -> str:
        """Which profile runs this task.

        Precedence: the task's own choice, then the configured policy
        (repo detection or an LLM pick), then the default profile.
        """
        from lrd.engine import selection

        if task.executor and task.executor in self._pool:
            return task.executor
        if len(self._pool) == 1:
            return self._pool.default

        policy = self.config.executor_policy
        if policy == "detect":
            detected = selection.detect_profile(self.config.target_repo, self._pool)
            if detected:
                return detected
        elif policy == "llm":
            try:
                answer = await self._run_judge(
                    selection.build_selection_prompt(task.goal, self._pool, task.context),
                    f"select-{task.task_id}",
                )
                chosen = selection.parse_selection(answer, self._pool)
                if chosen:
                    return chosen
            except Exception as e:
                from lrd.core.console import warn

                warn(f"executor selection failed, using default: {e}")

        return self._pool.default

    def _init_evaluator(self: AgentDaemon) -> Evaluator:
        """Initialize the evaluator (lazy).

        Uses ExecutorEvaluator which invokes the executor for evaluation.
        This keeps the architecture consistent - all LLM work flows through executors.
        """
        if self._evaluator is None:
            from lrd.engine.evaluator import ExecutorEvaluator

            # Hand it a pooled executor: configuring a model in one place
            # means the evaluator can't silently inherit the task's model
            evaluator: Evaluator = ExecutorEvaluator(
                executor=self._pool.get(self.config.evaluator or None)
            )
            self._evaluator = evaluator
            return evaluator
        return self._evaluator

    def _sandbox_refuses(self: AgentDaemon) -> str:
        """Ask the wrapper to run `true`, before asking it to run any work.

        A sandbox runtime that will not accept its settings refuses **every**
        command identically, and the daemon's banner has already said
        confinement is on — so the run looks like a confined executor doing as
        it was told, which is the one failure an operator cannot diagnose.
        Measured: `srt` 0.0.77 requires `network.deniedDomains` and
        `filesystem.denyWrite` to be present, a config without them was
        rejected, and every probe came back with the same unreadable error.

        This validates nothing about the settings — LRD deliberately does not,
        and the runtime's own complaint is better than one invented here. It
        asks the runtime whether it will run at all, once, and hands its
        answer back verbatim.
        """
        argv = list(getattr(self._pool, "sandbox", []) or [])
        if not argv:
            return ""

        import shlex

        from lrd.core.process import run_command

        result = run_command(shlex.join([*argv, "true"]), timeout=60)
        if result.success:
            return ""
        return (
            f"Error: the sandbox wrapper refused to start.\n\n"
            f"  {' '.join(argv)} true\n\n"
            f"{result.output.strip()[:1500]}\n\n"
            "Every executor would have failed this way, identically, and the "
            "banner would still have said confinement was on. Fix the settings "
            "or set daemon.sandbox.enabled: false."
        )

    def _framework_checkout(self: AgentDaemon) -> Path | None:
        """The framework source this instance may repair, if it has one."""
        if not self.config.enable_self_repair:
            return None
        if self.config.framework_repo:
            named = Path(self.config.framework_repo).expanduser()
            return (
                named if (named / "lrd").exists() or (named / "pyproject.toml").exists() else None
            )
        # `lrd create` lays the framework down as a git subtree beside `data`.
        subtree = self.data_path.parent / "lrd"
        return self.data_path.parent if subtree.exists() else None

    def _stage_skills(
        self: AgentDaemon,
        executor: Executor,
        task_id: str,
        skills_src: Path | None,
    ) -> Path | None:
        """Expose the skills this run may use where the harness will find them.

        Withheld skills are recorded rather than dropped silently: an operator
        wondering why the agent ignored a skill needs to see the missing
        capability, not guess at it.

        Args:
            executor: The adapter about to run — it declares its layout.
            task_id: Identifies the stage directory.
            skills_src: Skills directory (an experiment's, when routed).

        Returns:
            The stage root to grant the run, or None when there is nothing to
            stage or the harness cannot discover skills natively.
        """
        layout = executor.skills_layout
        src = skills_src or (self.data_path / "skills")
        if not layout or not src.exists():
            return None

        from lrd.capabilities.skills import load_skills, stage_skills, usable_skills

        usable, withheld = usable_skills(load_skills(src, level=1), self._declared)
        for skill, missing in withheld:
            self._audit.log("skill_withheld", task_id, skill=skill.name, missing=missing)
        if not usable:
            return None

        stage = self.data_path / "workspace" / "skills-stage" / task_id
        try:
            stage_skills(usable, stage, layout)
        except OSError as e:
            from lrd.core.console import warn

            warn(f"Could not stage skills: {e}")
            return None
        return stage

    def _declared_tokens(self: AgentDaemon) -> list[str]:
        """Capability tokens this instance asserts in its own card."""
        return [str(t) for t in (self.config.capabilities or [])]

    @property
    def _declared(self: AgentDaemon) -> list[str]:
        """Capability tokens taken at their word, not probed.

        Config supplies what probing cannot see; managing a repo is something
        the orchestrator knows about itself.
        """
        declared = list(self.config.capabilities)
        if self.config.target_repo:
            declared.append("repo")
        return declared

    def _weights(self: AgentDaemon) -> Any:
        """What this instance says a delivery, an hour and a token are worth.

        One place, because the gate and the record handed to a proposing agent
        must agree. When they did not, the agent optimised the defaults and was
        judged on the configuration.
        """
        from lrd.runtime import replay

        return replay.Weights(
            delivery_value=self.config.delivery_value,
            hour_value=self.config.hour_value,
            token_price=self.config.token_price,
        )

    async def _run_judge(self: AgentDaemon, prompt: str, name: str) -> str:
        """One single-turn LLM judgment, on the evaluator's profile.

        Shared by every decision an LLM makes outside a task: evolution
        verdicts, executor selection, tournament winners. Returns the raw
        answer — each caller parses what it asked for. The output is always
        persisted: a decision nobody can inspect is not auditable.
        """
        import tempfile
        from datetime import UTC, datetime

        from lrd.core.console import warn

        executor = self._pool.get(self.config.evaluator or None)
        with tempfile.TemporaryDirectory() as temp_dir:
            result = await executor.execute(
                goal=prompt,
                work_dir=Path(temp_dir),
                task_id=f"judge-{name}",
                system_prompt="You are a judge. Respond only with valid JSON.",
                max_turns=1,
                # A judge decides; it does not investigate. Left with tools, a
                # coding agent answers "why did this fail" by going to look —
                # and a filesystem search outlives the budget, so the judgment
                # never arrives. Every verdict in this loop is one turn over
                # facts already gathered.
                no_tools=True,
                timeout=300,
            )

        try:
            transcripts = self.data_path / "workspace" / "transcripts"
            transcripts.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
            (transcripts / f"judge-{name}-{stamp}.json").write_text(result.output or result.summary)
        except OSError:
            pass

        if result.metadata.get("error"):
            warn(
                f"judge run failed for {name}: {result.metadata['error']} — {result.summary[:160]}"
            )
        return result.summary or result.output
