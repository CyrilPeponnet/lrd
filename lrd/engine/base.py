"""Base executor interface and result types.

This module defines the generic executor interface that all implementations
must follow. The executor is the "hands" of the three-actor architecture -
it receives a goal and executes it, returning a structured result.

Architecture:
    Orchestrator (LRD) -> Executor (swappable) -> Evaluator (LLM)
"""

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# The contract marker (templates/prompts/core_system.md).
MARKER = "LRD-HEADLINE:"


#: Set in a confined executor's environment. What runs under it writes files
#: and leaves git to the daemon.
CONFINED = "LRD_CONFINED"


@dataclass
class ExecutorResult:
    """Output from any executor - generic, executor-agnostic.

    This is the standardized output format that all executors must produce.
    It captures the essential information needed for evaluation and learning.

    Attributes:
        task_id: Unique identifier for this execution
        outcome: Result status - 'success', 'partial', or 'failure'
        summary: Human-readable summary of what happened
        output: Raw output from the executor (logs, responses, etc.)
        files_modified: List of file paths that were changed
        transcript_path: Path to the persisted raw transcript, if saved
        cost: Cost information (tokens, API calls, dollars, etc.) — the
            adapter's native shape
        metadata: Additional executor-specific data. Every adapter also puts
            a normalized ``usage`` dict here: input_tokens, output_tokens,
            cache_read_tokens, cache_write_tokens, cost_usd, turns,
            duration_ms (the orchestrator adds tool_calls from the transcript)
    """

    task_id: str
    outcome: str  # success | partial | failure
    summary: str
    output: str = ""
    files_modified: list[str] = field(default_factory=list)
    transcript_path: str = ""
    cost: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def is_success(self) -> bool:
        """Check if execution succeeded."""
        return self.outcome == "success"

    def is_failure(self) -> bool:
        """Check if execution failed."""
        return self.outcome == "failure"

    def headline(self, limit: int = 80) -> str:
        """One line naming what happened — see `headline_from`."""
        return headline_from(self.summary, self.output, limit=limit)


def never_ran(result: "ExecutorResult") -> bool:
    """True when the executor failed without the model ever taking a turn.

    The provider refused the call, or the adapter came back with no turn at
    all — a missing key, a sandbox that denies the executor its own config,
    a binary that is not there. None of that is about the task, so the task
    must not be spent on it. Narrow on purpose: a timeout, or a run that
    took one turn and then failed, is a real attempt and stays one.
    """
    if result.is_success():
        return False
    usage = result.metadata.get("usage")
    if isinstance(usage, dict):
        return bool(usage.get("provider_error")) or not int(usage.get("turns") or 0)
    # The Claude Code CLI exits before writing its JSON envelope when it
    # cannot start at all.
    return result.metadata.get("parse_error") == "non_json_output"


#: Seconds a profile's `resolve:` command may take.
RESOLVE_TIMEOUT = 60


class LaunchError(Exception):
    """The executor could not be started: its profile's `resolve:` command failed."""

    def result(self, task_id: str) -> "ExecutorResult":
        # Zero turns: `never_ran`, so the task is not spent on it.
        return ExecutorResult(
            task_id=task_id,
            outcome="failure",
            summary=f"Could not start the executor: {self}",
            metadata={"error": "launch_failed", "usage": {"turns": 0}},
        )


def verified(result: "ExecutorResult") -> bool | None:
    """Did the run pass its verifier *and* deliver? None if there was no verifier.

    The one definition every record uses — a task's outcome, an experiment
    arm, the experiment's counters — because a paired comparison is only a
    comparison if both sides count the same thing. It must mean the
    deliverable passed, not the working tree: a 20-task run had 15 gates pass
    and 10 branches carrying a commit, so five verified passes were for work
    that existed nowhere a reviewer would look.
    """
    gate = result.metadata.get("gate") or {}
    if not gate:
        return None
    return bool(gate.get("passed")) and result.metadata.get("deliverable") != "no_commits"


