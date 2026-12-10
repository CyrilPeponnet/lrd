"""Pi executor implementation.

Drives the Pi coding agent (earendil-works/pi) in JSON event-stream mode
(`pi --mode json`): one subprocess per goal, LF-delimited JSON events on
stdout. Not TUI scraping — structured events, same spawn-per-goal shape as
the Claude Code adapter.

Why Pi: provider coverage. Pi speaks ~25+ providers (Anthropic, OpenAI,
DeepSeek, Gemini/Vertex, Bedrock, Mistral, Groq, xAI, OpenRouter, local
llama.cpp, ...) selected via --provider/--model, so claude_code + pi cover
the whole provider space. Provider affinity is per-instance config:
Anthropic models → claude_code; everything else → pi.

Pin the installed pi version (npm: @earendil-works/pi-coding-agent) and run
the contract tests in tests/engine/ before adopting an upgrade — pi's
surface moves fast and makes no stability guarantees. Last version verified
against this adapter: PI_TESTED_VERSION below (0.84.3).

Context injection: the LRD system prompt is written to a file beside the
working directory and passed with --append-system-prompt, which appends it to
pi's default system prompt and keeps its tool guidance intact.
Docs: https://github.com/earendil-works/pi
"""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from lrd.engine.base import (
    Executor,
    ExecutorResult,
    LaunchError,
    TranscriptEvent,
    board_task,
    run_subprocess,
)

# Last pi (npm: @earendil-works/pi-coding-agent) version this adapter was
# verified against. Bump only after re-running tests/engine/ against the new
# version — pi's surface moves fast and makes no stability guarantees.
PI_TESTED_VERSION = "0.84.3"


def _json_lines(raw_output: str) -> Iterator[dict[str, Any]]:
    """Every JSON object in a JSONL stream, skipping whatever is not one."""
    for line in raw_output.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            yield item


