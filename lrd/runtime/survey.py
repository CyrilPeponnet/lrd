"""What a *window* of runs spent its effort on.

Triage reads one run. That is the right unit for "did the harness break this
task", and the wrong one for "what does this harness waste". The difference
is not academic: the single largest cost ever measured on this instance — an
executor re-deriving a git flag, 23.7% of every tool call — was invisible to
per-run triage because **every one of those runs succeeded**. Nothing was
wrong with any of them individually. It took bucketing forty-nine
trajectories to see it at all.

So this summarises a window instead: what was run, how often, and which
shapes repeat across runs that have nothing else in common. A command that
appears once is this task; a command that appears in nine runs out of ten is
the harness.

Deliberately **descriptive**. It names no cause and proposes no fix — that is
a judgement, and the point of separating them is that this half needs no
model, no sample size and no gate. It is arithmetic over a log, and it is
right or wrong in a way an opinion is not.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

#: Task sources that are the instance maintaining itself, not doing its work.
SYSTEM_SOURCES = ("evolution:", "maintenance:", "repair:", "investigate:")

#: Volatile pieces that make two runs of the same command look different:
#: paths, ids, numbers, long literals. Normalising them is what turns 98
#: unique strings into one shape seen 98 times. Applied to the *command*, not
#: to the JSON wrapping it — stripping long quoted strings from the wrapper
#: collapses every bash call into `{"command": "..."}`, which is the signal
#: rather than the noise.
_NOISE = [
    (re.compile(r"/[\w./-]{10,}"), "<path>"),
    (re.compile(r"\btask-[\w-]+"), "<task>"),
    (re.compile(r"\b\d{3,}\b"), "<n>"),
    (re.compile(r"\s+"), " "),
]


def _command_text(event_text: str) -> str:
    """The command an agent actually ran, out of the tool's argument JSON."""
    try:
        args = json.loads(event_text)
    except (json.JSONDecodeError, TypeError):
        return event_text
    if not isinstance(args, dict):
        return event_text
    for key in ("command", "cmd", "path", "file_path"):
        if isinstance(args.get(key), str):
            return str(args[key])
    return event_text


def command_shape(text: str, width: int = 110) -> str:
    """A command reduced to its skeleton: what was run, not what it was run on.

    Two runs of the same corpus run `pytest test_lib.py -k initials` and
    `pytest test_lib.py::test_tokenise`. As strings those share nothing; as
    *behaviour* they are the same step, and a survey that cannot see that
    reports fifty shapes seen once each and no pattern at all.

    So operands go and structure stays: the program, the flags that change
    what it means (`-m`, `-c`), the shell operators joining them, and —
    first, because it is the whole reason this function exists — any
    environment assignments prefixing the command. An executor working around
    a harness defect does it exactly there, and `GIT_CONFIG_COUNT=1 git
    commit` must not reduce to `git commit`.
    """
    command = "; ".join(_command_text(text).strip().splitlines()[:3])
    command = re.sub(r'"[^"]*"|\'[^\']*\'', "", command)

    # Keep the operator: `a | b` is one call doing one thing through a pipe,
    # `a && b` is one call doing two. Rendering both as `&&` made a critic
    # read 134 piped calls as separate effort and propose truncating output
    # that was never a separate step — a correct inference from a wrong
    # picture, which is the expensive kind of wrong.
    parts: list[str] = []
    pieces = re.split(r"\s*(&&|\|\||[|;])\s*", command)
    segments = pieces[::2]
    joiners = [{"|": " | ", ";": " ; "}.get(j, f" {j} ") for j in pieces[1::2]]
    for segment in segments:
        words = segment.split()
        if not words:
            continue
        env = [w.split("=")[0] + "=" for w in words if re.match(r"^[A-Z_][A-Z0-9_]*=", w)]
        words = [w for w in words if not re.match(r"^[A-Z_][A-Z0-9_]*=", w)]
        if not words:
            parts.append(" ".join(sorted(set(env))))
            continue
        skeleton = [Path(words[0]).name]
        # `git add` and `git commit` are different things, and the word that
        # says which is positional. Keep a bare alphabetic sub-command;
        # operands (`test_lib.py`, a path) are excluded by the same test.
        for word in words[1:3]:
            if word.isalpha() and not word.startswith("-"):
                skeleton.append(word)
            else:
                break
        for i, word in enumerate(words[1:], start=1):
            # `-3` and `-5` on a `tail` are a count, not a meaning: keeping
            # them splits one step into as many shapes as the agent picked
            # numbers, which is how a real pattern hides as forty singletons.
            if re.fullmatch(r"-\d+", word):
                continue
            if word in ("-m", "-c") or (word.startswith("-") and len(word) <= 3):
                skeleton.append(word)
                if word == "-m" and i + 1 < len(words):
                    skeleton.append(words[i + 1])
        parts.append(" ".join(sorted(set(env)) + skeleton))
    # A leading `cd` is where the agent happened to be, not what it did.
    while parts and parts[0] == "cd":
        parts.pop(0)
        if joiners:
            joiners.pop(0)
    out = parts[0] if parts else ""
    for joiner, part in zip(joiners, parts[1:], strict=False):
        out += joiner + part
    return out[:width] or "(empty)"


