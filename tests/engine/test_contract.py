"""Executor contract tests.

Any executor adapter must satisfy this contract: given a goal, a work
directory, and a task id, execute() returns an ExecutorResult whose
task_id matches, whose outcome is one of the three allowed values, and
which never raises on failure (errors are results, not exceptions).

Run `assert_satisfies_contract` against every new adapter.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from lrd.engine.base import Executor, ExecutorResult
from lrd.engine.executors import EXECUTORS, get_executor, list_executors
from lrd.engine.executors.claude_code import ClaudeCodeExecutor
from lrd.engine.executors.pi import PiExecutor

VALID_OUTCOMES = {"success", "partial", "failure"}


class FakeExecutor(Executor):
    """Minimal in-memory executor used to validate the contract itself."""

    def __init__(self, outcome: str = "success", output: str = "done"):
        self.outcome = outcome
        self.output = output
        self.calls: list[dict[str, Any]] = []

    async def execute(
        self,
        goal: str,
        work_dir: Path,
        task_id: str,
        system_prompt: str = "",
        **kwargs: Any,
    ) -> ExecutorResult:
        self.calls.append(
            {"goal": goal, "work_dir": work_dir, "task_id": task_id, "kwargs": kwargs}
        )
        return ExecutorResult(
            task_id=task_id,
            outcome=self.outcome,
            summary=self.output[:500],
            output=self.output,
        )


async def assert_satisfies_contract(executor: Executor, work_dir: Path) -> ExecutorResult:
    """Assert an executor satisfies the generic contract. Returns the result."""
    result = await executor.execute(
        goal="say hello",
        work_dir=work_dir,
        task_id="contract-test",
        system_prompt="You are a test.",
    )
    assert isinstance(result, ExecutorResult)
    assert result.task_id == "contract-test"
    assert result.outcome in VALID_OUTCOMES
    assert isinstance(result.summary, str)
    assert isinstance(result.files_modified, list)
    assert isinstance(result.transcript_path, str)
    assert isinstance(executor.name, str) and executor.name
    return result


class TestContract:
    """The contract holds for the fake executor and for failure paths."""

    async def test_fake_executor_satisfies_contract(self, temp_dir: Path) -> None:
        result = await assert_satisfies_contract(FakeExecutor(), temp_dir)
        assert result.is_success()

    async def test_missing_cli_is_a_failure_result_not_an_exception(self, temp_dir: Path) -> None:
        executor = ClaudeCodeExecutor(claude_path="/nonexistent/claude")
        result = await assert_satisfies_contract(executor, temp_dir)
        assert result.is_failure()
        assert result.metadata.get("error") == "cli_not_found"


class TestRegistry:
    """Executor registry and factory."""

    def test_claude_code_registered_as_default(self) -> None:
        assert "claude_code" in list_executors()
        assert isinstance(get_executor("claude_code"), ClaudeCodeExecutor)

    def test_unknown_executor_raises_with_available_names(self) -> None:
        with pytest.raises(ValueError, match="claude_code"):
            get_executor("does-not-exist")

    def test_all_registered_executors_subclass_executor(self) -> None:
        for cls in EXECUTORS.values():
            assert issubclass(cls, Executor)

    def test_factory_passes_config(self) -> None:
        executor = get_executor("claude_code", model="haiku", max_turns=5)
        assert executor.model == "haiku"
        assert executor.max_turns == 5


class TestClaudeCodeDefaults:
    """Execution policy lives in the adapter, not the orchestrator."""

    def test_policy_defaults(self) -> None:
        executor = ClaudeCodeExecutor()
        assert executor.permission_mode == "plan"
        assert executor.max_turns == 50
        assert executor.max_budget_usd == 1.0

    def test_policy_overridable(self) -> None:
        executor = ClaudeCodeExecutor(permission_mode=None, max_turns=None, max_budget_usd=None)
        assert executor.permission_mode is None
        assert executor.max_turns is None
        assert executor.max_budget_usd is None


class TestClaudeCodeParsing:
    """JSON output parsing (pure, no CLI needed)."""

    def _parse(self, payload: dict[str, Any] | str, return_code: int = 0) -> ExecutorResult:
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        return ClaudeCodeExecutor()._parse_result(raw.encode(), b"", "t1", return_code)

    def test_success_json(self) -> None:
        result = self._parse(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "All done.",
                "session_id": "abc",
                "num_turns": 3,
                "total_cost_usd": 0.12,
                "usage": {"input_tokens": 10},
            }
        )
        assert result.is_success()
        assert result.summary == "All done."
        assert result.cost["total_usd"] == 0.12
        assert result.metadata["num_turns"] == 3

    def test_error_json(self) -> None:
        result = self._parse({"is_error": True, "result": "boom"})
        assert result.is_failure()

    def test_nonzero_return_code_is_failure(self) -> None:
        result = self._parse({"is_error": False, "result": "ok"}, return_code=1)
        assert result.is_failure()

    def test_non_json_output_falls_back_to_raw(self) -> None:
        result = self._parse("plain text output")
        assert result.is_success()
        assert result.metadata["parse_error"] == "non_json_output"
        assert "plain text output" in result.output


class TestSubprocessTimeout:
    """A hung executor CLI is killed and reported, never awaited forever."""

    async def test_timeout_kills_and_reports(self, temp_dir: Path) -> None:
        from lrd.engine.base import run_subprocess

        stdout, stderr, rc, timed_out = await run_subprocess(
            ["sleep", "30"], cwd=temp_dir, timeout=0.5
        )
        assert timed_out is True
        assert rc is not None  # process reaped

    async def test_fast_command_completes(self, temp_dir: Path) -> None:
        from lrd.engine.base import run_subprocess

        stdout, stderr, rc, timed_out = await run_subprocess(
            ["echo", "hi"], cwd=temp_dir, timeout=5
        )
        assert timed_out is False
        assert rc == 0
        assert stdout.strip() == b"hi"

    async def test_a_cli_that_reads_stdin_gets_eof_not_our_terminal(self, temp_dir: Path) -> None:
        """Executor CLIs are headless, so stdin is closed rather than inherited.

        `pi --mode json` reads stdin and blocks forever on an inherited
        terminal — every run died at its timeout with no output. This puts
        real bytes on fd 0 and asserts the child never sees them: inherited
        stdin would echo them back, and an interactive CLI would wait on the
        terminal they came from.
        """
        import os

        from lrd.engine.base import run_subprocess

        read_fd, write_fd = os.pipe()
        os.write(write_fd, b"data the child must not receive\n")
        os.close(write_fd)
        saved = os.dup(0)
        try:
            os.dup2(read_fd, 0)
            os.close(read_fd)
            stdout, _, rc, timed_out = await run_subprocess(["cat"], cwd=temp_dir, timeout=5)
        finally:
            os.dup2(saved, 0)
            os.close(saved)

        assert timed_out is False
        assert rc == 0
        assert stdout == b""

    async def test_adapter_reports_timeout_as_failure(self, temp_dir: Path) -> None:
        # A stand-in CLI that ignores its arguments and hangs: the adapter
        # must turn the kill into a failure result, not an exception
        fake_cli = temp_dir / "hung-pi"
        fake_cli.write_text("#!/bin/sh\nsleep 30\n")
        fake_cli.chmod(0o755)

        executor = PiExecutor(pi_path=str(fake_cli))
        result = await executor.execute(goal="g", work_dir=temp_dir, task_id="t", timeout=0.5)
        assert result.is_failure()
        assert result.metadata.get("error") == "timeout"


class TestPiContextReachesTheModel:
    """pi discovers AGENTS.md and CLAUDE.md — not the file LRD writes."""

    async def test_context_is_passed_as_a_flag_not_just_written(self, temp_dir: Path) -> None:
        """Writing the file alone reached nothing, so every instruction was lost.

        The first live run against a real endpoint failed every gate this way:
        the model implemented the function, never saw "commit your changes",
        and left the branch empty.
        """
        recorder = temp_dir / "recording-pi"
        recorder.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$(dirname "$0")/argv.txt"\n')
        recorder.chmod(0o755)

        executor = PiExecutor(pi_path=str(recorder))
        await executor.execute(
            goal="do the thing",
            work_dir=temp_dir,
            task_id="t",
            system_prompt="Commit your changes.",
        )
        argv = (temp_dir / "argv.txt").read_text().splitlines()

        assert "--append-system-prompt" in argv
        passed = Path(argv[argv.index("--append-system-prompt") + 1])
        assert "Commit your changes." in passed.read_text()
        # the goal stays last, after every flag
        assert argv[-1] == "do the thing"


class TestPerProfileEnvironment:
    """A profile points itself at a gateway without redirecting the machine."""

    async def test_overrides_reach_the_subprocess(self, temp_dir: Path) -> None:
        recorder = temp_dir / "env-pi"
        recorder.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$PI_CODING_AGENT_DIR" > "$(dirname "$0")/env.txt"\n'
        )
        recorder.chmod(0o755)

        executor = PiExecutor(pi_path=str(recorder), env={"PI_CODING_AGENT_DIR": "/srv/lab/pi"})
        await executor.execute(goal="g", work_dir=temp_dir, task_id="t")

        assert (temp_dir / "env.txt").read_text().strip() == "/srv/lab/pi"

    async def test_the_parent_environment_still_comes_through(self, temp_dir: Path) -> None:
        """Overrides add to the orchestrator's environment, never replace it.

        Credentials and PATH live there; a profile that wiped them would
        break every executor it configured.
        """
        import os

        os.environ["LRD_TEST_INHERITED"] = "yes"
        try:
            env = PiExecutor(env={"OTHER": "1"}).subprocess_env()
        finally:
            del os.environ["LRD_TEST_INHERITED"]

        assert env["LRD_TEST_INHERITED"] == "yes"
        assert env["OTHER"] == "1"

    def test_a_profile_without_env_changes_nothing(self) -> None:
        import os

        assert PiExecutor().subprocess_env() == dict(os.environ)

    def test_config_carries_it_per_profile(self) -> None:
        """Two profiles, two gateways, one machine."""
        from lrd.engine.pool import ExecutorPool

        pool = ExecutorPool.from_config(
            {
                "local": {"adapter": "pi", "env": {"PI_CODING_AGENT_DIR": "/srv/a"}},
                "hosted": {"adapter": "pi", "env": {"PI_CODING_AGENT_DIR": "/srv/b"}},
            },
            executor="local",
        )

        assert pool.get("local").subprocess_env()["PI_CODING_AGENT_DIR"] == "/srv/a"
        assert pool.get("hosted").subprocess_env()["PI_CODING_AGENT_DIR"] == "/srv/b"


class TestCancellationKillsTheProcess:
    """Abandoning the await does not abandon the work."""

    async def test_a_cancelled_run_leaves_nothing_behind(self, temp_dir: Path) -> None:
        import asyncio

        from lrd.engine.base import run_subprocess

        marker = temp_dir / "still-running"
        slow = temp_dir / "slow"
        slow.write_text(f'#!/bin/sh\nsleep 30\ntouch "{marker}"\n')
        slow.chmod(0o755)

        task = asyncio.create_task(run_subprocess([str(slow)], cwd=temp_dir, timeout=60))
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # If the child survived it would touch the marker after its sleep
        await asyncio.sleep(0.5)
        assert not marker.exists()