class PiExecutor(Executor):
    """Pi executor: `pi --mode json` per goal, JSONL events parsed from stdout."""

    # pi discovers skills from `.pi/skills` and `.agents/skills` relative to
    # its cwd, which is the task's work dir — not somewhere LRD should write.
    # `--skill <dir>` takes them from the stage instead.
    skills_layout = "skills"

    def __init__(
        self,
        provider: str = "",
        model: str = "",
        pi_path: str = "pi",
        no_session: bool = True,
        env: dict[str, str] | None = None,
        args: list[str] | None = None,
    ):
        """Initialize the executor.

        Args:
            provider: Default provider (anthropic, openai, deepseek, ...);
                empty uses pi's own default.
            model: Default model pattern (supports "provider/id" syntax).
            pi_path: Path to the pi CLI executable.
            no_session: Don't persist pi sessions to disk (default: True —
                LRD owns transcripts and memory).
            env: Environment overrides for this profile. `PI_CODING_AGENT_DIR`
                points pi at its own config directory, so an instance can
                declare providers and models without editing the machine-wide
                `~/.pi/agent` that every other tool on the box shares.
            args: Extra pi arguments for this profile — its **tool policy**,
                above all: `--no-builtin-tools`, `--tools a,b`, `-e ext.ts`.
                Which tools an executor may use is one of the strongest
                levers a harness has over a model, and a profile had no way
                to state it. As config it is also something evolution can
                change and the gate can measure, rather than a property of
                whichever machine the daemon happened to run on.
        """
        super().__init__(env=env)
        self.provider = provider
        self.model = model
        self.pi_path = pi_path
        self.no_session = no_session
        # Only a persisted session can be resumed: with `--no-session` (the
        # default) a parked task restarts with its question, answer and
        # recent steps in context instead.
        self.resumes_sessions = not no_session
        self.args = [str(a) for a in (args or [])]

    async def execute(
        self,
        goal: str,
        work_dir: Path,
        task_id: str,
        system_prompt: str = "",
        **kwargs: Any,
    ) -> ExecutorResult:
        """Execute goal via a pi subprocess in JSON event-stream mode.

        Args:
            goal: The task to accomplish (positional prompt argument).
            work_dir: Directory to execute in (cwd for subprocess).
            task_id: Unique task identifier.
            system_prompt: LRD context — written beside work_dir (see
                `context_path`) and appended to pi's default system prompt.
            **kwargs: Pi-specific options:
                - provider: Override default provider
                - model: Override default model
                - no_session: Override session persistence
                - add_dirs: Accepted for interface parity (pi has no
                  equivalent flag; paths are listed in the system prompt
                  so the agent knows where to look)

        Returns:
            ExecutorResult with outcome, summary, and metadata.
        """
        args = [self.pi_path, "--mode", "json"]

        # With `resolve:` the resolver names the provider and the model.
        provider = kwargs.get("provider", "" if self.resolve else self.provider)
        if provider:
            args.extend(["--provider", provider])

        model = kwargs.get("model", "" if self.resolve else self.model)
        if model:
            args.extend(["--model", model])

        session_id = ""
        if kwargs.get("resume_session"):
            # `--session-id` uses the exact id, creating it if missing: the
            # same flag starts a known session and continues it.
            session_id = str(kwargs["resume_session"])
            args.extend(["--session-id", session_id])
        elif kwargs.get("no_session", self.no_session):
            args.append("--no-session")
        else:
            import uuid

            session_id = str(uuid.uuid4())
            args.extend(["--session-id", session_id])

        # A judgment is not a task. Asked "why did this fail", a coding agent
        # with tools available investigates: one ran `find / -name stack.yaml`
        # across the whole filesystem and was still going when the 300s budget
        # expired, so every judge and evaluator call in the run returned
        # nothing. `stopReason` was `toolUse` — the model never refused, it
        # just never got round to answering.
        if kwargs.get("no_tools"):
            args.append("--no-tools")
        else:
            # Tool policy: the profile's, then the harness's (agent.md
            # `tools:`), which is the half an evolution branch can change.
            # Neither applies to a judgement, which gets no tools at all.
            args.extend(self.args)
            args.extend(str(a) for a in (kwargs.get("extra_args") or []))

        # Skills LRD staged for this run, one flag each (pi takes a skill
        # directory per --skill, repeatable)
        stage = kwargs.get("skills_stage") or ""
        if stage and self.skills_layout:
            for skill_dir in sorted((Path(stage) / self.skills_layout).glob("*")):
                if (skill_dir / "SKILL.md").exists():
                    args.extend(["--skill", str(skill_dir)])

        try:
            work_dir = Path(work_dir)
            work_dir.mkdir(parents=True, exist_ok=True)

            # Context injection. Passed explicitly: pi discovers AGENTS.md and
            # CLAUDE.md, not a file of ours, so writing one alone reached
            # nothing — the first live run dropped every instruction that way.
            # Written BESIDE the work directory, never in it: in it, the file
            # was in every task's repo (an `git add -A` shipped it) and in every
            # dream's memory worktree, where a dream indexed it as memory.
            context_parts = []
            if system_prompt:
                context_parts.append(system_prompt)
            add_dirs = kwargs.get("add_dirs") or []
            if add_dirs:
                dirs_list = "\n".join(f"- {d}" for d in add_dirs)
                context_parts.append(f"Additional directories you may read:\n{dirs_list}")
            if context_parts:
                context_file = self.context_path(work_dir)
                context_file.write_text("\n\n".join(context_parts))
                args.extend(["--append-system-prompt", str(context_file)])

            args.append(goal)

            # What the run actually touched, read from git rather than from
            # anything the model says about itself. The helpers are on the ABC
            # because the question is the same for every adapter that works in
            # a directory, and the answer must not depend on the executor
            # being honest or even self-aware.
            argv, env = await self.launch(
                args, work_dir, {"LRD_TASK_ID": board_task(task_id, kwargs)}
            )
            before = self._git_snapshot(work_dir)
            stdout, stderr, returncode, timed_out = await run_subprocess(
                argv, cwd=work_dir, env=env, timeout=kwargs.get("timeout")
            )
            self.settle(work_dir)
            if timed_out:
                return ExecutorResult(
                    task_id=task_id,
                    outcome="failure",
                    summary=f"Pi timed out after {kwargs.get('timeout')}s and was killed",
                    output=stdout.decode("utf-8", errors="replace"),
                    metadata={"error": "timeout"},
                )

            result = self._parse_events(stdout, stderr, task_id, returncode)
            result.files_modified = self._diff_snapshots(before, self._git_snapshot(work_dir))
            if session_id:
                result.metadata["session_id"] = session_id
                result.metadata["session_resumable"] = True
            return result

        except LaunchError as e:
            return e.result(task_id)
        except FileNotFoundError:
            return ExecutorResult(
                task_id=task_id,
                outcome="failure",
                summary=f"Pi CLI not found at: {self.pi_path}",
                output="",
                metadata={"error": "cli_not_found"},
            )
        except Exception as e:
            return ExecutorResult(
                task_id=task_id,
                outcome="failure",
                summary=f"Execution error: {e}",
                output="",
                metadata={"error": str(e)},
            )

    @staticmethod
    def context_path(work_dir: Path) -> Path:
        """Where a run's context file goes: beside its work directory, not in it."""
        return work_dir.parent / f".{work_dir.name}.lrd-context.md"

    def _parse_events(
        self,
        stdout: bytes,
        stderr: bytes,
        task_id: str,
        return_code: int | None,
    ) -> ExecutorResult:
        """Parse pi's JSONL event stream into an ExecutorResult.

        Relevant events (LF-delimited JSON lines on stdout):
        - {"type": "session", "id": ..., ...}        session header
        - {"type": "message_end", "message": {...}}  final message; an assistant one carries
                                                      the usage and cost of its model call
        - {"type": "message_update", ...}            streaming update of the current message
        - {"type": "agent_end", ...}                 overall completion
        """
        stdout_str = stdout.decode("utf-8", errors="replace")
        stderr_str = stderr.decode("utf-8", errors="replace")

        session_id = ""
        final_text = ""
        usage: dict[str, Any] = {}
        # pi's usage is per message: one assistant message_end per model call
        totals = {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "cost": 0.0}
        summed = False
        costed = False  # a call with no cost is "unknown", not free
        agent_ended = False
        provider_error = ""
        events = 0
        turns = 0
        timestamps: list[int] = []

        for line in stdout_str.split("\n"):
            line = line.rstrip("\r")
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue

            events += 1
            event_type = event.get("type", "")

            if event_type == "session":
                session_id = event.get("id", "")
            elif event_type in ("message_end", "message_update"):
                event_usage = event.get("usage") or event.get("message", {}).get("usage")
                if isinstance(event_usage, dict) and event_usage:
                    usage = event_usage
                if event_type == "message_end":
                    message = event.get("message", {})
                    if isinstance(message, dict):
                        if message.get("role") == "assistant":
                            turns += 1
                            per_call = message.get("usage")
                            if isinstance(per_call, dict) and per_call:
                                summed = True
                                for key in ("input", "output", "cacheRead", "cacheWrite"):
                                    totals[key] += per_call.get(key) or 0
                                call_cost = per_call.get("cost")
                                if (
                                    isinstance(call_cost, dict)
                                    and call_cost.get("total") is not None
                                ):
                                    costed = True
                                    totals["cost"] += call_cost["total"]
                        if isinstance(message.get("timestamp"), int):
                            timestamps.append(message["timestamp"])
                    # pi still emits `agent_end` when the provider refused the
                    # call, so "the stream completed" does not mean the model
                    # ran. Without this an expired key reads as a model that
                    # produced nothing, which is a very different fact.
                    if message.get("stopReason") == "error":
                        provider_error = str(message.get("errorMessage") or "provider error")
                    text = self._message_text(message)
                    if text:
                        final_text = text
            elif event_type == "agent_end":
                agent_ended = True

        if provider_error:
            outcome = "failure"  # the model never ran; see `provider_error`
        elif return_code != 0:
            outcome = "failure"
        elif events == 0:
            outcome = "failure"  # no protocol output at all
        elif not agent_ended:
            outcome = "partial"  # stream ended before completion
        else:
            outcome = "success"

        # Full final text — the evaluator parses structured answers from here
        summary = final_text if final_text else (stderr_str[:500] or "No result")
        if provider_error:
            summary = f"provider rejected the call: {provider_error}"[:500]

        if summed:
            input_tokens, output_tokens = totals["input"], totals["output"]
            cache_read, cache_write, cost_usd = (
                totals["cacheRead"],
                totals["cacheWrite"],
                totals["cost"] if costed else None,
            )
        else:
            cost_info = usage.get("cost") if isinstance(usage.get("cost"), dict) else {}
            input_tokens, output_tokens = usage.get("input", 0), usage.get("output", 0)
            cache_read, cache_write = usage.get("cacheRead", 0), usage.get("cacheWrite", 0)
            cost_usd = (cost_info or {}).get("total")
        return ExecutorResult(
            task_id=task_id,
            outcome=outcome,
            summary=summary,
            output=stdout_str,
            cost={"usage": usage} if usage else {},
            metadata={
                "session_id": session_id,
                "events": events,
                "agent_ended": agent_ended,
                "return_code": return_code,
                "provider_error": provider_error,
                # Normalized usage summary (same keys as every adapter)
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cache_read_tokens": cache_read,
                    "cache_write_tokens": cache_write,
                    "cost_usd": cost_usd,
                    "turns": turns,
                    "duration_ms": (
                        (max(timestamps) - min(timestamps)) if len(timestamps) > 1 else 0
                    ),
                    # Carried in `usage` because that is what reaches the
                    # tournament record, and replay must not read a refused
                    # call as evidence about the profile that never ran.
                    "provider_error": provider_error,
                },
                "pi_tested_version": PI_TESTED_VERSION,
            },
        )

    @staticmethod
    def _message_text(message: dict[str, Any]) -> str:
        """Extract text from a pi message (assistant messages only)."""
        if message.get("role") not in ("assistant", ""):
            return ""
        content = message.get("content", "")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                block.get("text", "")
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            return "\n".join(p for p in parts if p)
        return ""

    def parse_transcript(self, raw_output: str) -> list[TranscriptEvent]:
        """Normalize pi's JSONL event stream into TranscriptEvents.

        pi announces each tool call **twice**: once in the `message_end` that
        contains the assistant turn, and again in the `tool_execution_start`
        that runs it. Both were emitted, so every transcript held each call
        twice and `usage.tool_calls` — which the orchestrator computes by
        counting them — has been double for the life of this adapter. Ratios
        between two pi arms survived that; absolute figures did not, and
        neither did any comparison with another adapter.

        The execution event wins where both exist: it carries the arguments
        as actually run, and `toolCallId` is what the matching
        `tool_execution_end` is keyed on. Where only the message block
        exists — a call the stream announced and never ran — it is still
        reported, because a call that never executed is worth seeing.
        """
        events: list[TranscriptEvent] = []
        executed: set[str] = {
            str(item.get("toolCallId", ""))
            for item in _json_lines(raw_output)
            if item.get("type") == "tool_execution_start" and item.get("toolCallId")
        }
        for item in _json_lines(raw_output):
            kind = item.get("type", "")
            if kind == "message_end":
                message = item.get("message", {})
                if not isinstance(message, dict) or message.get("role") != "assistant":
                    continue
                content = message.get("content", [])
                if isinstance(content, str):
                    events.append(TranscriptEvent("message", "assistant", content))
                    continue
                for block in content if isinstance(content, list) else []:
                    if not isinstance(block, dict):
                        continue
                    block_type = block.get("type")
                    if block_type == "text":
                        events.append(
                            TranscriptEvent("message", "assistant", block.get("text", ""))
                        )
                    elif block_type == "thinking":
                        events.append(
                            TranscriptEvent("thinking", "assistant", block.get("thinking", ""))
                        )
                    elif block_type in ("toolCall", "tool_use", "tool_call"):
                        if str(block.get("id", "")) in executed:
                            continue  # the execution event reports this one
                        events.append(
                            TranscriptEvent(
                                "tool_call",
                                "assistant",
                                json.dumps(
                                    block.get("arguments", block.get("input", {})),
                                    ensure_ascii=False,
                                ),
                                tool=str(block.get("name", "")),
                                meta={"id": block.get("id", "")},
                            )
                        )
            elif kind == "tool_execution_start":
                events.append(
                    TranscriptEvent(
                        "tool_call",
                        "assistant",
                        json.dumps(item.get("args", item.get("arguments", {})), ensure_ascii=False),
                        tool=str(item.get("toolName", item.get("name", ""))),
                        meta={"id": item.get("toolCallId", "")},
                    )
                )
            elif kind == "tool_execution_end":
                result = item.get("result", item.get("output", ""))
                text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
                events.append(
                    TranscriptEvent(
                        "tool_result",
                        "tool",
                        text,
                        tool=str(item.get("toolName", "")),
                        meta={
                            "id": item.get("toolCallId", ""),
                            "is_error": bool(item.get("isError")),
                        },
                    )
                )
            elif kind == "agent_end":
                # Promote the last assistant message to the result
                last_text = next((e.text for e in reversed(events) if e.kind == "message"), "")
                events.append(TranscriptEvent("result", "assistant", last_text))
        return events

    @property
    def name(self) -> str:
        """Human-readable name for this executor."""
        target = self.model or self.provider or "default"
        return f"Pi({target})"