def call_shape(tool: str, text: str) -> str:
    """The shape of one call: a command's skeleton, or a tool and its arguments.

    `command_shape` was written for shells. A harness whose tools are the
    service's own operations has no command string, and every call reduced to
    the same `{:` — 94.5% of all calls in one shape, which says nothing. For
    those the shape is the tool and the names of the arguments it was given:
    `get_busy(date, person)` seen 596 times across 57 runs is the finding.
    """
    try:
        args = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        args = None
    if isinstance(args, dict) and not any(
        isinstance(args.get(k), str) for k in ("command", "cmd", "path", "file_path")
    ):
        keys = sorted(k for k in args if k != "task")
        return f"{tool or '?'}({', '.join(keys)})"
    return command_shape(text)


def survey(data_path: str | Path, limit: int = 200, since: str = "") -> dict[str, Any]:
    """Bucket a window of transcripts by what repeats across runs.

    `runs` is the number of distinct runs a shape appears in, which is the
    number that matters: a shape with many occurrences inside one run is that
    run being stuck, and a shape present in most runs is the harness.
    """
    from lrd.engine.base import TranscriptEvent
    from lrd.runtime.audit import read_events, read_transcript_events

    root = Path(data_path) / "workspace" / "transcripts"
    # The work, not the instance's own upkeep. A proposal or a maintenance
    # job runs with full tools whatever the work's policy, so counting them
    # put `bash` in the survey of a harness whose tasks cannot run one.
    starts = list(read_events(data_path, "task_start"))
    system = {e["task_id"] for e in starts if str(e.get("source", "")).startswith(SYSTEM_SOURCES)}
    # Only runs of the harness as it is now. A survey reaching back past the
    # last merge describes a harness that no longer exists: a proposer handed
    # "get_busy_day called 0 times" — every one of those runs predating the
    # merge that added it — proposed forcing the batching the live harness
    # was already doing, at 6.4 calls a goal.
    stale = {e["task_id"] for e in starts if since and str(e.get("ts", "")) < since}
    ids = sorted(
        (p.stem for p in root.glob("*.jsonl") if p.stem not in system | stale), reverse=True
    )[:limit]

    shapes: Counter[str] = Counter()
    runs_with: Counter[str] = Counter()
    by_tool: Counter[str] = Counter()
    per_run: list[int] = []
    errors = 0

    for task_id in ids:
        events: list[TranscriptEvent] = read_transcript_events(data_path, task_id)
        calls = [e for e in events if e.kind == "tool_call"]
        if not calls:
            continue
        per_run.append(len(calls))
        errors += sum(
            1 for e in events if e.kind in ("tool_result", "error") and e.meta.get("is_error")
        )
        seen_here = set()
        for call in calls:
            shape = call_shape(call.tool or "", call.text)
            shapes[shape] += 1
            by_tool[call.tool or "?"] += 1
            seen_here.add(shape)
        for shape in seen_here:
            runs_with[shape] += 1

    total = sum(shapes.values())
    repeated = [
        {
            "shape": shape,
            "calls": count,
            "runs": runs_with[shape],
            "share_of_all_calls": round(100 * count / total, 1) if total else 0.0,
            # A shape in every run is the harness; one called twelve times in
            # every run is the harness doing per-item what it could do once.
            "per_run": round(count / runs_with[shape], 1),
        }
        for shape, count in shapes.most_common(40)
        # Present in several runs that otherwise have nothing in common. The
        # bar is deliberately low: this half only has to produce candidates,
        # and `runs` is reported so whatever reads it can weigh them. Set it
        # high enough to look tidy and the pattern worth finding is the one
        # that gets filtered out.
        if per_run and runs_with[shape] >= max(3, len(per_run) // 12)
    ]
    return {
        "runs": len(per_run),
        "tool_calls": total,
        "calls_per_run": round(total / len(per_run), 2) if per_run else 0.0,
        "failed_calls": errors,
        "by_tool": dict(by_tool.most_common()),
        "repeated_across_runs": repeated,
    }


def render(data: dict[str, Any]) -> str:
    """The survey as text, for a person or a prompt."""
    rows = "\n".join(
        f"{r['runs']:3d} runs | {r['calls']:4d} calls | {r['per_run']:5.1f}/run | "
        f"{r['share_of_all_calls']:5.1f}% | {r['shape']}"
        for r in data["repeated_across_runs"]
    )
    return (
        f"{data['runs']} runs, {data['tool_calls']} tool calls, "
        f"{data['calls_per_run']} per run, {data['failed_calls']} calls returned an error.\n"
        f"Tools used: {data['by_tool']}\n\n"
        f"runs | calls | per run | share | shape\n{rows}"
    )
