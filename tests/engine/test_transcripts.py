"""Transcript normalization: every adapter yields the same TranscriptEvent shape."""

import json

import pytest

from lrd.engine.base import TranscriptEvent
from lrd.engine.executors.claude_code import ClaudeCodeExecutor
from lrd.engine.executors.pi import PiExecutor
from tests.engine.test_contract import FakeExecutor


def _jsonl(*items: dict) -> str:
    return "\n".join(json.dumps(i) for i in items)


CLAUDE_STREAM = _jsonl(
    {"type": "system", "subtype": "init", "session_id": "s1"},
    {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "plan it"}]}},
    {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "tool_use", "id": "tu1", "name": "Write", "input": {"path": "a.txt"}}
            ]
        },
    },
    {
        "type": "user",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "tu1",
                    "content": [{"type": "text", "text": "ok"}],
                }
            ]
        },
    },
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}},
    {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "Done.",
        "total_cost_usd": 0.01,
        "num_turns": 2,
    },
)


class TestClaudeCodeTranscript:
    def test_stream_normalizes_to_events(self) -> None:
        events = ClaudeCodeExecutor().parse_transcript(CLAUDE_STREAM)
        kinds = [e.kind for e in events]
        assert kinds == ["thinking", "tool_call", "tool_result", "message", "result"]
        assert events[1].tool == "Write"
        assert json.loads(events[1].text) == {"path": "a.txt"}
        assert events[2].text == "ok"
        assert events[4].meta["cost_usd"] == 0.01

    def test_final_result_found_in_stream(self) -> None:
        result = ClaudeCodeExecutor()._parse_result(CLAUDE_STREAM.encode(), b"", "t1", 0)
        assert result.is_success()
        assert result.summary == "Done."
        assert result.cost["total_usd"] == 0.01

    def test_noise_lines_are_skipped(self) -> None:
        noisy = "⚠ some warning\n" + CLAUDE_STREAM + "\ntrailing junk"
        events = ClaudeCodeExecutor().parse_transcript(noisy)
        assert events[-1].kind == "result"

    def test_plain_json_still_supported(self) -> None:
        result = ClaudeCodeExecutor()._parse_result(
            json.dumps({"is_error": True, "result": "boom"}).encode(), b"", "t1", 0
        )
        assert result.is_failure()


class TestPiTranscript:
    def test_events_normalize(self) -> None:
        stream = _jsonl(
            {"type": "session", "id": "s"},
            {
                "type": "tool_execution_start",
                "toolName": "bash",
                "toolCallId": "c1",
                "args": {"cmd": "ls"},
            },
            {
                "type": "tool_execution_end",
                "toolName": "bash",
                "toolCallId": "c1",
                "result": "a.txt",
            },
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "hm"},
                        {"type": "text", "text": "Listed."},
                    ],
                },
            },
            {"type": "agent_end"},
        )
        events = PiExecutor().parse_transcript(stream)
        assert [e.kind for e in events] == [
            "tool_call",
            "tool_result",
            "thinking",
            "message",
            "result",
        ]
        assert events[0].tool == "bash"
        assert events[1].text == "a.txt"
        assert events[4].text == "Listed."  # agent_end promotes the last message

    def test_user_messages_ignored(self) -> None:
        stream = _jsonl(
            {
                "type": "message_end",
                "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            }
        )
        assert PiExecutor().parse_transcript(stream) == []


class TestDefaultTranscript:
    def test_default_is_single_result_event(self) -> None:
        events = FakeExecutor().parse_transcript("raw text")
        assert len(events) == 1
        assert events[0].kind == "result"
        assert events[0].text == "raw text"

    def test_roundtrip(self) -> None:
        event = TranscriptEvent("tool_call", "assistant", "{}", tool="Bash", meta={"id": "x"})
        assert TranscriptEvent.from_dict(event.to_dict()) == event


class TestUsageSummary:
    """Every adapter exposes the same normalized usage keys."""

    def test_claude_code_usage(self) -> None:
        stream = CLAUDE_STREAM.replace(
            '"num_turns": 2',
            '"num_turns": 2, "duration_ms": 4200, "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 50, "cache_creation_input_tokens": 5}',
        )
        result = ClaudeCodeExecutor()._parse_result(stream.encode(), b"", "t1", 0)
        usage = result.metadata["usage"]
        assert usage["input_tokens"] == 100
        assert usage["output_tokens"] == 20
        assert usage["cache_read_tokens"] == 50
        assert usage["cache_write_tokens"] == 5
        assert usage["cost_usd"] == 0.01
        assert usage["turns"] == 2
        assert usage["duration_ms"] == 4200

    def test_pi_usage(self) -> None:
        stream = _jsonl(
            {"type": "session", "id": "s"},
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "a"}],
                    "timestamp": 1000,
                    "usage": {
                        "input": 10,
                        "output": 2,
                        "cacheRead": 0,
                        "cacheWrite": 0,
                        "cost": {"total": 0.001},
                    },
                },
            },
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "b"}],
                    "timestamp": 4000,
                    "usage": {
                        "input": 30,
                        "output": 8,
                        "cacheRead": 5,
                        "cacheWrite": 0,
                        "cost": {"total": 0.004},
                    },
                },
            },
            {"type": "agent_end"},
        )
        result = PiExecutor()._parse_events(stream.encode(), b"", "t1", 0)
        usage = result.metadata["usage"]
        # pi's usage is per model call: the run is their sum
        assert usage["input_tokens"] == 40
        assert usage["output_tokens"] == 10
        assert usage["cache_read_tokens"] == 5
        assert usage["cost_usd"] == pytest.approx(0.005)
        assert usage["turns"] == 2
        assert usage["duration_ms"] == 3000

    def test_partial_only_from_protocol(self) -> None:
        stream = _jsonl(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "Partially done but fine",
            }
        )
        assert ClaudeCodeExecutor()._parse_result(stream.encode(), b"", "t", 0).outcome == "success"
        stream = _jsonl({"type": "result", "subtype": "partial", "is_error": False, "result": "x"})
        assert ClaudeCodeExecutor()._parse_result(stream.encode(), b"", "t", 0).outcome == "partial"
