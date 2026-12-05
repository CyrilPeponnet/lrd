"""Generic CLI executor — an adapter defined entirely in configuration.

Any coding agent that (a) runs one prompt non-interactively, (b) puts its
answer on stdout or in a file, and (c) sets a meaningful exit code can be an
LRD executor without writing Python:

    executors:
      codex:
        adapter: command
        description: "OpenAI Codex. Strong on large refactors."
        command: [codex, exec, --json, --sandbox, workspace-write, "{goal}"]
        context: {mode: file, path: AGENTS.md}
        output: {mode: file, arg: --output-last-message}
        parse: {format: jsonl, usage: {input: usage.input_tokens}}

      dsh:
        adapter: command
        description: "DeepSeek Harness. Plain text only."
        command: [dsh, --profile, headless, "{goal}"]
        env: {DSH_MODEL: deepseek-chat}     # some CLIs configure via env, not flags

Placeholders in ``command``/``env`` are substituted from the profile's own
settings plus ``{goal}`` and ``{system_prompt}``; a placeholder with no value
drops its argument, so one template serves CLIs with and without a --model flag.

Three ways to get the answer, all data:

- ``output.mode: stdout`` (default) — stdout is the answer
- ``output.mode: file`` — the CLI writes the final message to a file we name
  and pass via ``output.arg`` (Codex's ``--output-last-message``)
- ``parse.format: jsonl`` — pick the answer and usage out of a JSONL stream
  using dotted paths, for CLIs that stream structured events

Fidelity follows the CLI: plain mode gives outcome and summary; ``parse``
adds usage and turn-level transcript events where the CLI emits them.
"""

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from lrd.engine.base import Executor, ExecutorResult, TranscriptEvent, run_subprocess

PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


def _dotted(data: Any, path: str) -> Any:
    """Follow a dotted path into nested dicts; None when it doesn't resolve."""
    current = data
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


