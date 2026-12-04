"""Commands that are not part of a group: `run`, `status`, `executors`, `completion`.

`run` is also the default — `lrd "some goal"` with no subcommand is rewritten
to it, which is why `app.main` checks the first word against the registered
top-level names before argparse ever sees it.
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lrd.cli.commands.daemon import _declared_capabilities
from lrd.cli.registry import arg, command
from lrd.cli.ui import err, warn


def _export_environment(data_path: str, config: str = "") -> None:
    """Make this instance reachable from every subprocess LRD spawns.

    Executors inherit `os.environ`, and skills tell the agent to run plain
    `lrd ...` commands. Both need to work from a task work dir: the data path
    has to travel, and the console script has to be on PATH even when the
    venv was never activated.

    The config travels for the same reason. Anything that lives in config
    rather than the data directory — the fleet remote above all — is
    invisible to a plain `lrd ...` inside a task, because `--config` defaults
    to a relative `config.yaml` that is not there. An agent told by its skills
    to run `lrd fleet peers` got "No fleet remote configured" and had no way
    to know the daemon was federated at all. One worked around it by finding
    the daemon's config file and passing `--config` itself, after thirteen
    attempts; that should not be something an agent has to deduce.
    """
    os.environ["LRD_DATA_PATH"] = str(Path(data_path).resolve())
    if config:
        resolved = Path(config).expanduser()
        if resolved.is_file():
            os.environ["LRD_CONFIG"] = str(resolved.resolve())
    bin_dir = str(Path(sys.executable).parent)
    path = os.environ.get("PATH", "")
    if bin_dir not in path.split(os.pathsep):
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{path}" if path else bin_dir


@command(
    "completion",
    help="Shell completion setup (bash, zsh, fish)",
    args=[
        arg("shell", nargs="?", choices=["bash", "zsh", "fish"], help="Your shell"),
        arg(
            "--check",
            action="store_true",
            help="Diagnose completion: is lrd on PATH, and does it answer the protocol?",
        ),
    ],
)
def cmd_completion(args: argparse.Namespace) -> int:
    """Print the shell snippet that enables completion for `lrd`.

    Args:
        args: Parsed arguments (shell).

    Returns:
        Exit code.
    """
    from lrd.completion import RC_FILES, probe, resolve_executable, shellcode
    from lrd.core.console import console, ok

    if getattr(args, "check", False):
        console.print("[heading]Completion check[/heading]")
        resolved, problem = resolve_executable()
        if resolved:
            ok(f"`lrd` on PATH: {resolved}")
        if problem:
            warn(problem)

        try:
            import argcomplete  # noqa: F401

            ok("argcomplete is installed for the interpreter running this command")
        except ImportError:
            err("argcomplete is not installed here — run: pip install argcomplete")
            return 1

        responded, detail = probe()
        if responded:
            ok(f"completion protocol answers: {detail}")
            console.print()
            console.print(
                "[dim]The backend works. If TAB still shows files, the shell has not "
                'registered it — run[/dim] [info]eval "$(lrd completion zsh)"[/info] '
                "[dim]in that shell (after oh-my-zsh/compinit, not before), then[/dim] "
                "[info]hash -r[/info]."
            )
            return 0
        err(f"completion protocol did not answer: {detail}")
        console.print(
            "[dim]That binary is what your shell runs on TAB. Reinstall it with[/dim] "
            "[info]pip install -e .[/info] [dim]in its environment.[/dim]"
        )
        return 1

    try:
        code = shellcode(args.shell)
    except ImportError:
        err("argcomplete is not installed — run: pip install argcomplete")
        return 1
    except ValueError as e:
        err(str(e))
        return 1

    # Completions are served by the `lrd` on PATH, which may not be this one.
    # warn() goes to stderr, so it reaches the user even while stdout is eval'd.
    resolved, problem = resolve_executable()
    if problem:
        warn(problem)

    # Plain stdout: this output is meant to be eval'd
    print(code)

    if sys.stdout.isatty():
        console.print()
        console.print(f"[dim]Keep it — add to {RC_FILES[args.shell]}:[/dim]")
        console.print(f'  [info]eval "$(lrd completion {args.shell})"[/info]')
        if resolved and not problem:
            console.print(f"[dim]Completions will be served by[/dim] {resolved}")
        console.print(
            "[dim]Completes task ids, experiment names, skills and memory addresses "
            "from the instance at --data-path.[/dim]"
        )
    return 0


@command(
    "executors",
    help="List executor profiles and how tasks are routed",
)
def cmd_executors(args: argparse.Namespace) -> int:
    """List this instance's executor profiles.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.core.config import load_config
    from lrd.core.console import console, escape, table
    from lrd.engine.pool import ExecutorPool

    daemon_section: dict[str, Any] = {}
    config_path = Path(args.config)
    if config_path.exists():
        try:
            daemon_section = load_config(config_path).get("daemon", {}) or {}
        except Exception as e:
            warn(f"Could not load config: {e}")

    pool = ExecutorPool.from_config(
        daemon_section.get("executors"),
        daemon_section.get("executor", ""),
        daemon_section.get("executor_config"),
    )
    evaluator = daemon_section.get("evaluator") or pool.default
    policy = daemon_section.get("executor_policy", "default")

    t = table("Profile", "Adapter", "Settings", "Description", title="Executor profiles")
    for name, profile in pool.profiles.items():
        roles = []
        if name == pool.default:
            roles.append("[ok]default[/ok]")
        if name == pool.resolve(evaluator):
            roles.append("[info]evaluator[/info]")
        label = f"[accent]{escape(name)}[/accent]"
        if roles:
            label += f"\n{' · '.join(roles)}"
        settings = ", ".join(f"{k}={v}" for k, v in profile.config.items() if k != "description")
        t.add_row(
            label,
            escape(profile.adapter),
            escape(settings[:60]),
            escape(profile.description or "—"),
        )
    console.print(t)
    console.print(f"[dim]Selection policy:[/dim] {escape(policy)}")
    if len(pool) == 1:
        console.print(
            "[dim]Define more under[/dim] daemon.executors [dim]to route tasks per goal.[/dim]"
        )
    return 0


