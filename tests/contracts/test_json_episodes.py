"""`lrd policy episodes --json` emits the table as JSON"""

import argparse
import json

from lrd.cli.commands.policy import cmd_policy_episodes
from lrd.runtime.audit import AuditLog


def _tape(path):
    log = AuditLog(path)
    log.log(
        "decision",
        "t-0",
        point="competitors",
        context={
            "goal": "make tests/test_a.py pass",
            "default_profile": "fast",
            "requested": ["fast", "deep"],
        },
        choice=["fast", "deep"],
    )
    log.log(
        "tournament",
        "t-0",
        candidates=[
            {
                "profile": "fast",
                "outcome": "success",
                "usage": {"cost_usd": 0.01, "duration_ms": 30000},
            },
            {
                "profile": "deep",
                "outcome": "failure",
                "usage": {"cost_usd": 0.05, "duration_ms": 50000},
            },
        ],
    )


def test_json_flag_emits_parseable_rows(temp_dir, capsys):
    _tape(temp_dir)
    args = argparse.Namespace(data_path=str(temp_dir), point="competitors", history="", json=True)
    assert cmd_policy_episodes(args) == 0

    rows = json.loads(capsys.readouterr().out)
    assert isinstance(rows, list) and len(rows) == 1
    row = rows[0]
    assert row["goal"] == "make tests/test_a.py pass"
    assert row["options"]["fast"] == {"delivered": True, "seconds": 30.0}
    assert row["options"]["deep"]["delivered"] is False


def test_without_the_flag_it_still_prints_a_table(temp_dir, capsys):
    _tape(temp_dir)
    args = argparse.Namespace(data_path=str(temp_dir), point="competitors", history="", json=False)
    assert cmd_policy_episodes(args) == 0
    assert "fast" in capsys.readouterr().out
