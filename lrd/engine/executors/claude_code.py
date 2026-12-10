"""Claude Code executor implementation.

This executor uses the Claude Code CLI to execute goals. It maps the generic
execute() interface to Claude Code CLI flags and parses the JSON output.

CLI Reference: https://code.claude.com/docs/en/cli-reference
"""

import json
import re
import uuid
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

#: What only a provider says. Kept narrow on purpose: a false positive here
#: drops a real result from every aggregate, silently, which is worse than
#: the contamination it is meant to prevent. Generic words that an ordinary
#: task failure also produces ("timeout", "connection") are NOT here — a
#: provider timeout arrives with `num_turns == 0`, which is checked separately.
_PROVIDER_REFUSED = re.compile(
    r"rate.?limit|overloaded_error|api_error|authentication_error|"
    r"permission_error|not_found_error|request_too_large|\b(429|500|502|503|529)\b",
    re.I,
)


class ClaudeCodeExecutor(Executor):
    """Claude Code executor implementation.

    Maps generic execute() call to Claude Code CLI. Executor-specific
    options are passed via **kwargs.

    Key CLI flags used:
        -p, --print: Non-interactive mode, output to stdout
        --output-format json: Structured JSON output for parsing
        --model: Model selection (sonnet, opus, haiku, or full name)
        --max-turns: Limit agentic turns
        --max-budget-usd: Cost limit in dollars
        --add-dir: Additional directories to access
        --append-system-prompt: Add to default system prompt
        --system-prompt: Replace entire system prompt
        --allowedTools: Tools that execute without prompting
        --disallowedTools: Tools to disable
        --permission-mode: Permission mode (plan, default, etc.)
        --dangerously-skip-permissions: Skip all permission prompts
        --session-id: Session ID for conversation tracking
        --no-session-persistence: Don't save session to disk
        --tools: Restrict which tools can be used
    """

    resumes_sessions = True

    # Claude Code loads `.claude/skills/` from every directory passed with
    # --add-dir, so staging there needs no extra flag.
    skills_layout = ".claude/skills"

    def __init__(
        self,
        model: str = "sonnet",
        claude_path: str = "claude",
        permission_mode: str | None = "plan",
        max_turns: int | None = 50,
        max_budget_usd: float | None = 1.0,
        env: dict[str, str] | None = None,
    ):
        """Initialize the executor.

        Execution-policy defaults live here (not in the orchestrator) so the
        orchestrator stays executor-agnostic; override via executor_config
        or per-call kwargs.

        Args:
            model: Default model to use (sonnet, opus, haiku, or full model name)
            claude_path: Path to claude CLI executable
            permission_mode: Default permission mode (None to omit the flag)
            max_turns: Default turn limit (None for unlimited)
            max_budget_usd: Default cost limit per execution (None for unlimited)
            env: Environment overrides for this profile. `ANTHROPIC_BASE_URL`
                plus a credential points one profile at a gateway without
                redirecting every Claude Code on the machine.
        """
        super().__init__(env=env)
        self.model = model
        self.claude_path = claude_path
        self.permission_mode = permission_mode
        self.max_turns = max_turns
        self.max_budget_usd = max_budget_usd

    async def execute(
        self,
        goal: str,
        work_dir: Path,
        task_id: str,
        system_prompt: str = "",
        **kwargs: Any,
    ) -> ExecutorResult:
        """Execute goal via Claude Code subprocess.

        Args:
            goal: The task to accomplish (passed as positional argument)
            work_dir: Directory to execute in (cwd for subprocess)
            task_id: Unique task identifier (used for session-id)
            system_prompt: Additional context/instructions (appended to default)
            **kwargs: Claude Code specific options:
                - model: Override default model (sonnet, opus, haiku)
                - add_dirs: List of additional directories to grant access to
                - permission_mode: 'plan', 'default', or None
                - skip_permissions: If True, use --dangerously-skip-permissions
                - max_turns: Maximum agentic turns
                - max_budget_usd: Cost limit in dollars
                - allowed_tools: List of tools to allow without prompting
                - disallowed_tools: List of tools to disable
                - tools: Restrict which tools can be used (e.g., "Bash,Edit,Read")
                - replace_system_prompt: If True, use --system-prompt instead of --append
                - no_session_persistence: If True, don't save session to disk
                - continue_session: If True, continue from previous session
                - verbose: If True, enable verbose logging

        Returns:
            ExecutorResult with outcome, summary, and metadata
        """
        # Build CLI args - print mode with the streaming JSONL trace so the
        # persisted transcript carries every turn and tool call, not just the
        # final envelope (stream-json requires --verbose in print mode)
        args = [self.claude_path, "-p", "--output-format", "stream-json", "--verbose"]

        # Model selection
        # With `resolve:` the resolver names the model.
        model = kwargs.get("model", "" if self.resolve else self.model)
        if model:
            args.extend(["--model", model])

        # Session id. An explicit one is honoured exactly; otherwise it is
        # derived per *execution*, not per task.
        #
        # It used to be `uuid5(NAMESPACE_DNS, task_id)` — a pure function, so
        # the same task always asked for the same session, and Claude Code
        # refuses a session id it has already seen. That is fine until a task
        # runs twice, which happens on every ordinary path: a daemon killed
        # mid-task re-queues it (`requeue_running_tasks`) with the same id, so
        # the retry died on startup with "Session ID is already in use" and
        # the task could never succeed again. The same shape took out every
        # `lrd run` after the first, when the id was the constant "cli-run".
        #
        # Nothing reads the derived value back, so determinism bought nothing
        # and cost a whole class of re-runs. The id used is reported in the
        # result metadata either way.
        resume = kwargs.get("resume_session")
        session_id = kwargs.get("session_id")
        if resume:
            session_id = str(resume)
        elif session_id:
            try:
                uuid.UUID(session_id)
            except ValueError:
                session_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, session_id))
        else:
            session_id = str(uuid.uuid4())
        if resume:
            args.extend(["--resume", session_id])
        else:
            args.extend(["--session-id", session_id])

        # System prompt handling
        if system_prompt:
            if kwargs.get("replace_system_prompt"):
                args.extend(["--system-prompt", system_prompt])
            else:
                args.extend(["--append-system-prompt", system_prompt])

        # Additional directories
        if "add_dirs" in kwargs:
            for d in kwargs["add_dirs"]:
                dir_path = Path(d)
                if dir_path.exists() and dir_path.is_dir():
                    args.extend(["--add-dir", str(dir_path)])

        # Permission handling
        permission_mode = kwargs.get("permission_mode", self.permission_mode)
        if kwargs.get("skip_permissions"):
            args.append("--dangerously-skip-permissions")
        elif permission_mode:
            args.extend(["--permission-mode", permission_mode])

        # Max turns (agentic iterations)
        max_turns = kwargs.get("max_turns", self.max_turns)
        if max_turns is not None:
            args.extend(["--max-turns", str(max_turns)])

        # Cost limit
        max_budget_usd = kwargs.get("max_budget_usd", self.max_budget_usd)
        if max_budget_usd is not None:
            args.extend(["--max-budget-usd", str(max_budget_usd)])

        # Tool restrictions
        if "tools" in kwargs:
            # Restrict which tools can be used
            tools = kwargs["tools"]
            if isinstance(tools, list):
                tools = ",".join(tools)
            args.extend(["--tools", tools])

        if "allowed_tools" in kwargs:
            # Tools that execute without prompting
            for tool in kwargs["allowed_tools"]:
                args.extend(["--allowedTools", tool])

        if "disallowed_tools" in kwargs:
            # Tools to disable
            for tool in kwargs["disallowed_tools"]:
                args.extend(["--disallowedTools", tool])

        # The harness's tool policy (agent.md `tools: {claude_code: [...]}`),
        # the half an evolution branch can change. Never for a judgement.
        if not kwargs.get("no_tools"):
            args.extend(str(a) for a in (kwargs.get("extra_args") or []))

        # Session persistence
        if kwargs.get("no_session_persistence"):
            args.append("--no-session-persistence")

        # Continue from previous session
        if kwargs.get("continue_session"):
            args.append("--continue")

        # Verbose logging
        if kwargs.get("verbose"):
            args.append("--verbose")

        # Goal is the final positional argument (the prompt)
        args.append(goal)

        # Execute
        try:
            # Ensure work_dir exists
            work_dir = Path(work_dir)
            work_dir.mkdir(parents=True, exist_ok=True)

            # This process's environment plus the profile's own overrides —
            # ANTHROPIC_BASE_URL and a credential point one profile at a
            # gateway without redirecting every Claude Code on the machine.
            argv, env = await self.launch(
                args, work_dir, {"LRD_TASK_ID": board_task(task_id, kwargs)}
            )

            before = self._git_snapshot(work_dir)

            stdout, stderr, returncode, timed_out = await run_subprocess(
                argv, cwd=work_dir, env=env, timeout=kwargs.get("timeout")
            )
            self.settle(work_dir)

            files_modified = self._diff_snapshots(before, self._git_snapshot(work_dir))

            if timed_out:
                return ExecutorResult(
                    task_id=task_id,
                    outcome="failure",
                    summary=f"Claude Code timed out after {kwargs.get('timeout')}s and was killed",
                    output=stdout.decode("utf-8", errors="replace"),
                    files_modified=files_modified,
                    metadata={"error": "timeout"},
                )

            result = self._parse_result(stdout, stderr, task_id, returncode)
            result.files_modified = files_modified
            result.metadata.setdefault("session_id", session_id)
            result.metadata["session_resumable"] = not kwargs.get("no_session_persistence")
            return result

        except LaunchError as e:
            return e.result(task_id)
        except FileNotFoundError:
            return ExecutorResult(
                task_id=task_id,
                outcome="failure",
                summary=f"Claude Code CLI not found at: {self.claude_path}",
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

    def _parse_result(
        self,
        stdout: bytes,
        stderr: bytes,
        task_id: str,
        return_code: int | None,
    ) -> ExecutorResult:
        """Parse Claude Code JSON output into ExecutorResult.

        Expected JSON format (from --output-format json):
        {
            "type": "result",
            "subtype": "success" | "error" | ...,
            "is_error": bool,
            "duration_ms": int,
            "duration_api_ms": int,
            "num_turns": int,
            "result": "...",  # The main response text
            "session_id": "uuid",
            "total_cost_usd": float,
            "usage": {...},
            "modelUsage": {...},
            ...
        }
        """
        stdout_str = stdout.decode("utf-8", errors="replace")
        stderr_str = stderr.decode("utf-8", errors="replace")

        # Locate the final result envelope in the stream (or a lone JSON object)
        try:
            data = self._final_result(stdout_str)
            if data is None:
                raise json.JSONDecodeError("no result event in output", stdout_str, 0)

            # Extract result text
            result_text = data.get("result", "")

            # Determine outcome from JSON fields
            is_error = data.get("is_error", False)
            subtype = data.get("subtype", "")

            # A call the provider refused is not evidence about the harness
            # that would have served it. `runtime/replay.py` has filtered on
            # this field since it was written and this adapter never set it,
            # so on the default executor the filter had nothing to filter —
            # which is how 61 of 65 runs in one campaign carried a rate limit
            # into the aggregates as if they were results.
            #
            # pi's stream says outright which turn the provider rejected. The
            # Claude Code CLI does not, so the rule here is one the envelope
            # can actually support: **the model was never given a turn**, or
            # the error text names something only a provider says. It is a
            # heuristic and deliberately a narrow one — a false positive here
            # silently drops a real result, which is worse than the disease.
            provider_error = ""
            if is_error or return_code != 0 or subtype == "error":
                outcome = "failure"
                if data.get("num_turns", 0) == 0 or _PROVIDER_REFUSED.search(
                    str(result_text)[:2000]
                ):
                    provider_error = (str(result_text)[:300] or subtype or "provider error").strip()
            elif subtype == "partial":
                # Only the protocol decides "partial" — a result text merely
                # containing the word used to downgrade real successes
                outcome = "partial"
            else:
                outcome = "success"

            # Extract cost info
            cost = {}
            if "total_cost_usd" in data:
                cost["total_usd"] = data["total_cost_usd"]
            if "usage" in data:
                cost["usage"] = data["usage"]
            if "modelUsage" in data:
                cost["model_usage"] = data["modelUsage"]

            # Extract metadata, including the normalized usage summary every
            # adapter provides (see ExecutorResult docs): tokens, cost, turns
            usage = data.get("usage") or {}
            metadata = {
                "session_id": data.get("session_id", task_id),
                "num_turns": data.get("num_turns", 0),
                "duration_ms": data.get("duration_ms", 0),
                "duration_api_ms": data.get("duration_api_ms", 0),
                "subtype": subtype,
                "usage": {
                    "input_tokens": usage.get("input_tokens", 0),
                    "output_tokens": usage.get("output_tokens", 0),
                    "cache_read_tokens": usage.get("cache_read_input_tokens", 0),
                    "cache_write_tokens": usage.get("cache_creation_input_tokens", 0),
                    "cost_usd": data.get("total_cost_usd"),
                    "turns": data.get("num_turns", 0),
                    "duration_ms": data.get("duration_ms", 0),
                    "provider_error": provider_error,
                },
            }

            # Include any subagent results
            if "subagent_results" in data:
                metadata["subagent_results"] = data["subagent_results"]

            return ExecutorResult(
                task_id=task_id,
                outcome=outcome,
                # Full final text — the evaluator parses structured answers
                # from here; truncate at display time, not here.
                summary=result_text if result_text else "No result",
                output=stdout_str,
                cost=cost,
                metadata=metadata,
            )

        except json.JSONDecodeError:
            # If not JSON, treat raw output as result
            combined_output = stdout_str
            if stderr_str:
                combined_output += f"\n\nSTDERR:\n{stderr_str}"

            outcome = "failure" if return_code != 0 else "success"

            return ExecutorResult(
                task_id=task_id,
                outcome=outcome,
                summary=stdout_str[:500] if stdout_str else stderr_str[:500],
                output=combined_output,
                metadata={"parse_error": "non_json_output", "return_code": return_code},
            )

    @staticmethod
    def _json_lines(raw: str) -> list[dict[str, Any]]:
        """Parse a stream-json output into dicts, skipping non-JSON noise."""
        events: list[dict[str, Any]] = []
        for line in raw.split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                events.append(parsed)
        return events

    def _final_result(self, raw: str) -> dict[str, Any] | None:
        """The final result envelope: last type=result line, or a lone JSON object."""
        events = self._json_lines(raw)
        results = [e for e in events if e.get("type") == "result"]
        if results:
            return results[-1]
        if len(events) == 1:  # plain --output-format json compatibility
            return events[0]
        return None

    def parse_transcript(self, raw_output: str) -> list[TranscriptEvent]:
        """Normalize Claude Code's stream-json into TranscriptEvents."""
        events: list[TranscriptEvent] = []
        for item in self._json_lines(raw_output):
            item_type = item.get("type")
            message = item.get("message") if isinstance(item.get("message"), dict) else {}
            content = message.get("content", []) if message else []
            if item_type == "assistant" and isinstance(content, list):
                for block in content:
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
                    elif block_type == "tool_use":
                        events.append(
                            TranscriptEvent(
                                "tool_call",
                                "assistant",
                                json.dumps(block.get("input", {}), ensure_ascii=False),
                                tool=str(block.get("name", "")),
                                meta={"id": block.get("id", "")},
                            )
                        )
            elif item_type == "user" and isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        events.append(
                            TranscriptEvent(
                                "tool_result",
                                "tool",
                                self._block_text(block.get("content", "")),
                                meta={
                                    "id": block.get("tool_use_id", ""),
                                    "is_error": bool(block.get("is_error")),
                                },
                            )
                        )
            elif item_type == "result":
                events.append(
                    TranscriptEvent(
                        "error" if item.get("is_error") else "result",
                        "assistant",
                        str(item.get("result", "")),
                        meta={
                            "cost_usd": item.get("total_cost_usd"),
                            "duration_ms": item.get("duration_ms"),
                            "num_turns": item.get("num_turns"),
                        },
                    )
                )
        return events

    @staticmethod
    def _block_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                str(b.get("text", ""))
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            )
        return str(content)

    @property
    def name(self) -> str:
        """Human-readable name for this executor."""
        return f"ClaudeCode({self.model})"