@command(
    "run",
    help="Run engine with a goal",
    args=[
        arg("goal", nargs="*", help="Goal to execute"),
    ],
)
def cmd_run(args: argparse.Namespace) -> int:
    """Run a single goal via the executor.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    import asyncio

    from lrd.engine import ExecutorResult, get_executor

    goal = " ".join(args.goal) if args.goal else None
    if not goal:
        err("No goal provided")
        return 1

    data_path = Path(args.data_path)
    work_dir = data_path / "workspace" / "run"
    work_dir.mkdir(parents=True, exist_ok=True)

    # Get executor config
    executor_name = getattr(args, "executor", "claude_code")
    model = getattr(args, "model", "sonnet")

    # Unique per invocation. The id was the constant "cli-run", and
    # `ClaudeCodeExecutor` derives a session id from it with
    # `uuid5(NAMESPACE_DNS, task_id)` — a pure function, so every `lrd run`
    # ever issued asked for session fc728651-3b17-5f88-805b-d54be9b6e5ac and
    # every one after the first was refused with "Session ID is already in
    # use". Timestamp first so runs sort, random suffix so two in the same
    # second do not collide.
    task_id = f"cli-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"

    async def run_goal() -> ExecutorResult:
        executor = get_executor(executor_name, model=model)
        return await executor.execute(
            goal=goal,
            work_dir=work_dir,
            task_id=task_id,
            system_prompt="",
        )

    print(f"Running goal: {goal[:80]}...")
    result = asyncio.run(run_goal())

    print(f"\nOutcome: {result.outcome}")
    print(f"Summary: {result.summary}")

    return 0 if result.is_success() else 1


@command(
    "status",
    help="Show status",
)
def cmd_status(args: argparse.Namespace) -> int:
    """Show LRD status.

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    from lrd.capabilities.index import load_index
    from lrd.capabilities.skills import load_skills
    from lrd.core.console import console, header
    from lrd.engine.executors import list_executors

    data_path = Path(args.data_path)

    header("LRD Status")

    memory_git = data_path / "memory" / ".git"
    memory_state = "[ok]OK[/ok]" if memory_git.exists() else "[warn]Not initialized[/warn]"
    console.print(f"[dim]Executors:[/dim]  {', '.join(list_executors())}")
    console.print(f"[dim]Memory Git:[/dim] {memory_state}")

    # Skills, and how many a run would actually be offered
    from lrd.capabilities.skills import usable_skills

    skills = load_skills(data_path / "skills")
    usable, withheld = usable_skills(
        skills, _declared_capabilities(getattr(args, "config", "config.yaml"))
    )
    line = f"{len(skills)} loaded"
    if withheld:
        line += f" [warn]({len(withheld)} withheld — see 'lrd skills list')[/warn]"
    console.print(f"[dim]Skills:[/dim]     {line}")

    # The commit index: a typed activity log, so say what KIND of activity
    # rather than a bare count. "Index: 0 entries" was the only thing this
    # ever printed, because nothing built it.
    try:
        index = load_index(data_path / "workspace" / "index.json")
        if index:
            from collections import Counter

            kinds = Counter(entry.type for entry in index)
            summary = "  ".join(f"{n} {kind}" for kind, n in kinds.most_common(5))
            console.print(f"[dim]Index:[/dim]      {len(index)} entries  [dim]{summary}[/dim]")
        else:
            console.print(
                "[dim]Index:[/dim]      [dim]not built — the daemon builds it on start[/dim]"
            )
    except Exception:
        console.print("[dim]Index:[/dim]      [dim]not built[/dim]")

    # Skills
    try:
        if skills:
            from lrd.core.console import escape

            console.print("\n[heading]Available Skills[/heading]")
            unusable = {s.name for s, _ in withheld}
            for skill in skills[:10]:
                mark = " [warn](withheld)[/warn]" if skill.name in unusable else ""
                console.print(
                    f"  [info]{skill.name}[/info]{mark}"
                    f" [dim]{escape(skill.description[:50])}...[/dim]"
                )
    except Exception:
        pass

    return 0
