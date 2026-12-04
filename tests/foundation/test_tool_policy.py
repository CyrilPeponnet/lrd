"""Tool policy is part of the harness, so evolution can change it.

The first measured improvement on this project was a tool-policy change: a
terminating `submit_answer`, −10.3% [−13.1, −7.6] over 40 paired tasks. The
instance had diagnosed the defect itself from its own runs — "issued the
identical call at least 5 more times, each time narrating that it was
stopping" — but tool policy lived in profile config, which an evolution
branch does not carry, so the only remedy open to it was a note to itself.

It now lives in agent.md, next to persona: the file a branch carries, the
diff the judge reads, and the harness each paired arm runs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest


class TestItLivesInAgentMd:
    def test_round_trip(self, tmp_path: Path) -> None:
        from lrd.identity.agent import create_agent, load_agent, save_agent

        a = create_agent(name="a-01", data_path=tmp_path)
        a.tools = {"pi": ["--no-builtin-tools", "-e", "/x/t.ts"]}
        save_agent(a, tmp_path / "agent.md")
        assert load_agent(tmp_path / "agent.md").tools == a.tools

    def test_a_malformed_policy_is_dropped_not_fatal(self, tmp_path: Path) -> None:
        """A branch that wrote nonsense here should lose its experiment, not
        stop the daemon starting."""
        from lrd.identity.agent import create_agent, load_agent, save_agent

        save_agent(create_agent(name="a-01", data_path=tmp_path), tmp_path / "agent.md")
        text = (tmp_path / "agent.md").read_text()
        (tmp_path / "agent.md").write_text(text.replace("---\n", "---\ntools: nonsense\n", 1))
        assert load_agent(tmp_path / "agent.md").tools == {}

    def test_absent_means_none(self, tmp_path: Path) -> None:
        from lrd.identity.agent import harness_tool_args

        assert harness_tool_args(tmp_path, "pi") == []


class TestEachArmRunsItsOwnPolicy:
    @pytest.fixture
    def setup(self, tmp_path: Path):
        from lrd.capabilities.evolution import Experiment, save_experiments
        from lrd.federation.bbs import BBS
        from lrd.identity.agent import create_agent, save_agent
        from lrd.runtime.daemon import AgentDaemon, DaemonConfig

        data = tmp_path / "data"
        data.mkdir(parents=True)
        base = create_agent(name="a-01", data_path=data)
        base.tools = {"pi": ["-e", "/tools/baseline.ts"]}
        save_agent(base, data / "agent.md")
        BBS(data, "a-01", base.fingerprint)

        wt = tmp_path / "wt" / "data"
        wt.mkdir(parents=True)
        arm = create_agent(name="a-01", data_path=wt)
        arm.tools = {"pi": ["-e", "/tools/terminating.ts"]}
        save_agent(arm, wt / "agent.md")
        save_experiments(
            data,
            {
                "term": Experiment(
                    name="term",
                    branch="evolve/term",
                    base_branch="main",
                    worktree=str(tmp_path / "wt"),
                    data_rel="data",
                    hypothesis="h",
                )
            },
        )

        daemon = AgentDaemon(
            data,
            DaemonConfig(
                executors={"base": {"adapter": "pi"}}, executor="base", enable_evolution=True
            ),
        )
        return daemon, data, wt

    def test_the_baseline_gets_the_live_policy(self, setup) -> None:
        daemon, data, _ = setup
        assert daemon._harness_tool_args("base", None) == ["-e", "/tools/baseline.ts"]

    def test_an_arm_gets_its_branch_policy(self, setup) -> None:
        daemon, _, wt = setup
        assert daemon._harness_tool_args("base", wt) == ["-e", "/tools/terminating.ts"]

    def test_a_judgement_gets_no_tools_whatever_the_policy(self) -> None:
        import asyncio
        from unittest.mock import patch

        from lrd.engine.executors.pi import PiExecutor

        seen: dict[str, Any] = {}

        async def fake(args, cwd, env=None, timeout=None):
            seen["argv"] = list(args)
            return b"", b"", 0, False

        with patch("lrd.engine.executors.pi.run_subprocess", fake):
            asyncio.run(
                PiExecutor().execute(
                    goal="g",
                    work_dir=Path("/tmp"),
                    task_id="t",
                    no_tools=True,
                    extra_args=["-e", "/x.ts"],
                )
            )
        assert "--no-tools" in seen["argv"] and "-e" not in seen["argv"]

    async def test_a_paired_run_hands_each_arm_its_own_policy(self, setup, tmp_path) -> None:
        """The property everything rests on: same task, different tool policy
        per arm, decided by the branch rather than by config."""
        from lrd.engine.base import ExecutorResult
        from lrd.federation.queue import Task

        daemon, data, _ = setup
        seen: list[list[str]] = []

        async def fake_execute(**kwargs):
            seen.append(list(kwargs.get("extra_args") or []))
            return ExecutorResult(task_id="t", outcome="success", summary="ok")

        executor = daemon._pool.get("base")
        executor.execute = AsyncMock(side_effect=fake_execute)
        daemon._pool.get = lambda *a, **k: executor  # both arms, one fake executor

        task = Task(
            task_id="t-1", submitter_id="a-01", submitter_fingerprint="f", goal="g", source="agent"
        )
        await daemon._run_paired(task, [], "base", None)

        assert sorted(seen) == sorted(
            [["-e", "/tools/baseline.ts"], ["-e", "/tools/terminating.ts"]]
        )


class TestAChangeTheArmNeverRunsIsCalledUnmeasured:
    """`config.yaml` is a path a branch may change, and the proposal prompt
    used to steer tool changes there — but executors are built once from the
    live config, so no arm ever ran its branch's copy. A tool change proposed
    there was compared against an identical harness: an A/A in disguise, read
    by a judge who believed it had tested something."""

    def _repo(self, tmp_path: Path, files: dict[str, str]):
        import subprocess

        from lrd.capabilities.evolution import Experiment

        root = tmp_path / "r"
        root.mkdir()
        run = lambda *a: subprocess.run(["git", *a], cwd=root, check=True, capture_output=True)
        run("init", "-q", "-b", "main")
        run("config", "user.email", "t@t")
        run("config", "user.name", "t")
        (root / "config.yaml").write_text("a: 1\n")
        (root / "agent.md").write_text("x\n")
        run("add", "-A")
        run("commit", "-qm", "base")
        run("checkout", "-qb", "evolve/x")
        for name, text in files.items():
            (root / name).write_text(text)
        run("add", "-A")
        run("commit", "-qm", "change")
        run("checkout", "-q", "main")
        return root, Experiment(
            name="x",
            branch="evolve/x",
            base_branch="main",
            worktree=str(root),
            data_rel=".",
            hypothesis="h",
        )

    def test_a_config_change_is_flagged(self, tmp_path: Path) -> None:
        from lrd.capabilities.evolution import _scope_note, unmeasured_changes

        root, exp = self._repo(tmp_path, {"config.yaml": "a: 2\n"})
        assert unmeasured_changes(root, exp) == ["config.yaml"]
        assert "does not run" in _scope_note(root, exp)

    def test_an_agent_md_tool_change_is_not(self, tmp_path: Path) -> None:
        from lrd.capabilities.evolution import _scope_note

        root, exp = self._repo(tmp_path, {"agent.md": "tools: {pi: [-e, t.ts]}\n"})
        assert _scope_note(root, exp) == ""


class TestAHarnessCanShipItsOwnTools:
    """The instance could change *which* tool it loads but never *what the
    tool does*, because tool code had to live outside the harness. With
    `{harness}`, the code ships inside it and a branch edits it like a skill."""

    def test_the_placeholder_expands_to_the_harness(self, tmp_path: Path) -> None:
        from lrd.identity.agent import create_agent, harness_tool_args, save_agent

        a = create_agent(name="a-01", data_path=tmp_path)
        a.tools = {"pi": ["-e", "{harness}/tools/x.ts"]}
        save_agent(a, tmp_path / "agent.md")
        assert harness_tool_args(tmp_path, "pi") == ["-e", f"{tmp_path.resolve()}/tools/x.ts"]

    def test_each_arm_resolves_its_own_copy(self, tmp_path: Path) -> None:
        """The baseline loads its tool; the branch loads the branch's edit."""
        from lrd.identity.agent import create_agent, harness_tool_args, save_agent

        for d in (tmp_path / "live", tmp_path / "branch"):
            d.mkdir()
            a = create_agent(name="a-01", data_path=d)
            a.tools = {"pi": ["-e", "{harness}/tools/x.ts"]}
            save_agent(a, d / "agent.md")
        assert harness_tool_args(tmp_path / "live", "pi")[1].startswith(
            str((tmp_path / "live").resolve())
        )
        assert harness_tool_args(tmp_path / "branch", "pi")[1].startswith(
            str((tmp_path / "branch").resolve())
        )


class TestThePolicyGovernsTheWorkNotTheSelfImprovement:
    """An instance whose work tools are 'the service's operations only' still
    needs file tools to write a proposal, dream over its memory or repair the
    framework. Applied to everything, the policy would leave it able to
    diagnose a defect and unable to write the branch that fixes it."""

    @pytest.mark.parametrize(
        "source,applies",
        [
            ("agent", True),
            ("webhook:github", True),
            ("evolution:auto-1", False),
            ("maintenance:dream", False),
            ("repair:self", False),
            ("investigate:self", False),
        ],
    )
    def test_who_is_governed(self, source: str, applies: bool) -> None:
        from lrd.federation.queue import Task
        from lrd.runtime.daemon import AgentDaemon

        task = Task(
            task_id="t", submitter_id="a", submitter_fingerprint="f", goal="g", source=source
        )
        assert AgentDaemon._tool_policy_applies(task) is applies
