"""Tests for the Pi executor adapter (JSON event-stream mode)."""

import json
from pathlib import Path
from typing import Any

from lrd.engine.executors import get_executor, list_executors
from lrd.engine.executors.pi import PiExecutor
from tests.engine.test_contract import assert_satisfies_contract


def _events(*events: dict[str, Any]) -> bytes:
    return "\n".join(json.dumps(e) for e in events).encode()


def _full_run(text: str = "All done.") -> bytes:
    return _events(
        {"type": "session", "version": 3, "id": "sess-1", "cwd": "/tmp"},
        {"type": "agent_start"},
        {
            "type": "message_update",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
        {
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
        },
        {"type": "agent_end"},
    )


class TestPiContract:
    async def test_missing_cli_is_a_failure_result_not_an_exception(self, temp_dir: Path) -> None:
        executor = PiExecutor(pi_path="/nonexistent/pi")
        result = await assert_satisfies_contract(executor, temp_dir)
        assert result.is_failure()
        assert result.metadata.get("error") == "cli_not_found"

    def test_registered(self) -> None:
        assert "pi" in list_executors()
        executor = get_executor("pi", provider="deepseek", model="deepseek/deepseek-chat")
        assert isinstance(executor, PiExecutor)
        assert executor.provider == "deepseek"
        assert executor.name == "Pi(deepseek/deepseek-chat)"

    async def test_context_injected_beside_the_work_dir(self, temp_dir: Path) -> None:
        # The context write happens before the spawn, so it is observable
        # even when the CLI is missing.
        executor = PiExecutor(pi_path="/nonexistent/pi")
        await executor.execute(
            goal="g",
            work_dir=temp_dir,
            task_id="t1",
            system_prompt="You are the test agent.",
            add_dirs=["/data/memory"],
        )
        content = PiExecutor.context_path(temp_dir).read_text()
        assert "You are the test agent." in content
        assert "/data/memory" in content


class TestPiEventParsing:
    def _parse(self, stdout: bytes, rc: int = 0, stderr: bytes = b"") -> Any:
        return PiExecutor()._parse_events(stdout, stderr, "t1", rc)

    def test_successful_run(self) -> None:
        result = self._parse(_full_run())
        assert result.is_success()
        assert result.summary == "All done."
        assert result.cost["usage"]["output_tokens"] == 5
        assert result.metadata["session_id"] == "sess-1"
        assert result.metadata["agent_ended"] is True

    def test_usage_is_summed_over_model_calls(self) -> None:
        """pi reports usage per assistant message: a run's cost is their sum, not the last one."""

        def call(cost: float, cache_read: int) -> dict[str, Any]:
            return {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "step"}],
                    "usage": {
                        "input": 1,
                        "output": 10,
                        "cacheRead": cache_read,
                        "cacheWrite": 5,
                        "cost": {"total": cost},
                    },
                },
            }

        result = self._parse(
            _events(
                {"type": "session", "id": "s"},
                call(0.25, 1000),
                {"type": "message_end", "message": {"role": "toolResult", "content": []}},
                call(0.5, 2000),
                {"type": "agent_end"},
            )
        )
        usage = result.metadata["usage"]
        assert usage["cost_usd"] == 0.75
        assert usage["cache_read_tokens"] == 3000
        assert usage["output_tokens"] == 20
        assert usage["input_tokens"] == 2
        assert usage["cache_write_tokens"] == 10
        assert usage["turns"] == 2

    def test_no_reported_cost_is_unknown_not_free(self) -> None:
        result = self._parse(
            _events(
                {"type": "session", "id": "s"},
                {
                    "type": "message_end",
                    "message": {"role": "assistant", "content": [], "usage": {"input": 3}},
                },
                {"type": "agent_end"},
            )
        )
        assert result.metadata["usage"]["input_tokens"] == 3
        assert result.metadata["usage"]["cost_usd"] is None

    def test_string_content_message(self) -> None:
        result = self._parse(
            _events(
                {"type": "session", "id": "s"},
                {"type": "message_end", "message": {"role": "assistant", "content": "plain"}},
                {"type": "agent_end"},
            )
        )
        assert result.is_success()
        assert result.summary == "plain"

    def test_nonzero_return_code_is_failure(self) -> None:
        result = self._parse(_full_run(), rc=1)
        assert result.is_failure()

    def test_no_output_is_failure(self) -> None:
        result = self._parse(b"", rc=0, stderr=b"auth error")
        assert result.is_failure()
        assert "auth error" in result.summary

    def test_stream_without_agent_end_is_partial(self) -> None:
        result = self._parse(
            _events(
                {"type": "session", "id": "s"},
                {"type": "message_end", "message": {"role": "assistant", "content": "half"}},
            )
        )
        assert result.outcome == "partial"

    def test_garbage_lines_are_skipped(self) -> None:
        stdout = b"not json\n" + _full_run() + b"\nalso not json"
        result = self._parse(stdout)
        assert result.is_success()
        assert result.summary == "All done."