def board_task(task_id: str, kwargs: dict[str, Any]) -> str:
    """The board task a run belongs to, for `LRD_TASK_ID`: a gate retry runs as `<task>-rN`."""
    return str(kwargs.get("board_task_id") or task_id)


def headline_from(*texts: str, limit: int = 80) -> str:
    """One line naming what happened, for a listing that shows a hundred rows.

    `LRD-HEADLINE:` from the contract if the executor wrote one, else the
    first line of the first text given. That fallback is what every listing
    used to show, and it is the reason the marker exists: a model's closing
    message opens with "I've completed the task. Here's a summary of the
    changes:", so the first 80 characters of a hundred rows were the same 80
    characters and the column carried no information at all.

    It falls back rather than blanking, because the marker is a contract an
    executor may not honour and a row with poor text still beats an empty one.
    """
    for source in texts:
        for line in source.splitlines():
            # Models emphasise the markers ("**LRD-HEADLINE:** ...") often
            # enough that refusing those would lose most of the real ones.
            stripped = line.strip().lstrip("*#> ").strip()
            if stripped.upper().startswith(MARKER):
                # One pass over the whole set: "** `text`" leaves a space
                # between the emphasis and the quote, and strip() stops at
                # the first character not in its set.
                text = stripped[len(MARKER) :].strip(" *`_")
                if text:
                    return text[:limit]
    for source in texts:
        first = source.strip().splitlines()[0].strip() if source.strip() else ""
        if first:
            return first[:limit]
    return ""


@dataclass
class TranscriptEvent:
    """One step of an execution, normalized across executors.

    Every adapter translates its native stream (Claude Code stream-json, pi
    JSONL, ...) into this shape so audit tooling is executor-agnostic.

    Attributes:
        kind: message | thinking | tool_call | tool_result | result | error
        role: assistant | user | tool | system
        text: Human-readable content (tool input/output, message text)
        tool: Tool name for tool_call / tool_result
        meta: Executor-specific extras (tokens, cost, duration, ids)
    """

    kind: str
    role: str = "assistant"
    text: str = ""
    tool: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "role": self.role,
            "text": self.text,
            "tool": self.tool,
            "meta": self.meta,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TranscriptEvent":
        return cls(
            kind=str(data.get("kind", "message")),
            role=str(data.get("role", "assistant")),
            text=str(data.get("text", "")),
            tool=str(data.get("tool", "")),
            meta=dict(data.get("meta") or {}),
        )


def git_signing_env(key: str | Path | None, env: dict[str, str]) -> dict[str, str]:
    """Make `git commit` sign with **this instance's own key**, under confinement.

    `gpg` cannot sign inside the sandbox: it tries to *spawn* gpg-agent, and
    the runtime blocks the process and the bind, so every commit in a task
    worktree fails. The obvious response is to turn signing off, and it is
    the wrong one — an instance already has an ed25519 identity, the one it
    signs its task submissions with. Git has signed with SSH keys since
    2.34, `ssh-keygen -Y sign` reads the key file directly, and there is no
    agent to spawn. So the history an agent writes can be attributable to the
    agent that wrote it, which is the point of giving it an identity at all.

    Why this matters more than a tidy commit log. Left to itself the executor
    discovers that commits fail, works around it by disabling signing, and
    **writes itself a memory saying to do that** — measured, twice, on
    independent instances. After which it disables signing *pre-emptively*,
    on every run, whether or not anything would have failed: 98 calls over 49
    runs, 23.7% of every tool call on that corpus, with its own
    `GIT_CONFIG_COUNT=1` clobbering whatever the harness had set. A harness
    that makes a correct action impossible does not merely lose that action;
    it teaches a workaround that outlives the defect.

    Layered over any `GIT_CONFIG_COUNT` already in the environment, so an
    operator who configures git this way keeps theirs. Returns nothing when
    the instance has no key — there is then no identity to sign with, and
    inventing one would be worse than leaving git alone.
    """
    if not key or not Path(key).exists():
        return {}
    try:
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        count = 0
    settings = [
        ("gpg.format", "ssh"),
        ("user.signingkey", str(key)),
        ("commit.gpgsign", "true"),
        ("tag.gpgsign", "true"),
    ]
    out = {f"GIT_CONFIG_KEY_{count + i}": k for i, (k, _) in enumerate(settings)}
    out.update({f"GIT_CONFIG_VALUE_{count + i}": v for i, (_, v) in enumerate(settings)})
    out["GIT_CONFIG_COUNT"] = str(count + len(settings))
    return out


