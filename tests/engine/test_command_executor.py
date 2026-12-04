"""The config-only executor, checked against each CLI's real shape.

The four shapes verified from the CLIs' own docs/help:

- claude_code: flag context, stream-json, {"type":"result","result":…}
- pi:          flag context, JSONL message_end/agent_end
- codex:       AGENTS.md file context, --output-last-message file, JSONL usage
- dsh:         plain stdout, exit 0/1, model via env — no structured output
"""

import json
from pathlib import Path

import pytest

from lrd.engine.executors import get_executor
from lrd.engine.executors.command import CommandExecutor
from tests.engine.test_contract import assert_satisfies_contract


def _script(tmp: Path, name: str, body: str) -> Path:
    path = tmp / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


class TestTemplating:
    def test_placeholders_are_filled(self, temp_dir: Path) -> None:
        ex = CommandExecutor(command=["cli", "--model", "{model}", "{goal}"], model="haiku")
        assert ex._build_argv({"model": "haiku", "goal": "do it"}) == [
            "cli",
            "--model",
            "haiku",
            "do it",
        ]

    def test_unset_placeholder_drops_its_flag(self, temp_dir: Path) -> None:
        """dsh has no --model flag; one template must serve both shapes."""
        ex = CommandExecutor(command=["cli", "--model", "{model}", "{goal}"])
        assert ex._build_argv({"goal": "do it"}) == ["cli", "do it"]

    def test_name_reflects_the_configured_target(self) -> None:
        assert CommandExecutor(command=["dsh"], model="deepseek-chat").name == "dsh(deepseek-chat)"
        assert CommandExecutor(command=["dsh"]).name == "dsh"

    def test_command_is_required(self) -> None:
        with pytest.raises(ValueError, match="`command` template"):
            CommandExecutor()

    def test_registered_as_an_adapter(self) -> None:
        executor = get_executor("command", command=["echo", "{goal}"])
        assert isinstance(executor, CommandExecutor)


class TestDshShape:
    """Plain stdout, exit code, model via env — the lowest-fidelity CLI."""

    async def test_runs_and_takes_stdout_as_the_answer(self, temp_dir: Path) -> None:
        cli = _script(temp_dir, "dsh", 'echo "model=$DSH_MODEL"\necho "the answer"\n')
        executor = CommandExecutor(
            command=[str(cli), "--profile", "headless", "{goal}"],
            env={"DSH_MODEL": "{model}"},
            model="deepseek-chat",
        )
        result = await executor.execute(goal="do it", work_dir=temp_dir, task_id="t1")
        assert result.is_success()
        assert "the answer" in result.summary
        assert "model=deepseek-chat" in result.output  # env reached the CLI

    async def test_nonzero_exit_is_failure(self, temp_dir: Path) -> None:
        cli = _script(temp_dir, "dsh", 'echo "boom" >&2\nexit 1\n')
        executor = CommandExecutor(command=[str(cli), "{goal}"])
        result = await executor.execute(goal="g", work_dir=temp_dir, task_id="t1")
        assert result.is_failure()

    async def test_satisfies_the_executor_contract(self, temp_dir: Path) -> None:
        cli = _script(temp_dir, "dsh", 'echo "done"\n')
        await assert_satisfies_contract(CommandExecutor(command=[str(cli), "{goal}"]), temp_dir)


class TestCodexShape:
    """Final message written to a file we name; usage from the JSONL stream."""

    async def test_output_file_and_usage(self, temp_dir: Path) -> None:
        events = "\n".join(
            json.dumps(e)
            for e in (
                {"type": "thread.started"},
                {"type": "item.completed", "item": {"type": "agent_message"}},
                {"type": "turn.completed", "usage": {"input_tokens": 120, "output_tokens": 30}},
            )
        )
        cli = _script(
            temp_dir,
            "codex",
            f"cat <<'EOF'\n{events}\nEOF\n"
            'while [ $# -gt 0 ]; do if [ "$1" = "--output-last-message" ]; '
            'then echo "refactored the parser" > "$2"; fi; shift; done\n',
        )
        executor = CommandExecutor(
            command=[str(cli), "exec", "--json", "{goal}"],
            context={"mode": "file", "path": "AGENTS.md"},
            output={"mode": "file", "arg": "--output-last-message"},
            parse={
                "format": "jsonl",
                "usage": {
                    "input_tokens": "usage.input_tokens",
                    "output_tokens": "usage.output_tokens",
                },
            },
        )
        result = await executor.execute(
            goal="refactor", work_dir=temp_dir, task_id="t1", system_prompt="LRD context"
        )
        assert result.is_success()
        assert result.summary == "refactored the parser"  # from the output file
        assert result.metadata["usage"]["input_tokens"] == 120
        assert (temp_dir / "AGENTS.md").read_text() == "LRD context"  # file-mode context


class TestClaudeCodeShape:
    """Stream-json: final message and usage picked out by dotted paths."""

    async def test_parses_final_and_usage(self, temp_dir: Path) -> None:
        events = "\n".join(
            json.dumps(e)
            for e in (
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}},
                {
                    "type": "result",
                    "result": "All done.",
                    "total_cost_usd": 0.02,
                    "usage": {"input_tokens": 10},
                },
            )
        )
        cli = _script(temp_dir, "claude", f"cat <<'EOF'\n{events}\nEOF\n")
        executor = CommandExecutor(
            command=[str(cli), "-p", "{goal}"],
            context={"mode": "flag", "arg": "--append-system-prompt"},
            parse={
                "format": "jsonl",
                "final": {"match": {"type": "result"}, "text": "result"},
                "usage": {"cost_usd": "total_cost_usd", "input_tokens": "usage.input_tokens"},
                "steps": {"result": {"match": {"type": "result"}, "text": "result"}},
            },
        )
        result = await executor.execute(
            goal="g", work_dir=temp_dir, task_id="t1", system_prompt="ctx"
        )
        assert result.summary == "All done."
        assert result.metadata["usage"] == {"cost_usd": 0.02, "input_tokens": 10}

        steps = executor.parse_transcript(result.output)
        assert [s.kind for s in steps] == ["result"]

    async def test_flag_context_does_not_write_files(self, temp_dir: Path) -> None:
        cli = _script(temp_dir, "claude", 'echo "ok"\n')
        executor = CommandExecutor(
            command=[str(cli), "{goal}"], context={"mode": "flag", "arg": "--append-system-prompt"}
        )
        await executor.execute(goal="g", work_dir=temp_dir, task_id="t1", system_prompt="ctx")
        assert not (temp_dir / "AGENTS.md").exists()


class TestPlainFallback:
    def test_transcript_without_parse_is_a_single_event(self) -> None:
        executor = CommandExecutor(command=["dsh", "{goal}"])
        steps = executor.parse_transcript("just text")
        assert [s.kind for s in steps] == ["result"]
        assert executor.parse_transcript("") == []