class TestTheContextFileIsNotInTheWorkDir:
    async def test_nothing_is_written_into_the_work_dir(self, temp_dir: Path) -> None:
        """In it, the file reached every task's repo and every dream's memory
        worktree, where a dream linked it from MEMORY.md as if it were memory."""
        work = temp_dir / "work"
        executor = PiExecutor(pi_path="/nonexistent/pi")
        await executor.execute(goal="g", work_dir=work, task_id="t1", system_prompt="ctx")

        assert list(work.iterdir()) == []
        assert PiExecutor.context_path(work).parent == temp_dir


class TestProviderErrors:
    """pi emits `agent_end` even when the provider refused the call.

    An expired key therefore reads as a completed run that produced nothing,
    which is indistinguishable from a model that tried and failed — except
    that it is a fact about the credentials, not about the executor. A live
    run lost twenty goals to this before anyone noticed.
    """

    def _stream(self, stop_reason: str, error: str = "") -> bytes:
        message = {
            "role": "assistant",
            "content": [],
            "usage": {"input": 0, "output": 0},
            "stopReason": stop_reason,
        }
        if error:
            message["errorMessage"] = error
        lines = [
            {"type": "session", "id": "s-1"},
            {"type": "message_end", "message": message},
            {"type": "agent_end", "messages": []},
        ]
        return "\n".join(json.dumps(line) for line in lines).encode()

    def _parse(self, stream: bytes):
        return PiExecutor()._parse_events(stream, b"", "t-1", 0)

    def test_a_refused_call_is_a_failure_not_a_success(self) -> None:
        result = self._parse(self._stream("error", "401: invalid api key"))
        assert result.outcome == "failure"

    def test_the_provider_message_reaches_the_summary(self) -> None:
        result = self._parse(self._stream("error", "401: invalid api key"))
        assert "401: invalid api key" in result.summary

    def test_it_is_flagged_so_replay_can_refuse_to_score_it(self) -> None:
        result = self._parse(self._stream("error", "401: invalid api key"))
        assert result.metadata["usage"]["provider_error"] == "401: invalid api key"

    def test_an_ordinary_empty_answer_is_still_a_success(self) -> None:
        """Only `stopReason: error` means the model never ran."""
        result = self._parse(self._stream("stop"))
        assert result.outcome == "success"
        assert not result.metadata["usage"]["provider_error"]


