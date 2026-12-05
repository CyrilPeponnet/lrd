"""Two ways a gate can be wrong: what it gives away, and where it runs.

A verifier is the one thing that outranks the evaluator, so a gate that is
quietly wrong does not fail loudly — it certifies the wrong answer. Both
checks here **warn and never block**, because both shapes are occasionally
exactly what was meant, and a checker that refuses to run is worse than one
that tells you what you are about to do.


`_execute_with_gate` feeds a failed gate's **command string** back to the
executor along with its output, because an executor told only "that failed"
cannot fix anything. The consequence is that whatever the verifier contains is
disclosed on the first retry. `pytest -q` teaches nothing; `grep -q "4187"
report.md` teaches the answer.

That is not hypothetical here. An instance with no route to a private service
produced its exact figures on retry, having been handed them by the gate it
had just failed — the run looked like a success and measured nothing.

So this reads a verifier the way the executor will and says what it would give
away. It **warns and never blocks**: a gate that names a literal is sometimes
exactly right (`grep -q "^## Summary" report.md` checks a heading, and the
heading is not the answer), and a checker that refuses to run is worse than one
that tells you what you are about to disclose. Where the answer must not reach
the executor, put the check behind a command — `python3 /elsewhere/check.py
report.md` — and keep the expected values inside it, which this recognises and
stays quiet about.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

#: Commands that compare something against a literal given right there.
#: `diff` is absent on purpose: it names two files, and a file is not a value.
MATCHERS = frozenset(
    {"grep", "egrep", "fgrep", "rg", "ag", "ack", "jq", "yq", "test", "[", "[[", "expr"}
)

#: Runners whose arguments are a program, not an expected value. A checker
#: script is the documented way to keep an answer away from the executor, so
#: naming one must not itself read as a leak.
RUNNERS = frozenset(
    {
        "pytest",
        "py.test",
        "tox",
        "nox",
        "make",
        "npm",
        "yarn",
        "pnpm",
        "cargo",
        "go",
        "mvn",
        "gradle",
        "ruff",
        "flake8",
        "mypy",
        "black",
        "isort",
        "shellcheck",
    }
)

#: A literal worth warning about: a number of two digits or more, or a phrase
#: of two or more words. One short word is a flag, a filename or a field name
#: far more often than it is an answer.
_NUMBER = re.compile(r"\d{2,}")
_PHRASE = re.compile(r"[^\W\d_]+(?:[ \t]+[^\W\d_]+)+", re.UNICODE)

#: Inline interpreters: the expected value hides in the script, not in argv.
_INLINE = re.compile(r"\b(?:python3?|ruby|perl|node|deno|bun)\b[^|;&]*\s-(?:c|e)\b")


def _is_value(token: str) -> bool:
    """Would a reader learn something from seeing this token?"""
    if token.startswith("-") or "/" in token or token.startswith("$"):
        return False  # a flag, a path, a variable
    if _NUMBER.search(token):
        return True
    phrase = _PHRASE.search(token)
    return bool(phrase and len(phrase.group().split()) >= 2)


def discloses_answer(verifier: str) -> list[str]:
    """What a failed run of this verifier would teach the executor.

    Returns one human-readable reason per disclosure, empty when the command
    gives nothing away. Never raises: an unparsable command is reported as
    nothing to say rather than as a problem, because this runs on the submit
    path and must not stand between a person and their task.
    """
    if not verifier.strip():
        return []

    reasons: list[str] = []
    if _INLINE.search(verifier):
        reasons.append("an inline script (-c/-e) is disclosed whole, expected values and all")

    try:
        tokens = shlex.split(verifier)
    except ValueError:
        return reasons  # unbalanced quotes: say nothing rather than guess

    reasons += [
        f"`{command}` compares against the literal {token!r}"
        for command, token in _matched_literals(tokens)
    ]

    # A heredoc or a here-string carries its expected content in the command.
    if "<<<" in verifier or re.search(r"<<-?\s*'?\w+", verifier):
        reasons.append("a here-document carries the expected content inline")
    return reasons


def _matched_literals(tokens: list[str]) -> list[tuple[str, str]]:
    """(command, literal) for each value a matcher compares against."""
    found: list[tuple[str, str]] = []
    command = ""
    for token in tokens:
        if token in ("&&", "||", "|", ";"):
            command = ""
            continue
        if not command:
            command = token.rsplit("/", 1)[-1]
            continue
        if command in MATCHERS and _is_value(token):
            found.append((command, token))
    return found


def disclosed_values(verifier: str) -> list[str]:
    """The literals this verifier checks for — what its failure teaches.

    The values themselves, for `harness_check.leaked_values` and the dream
    admission: a literal a gate disclosed on a retry is a per-run leak, and
    the same literal turning up in a skill or a memory entry is a permanent
    one.
    """
    try:
        tokens = shlex.split(verifier)
    except ValueError:
        return []
    return [token for _, token in _matched_literals(tokens)]


def gate_values(data_path: str | Path, limit: int = 500) -> list[str]:
    """The literals the verifiers on this instance's board check for.

    The most recent `limit` tasks, any state. Read from the board's files
    directly: this runs inside `lrd evolution check`, which a proposal's gate
    calls, and must not need a daemon or a signing key to answer.
    """
    import json

    root = Path(data_path) / ".bbs" / "tasks"
    if not root.is_dir():
        return []
    files = sorted(root.rglob("task-*.json"), key=lambda p: p.name, reverse=True)[:limit]
    values: set[str] = set()
    for path in files:
        try:
            verifier = json.loads(path.read_text(encoding="utf-8")).get("verifier") or ""
        except (OSError, ValueError):
            continue
        values.update(disclosed_values(verifier))
    return sorted(values)


def warning(verifier: str) -> str:
    """One line for a CLI, or empty when there is nothing to say."""
    escapes = escapes_workdir(verifier)
    discloses = discloses_answer(verifier)
    parts = []
    if escapes:
        parts.append("; ".join(escapes) + ", so it grades a different tree than the task changed")
    if discloses:
        parts.append(
            "it is shown to the executor when it fails — "
            + "; ".join(discloses)
            + ", so put the check behind a script if the answer must not reach it"
        )
    return ("this verifier " + ". ".join(parts) + ".") if parts else ""


#: Ways a command leaves the directory it was handed.
_LEAVES = re.compile(
    r"""(?:^|[;&|]\s*)          # start, or after a separator
        (?:cd|pushd)\s+         # the command that moves
        (?P<dest>[^\s;&|]+)""",
    re.VERBOSE,
)

#: `-C <dir>` — git, make and tar all spell "work over there" this way.
_DASH_C = re.compile(r"(?:^|\s)-C\s+(?P<dest>[^\s;&|]+)")


def escapes_workdir(verifier: str) -> list[str]:
    """Where this verifier would run, if not in the directory it is given.

    The daemon runs a gate with `cwd=work_dir` — the task's own worktree of
    the managed repo, on the branch that IS the deliverable. A gate that
    starts `cd /somewhere/else && ...` measures a different tree than the one
    the task changed, and the failure mode is not a crash: it is a *verdict*.

    Measured here, and it took three runs to see. Every verifier in a lab
    experiment began `cd <target_repo> && pytest ...`, so the gate graded the
    shared checkout on `main` instead of each task's branch. A correct fix on
    the branch failed; racing tasks fought over one directory; and the
    instance dutifully wrote itself three memory patterns about syncing files
    into the verifier's directory by hand — learning, faithfully, to work
    around a gate that was pointed at the wrong tree.

    An absolute destination is the signal. A relative `cd build && ...` stays
    inside the worktree and is ordinary.
    """
    reasons: list[str] = []
    for match in _LEAVES.finditer(verifier):
        dest = match.group("dest").strip("\"'")
        if dest.startswith(("/", "~")) or dest.startswith(".."):
            reasons.append(f"`cd {dest}` runs the gate outside the task's worktree")
    for match in _DASH_C.finditer(verifier):
        dest = match.group("dest").strip("\"'")
        if dest.startswith(("/", "~")) or dest.startswith(".."):
            reasons.append(f"`-C {dest}` points the gate outside the task's worktree")
    return reasons


def grades_another_tree(verifier: str, root: str | Path) -> list[str]:
    """Does this gate read `root` itself, when it should read a worktree of it?

    `escapes_workdir` catches a gate that *changes directory* out of the
    worktree. This catches the quieter version: a bare absolute path handed to
    a command, which needs no `cd` to do the same damage.

    It matters for a repair, and only for a repair. A repair task works in a
    worktree of the framework, so a reproduction naming
    `/srv/lrd/lrd/templates/skills/memory/SKILL.md` reads the *shared*
    checkout — the one the fix is not in. The gate then stays red however
    correct the work, which is the worst shape a gate can have: it cannot be
    satisfied, and nothing about the output says so.

    Measured: the first reproduction this loop ever filed did exactly this.

    A path outside `root` is left alone — a checker deliberately kept where
    the executor cannot read it is a documented pattern, and the point here is
    the tree being graded, not absolute paths as such.
    """
    root_str = str(Path(root).resolve())
    reasons: list[str] = []
    for token in re.findall(r"[\"']?(/[^\s\"';|&)]+)", verifier):
        try:
            resolved = str(Path(token).resolve())
        except (OSError, ValueError):  # pragma: no cover - defensive
            continue
        if resolved == root_str or resolved.startswith(root_str + "/"):
            reasons.append(
                f"`{token}` reads the shared checkout, not the worktree the "
                "repair happens in — the gate could never go green. Write it "
                "relative to the repository root."
            )
    return reasons


def names_a_missing_path(verifier: str, root: str | Path) -> list[str]:
    """Is this gate red because the defect is there, or because the path is wrong?

    Told this could not be decided in general, and in general it cannot. This
    slice of it can: a gate that greps a file which **does not exist** is red
    for a reason that has nothing to do with the defect, and the shape of
    "make it green" is then *make the path exist*.

    Measured, and it is not a small failure. A judge wrote
    `grep -q -- --body lrd/templates/skills/memory/SKILL.md` for an instance
    whose framework nests the package one level deeper. The grep failed
    because the path was wrong. The executor fixed the real defect, watched
    the gate stay red, and **moved all 25 template files** to make the path
    the verifier named exist.

    A `gap` is exempt and must be: "this file should exist and does not" is
    exactly the claim a gap makes, and its reproduction is supposed to name
    something absent. A `defect` is a claim about something that is *there*
    and wrong, so a path it names should resolve.
    """
    root_path = Path(root)
    reasons: list[str] = []
    for token in re.findall(r"(?<![\w/=-])([\w.][\w./-]*\.[A-Za-z][\w]*)", verifier):
        if token.startswith(("http", "-")) or "/" not in token:
            continue
        if not (root_path / token).exists():
            reasons.append(
                f"`{token}` does not exist in the repository, so this gate is red "
                "for a reason unrelated to the defect — and the cheapest way to "
                "turn it green is to move files until the path resolves."
            )
    return reasons


def hides_exit_status(verifier: str) -> list[str]:
    """Does this gate throw away the exit status of what it actually tested?

    `a; b` reports only `b`'s status, so a gate built that way grades the last
    command and silently ignores the one that mattered. Seen from a judge that
    wrote `grep ... ; lrd ... | grep -q ... && echo` — the interesting command
    was in the middle, and its result reached nothing.

    `&&` and `||` are not flagged: both propagate a status deliberately.
    """
    import re

    # A `;` outside quotes, with something on both sides of it.
    stripped = re.sub(r"'[^']*'|\"[^\"]*\"", "", verifier)
    if re.search(r"\S\s*;\s*\S", stripped):
        return [
            "`;` reports only the last command's status — the gate grades that "
            "one and ignores everything before it. Use `&&` to require each step."
        ]
    return []


def critique(verifier: str) -> list[str]:
    """Everything wrong with this gate, one reason per line."""
    return escapes_workdir(verifier) + discloses_answer(verifier) + hides_exit_status(verifier)


def reproduces(
    verifier: str, cwd: str | Path, timeout: int = 300, wrapper: list[str] | None = None
) -> tuple[bool, str]:
    """Does this verifier currently FAIL? That is what makes it a reproduction.

    A repair task carries a gate that demonstrates the defect: it must fail
    now and pass once the defect is gone. Run it at filing time and the claim
    checks itself — **a repair whose verifier already passes is not a repair**,
    it is a description of something that is not happening, and nothing
    downstream can tell the difference afterwards.

    This is the whole gate for defect work, and it is a different instrument
    from the evolution canary. A canary answers "is this harness better on
    average", which needs samples, matched arms and a noise floor — and is
    fragile for exactly those reasons. A repair answers "is this specific
    failure gone", which one command settles.

    **What this cannot do** is tell "red because the defect is there" from
    "red because the command is broken", and that is not a gap to be closed
    later — it is undecidable without the fix already in hand. Two cases are
    decidable and are handled: a run that never finished, and a shell that
    could not find the command at all. Measured: a judge wrote a reproduction
    invoking `python`, which is not on PATH on this machine, and it went red
    as convincingly as a real one would have.

    Exit 127 is therefore not a reproduction. That does not block an honest
    claim that something is *missing* — `command -v lrd-prune` and
    `lrd memory prune --help` both exit non-zero without exiting 127, because
    something ran and reported the absence. Only a verifier that failed to
    launch exits 127, and a verifier that failed to launch tested nothing.

    `wrapper` is the confinement to run it in: a reproduction the daemon
    checks was written by a judge that read a run's transcript, so it runs
    no less confined than that run did.

    Returns (reproduces, output).
    """
    import shlex

    from lrd.core.process import run_command

    if not verifier.strip():
        return False, "no verifier given"
    command = shlex.join([*wrapper, "bash", "-c", verifier]) if wrapper else verifier
    result = run_command(command, cwd=str(cwd), timeout=timeout)
    if result.timed_out:
        return False, f"the reproduction timed out after {timeout}s — it proves nothing"
    if result.returncode == 127:
        return False, (
            "the shell could not find the command, so nothing was tested — "
            f"a reproduction has to run:\n{result.output[-500:]}"
        )
    return (not result.success), result.output