class Executor(ABC):
    """Generic executor interface.

    Implementations (like ClaudeCodeExecutor) inherit this and provide
    their own execute() implementation. The interface is intentionally
    minimal - just execute a goal and return a result.

    The executor is a black box from the orchestrator's perspective.
    It receives:
    - A goal (what to do)
    - A working directory (where to do it)
    - A task ID (for tracking)
    - A system prompt (context about the agent)
    - Additional kwargs (executor-specific options)

    And returns an ExecutorResult with the outcome.

    `resumes_sessions` says whether this adapter can continue a run it left:
    when it is true, `execute(..., resume_session=<id>)` picks the
    conversation up where it stopped, and the result's metadata carries the
    `session_id` with `session_resumable: True`. A task that parked to ask
    someone something then resumes the same session with the answer, rather
    than a fresh run reconstructing what it had been doing.
    """

    # Where this harness discovers skills, relative to a directory LRD stages
    # for the run — '.claude/skills' for Claude Code, 'skills' for pi. None
    # means it cannot discover them, and LRD falls back to naming skills in
    # the system prompt. Every harness that reads the Agent Skills standard
    # handles progressive disclosure itself, so staging is all LRD owes it.
    skills_layout: str | None = None
    #: Can `execute(resume_session=...)` continue a previous session?
    resumes_sessions: bool = False

    def __init__(self, env: dict[str, str] | None = None, sandbox: list[str] | None = None) -> None:
        """
        Args:
            env: Environment overrides for this profile's subprocesses.
            sandbox: Argv prepended to every command this executor spawns.
        """
        self.env = {str(k): str(v) for k, v in (env or {}).items()}
        self.sandbox = list(sandbox or [])
        #: The profile's `resolve:` command (see `launch`). Set by the pool,
        #: like the sandbox, so no adapter has to know about it.
        self.resolve: list[str] = []
        #: This instance's own signing key. Set by the pool, because an
        #: executor has no idea which instance it belongs to and the identity
        #: is the instance's, not the adapter's.
        self.signing_key: str = ""
        #: Set for one confined task: the environment its git needs (its own
        #: object directory) and what the daemon does when the run ends,
        #: before any git of its own runs there (`settle`).
        self.task_env: dict[str, str] = {}
        self.adopt: Callable[[Path], None] | None = None

    def settle(self, work_dir: Path) -> None:
        """Take in what a confined run left for the daemon: its objects, its
        branch (`sandbox.adopt`). Called by every adapter as the run ends,
        before it looks at the work directory with git."""
        if self.adopt is not None:
            self.adopt(work_dir)

    def wrap(self, args: list[str]) -> list[str]:
        """The command to actually spawn, confined if this instance asked for it.

        One place, because confinement that lives in an adapter's own path
        setting is confinement that disappears when the profile changes
        adapter — which is exactly how it was lost once already. LRD does not
        implement any of it: the wrapper is somebody else's sandbox, and all
        this does is put it in front.
        """
        return [*self.sandbox, *args] if self.sandbox else list(args)

    def subprocess_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        """The orchestrator's environment, plus this profile's overrides.

        Per *profile*, so one executor can be pointed at a different gateway
        or config directory without touching anything global. A machine-wide
        harness config is shared by every other tool on that machine, and an
        LRD profile is not entitled to redefine it — the same reason tasks run
        in a worktree rather than the repo.

        Config sets it under the profile, e.g.::

            executors:
              local:
                adapter: pi
                env:
                  PI_CODING_AGENT_DIR: /srv/lrd/.lab/pi

        Values are passed verbatim, so use absolute paths: the subprocess runs
        in the task's work dir, not anywhere predictable. ``${VAR}`` in
        config.yaml is expanded by the config loader before it reaches here,
        which is how a credential stays out of the file.
        """
        import os

        merged = os.environ.copy()
        merged.update(self.env)
        merged.update(self.task_env)
        # Per-run variables, layered on last. The task's own id travels this
        # way: work an agent hands to a peer mid-task is delegated *on behalf
        # of that task*, and without the id the answer comes back addressed to
        # nothing and the task that asked waits for a reply it can never
        # receive.
        merged.update(extra or {})
        merged.update(git_signing_env(self.signing_key, merged))
        # Inside the sandbox no `.git` is writable, and `lrd memory add` must
        # not fail for it: it writes the file and the daemon commits it
        # (`CONFINED`, `capabilities/memory.py`).
        if self.sandbox:
            merged[CONFINED] = "1"
        else:
            merged.pop(CONFINED, None)
        return merged

    async def launch(
        self,
        args: list[str],
        work_dir: Path,  # noqa: ARG002 - the resolver deliberately does not run there
        extra: dict[str, str] | None = None,
    ) -> tuple[list[str], dict[str, str]]:
        """The command and environment to spawn: the profile resolved, then confined.

        A profile with `resolve:` names a command that prints what this run
        should add, as JSON — `{"args": [...], "env": {...}}`, a null value
        unsetting a variable. The args go right after the binary. This is how
        a launcher such as `lm` keeps owning the model, the endpoint and the
        key: LRD asks it on every run, so an edit to its profile reaches the
        next run and nothing is copied into LRD's config. With `resolve:` the
        adapters do not pass the profile's own model or provider.

        It runs here, in the daemon's process and outside the sandbox — as a
        verifier does — so the confined executor needs no access to whatever
        the resolver reads. A failure raises `LaunchError`, which the adapter
        reports as a run that never started.
        """
        env = self.subprocess_env(extra)
        if self.resolve:
            import json

            # Not in the work directory: the resolver runs unconfined, and a
            # directory a task wrote is where an interpreter looks for code
            # first (`python -m`, a local `node_modules`, a `.envrc`).
            out, err, rc, timed_out = await run_subprocess(
                self.resolve, cwd=Path.home(), env=env, timeout=RESOLVE_TIMEOUT
            )
            command = " ".join(self.resolve)
            if timed_out or rc != 0:
                said = err.decode(errors="replace").strip().splitlines()[-3:]
                why = f"timed out after {RESOLVE_TIMEOUT}s" if timed_out else f"exit {rc}"
                raise LaunchError(f"{command}: {why}: {' | '.join(said)}".rstrip(": "))
            try:
                got = json.loads(out)
                added = [str(a) for a in got.get("args") or []]
                changes = dict(got.get("env") or {})
            except (ValueError, AttributeError, TypeError) as e:
                raise LaunchError(f"{command} did not print {{args, env}} JSON: {e}") from e
            args = [args[0], *added, *args[1:]]
            for key, value in changes.items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = str(value)
        return self.wrap(args), env

    @abstractmethod
    async def execute(
        self,
        goal: str,
        work_dir: Path,
        task_id: str,
        system_prompt: str = "",
        **kwargs: Any,
    ) -> ExecutorResult:
        """Execute a goal in work_dir. Returns result.

        Args:
            goal: The task to accomplish (natural language)
            work_dir: Directory to execute in
            task_id: Unique identifier for this execution
            system_prompt: Context/instructions for the executor
            **kwargs: Executor-specific options (add_dirs, max_budget, etc.)

        Returns:
            ExecutorResult with outcome, summary, and metadata
        """
        ...

    @property
    def name(self) -> str:
        """Human-readable name for this executor."""
        return self.__class__.__name__

    def parse_transcript(self, raw_output: str) -> list[TranscriptEvent]:
        """Normalize this executor's raw output into transcript events.

        Adapters override this to expose turns and tool calls. The default
        treats the whole output as one final message so audit tooling always
        has something to show.
        """
        return [TranscriptEvent(kind="result", text=raw_output)] if raw_output else []

    @staticmethod
    def _git_snapshot(work_dir: Path) -> dict[str, str] | None:
        """Map of path -> porcelain status code for work_dir, or None if it
        isn't a git working tree.

        `git status --porcelain` covers modified, staged, and untracked
        paths in one call, which is all `files_modified` needs.
        """
        from lrd.core.git import _run_git

        result = _run_git(
            "status", "--porcelain=v1", "--untracked-files=all", cwd=work_dir, check=False
        )
        if result.returncode != 0:
            return None

        snapshot: dict[str, str] = {}
        for line in result.stdout.splitlines():
            if len(line) < 4:
                continue
            status, path = line[:2], line[3:]
            if " -> " in path:  # renames: "old -> new"
                path = path.split(" -> ", 1)[1]
            snapshot[path] = status
        return snapshot

    @staticmethod
    def _diff_snapshots(before: dict[str, str] | None, after: dict[str, str] | None) -> list[str]:
        """Paths that are new or whose status changed between two snapshots.

        Paths already dirty before execution and left in the same state are
        excluded — only what this run actually touched is reported. Not a
        git repo (after is None) yields no files_modified.
        """
        if after is None:
            return []
        before = before or {}
        return sorted(path for path, status in after.items() if before.get(path) != status)