class TestPiReportsWhatItTouched:
    """`files_modified` comes from git, not from the model's own account.

    Only `claude_code` populated it, so a fleet or a tournament running on
    `pi` had no record of which files a run changed — and the obvious fix,
    asking the executor, is the one thing that cannot be trusted: a model
    that describes work it did not do would describe files it did not write.
    The helpers live on the ABC because the question is identical for every
    adapter that works in a directory.
    """

    def _repo(self, tmp: Path) -> Path:
        import subprocess

        for args in (("init",), ("config", "user.email", "t@lrd"), ("config", "user.name", "T")):
            subprocess.run(["git", *args], cwd=tmp, capture_output=True, check=True)
        return tmp

    def test_a_new_file_is_reported(self, temp_dir: Path) -> None:
        repo = self._repo(temp_dir)
        executor = PiExecutor()
        before = executor._git_snapshot(repo)
        (repo / "made.py").write_text("x = 1\n")

        assert executor._diff_snapshots(before, executor._git_snapshot(repo)) == ["made.py"]

    def test_what_was_already_dirty_is_not_claimed(self, temp_dir: Path) -> None:
        """Only what this run changed — the work dir may arrive untidy."""
        repo = self._repo(temp_dir)
        (repo / "theirs.py").write_text("old\n")
        executor = PiExecutor()
        before = executor._git_snapshot(repo)
        (repo / "mine.py").write_text("new\n")

        assert executor._diff_snapshots(before, executor._git_snapshot(repo)) == ["mine.py"]

    def test_outside_a_repo_it_claims_nothing(self, temp_dir: Path) -> None:
        executor = PiExecutor()

        assert executor._git_snapshot(temp_dir) is None
        assert executor._diff_snapshots(None, None) == []


class TestNoTools:
    """A judgment is not a task, and a judge with tools investigates.

    Asked why a run failed, a coding agent with bash available went looking:
    `find / -name stack.yaml` across the whole filesystem, still running when
    the 300s budget expired. `stopReason` was `toolUse` — it never refused,
    it just never got round to answering, so every verdict in the loop came
    back empty and the daemon read the silence as "nothing to escalate".
    """

    async def _args(self, temp_dir: Path, monkeypatch: Any, **kw: Any) -> list[str]:
        seen: dict[str, list[str]] = {}

        async def fake(args: list[str], **_: Any) -> Any:
            seen["args"] = args
            return (b"", b"", 0, False)

        monkeypatch.setattr("lrd.engine.executors.pi.run_subprocess", fake)
        await PiExecutor().execute(goal="g", work_dir=temp_dir, task_id="t", **kw)
        return seen["args"]

    async def test_a_judge_runs_without_tools(self, temp_dir: Path, monkeypatch: Any) -> None:
        assert "--no-tools" in await self._args(temp_dir, monkeypatch, no_tools=True)

    async def test_ordinary_work_keeps_its_tools(self, temp_dir: Path, monkeypatch: Any) -> None:
        assert "--no-tools" not in await self._args(temp_dir, monkeypatch)


class TestSelectionParsing:
    """The chosen profile must survive the model's formatting.

    The menu is rendered `- hosted: claude_code (sonnet) — description`, and a
    model asked for "the name" sometimes answers with the line. That parsed as
    no choice, and the caller fell back to the default — silently, in the case
    that matters most: work delegated *because* the sender's model would not
    do it, handed to the default, which on a fleet of similar instances is
    another model of the same family.
    """

    def _pool(self) -> Any:
        from lrd.engine.pool import ExecutorPool, ExecutorProfile

        return ExecutorPool(
            {
                "local": ExecutorProfile(
                    name="local", adapter="pi", config={}, description="Local"
                ),
                "hosted": ExecutorProfile(
                    name="hosted", adapter="claude_code", config={}, description="Hosted"
                ),
            },
            "local",
        )

    def _pick(self, raw: str) -> Any:
        from lrd.engine.selection import parse_selection

        return parse_selection(json.dumps({"executor": raw}), self._pool())

    def test_the_bare_name_works(self) -> None:
        assert self._pick("hosted") == "hosted"
        assert self._pick("  hosted  ") == "hosted"

    def test_a_name_with_its_description_resolves(self) -> None:
        assert self._pick("hosted: claude_code (sonnet)") == "hosted"
        assert self._pick("hosted — Hosted frontier model") == "hosted"

    def test_an_unknown_choice_is_still_refused(self) -> None:
        """Abstaining beats guessing: the caller falls back deliberately."""
        assert self._pick("nonexistent") is None
        assert self._pick("ho") is None
        assert self._pick("") is None


