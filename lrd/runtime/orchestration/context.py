"""What an executor is told: the system prompt built from persona, memory and skills.

A mixin of `AgentDaemon`, split out of `runtime/daemon.py` unchanged: its
methods are typed `self: AgentDaemon` and see the whole daemon.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lrd.federation.bbs import Task

if TYPE_CHECKING:
    from lrd.runtime.daemon import AgentDaemon


class ContextMixin:
    """What an executor is told: the system prompt built from persona, memory and skills."""

    def _build_system_prompt(
        self: AgentDaemon,
        task: Task,
        harness_data: Path | None = None,
        profile: str | None = None,
        memory_dir: Path | None = None,
    ) -> str:
        """Build system prompt via progressive disclosure.

        Memory comes in two tiers (docs/DESIGN.md, "Memory"): MEMORY.md
        verbatim, then the entries this goal retrieves. A harness with a shell
        can search for the rest; one without has only those two.

        When harness_data points at an evolution experiment's worktree, the
        persona and skills come from there. `memory_dir` replaces memory the
        same way, for the arm trying a dream; nothing else does.

        An evolution proposal is the exception: its goal already carries the
        decision record and the policy API, and it may only touch its own
        worktree. Handing it memory as well is not context, it is
        distraction — and specifically a list of *previous proposals that were
        killed*, which is what the first three autonomous attempts spent their
        whole budget reading before returning nothing at all.
        """
        from lrd.capabilities.evolution import parse_evolution_source
        from lrd.core.system_prompt import build_system_message

        if parse_evolution_source(task.source):
            return (
                "You are revising this agent's own configuration. Everything you "
                "need is in the task: the decision record, what each surface does, "
                "and the paths you may touch. Do not go looking for more."
            )

        parts = []

        # Layer 1+2: Core + Persona (experimental harness overrides when routed)
        agent = self._agent
        if harness_data:
            try:
                from lrd.identity.agent import load_agent

                agent = load_agent(harness_data / "agent.md")
            except Exception as error:
                # The arm now runs the live persona, so the pair compares the
                # baseline with itself — record it, or "no effect" is a lie.
                self._degraded(
                    "load the experiment's persona; this arm runs the live one",
                    error,
                    task.task_id,
                )
                agent = self._agent
        shell = self._has_shell(task, harness_data, profile)
        if agent:
            parts.append(build_system_message(agent, shell=shell))

        # Layer 3a: memory — the index verbatim, then the entries this goal
        # retrieves. The index first: it is the same for every run, so the
        # prompt prefix stays cacheable, and prefill is what LRD pays for.
        try:
            from lrd.capabilities.memory import index_in, retrieve_in, root

            base = memory_dir or root(self.data_path)
            index = index_in(base).strip()
            if index:
                parts.append(
                    "Memory (memory/MEMORY.md):\n"
                    + index
                    + (
                        "\n\nMore is under memory/ — search it with `lrd memory search "
                        "<words>` or grep before working something out from scratch."
                        if shell
                        else ""
                    )
                )
            relevant = retrieve_in(base, task.goal)
            if relevant:
                parts.append(
                    "Memory relevant to this goal:\n"
                    + "\n".join(f"- {e.text} ({e.file})" for e in relevant)
                )
            # Usage is a run-log event, never a write to memory: dreaming
            # forgets what no run was ever given or read. Main memory's only —
            # a trial arm's entries are not main's to keep alive.
            if memory_dir is None:
                self._audit.log(
                    "memory_used",
                    task.task_id,
                    injected=[f"{e.file}: {e.key}" for e in relevant],
                )
        except Exception as error:  # the run goes ahead without memory, on the record
            self._degraded("load memory; prompting without it", error, task.task_id)

        # Layer 3b: skills index — every skill this instance can actually run,
        # domain ones included. Harnesses that discover skills natively also
        # see them staged (see _stage_skills); this index is what reaches the
        # ones that cannot.
        try:
            from lrd.capabilities.skills import load_skills, usable_skills

            skills = load_skills((harness_data or self.data_path) / "skills", level=1)
            usable, _ = usable_skills(skills, self._declared)
            # Read through `lrd skills show`, which a run with no shell cannot
            if usable and shell:
                skill_list = "\n".join([f"- {s.name}: {s.description}" for s in usable])
                parts.append(
                    f"Skills (run 'lrd skills show <name>' for full content):\n{skill_list}"
                )
        except Exception as error:  # the run goes ahead without the skills index
            self._degraded("list skills; prompting without them", error, task.task_id)

        # Task-specific context from BBS
        if task.context:
            parts.append(f"Task context:\n{task.context}")

        return "\n\n".join(parts)
