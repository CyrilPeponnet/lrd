"""Shell completion for the LRD CLI.

Completion runs through argcomplete, which hands each completer the
already-parsed namespace — so completers can read the instance at
``--data-path`` and offer *live* values: real task ids, experiment names,
memory addresses, skills. Those are the arguments nobody can type from
memory, which is where completion actually earns its keep.

Enable it once per shell (see ``lrd completion --help``):

    eval "$(lrd completion zsh)"

The snippet is generated in-process by argcomplete, so it does not depend on
the ``register-python-argcomplete`` helper script being on PATH — that script
lives beside whichever interpreter installed argcomplete, which is often not
where ``lrd`` itself resolves from.
"""

import shutil
import sys
from pathlib import Path

SHELLS = ("bash", "zsh", "fish")

RC_FILES = {"bash": "~/.bashrc", "zsh": "~/.zshrc", "fish": "~/.config/fish/config.fish"}


def shellcode(shell: str, executable: str = "lrd") -> str:
    """The completion registration code for a shell, generated in-process.

    Args:
        shell: bash, zsh or fish.
        executable: The command being completed.

    Returns:
        Shell code to eval or source.

    Raises:
        ImportError: argcomplete is not installed.
        ValueError: Unsupported shell.
    """
    if shell not in SHELLS:
        raise ValueError(f"unsupported shell '{shell}' (choose from: {', '.join(SHELLS)})")

    import argcomplete

    code = argcomplete.shellcode([executable], shell=shell)  # type: ignore[attr-defined]

    if shell == "zsh":
        # argcomplete's zsh code calls `compdef`, which only exists once the
        # completion system is initialized. Interactive shells usually have it
        # (oh-my-zsh, prezto, a bare compinit in .zshrc) but not always, and
        # never in `zsh -c`. Insert a guard after the leading `#compdef` line,
        # which must stay first for anyone dropping this into their fpath.
        first, _, rest = code.partition("\n")
        guard = "(( $+functions[compdef] )) || { autoload -Uz compinit && compinit -C }"
        code = f"{first}\n{guard}\n{rest}"

    return code


def resolve_executable(executable: str = "lrd") -> tuple[str | None, str | None]:
    """Check that the ``lrd`` on PATH is the one that will serve completions.

    When TAB fires, the shell runs whatever ``lrd`` PATH resolves to — not the
    interpreter you typed ``lrd completion`` with. A stale install there
    silently produces no completions and the shell falls back to file names,
    which looks like completion "not working".

    Returns:
        (resolved path or None, warning or None).
    """
    resolved = shutil.which(executable)
    if resolved is None:
        return None, (
            f"`{executable}` is not on PATH. Completion registers a command name, "
            f"so the console script must exist — run `pip install -e .`."
        )

    expected = Path(sys.executable).parent / executable
    if expected.exists() and Path(resolved).resolve() != expected.resolve():
        return resolved, (
            f"PATH resolves `{executable}` to {resolved}, but you are running "
            f"{expected}. Completions come from the PATH one — if it is an older "
            f"install it will silently complete nothing. Fix with "
            f"`pip install -e .` in that environment, then `hash -r`."
        )
    return resolved, None


def probe(executable: str = "lrd", line: str = "lrd bbs ") -> tuple[bool, str]:
    """Ask the ``lrd`` on PATH for completions, exactly as the shell would.

    This is the ground truth: the shell runs that binary with argcomplete's
    protocol and collects the candidates it emits. If it answers, completion
    works and any remaining problem is shell-side registration.

    Uses argcomplete's ``_ARGCOMPLETE_STDOUT_FILENAME`` file transport rather
    than its file-descriptor-8 default — no fd plumbing across the fork.

    Args:
        executable: Command to probe.
        line: The command line to complete.

    Returns:
        (responded, detail).
    """
    import os
    import subprocess
    import tempfile

    path = shutil.which(executable)
    if path is None:
        return False, f"`{executable}` is not on PATH"

    with tempfile.TemporaryDirectory() as tmp:
        out_file = Path(tmp) / "completions"
        env = {
            **os.environ,
            "_ARGCOMPLETE": "1",
            "_ARGCOMPLETE_SHELL": "bash",
            "_ARGCOMPLETE_IFS": "\n",
            "_ARGCOMPLETE_SUPPRESS_SPACE": "1",
            "_ARGCOMPLETE_STDOUT_FILENAME": str(out_file),
            "COMP_LINE": line,
            "COMP_POINT": str(len(line)),
            "COMP_TYPE": "9",
        }
        try:
            result = subprocess.run(
                [path],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"probe failed: {e}"

        candidates = out_file.read_text() if out_file.exists() else ""

    found = [c for c in candidates.split("\n") if c.strip()]
    if found:
        return True, f"{path} → {len(found)} candidates for '{line.strip()} …'"

    detail = result.stderr.decode("utf-8", "replace").strip().splitlines()
    hint = f" ({detail[-1]})" if detail else ""
    return False, f"{path} answered nothing — it may predate completion support{hint}"