class TestPiAnnouncesEachCallTwice:
    """pi emits a tool call in `message_end` and again in
    `tool_execution_start`. Both were turned into events, so every transcript
    held each call twice and `usage.tool_calls` — which the orchestrator
    computes by counting them — was double for the life of this adapter.

    Ratios between two pi arms survived that. Absolute figures did not, and
    neither did any comparison against another adapter.
    """

    def _stream(self, *objs: dict) -> str:
        import json

        return "\n".join(json.dumps(o) for o in objs)

    def test_one_call_is_one_event(self) -> None:
        from lrd.engine.executors.pi import PiExecutor

        raw = self._stream(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "running it"},
                        {
                            "type": "toolCall",
                            "id": "c1",
                            "name": "bash",
                            "arguments": {"command": "ls"},
                        },
                    ],
                },
            },
            {
                "type": "tool_execution_start",
                "toolCallId": "c1",
                "toolName": "bash",
                "args": {"command": "ls"},
            },
            {
                "type": "tool_execution_end",
                "toolCallId": "c1",
                "toolName": "bash",
                "result": "a  b",
            },
        )
        events = PiExecutor().parse_transcript(raw)
        assert sum(1 for e in events if e.kind == "tool_call") == 1
        assert sum(1 for e in events if e.kind == "tool_result") == 1

    def test_a_call_that_never_ran_is_still_reported(self) -> None:
        # Announced and never executed is worth seeing, not worth hiding.
        from lrd.engine.executors.pi import PiExecutor

        raw = self._stream(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "toolCall",
                            "id": "c9",
                            "name": "bash",
                            "arguments": {"command": "never ran"},
                        },
                    ],
                },
            },
        )
        events = PiExecutor().parse_transcript(raw)
        assert [e.text for e in events if e.kind == "tool_call"] == ['{"command": "never ran"}']

    def test_a_failed_call_is_marked_as_one(self) -> None:
        from lrd.engine.executors.pi import PiExecutor

        raw = self._stream(
            {
                "type": "tool_execution_start",
                "toolCallId": "c1",
                "toolName": "bash",
                "args": {"command": "lrd memory create --summary x"},
            },
            {
                "type": "tool_execution_end",
                "toolCallId": "c1",
                "toolName": "bash",
                "result": "unrecognized arguments: --summary",
                "isError": True,
            },
        )
        events = PiExecutor().parse_transcript(raw)
        [failed] = [e for e in events if e.kind == "tool_result"]
        assert failed.meta["is_error"] is True


class TestAProfileCarriesItsToolPolicy:
    """Which tools an executor may use is one of the strongest levers a
    harness has, and a pi profile had no way to state it.

    Measured with it: the same model, same service, same tasks — with a
    shell it solved a stateful booking corpus 20/20 in ~10 calls, because a
    shell is already a calculator and a state store; restricted to the
    service's own operations it took ~25 calls, which is where a structural
    change (a terminating submit) then measured −10.3% [−13.1, −7.6] over 40
    paired tasks with correctness unchanged. None of that was expressible
    before profiles could pass a tool policy.
    """

    def _argv(self, **kwargs):
        import asyncio
        from pathlib import Path
        from unittest.mock import patch

        from lrd.engine.executors.pi import PiExecutor

        ex = PiExecutor(args=["--no-builtin-tools", "-e", "/x/tools.ts"])
        seen = {}

        async def fake(args, cwd, env=None, timeout=None):
            seen["argv"] = list(args)
            return b"", b"", 0, False

        with patch("lrd.engine.executors.pi.run_subprocess", fake):
            asyncio.run(ex.execute(goal="g", work_dir=Path("/tmp"), task_id="t", **kwargs))
        return seen["argv"]

    def test_the_policy_reaches_pi(self) -> None:
        argv = self._argv()
        assert "--no-builtin-tools" in argv
        assert argv[argv.index("-e") + 1] == "/x/tools.ts"

    def test_a_judgement_gets_no_tools_whatever_the_profile_allows(self) -> None:
        argv = self._argv(no_tools=True)
        assert "--no-tools" in argv
        assert "-e" not in argv and "--no-builtin-tools" not in argv

    def test_no_policy_means_pi_defaults(self) -> None:
        from lrd.engine.executors.pi import PiExecutor

        assert PiExecutor().args == []