async def run_subprocess(
    args: list[str],
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> tuple[bytes, bytes, int | None, bool]:
    """Run an executor CLI to completion with an optional hard timeout.

    Shared by adapters so every executor gets the same safety: a hung CLI
    is killed and reported instead of blocking the orchestrator forever.

    Returns:
        (stdout, stderr, returncode, timed_out)
    """
    import asyncio
    import contextlib
    import os
    import signal

    # Own process group so a timeout kills the CLI *and* everything it
    # spawned — a surviving child holding the stdout pipe would otherwise
    # keep communicate() blocked past the deadline.
    #
    # stdin is closed, not inherited. An executor CLI is headless by
    # definition, but several read stdin anyway and block on an empty
    # terminal until the timeout kills them — `pi --mode json` does exactly
    # that. Handing a batch process the orchestrator's terminal is never
    # what we want; a closed stdin makes it exit instead of hang.
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    # Drained into buffers rather than collected by `communicate()`, because
    # a timeout is exactly when the output matters and `communicate()` loses
    # it: `wait_for` cancels its internal readers, and everything buffered so
    # far goes with them. A second `communicate()` after the kill returns only
    # what was still in the pipe, which is usually nothing — so a run killed
    # at its deadline produced no transcript at all, and the one question
    # worth asking about it ("what was it doing for ten minutes?") had no
    # evidence behind it. Draining as it arrives keeps the partial output.
    out_buf, err_buf = bytearray(), bytearray()

    async def drain(stream: Any, buf: bytearray) -> None:
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return
            buf.extend(chunk)

    readers = [
        asyncio.create_task(drain(proc.stdout, out_buf)),
        asyncio.create_task(drain(proc.stderr, err_buf)),
    ]
    try:
        await asyncio.wait_for(asyncio.gather(*readers, proc.wait()), timeout=timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        # The readers end when the pipes close after the kill; bounded in case
        # a surviving child still holds one.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.gather(*readers, return_exceptions=True), 10)
        # Reap it. `communicate()` used to do this on the way past; without it
        # the killed process stays a zombie and returncode is never set.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), 10)
        return bytes(out_buf), bytes(err_buf), proc.returncode, True
    except asyncio.CancelledError:
        for reader in readers:
            reader.cancel()
        # A cancelled await does not stop the process it was waiting on. A
        # tournament that abandons its losers without this leaves them running
        # against the same repo, spending the same budget, unobserved.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        raise
    # And on a normal exit: whatever the run left behind in the background
    # (`cmd &` with its output redirected) would go on writing where the run
    # could, while the daemon reads and commits what it wrote.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    return bytes(out_buf), bytes(err_buf), proc.returncode, False