class CommandExecutor(Executor):
    """An executor described by configuration rather than code."""

    def __init__(
        self,
        command: list[str] | None = None,
        context: dict[str, Any] | None = None,
        output: dict[str, Any] | None = None,
        parse: dict[str, Any] | None = None,
        env: dict[str, str] | None = None,
        success_exit: list[int] | None = None,
        label: str = "",
        **settings: Any,
    ):
        """Initialize from a profile.

        Args:
            command: argv template, e.g. ``[claude, -p, --model, "{model}", "{goal}"]``.
            context: How LRD's context reaches the CLI —
                ``{mode: flag, arg: --append-system-prompt}`` or
                ``{mode: file, path: AGENTS.md}`` or ``{mode: none}``.
            output: ``{mode: stdout}`` (default) or
                ``{mode: file, arg: --output-last-message}``.
            parse: ``{format: jsonl, final: {...}, usage: {...}}`` for structured streams.
            env: Extra environment variables (placeholders allowed).
            success_exit: Exit codes meaning success (default ``[0]``).
            label: Display name; defaults to the command's first word.
            skills_layout: Relative path inside LRD's skill stage where this
                CLI looks, e.g. ``.claude/skills``; omit if it cannot.
            **settings: Free-form values usable as placeholders (model, provider, ...).
        """
        if not command:
            raise ValueError("a command executor needs a `command` template")
        self.command = list(command)
        # Where this CLI discovers staged skills, so adding a harness that
        # reads SKILL.md stays a config change. Reference the stage in the
        # argv template with {skills_stage}.
        self.skills_layout = str(settings.pop("skills_layout", "") or "") or None
        self.context = context or {}
        self.output = output or {}
        self.parse = parse or {}
        # `env` here allows placeholders, so it is kept raw rather than passed
        # to the base; the base is still initialised, for everything else it
        # owns — the sandbox prefix above all, which a config-defined adapter
        # must honour like any other.
        super().__init__()
        self.env = env or {}
        self.success_exit = success_exit or [0]
        self.settings = settings
        self.label = label or Path(self.command[0]).name

    def _substitute(self, template: str, values: dict[str, str]) -> str | None:
        """Fill placeholders; None when a referenced value is missing."""
        missing = False

        def replace(match: re.Match[str]) -> str:
            nonlocal missing
            value = values.get(match.group(1))
            if value in (None, ""):
                missing = True
                return ""
            return str(value)

        rendered = PLACEHOLDER.sub(replace, template)
        return None if missing else rendered

    def _build_argv(self, values: dict[str, str]) -> list[str]:
        """Render the argv template, dropping args whose placeholder is unset."""
        argv: list[str] = []
        for index, item in enumerate(self.command):
            rendered = self._substitute(item, values)
            if rendered is None:
                # Drop this argument and the flag introducing it, so a template
                # written for a CLI with --model also serves one without
                if argv and index and self.command[index - 1].startswith("-"):
                    argv.pop()
                continue
            argv.append(rendered)
        return argv

    async def execute(
        self,
        goal: str,
        work_dir: Path,
        task_id: str,
        system_prompt: str = "",
        **kwargs: Any,
    ) -> ExecutorResult:
        """Run the configured CLI once and normalize what it returns."""
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)

        values: dict[str, str] = {
            **{k: str(v) for k, v in self.settings.items()},
            **{k: str(v) for k, v in kwargs.items() if isinstance(v, str | int | float)},
            "goal": goal,
            "system_prompt": system_prompt,
            "work_dir": str(work_dir),
        }

        try:
            argv = self._build_argv(values)
            argv += self._context_args(work_dir, system_prompt)

            with tempfile.TemporaryDirectory() as tmp:
                answer_file = self._output_file(tmp)
                if answer_file:
                    argv += [str(self.output.get("arg")), str(answer_file)]

                env = {**os.environ, **self.task_env}
                for key, template in self.env.items():
                    rendered = self._substitute(str(template), values)
                    if rendered is not None:
                        env[key] = rendered

                stdout, stderr, returncode, timed_out = await run_subprocess(
                    self.wrap(argv), cwd=work_dir, env=env, timeout=kwargs.get("timeout")
                )
                self.settle(work_dir)
                if timed_out:
                    return ExecutorResult(
                        task_id=task_id,
                        outcome="failure",
                        summary=f"{self.label} timed out after {kwargs.get('timeout')}s",
                        output=stdout.decode("utf-8", "replace"),
                        metadata={"error": "timeout"},
                    )

                answer = ""
                if answer_file and Path(answer_file).exists():
                    answer = Path(answer_file).read_text()

            return self._result(stdout, stderr, returncode, task_id, answer)

        except FileNotFoundError:
            return ExecutorResult(
                task_id=task_id,
                outcome="failure",
                summary=f"{self.label} not found: {self.command[0]}",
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

    def _context_args(self, work_dir: Path, system_prompt: str) -> list[str]:
        """Deliver LRD's context the way this CLI accepts it."""
        if not system_prompt:
            return []
        mode = self.context.get("mode", "none")
        if mode == "flag":
            return [str(self.context.get("arg", "--append-system-prompt")), system_prompt]
        if mode == "file":
            path = work_dir / str(self.context.get("path", "AGENTS.md"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(system_prompt)
            self._exclude_from_git(work_dir, path.name)
        return []

    def _output_file(self, tmp: str) -> Path | None:
        """Where the CLI should write its final message, when it supports that."""
        if self.output.get("mode") == "file" and self.output.get("arg"):
            return Path(tmp) / "answer.txt"
        return None

    @staticmethod
    def _exclude_from_git(work_dir: Path, name: str) -> None:
        """Keep an injected context file out of the deliverable branch."""
        if not (work_dir / ".git").exists():
            return
        try:
            from lrd.core import git

            result = git._run_git(
                "rev-parse", "--git-path", "info/exclude", cwd=work_dir, check=False
            )
            if result.returncode != 0:
                return
            exclude = Path(result.stdout.strip())
            if not exclude.is_absolute():
                exclude = work_dir / exclude
            existing = exclude.read_text() if exclude.exists() else ""
            if name not in existing:
                exclude.parent.mkdir(parents=True, exist_ok=True)
                exclude.write_text(existing + f"{name}\n")
        except OSError:
            pass

    def _result(
        self, stdout: bytes, stderr: bytes, returncode: int | None, task_id: str, answer: str
    ) -> ExecutorResult:
        """Normalize the run into an ExecutorResult."""
        stdout_str = stdout.decode("utf-8", "replace")
        stderr_str = stderr.decode("utf-8", "replace")
        outcome = "success" if returncode in self.success_exit else "failure"

        summary = answer.strip()
        usage: dict[str, Any] = {}
        if self.parse.get("format") == "jsonl":
            parsed_summary, usage = self._parse_jsonl(stdout_str)
            summary = summary or parsed_summary
        summary = summary or stdout_str.strip() or stderr_str.strip() or "No result"

        metadata: dict[str, Any] = {"return_code": returncode}
        if usage:
            metadata["usage"] = usage
        return ExecutorResult(
            task_id=task_id,
            outcome=outcome,
            summary=summary,
            output=stdout_str,
            metadata=metadata,
        )

    def _events(self, raw: str) -> list[dict[str, Any]]:
        events = []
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

    def _matches(self, event: dict[str, Any], match: dict[str, Any]) -> bool:
        return all(_dotted(event, key) == value for key, value in match.items())

    def _parse_jsonl(self, raw: str) -> tuple[str, dict[str, Any]]:
        """Pull the final message and usage out of a JSONL stream, per config."""
        final_spec = self.parse.get("final") or {}
        usage_spec = self.parse.get("usage") or {}
        summary = ""
        usage: dict[str, Any] = {}

        for event in self._events(raw):
            if final_spec and self._matches(event, final_spec.get("match") or {}):
                text = _dotted(event, str(final_spec.get("text", "")))
                if isinstance(text, str) and text:
                    summary = text
            for key, path in usage_spec.items():
                value = _dotted(event, str(path))
                if value is not None:
                    usage[key] = value
        return summary, usage

    def parse_transcript(self, raw_output: str) -> list[TranscriptEvent]:
        """Turn-level events when the CLI streams them; one result event otherwise."""
        if self.parse.get("format") != "jsonl":
            return [TranscriptEvent("result", text=raw_output)] if raw_output else []

        steps_spec = self.parse.get("steps") or {}
        events: list[TranscriptEvent] = []
        for event in self._events(raw_output):
            for kind, spec in steps_spec.items():
                if self._matches(event, spec.get("match") or {}):
                    text = _dotted(event, str(spec.get("text", ""))) or ""
                    tool = _dotted(event, str(spec.get("tool", ""))) or ""
                    events.append(TranscriptEvent(kind, text=str(text), tool=str(tool)))
        return events

    @property
    def name(self) -> str:
        target = self.settings.get("model") or self.settings.get("provider") or ""
        return f"{self.label}({target})" if target else self.label
