"""Profiles raced or escalated through on one goal, and how a winner is chosen.

A mixin of `AgentDaemon`, split out of `runtime/daemon.py` unchanged: its
methods are typed `self: AgentDaemon` and see the whole daemon.
"""

from __future__ import annotations

import asyncio
import random
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lrd.engine.base import ExecutorResult
    from lrd.federation.bbs import Task

if TYPE_CHECKING:
    from lrd.runtime.daemon import AgentDaemon


class CompetitionMixin:
    """Profiles raced or escalated through on one goal, and how a winner is chosen."""

    def _competitors(self: AgentDaemon, task: Task) -> list[str]:
        """Profiles racing this goal, as the policy decides — then validated.

        The policy proposes; this validates. An unknown profile, a duplicate
        or an over-long list cannot reach execution, so a bad policy costs a
        bad choice and never a broken run.
        """
        if len(self._pool) < 2:
            return []
        self._decided += 1
        chosen: list[str] = self._policy.decide(
            "competitors",
            {
                "goal": task.goal,
                "kind": task.kind,
                "profiles": self._pool.names(),
                "requested": list(task.compete or []),
                # Replay needs this: "do not race" means "run the default
                # alone", which is only scorable if that profile was recorded
                "default_profile": self._pool.default,
                "max_compete": self.config.max_compete,
            },
            validate=self._valid_competitors,
            task_id=task.task_id,
        )
        # The policy answered "who should do this". Whether to *also* buy
        # evidence is the framework's call, and it overrides the answer — but
        # never a race the submitter asked for by name, which is an
        # instruction rather than a preference.
        if task.compete:
            return chosen
        return self._explore_race() or chosen

    def _explore_race(self: AgentDaemon) -> list[str]:
        """Occasionally race the whole pool, whatever the policy wanted.

        This is deliberately out of a policy's reach. A policy is scored on
        episodes that exist only because the agent once raced profiles it had
        no immediate reason to race; a policy that stops doing that scores
        better at once, and then records nothing, so nothing can ever be
        scored again. The highest-scoring policy available is the one that
        ends the loop — which the replay gate would cheerfully promote.

        Racing the pool *whole* is what makes the evidence worth having: with
        every profile's outcome recorded, every subset of them is scorable,
        so any future policy's choice can be replayed on this episode. A
        rotating pair buys two runs and leaves most choices unmeasurable.

        `max_compete` still bounds the bill. A pool wider than the cap gets a
        sliding window of that width rather than a truncation, so no profile
        is starved of evidence — and the default profile is always in it,
        because "no race" replays as "the default ran alone" and an episode
        without it cannot score that. Losing the incumbent's own choice is a
        silent way to throw evidence away.

        Returns:
            Profiles to race, or [] when this is not an exploring decision.
        """
        every = self.config.explore_every
        profiles = self._pool.names()
        if every <= 0 or len(profiles) < 2 or self._decided % every:
            return []
        width = max(2, min(self.config.max_compete or len(profiles), len(profiles)))
        if width >= len(profiles):
            return profiles
        start = (self._decided // every) % len(profiles)
        window = [profiles[(start + step) % len(profiles)] for step in range(width)]
        if (default := self._pool.default) in profiles and default not in window:
            window[-1] = default
        return window

    def _attempt_plan(self: AgentDaemon, task: Task, profile: str) -> list[str]:
        """The ordered profiles to try for this task, as the policy sees it.

        The only decision point whose context carries state that changes —
        an attempt failed, and the plan says who takes the next one. Empty
        keeps the old behaviour: the same profile, retried with feedback.
        """
        if len(self._pool) < 2:
            return []
        chosen: list[str] = self._policy.decide(
            "attempts",
            {
                "goal": task.goal,
                "kind": task.kind,
                "profiles": self._pool.names(),
                "default_profile": profile,
                "max_attempts": self.config.max_gate_retries + 1,
            },
            validate=self._valid_plan,
            task_id=task.task_id,
        )
        return chosen

    def _valid_plan(self: AgentDaemon, choice: Any) -> list[str] | None:
        """A plan must be profiles that exist; anything else is not a plan."""
        if not isinstance(choice, list):
            return None
        names = [str(name) for name in choice if str(name) in self._pool]
        return names if len(names) == len(choice) else None

    def _valid_competitors(self: AgentDaemon, choice: Any) -> list[str] | None:
        """Coerce a policy's answer into profiles that can actually run it.

        The list means what it says: several profiles race, **one profile runs
        it alone**, none lets the executor policy decide. Collapsing a single
        choice to "no race" would make the most valuable decision — which
        executor suits this goal — impossible to express, even though it is
        exactly the one replay can score.
        """
        if not isinstance(choice, list):
            return None
        seen: list[str] = []
        for name in choice:
            if not isinstance(name, str):
                return None
            resolved = self._pool.resolve(name)
            if resolved in self._pool and resolved not in seen:
                seen.append(resolved)
        return seen[: self.config.max_compete]

    async def _run_tournament(
        self: AgentDaemon,
        task: Task,
        base_prompt: str,
        add_dirs: list[str],
        competitors: list[str],
        skills_src: Path | None = None,
    ) -> tuple[ExecutorResult, Path, str, str, str]:
        """Run one goal on several executors; a judge elects the winner.

        Each competitor gets its own worktree and branch (``lrd/<task>-<profile>``)
        and passes through the same gate, so a candidate that fails its verifier
        loses on the evidence. Losing branches are kept: they are what the
        verdict was made from.

        Returns:
            The winner's (result, work_dir, branch, base_sha, profile).
        """
        from lrd.core.console import console, escape

        console.print(f"  [accent]⚔ tournament: {', '.join(competitors)}[/accent]")

        async def run_one(profile: str) -> dict[str, Any]:
            work_dir, branch, base_sha = self._task_workspace(task, suffix=profile)
            shell = self._has_shell(task, None, profile)
            prompt = base_prompt + (self._branch_instruction(branch) if branch and shell else "")
            result = await self._execute_with_gate(
                task, work_dir, prompt, add_dirs, profile, skills_src=skills_src
            )
            # Judge on what was delivered, not on what the run claims: check
            # the branch and count tool calls before the candidate is presented
            if branch:
                self._check_deliverable(task, result, work_dir, branch, base_sha)
            if result.output:
                steps = self._pool.get(profile).parse_transcript(result.output)
                self._record_step_counts(result, steps)
            return {
                "profile": profile,
                "result": result,
                "work_dir": work_dir,
                "branch": branch,
                "base_sha": base_sha,
                "evidence": self._deliverable_evidence(work_dir, base_sha) if branch else "",
            }

        candidates, abandoned = await self._settle_tournament(task, competitors, run_one)

        winner, reasoning = await self._judge_tournament(task, candidates)
        chosen = next(c for c in candidates if c["profile"] == winner)

        total_cost = sum(
            float((c["result"].metadata.get("usage") or {}).get("cost_usd") or 0)
            for c in candidates
        )
        summary = [
            {
                "profile": c["profile"],
                # The adapter's own name, so usage aggregates with non-raced runs
                "executor": self._pool.get(c["profile"]).name,
                "outcome": c["result"].outcome,
                "branch": c["branch"],
                "usage": c["result"].metadata.get("usage") or {},
            }
            for c in candidates
        ]
        # Abandoned profiles are reported but kept out of `candidates`, which
        # is what replay reads. A run that was killed mid-flight did not fail —
        # it was never observed, and scoring it as a failure would make every
        # policy that picks it look terrible on evidence that does not exist.
        chosen["result"].metadata["tournament"] = {
            "winner": winner,
            "reasoning": reasoning,
            "candidates": summary,
            "abandoned": abandoned,
            "total_cost_usd": round(total_cost, 6),
        }
        self._audit.log(
            "tournament",
            task.task_id,
            winner=winner,
            reasoning=reasoning[:300],
            candidates=summary,
            abandoned=abandoned,
            total_cost_usd=round(total_cost, 6),
        )
        console.print(
            f"  [ok]⚔ winner: {escape(winner)}[/ok] "
            f"[dim](${total_cost:.3f} across {len(candidates)})[/dim]"
        )
        return (
            chosen["result"],
            chosen["work_dir"],
            chosen["branch"],
            chosen["base_sha"],
            chosen["profile"],
        )

    async def _settle_tournament(
        self: AgentDaemon,
        task: Task,
        competitors: list[str],
        run_one: Any,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Run the competitors, and decide how long to keep running them.

        Default: run them all and judge the results, which is what makes the
        tape worth having — every option observed, every counterfactual
        scorable for free.

        With ``race_to_first`` and a verifier, the first competitor through the
        gate wins and the others are killed. The verifier is the quality bar,
        so a slower run that would also have passed adds nothing this task
        needs — it only adds evidence, which is the trade the operator is
        making.

        Returns:
            (observed candidates, profiles abandoned unobserved)
        """
        if not (self.config.race_to_first and task.verifier) or len(competitors) < 2:
            return list(await asyncio.gather(*(run_one(p) for p in competitors))), []

        from lrd.core.console import console

        running = {asyncio.ensure_future(run_one(p)): p for p in competitors}
        observed: list[dict[str, Any]] = []
        while running:
            done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            for finished in done:
                running.pop(finished)
                observed.append(finished.result())
            if any(c["result"].outcome == "success" for c in observed) and running:
                abandoned = sorted(running.values())
                for pending in running:
                    pending.cancel()
                await asyncio.gather(*running, return_exceptions=True)
                console.print(
                    f"  [dim]⚔ abandoned {', '.join(abandoned)} — "
                    f"{observed[-1]['profile']} already cleared the gate[/dim]"
                )
                return observed, abandoned
        return observed, []

    async def _judge_tournament(
        self: AgentDaemon, task: Task, candidates: list[dict[str, Any]]
    ) -> tuple[str, str]:
        """Ask the judge which candidate won; fall back to the best-delivering one."""
        from lrd.core.utils import extract_json
        from lrd.templates import load_prompt

        # Shuffled, because position bias is real and this order is not.
        # `candidates` follows the config/policy list, so without this the
        # same profile occupies the first slot in every race for the life of
        # the instance and collects the judge's first-position preference as
        # a standing advantage. The winner is matched back by name below, so
        # order carries no meaning for anything but the judge. This turns a
        # systematic bias into noise that averages out across races.
        blocks = []
        for c in random.sample(candidates, len(candidates)):
            result = c["result"]
            usage = result.metadata.get("usage") or {}
            gate = result.metadata.get("gate")
            cost = usage.get("cost_usd")
            blocks.append(
                f"### {c['profile']}\n"
                f"- outcome: {result.outcome}\n"
                f"- gate: {'passed' if gate and gate.get('passed') else ('FAILED' if gate else 'none')}\n"
                # Cost is the comparable number: raw input_tokens excludes cache
                # reads, so it understates work for cache-using executors
                f"- cost: {f'${float(cost):.4f}' if cost is not None else 'unknown (this executor reports none)'}"
                f" · output tokens: {usage.get('output_tokens', '?')}"
                f" · tool calls: {usage.get('tool_calls', '?')}\n"
                f"- delivered: {'no — branch has no commits' if result.metadata.get('deliverable') == 'no_commits' else 'yes'}\n"
                f"- summary: {result.summary[:600]}\n"
                f"- deliverable:\n{c['evidence'][:1500] or '(no branch)'}\n"
            )

        fallback = self._fallback_winner(candidates)
        try:
            answer = await self._run_judge(
                load_prompt(
                    "tournament",
                    _data_path=self.data_path,
                    goal=task.goal,
                    candidates="\n".join(blocks),
                ),
                f"tournament-{task.task_id}",
            )
            data = extract_json(answer) or {}
            winner = str(data.get("winner", "")).strip()
            names = [c["profile"] for c in candidates]
            if winner in names:
                return winner, str(data.get("reasoning", ""))[:500]
        except Exception as e:
            from lrd.core.console import warn

            warn(f"tournament judge failed: {e}")

        return fallback, "judge unavailable or unusable; picked the best-delivering candidate"

    @staticmethod
    def _fallback_winner(candidates: list[dict[str, Any]]) -> str:
        """Best objective candidate when the judge is unusable.

        Delivery first. The tiebreak is cost only when *every* candidate
        reports it — cost is executor-reported, and a local model reports
        none or zero, so treating a missing figure as free would hand the
        race to whichever executor happens to be the quietest about usage.
        Otherwise the tiebreak is output tokens, which everyone reports.
        """
        usages = [c["result"].metadata.get("usage") or {} for c in candidates]
        comparable_cost = all(u.get("cost_usd") is not None for u in usages)

        def rank(c: dict[str, Any]) -> tuple[int, float]:
            result = c["result"]
            gate = result.metadata.get("gate")
            delivered = result.is_success() and result.metadata.get("deliverable") != "no_commits"
            gate_ok = gate is None or gate.get("passed", False)
            usage = result.metadata.get("usage") or {}
            key = usage.get("cost_usd") if comparable_cost else usage.get("output_tokens")
            return (0 if (delivered and gate_ok) else 1, float(key or 0))

        return str(min(candidates, key=rank)["profile"])
