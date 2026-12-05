"""Process execution utilities.

Safe command execution with timeout and output capture.
"""

import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass
class ProcessResult:
    """Result of a process execution."""

    stdout: str
    stderr: str
    returncode: int
    timed_out: bool = False

    @property
    def success(self) -> bool:
        """Whether the process succeeded."""
        return self.returncode == 0 and not self.timed_out

    @property
    def output(self) -> str:
        """Combined stdout and stderr."""
        parts = []
        if self.stdout:
            parts.append(self.stdout)
        if self.stderr:
            parts.append(f"STDERR: {self.stderr}")
        if self.timed_out:
            parts.append("TIMEOUT")
        return "\n".join(parts)


# Environment variables that should never be passed to agent commands
SENSITIVE_ENV_VARS = frozenset(
    {
        "LRD_MNEMONIC",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "SOPS_AGE_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "GITHUB_TOKEN",
        "GH_TOKEN",
    }
)


def _filter_sensitive_env(env: dict[str, str]) -> dict[str, str]:
    """Remove sensitive environment variables.

    Args:
        env: Environment dictionary.

    Returns:
        Filtered environment without sensitive vars.
    """
    return {k: v for k, v in env.items() if k not in SENSITIVE_ENV_VARS}


def run_command(
    command: str,
    cwd: str | Path | None = None,
    timeout: int = 60,
    env: dict[str, str] | None = None,
    shell: bool = True,
) -> ProcessResult:
    """Run a shell command.

    Args:
        command: Command string to execute.
        cwd: Working directory.
        timeout: Timeout in seconds.
        env: Additional environment variables.
        shell: Whether to run in shell.

    Returns:
        ProcessResult with output and status.
    """
    import os

    # Filter out sensitive variables to prevent agent from accessing secrets
    run_env = _filter_sensitive_env(os.environ.copy())
    if env:
        run_env.update(_filter_sensitive_env(env))

    try:
        result = subprocess.run(
            command,
            shell=shell,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=run_env,
        )
        return ProcessResult(
            stdout=result.stdout,
            stderr=result.stderr,
            returncode=result.returncode,
        )
    except subprocess.TimeoutExpired:
        return ProcessResult(
            stdout="",
            stderr=f"Command timed out after {timeout}s",
            returncode=-1,
            timed_out=True,
        )
    except Exception as e:
        return ProcessResult(
            stdout="",
            stderr=str(e),
            returncode=-1,
        )


def run_python(
    code: str,
    cwd: str | Path | None = None,
    timeout: int = 60,
    env: dict[str, str] | None = None,
) -> ProcessResult:
    """Run Python code in a subprocess.

    Args:
        code: Python code to execute.
        cwd: Working directory.
        timeout: Timeout in seconds.
        env: Additional environment variables.

    Returns:
        ProcessResult with output and status.
    """
    import os

    # Filter out sensitive variables to prevent agent from accessing secrets
    run_env = _filter_sensitive_env(os.environ.copy())
    if env:
        run_env.update(_filter_sensitive_env(env))

    # Write code to temp file
    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".py",
        delete=False,
    ) as f:
        f.write(code)
        temp_path = Path(f.name)

    try:
        result = subprocess.run(
            [sys.executable, str(temp_path)],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=run_env,
        )
        return ProcessResult(
            stdout=result.stdout,
            stderr=result.stderr,
            returncode=result.returncode,
        )
    except subprocess.TimeoutExpired:
        return ProcessResult(
            stdout="",
            stderr=f"Python code timed out after {timeout}s",
            returncode=-1,
            timed_out=True,
        )
    except Exception as e:
        return ProcessResult(
            stdout="",
            stderr=str(e),
            returncode=-1,
        )
    finally:
        temp_path.unlink(missing_ok=True)


def is_command_available(command: str) -> bool:
    """Check if a command is available on the system.

    Args:
        command: Command name to check.

    Returns:
        True if command is available.
    """
    import shutil

    return shutil.which(command) is not None


def daemon_lock(data_path: str | Path) -> Path:
    return Path(data_path) / "workspace" / "daemon.lock"


def daemon_pid(data_path: str | Path) -> int | None:
    """The pid of the daemon running against this instance, or None.

    The lock FILE outlives the process that held it (flock releases on exit,
    the file stays), so its existence means "a daemon ran here once". The
    authoritative test is the one the daemon itself uses: try to take the
    lock. Opened read-only, so looking never truncates the pid it holds.
    """
    import fcntl

    path = daemon_lock(data_path)
    if not path.is_file():
        return None
    try:
        with path.open("r") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                text = handle.read().strip()
                return int(text) if text.isdigit() else 0
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return None
    except OSError:
        return None
