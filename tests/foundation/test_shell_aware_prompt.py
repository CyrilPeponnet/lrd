"""A run with no shell is not told to commit or to save notes.

The core prompt asks every run to commit and to record what it learned with
`lrd memory`. An instance whose tool policy removed the shell found, reading
its own fifteen runs, that twelve kept calling tools after the answer was
recorded — and named the cause: it was still being told to do bookkeeping it
had no tool for.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lrd.identity.agent import harness_has_shell


class TestReadingTheFlags:
    @pytest.mark.parametrize(
        "args,adapter,expected",
        [
            ([], "pi", True),
            (["--no-builtin-tools", "-e", "/t.ts"], "pi", False),
            (["--no-tools"], "pi", False),
            (["--no-builtin-tools", "--tools", "read,bash"], "pi", True),
            (["--tools", "read,grep"], "pi", False),
            (["--exclude-tools=bash"], "pi", False),
            (["-e", "/t.ts"], "pi", True),
            ([], "claude_code", True),
            (["--disallowedTools", "Bash"], "claude_code", False),
            (["--tools", "Read", "Edit"], "claude_code", False),
            (["--tools", "Read,Bash"], "claude_code", True),
            (["--whatever"], "some_new_adapter", True),
        ],
    )
    def test_flags(self, args: list[str], adapter: str, expected: bool) -> None:
        assert harness_has_shell(args, adapter) is expected


class TestTheCorePrompt:
    def test_with_a_shell_it_documents_the_memory_cli(self) -> None:
        from lrd.core.system_prompt import get_core_prompt

        assert "lrd memory search" in get_core_prompt(shell=True)

    def test_without_one_it_does_not_and_keeps_the_verdict(self) -> None:
        from lrd.core.system_prompt import get_core_prompt

        text = get_core_prompt(shell=False)
        assert "lrd memory" not in text
        assert "lrd fleet" not in text
        assert "LRD-VERDICT: done" in text
        assert "{%" not in text


def _daemon(tmp: Path, tools: dict[str, list[str]]):
    from lrd.federation.bbs import BBS
    from lrd.identity.agent import create_agent, save_agent
    from lrd.runtime.daemon import AgentDaemon, DaemonConfig

    data = tmp / "data"
    data.mkdir(parents=True, exist_ok=True)
    agent = create_agent(name="a-01", data_path=data)
    agent.tools = tools
    save_agent(agent, data / "agent.md")
    BBS(data, "a-01", agent.fingerprint)
    return AgentDaemon(data, DaemonConfig(executors={"base": {"adapter": "pi"}}, executor="base"))


def _task(source: str = "agent"):
    from lrd.federation.queue import Task

    return Task(task_id="t-1", submitter_id="a", submitter_fingerprint="f", goal="g", source=source)


class TestTheDaemonAsksTheHarness:
    def test_a_tool_only_harness_gets_no_bookkeeping(self, tmp_path: Path) -> None:
        daemon = _daemon(tmp_path, {"pi": ["--no-builtin-tools", "-e", "/t.ts"]})
        prompt = daemon._build_system_prompt(_task())
        assert "lrd memory" not in prompt
        assert "no shell" in prompt

    def test_an_ordinary_harness_is_unchanged(self, tmp_path: Path) -> None:
        daemon = _daemon(tmp_path, {})
        assert "lrd memory search" in daemon._build_system_prompt(_task())

    def test_system_work_is_not_governed_by_the_work_policy(self, tmp_path: Path) -> None:
        # Maintenance runs with full tools whatever the work's policy says
        daemon = _daemon(tmp_path, {"pi": ["--no-builtin-tools"]})
        assert daemon._has_shell(_task("maintenance:dream"), None)

    def test_each_arm_reads_its_own_branch(self, tmp_path: Path) -> None:
        from lrd.identity.agent import create_agent, save_agent

        daemon = _daemon(tmp_path, {})
        arm = tmp_path / "wt" / "data"
        arm.mkdir(parents=True)
        branch = create_agent(name="a-01", data_path=arm)
        branch.tools = {"pi": ["--no-builtin-tools"]}
        save_agent(branch, arm / "agent.md")
        assert daemon._has_shell(_task(), None)
        assert not daemon._has_shell(_task(), arm)


class TestEachArmIsToldItsOwnHarness:
    """A paired arm must be prompted from its branch, or both arms run the
    same harness and the pair measures nothing."""

    def test_an_arm_gets_its_branch_persona(self, tmp_path: Path) -> None:
        from lrd.identity.agent import create_agent, save_agent

        daemon = _daemon(tmp_path, {})
        live = daemon._build_system_prompt(_task())
        arm = tmp_path / "wt" / "data"
        arm.mkdir(parents=True)
        branch = create_agent(name="a-01", data_path=arm)
        branch.specialty = "routes every lookup through one batched call"
        save_agent(branch, arm / "agent.md")

        armed = daemon._build_system_prompt(_task(), harness_data=arm)
        assert "routes every lookup through one batched call" in armed
        assert "routes every lookup through one batched call" not in live

    def test_task_context_is_passed_through(self, tmp_path: Path) -> None:
        from lrd.federation.queue import Task

        daemon = _daemon(tmp_path, {})
        task = Task(
            task_id="t-1",
            submitter_id="a",
            submitter_fingerprint="f",
            goal="g",
            source="agent",
            context="the alert fired at 03:12 on node-7",
        )
        assert "the alert fired at 03:12 on node-7" in daemon._build_system_prompt(task)
