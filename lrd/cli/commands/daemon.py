"""`lrd daemon` — the orchestrator loop.

One command, and the largest surface in the CLI: it selects connectors,
resolves executor profiles, and prints the banner that says whether the
executor is confined. The sandbox helpers live here because the banner is the
only place an operator finds out which of the two modes they are running.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lrd.cli._constants import STANDALONE_CONNECTORS
from lrd.cli.registry import arg, command
from lrd.cli.ui import warn

if TYPE_CHECKING:
    from lrd.runtime.daemon import DaemonConfig


def select_connectors(
    requested: str, configured: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Pick which connectors to run from a comma-separated list.

    The flag selects, it does not describe: a connector that needs settings
    keeps the ones config.yaml gave it, so naming it on the command line
    cannot quietly replace a configured remote with a default.

    Returns:
        The selected connectors, and any names that matched nothing.
    """
    selected: dict[str, Any] = {}
    unknown: list[str] = []
    for name in (part.strip() for part in requested.split(",")):
        if not name:
            continue
        if name in configured:
            selected[name] = configured[name]
        elif name in STANDALONE_CONNECTORS:
            selected[name] = dict(STANDALONE_CONNECTORS[name])
        else:
            unknown.append(name)
    return selected, unknown


def _reachable_framework(cfg: DaemonConfig) -> Path | None:
    """The `lrd` tree an **executor** reaches when it types `lrd`.

    Not the one this process imported. The daemon runs from the operator's
    environment and the executor runs from the profile's, and it is the
    executor that goes looking for a framework to repair — so a profile that
    overrides `PATH` to point at the instance's own venv has fixed the
    problem, and a banner reading `sys.modules` would still cry wolf.

    Resolving it means asking the interpreter beside that `lrd` where its
    package lives, which is a subprocess at startup. It is bounded, run once,
    and swallows everything: a banner is not worth failing a daemon over.
    """
    import os
    import shutil
    import subprocess

    profile = (cfg.executors or {}).get(cfg.executor) or {}
    path = (profile.get("env") or {}).get("PATH") or os.environ.get("PATH", "")
    exe = shutil.which("lrd", path=path)
    if not exe:
        return None

    python = Path(exe).with_name("python")
    if not python.exists():
        python = Path(exe).with_name("python3")
    if not python.exists():
        return None
    try:
        out = subprocess.run(
            [str(python), "-c", "import lrd,pathlib;print(pathlib.Path(lrd.__file__).resolve())"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or not out.stdout.strip():
        return None

    # The importable root — the directory that has to be inside the framework
    # for a repair to reach the code it is repairing. Deliberately **not**
    # "the enclosing git checkout": the first version of this returned None
    # when it could not find a `.git`, and None means no warning, so a
    # package resolving somewhere strange was reported as fine. A check that
    # says nothing when it cannot tell is worse than no check.
    #
    # It has already mattered. A repair task ran `pip install -e .` inside its
    # own worktree, which re-pointed this instance's editable install at a
    # scratch directory — one that is deleted before the next run. The
    # instance was then running its framework out of a throwaway.
    return Path(out.stdout.strip()).parent.parent


def _framework_lines(cfg: DaemonConfig, data_path: Path) -> list[str]:
    """Say which framework tree a self-repair task will find, and warn if two.

    `framework_repo` routes a repair task's worktree. It is **not a boundary**,
    and the difference has been measured: an instance told to repair
    `.lab/repair` found the defect in `/Users/…/lrd` instead, wrote a correct
    fix and committed it there, because the venv was an editable install and
    `lrd` on PATH resolved to the source repo. It followed the code it could
    see, which is the right instinct and the wrong tree.

    Nothing here enforces anything — the only enforcement LRD has is
    `daemon.sandbox`, and the banner already says whether that is on. What this
    prints is the one fact that makes the outcome predictable instead of
    surprising: when the installed package and the configured framework are
    different trees, the executor will reach the installed one.
    """
    from lrd.core.console import escape

    if not cfg.enable_self_repair:
        return []

    configured = Path(cfg.framework_repo).resolve() if cfg.framework_repo else None
    if configured is None:
        parent = data_path.resolve().parent
        configured = parent if (parent / "lrd").exists() else None

    installed = _reachable_framework(cfg)
    out = []
    if configured:
        out.append(f"[dim]Self-repair:[/dim]    {escape(str(configured))}")
    # A task's own worktree is the one place that is *inside* the framework
    # and still wrong. It is deleted between runs, so an instance importing
    # from one is running its framework out of a directory that is about to
    # stop existing — which is what `pip install -e .` inside a repair task
    # did here, silently, and it took a plant that would not crash to notice.
    scratch = data_path.resolve() / "workspace"
    in_scratch = bool(installed and str(installed).startswith(str(scratch) + "/"))
    # Otherwise, inside the framework is fine however deep: a repo carrying
    # the package in an `lrd/` subtree resolves to `<framework>/lrd`.
    inside = bool(
        installed
        and configured
        and (installed == configured or str(installed).startswith(str(configured) + "/"))
    )

    if installed and in_scratch:
        out.append(
            "[failure]  ⚠ the executor's `lrd` resolves INTO A TASK WORKTREE[/failure]\n"
            f"[dim]    {escape(str(installed))}\n"
            "    that directory is deleted between runs — something ran "
            "`pip install -e .` inside a task. Reinstall the framework.[/dim]"
        )
    elif installed and configured and not inside:
        out.append(
            "[warn]  ⚠ the executor's `lrd` resolves to "
            f"{escape(str(installed))}[/warn]\n"
            "[dim]    a repair task will find that tree, not the one above — "
            "confine it, or give the profile a PATH that reaches this one[/dim]"
        )
    elif configured and installed is None:
        out.append(
            "[warn]  ⚠ no `lrd` on the executor's PATH[/warn]\n"
            "[dim]    a repair task cannot run the framework it is repairing[/dim]"
        )
    elif installed and not configured:
        out.append(
            f"[dim]Self-repair:[/dim]    [warn]{escape(str(installed))}"
            " — the installed package[/warn]"
        )
    return out


def _judge_note(cfg: Any) -> str:
    """Say when the judge and the judged are the same model.

    Models rate their own output higher than others' at equivalent quality,
    and the size of that bias scales linearly with how well a model
    recognises its own generations (arXiv:2404.13076). LRD's evaluator runs
    through the same pool as its executor, so the default configuration is
    often *literally the same model* scoring its own work — and that score is
    what the Tier 2 canary gate reads.

    Not an error: on a one-model instance there is nothing else to use, and a
    biased judge still beats no judge. But it is not something an operator
    should have to infer from two config keys that happen to match.
    """
    from lrd.engine.pool import ExecutorPool

    try:
        pool = ExecutorPool.from_config(
            getattr(cfg, "executors", None), cfg.executor, getattr(cfg, "executor_config", None)
        )
        judge = pool.profiles.get(pool.resolve(getattr(cfg, "evaluator", "") or pool.default))
        worker = pool.profiles.get(pool.default)
    except Exception:
        return ""
    if not judge or not worker:
        return ""
    same_model = judge.config.get("model") == worker.config.get("model")
    if judge.adapter == worker.adapter and same_model:
        return " [warn](judge is the same model as the executor)[/warn]"
    return ""


def _sandbox_line(cfg: Any) -> str:
    """What confinement is in force, for the startup banner.

    Printed either way. The previous way to learn an executor was unconfined
    was to notice a line that had not been printed.
    """
    from lrd.core.console import escape

    section = cfg.sandbox
    if not section or (isinstance(section, dict) and not section.get("enabled", True)):
        return "[warn]none — executors run unconfined with your rights[/warn]"
    if isinstance(section, dict):
        command = escape(str(section.get("command") or "srt"))
        settings = section.get("settings")
        if isinstance(settings, str):
            # Somebody else's file; its contents are not ours to summarise.
            return f"[ok]{command}[/ok] [dim]· settings: {escape(settings)}[/dim]"
        allowed = ((settings or {}).get("network") or {}).get("allowedDomains") or []
        where = ", ".join(str(d) for d in allowed[:4]) or "nothing"
        more = f" +{len(allowed) - 4}" if len(allowed) > 4 else ""
        return f"[ok]{command}[/ok] [dim]· network: {escape(where)}{more}[/dim]"
    argv = section if isinstance(section, list) else [section]
    return f"[ok]{escape(' '.join(str(a) for a in argv))}[/ok]"


def _declared_capabilities(config_path: str = "config.yaml") -> list[str]:
    """Capability tokens the operator asserted, as the daemon would read them."""
    from lrd.core.config import load_config

    try:
        daemon = (load_config(config_path) or {}).get("daemon") or {}
    except Exception:
        daemon = {}
    declared = [str(t) for t in (daemon.get("capabilities") or [])]
    if daemon.get("target_repo"):
        declared.append("repo")
    return declared


@command(
    "daemon",
    help="Run in daemon mode",
    args=[
        arg(
            "--connectors",
            help="Comma-separated BBS connectors to run; must be configured or self-describing (webhook, cron). Omit to run everything configured.",
        ),
        arg(
            "--max-goals",
            type=int,
            help="Maximum goals to process before exiting (default: unlimited)",
        ),
        arg(
            "--executor",
            default="claude_code",
            help="Executor adapter to use (claude_code, pi). Default: claude_code.",
        ),
        arg(
            "--max-concurrent",
            default=3,
            type=int,
            help="Maximum concurrent task executions. Default: 3.",
        ),
        arg(
            "--no-evaluation",
            action="store_true",
            help="Disable LLM evaluation after task execution.",
        ),
        arg(
            "--force",
            action="store_true",
            help="Start even though the instance remote has commits this host lacks.",
        ),
        arg(
            "--stop",
            action="store_true",
            help="Stop the running daemon: finish its tasks, commit its state, push it, exit.",
        ),
    ],
)
def cmd_daemon(args: argparse.Namespace) -> int:
    """Run in daemon mode, processing goals from BBS.

    v0.5 Three-Actor Architecture:
    - Orchestrator (this daemon): Manages tasks, builds context, routes results
    - Executor (swappable): Executes goals (Claude Code, API, custom)
    - Evaluator: Assesses results, extracts learnings

    Args:
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    import asyncio

    from lrd.core.config import load_config
    from lrd.runtime.daemon import AgentDaemon, config_from_dict

    data_path = Path(args.data_path)
    config_path = Path(args.config)
    if getattr(args, "stop", False):
        return _stop(data_path, config_path)

    # Load config: the daemon section maps onto DaemonConfig generically —
    # every knob in config.yaml reaches the daemon, no per-key plumbing
    daemon_section: dict[str, Any] = {}
    if config_path.exists():
        try:
            config = load_config(config_path)
            daemon_section = config.get("daemon", {}) or {}
        except Exception as e:
            warn(f"Could not load config: {e}")

    cfg = config_from_dict(daemon_section)

    # CLI values fill in only where the config file is silent...
    if "executor" not in daemon_section:
        cfg.executor = getattr(args, "executor", cfg.executor)
    if "max_concurrent" not in daemon_section:
        cfg.max_concurrent = getattr(args, "max_concurrent", cfg.max_concurrent)
    # ...except explicit CLI switches, which win outright
    if getattr(args, "no_evaluation", False):
        cfg.enable_evaluation = False
    cfg.max_goals_per_run = args.max_goals
    if getattr(args, "force", False):
        cfg.start_behind_remote = True

    # CLI connectors override config. The flag *selects* which connectors to
    # run, it does not describe them: a connector that needs settings (fleet
    # needs a remote) keeps whatever config.yaml gave it. Naming one that is
    # neither configured nor self-describing used to be dropped in silence,
    # which then fell through to the webhook default — so the daemon started,
    # looked healthy, and ran a connector nobody asked for.
    if hasattr(args, "connectors") and args.connectors:
        from lrd.core.console import err

        selected, unknown = select_connectors(args.connectors, cfg.connectors or {})
        if unknown:
            available = sorted(set(cfg.connectors or {}) | set(STANDALONE_CONNECTORS))
            err(
                f"Not configured: {', '.join(unknown)}. "
                f"Available: {', '.join(available) or 'none'}. "
                "A connector needing settings must be defined under daemon.connectors "
                "in config.yaml before --connectors can select it."
            )
            return 1
        cfg.connectors = selected

    # Default connectors
    if not cfg.connectors:
        cfg.connectors = {"webhook": {"port": 8080}}

    from lrd.core.console import console, escape, header

    lines = [
        f"[dim]Data path:[/dim]      {data_path}",
        f"[dim]Executor:[/dim]       [info]{cfg.executor}[/info]",
        f"[dim]Max concurrent:[/dim] {cfg.max_concurrent}",
        f"[dim]Evaluation:[/dim]     "
        f"{'[ok]enabled[/ok]' if cfg.enable_evaluation else '[warn]disabled[/warn]'}"
        + _judge_note(cfg),
        f"[dim]Connectors:[/dim]     {', '.join(cfg.connectors.keys()) or 'none'}",
        # Said out loud either way. An executor runs as the invoking user with
        # the user's rights, and the absence of a boundary is not something
        # anyone should have to infer from a line that is not printed.
        "[dim]Sandbox:[/dim]        " + _sandbox_line(cfg),
    ]
    if cfg.target_repo:
        lines.append(f"[dim]Target repo:[/dim]    {escape(cfg.target_repo)}")
    lines.extend(_framework_lines(cfg, data_path))
    if args.max_goals:
        lines.append(f"[dim]Max goals:[/dim]      {args.max_goals}")
    header("LRD Daemon — Three-Actor Loop", "\n".join(lines))
    console.print()

    try:
        asyncio.run(AgentDaemon(data_path, cfg).run())
        return 0
    except KeyboardInterrupt:
        print("\nInterrupted.")
        return 130
    except Exception as e:
        print(f"Daemon error: {e}")
        return 1


def _stop(data_path: Path, config_path: Path) -> int:
    """Stop the daemon the way a move needs: drained, committed, pushed.

    SIGTERM is the daemon's own graceful path: it stops claiming, lets tasks
    in flight finish, snapshots `state` and pushes the instance. This waits
    for the lock to be released, then says whether the remote has it all, so
    the next host starts from exactly here (docs/DESIGN.md, "Portability").
    """
    import contextlib
    import os
    import signal
    import time

    from lrd.core import instance_remote, instance_repo
    from lrd.core.config import load_config
    from lrd.core.console import err, info, ok
    from lrd.core.console import warn as warn_
    from lrd.core.process import daemon_pid

    pid = daemon_pid(data_path)
    if pid is None:
        info(f"No daemon is running against {data_path}.")
    elif pid == 0:
        err("A daemon holds the lock, but its pid is not recorded. Stop it by hand.")
        return 1
    else:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
        info(f"Asked daemon {pid} to stop. Waiting while it finishes its tasks and pushes...")
        try:
            while daemon_pid(data_path) is not None:
                time.sleep(0.5)
        except KeyboardInterrupt:
            warn_("Stopped waiting. The daemon is still shutting down.")
            return 1
        ok("Daemon stopped.")

    try:
        url = str(
            ((load_config(config_path) or {}).get("daemon") or {}).get("instance_remote") or ""
        )
    except Exception:
        url = ""
    home = instance_repo.root(data_path)
    if not url or home is None:
        return 0
    moved = instance_remote.moved_on(home, url)
    if moved.success and moved.value:
        warn_(
            f"Another host pushed this instance: the remote has commits on "
            f"{', '.join(moved.value)} that this host does not, and this host's own "
            "changes there will not be accepted. This copy is no longer the instance; "
            "`lrd clone` it again to continue here."
        )
        return 1
    behind = instance_remote.unpushed(home, url)
    if not behind.success:
        warn_(f"Could not check the remote: {behind.error}")
        return 1
    if behind.value:
        warn_(f"The remote is behind on {', '.join(behind.value)}. Run `lrd push`.")
        return 1
    ok(f"The remote has everything: {url}")
    return 0
