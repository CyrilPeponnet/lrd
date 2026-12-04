"""`lrd survey` — where a window of runs actually spent its effort."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from lrd.cli.registry import arg, command
from lrd.cli.ui import err, json_out, ok


def _summary(data: dict[str, Any]) -> str:
    from lrd.runtime.survey import render

    return render(data)


@command(
    "survey",
    help="What a window of runs spent its effort on",
    description=(
        "Triage reads one run, which is the right unit for 'did the harness break this "
        "task' and the wrong one for 'what does this harness waste'. The largest cost "
        "ever measured on this instance — an executor re-deriving a git flag, 23.7% of "
        "every tool call — was invisible per-run because every one of those runs "
        "SUCCEEDED. It took bucketing forty-nine trajectories to see it.\n\n"
        "The counting is arithmetic over a log and needs no model. `--critic` adds an "
        "LLM reading of it, and should be treated as a candidate generator: scored "
        "against ground truth on real data it produced one real observation in three "
        "findings, attached to the wrong cause."
    ),
    examples=(
        "lrd survey",
        "lrd survey --limit 50 --json",
        "lrd survey --critic",
    ),
    args=[
        arg("--limit", type=int, default=200, help="How many recent runs to read"),
        arg("--critic", action="store_true", help="Also ask a judge what it means"),
        arg("--json", action="store_true", help="Machine-readable output"),
    ],
)
def survey_cmd(args: argparse.Namespace) -> int:
    import asyncio

    from lrd.runtime.survey import survey

    data_path = Path(args.data_path)
    data = survey(data_path, limit=args.limit)
    if not data["runs"]:
        err("no transcripts yet — run some goals first")
        return 1

    if args.json and not args.critic:
        json_out(data)
        return 0

    print(_summary(data))

    if not args.critic:
        return 0

    from lrd.core.utils import extract_json
    from lrd.runtime.daemon import AgentDaemon, DaemonConfig
    from lrd.templates import load_prompt

    daemon = AgentDaemon(data_path, DaemonConfig())
    answer = asyncio.run(
        daemon._run_judge(load_prompt("trajectory_survey", survey=_summary(data)), "survey")
    )
    verdict = extract_json(answer) or {}
    if args.json:
        json_out({"survey": data, "critic": verdict})
        return 0

    print()
    for i, finding in enumerate(verdict.get("findings") or [], start=1):
        ok(f"finding {i}: {finding.get('observation', '')}")
        for key in ("cause", "change", "expected"):
            if finding.get(key):
                print(f"    {key}: {finding[key]}")
    if not verdict.get("findings"):
        ok("the critic found nothing systematic")
    return 0
