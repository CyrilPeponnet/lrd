"""`lrd bbs tasks stats --json` emits usage as JSON"""

import argparse
import json

from lrd.cli.commands.bbs import cmd_bbs_tasks_stats
from lrd.runtime.audit import AuditLog


def test_json_flag_reports_per_executor_totals(temp_dir, capsys):
    log = AuditLog(temp_dir)
    log.log(
        "tournament",
        "t-0",
        candidates=[
            {
                "profile": "fast",
                "executor": "Pi(a)",
                "outcome": "success",
                "usage": {"cost_usd": 0.02, "output_tokens": 100},
            },
            {
                "profile": "deep",
                "executor": "Pi(b)",
                "outcome": "failure",
                "usage": {"cost_usd": 0.07, "output_tokens": 300},
            },
        ],
    )
    args = argparse.Namespace(data_path=str(temp_dir), json=True)
    assert cmd_bbs_tasks_stats(args) == 0

    out = json.loads(capsys.readouterr().out)
    assert out["total"]["runs"] == 2
    assert out["executors"]["Pi(a)"]["runs"] == 1
    assert out["executors"]["Pi(a)"]["successes"] == 1
