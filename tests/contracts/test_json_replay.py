"""`lrd policy replay --json` emits the scores as JSON"""

import argparse
import json

from lrd.cli.commands.policy import cmd_policy_replay
from lrd.runtime.audit import AuditLog


def _tape(path):
    log = AuditLog(path)
    for i in range(5):
        log.log(
            "decision",
            f"t-{i}",
            point="competitors",
            context={"goal": "g", "default_profile": "fast", "requested": ["fast", "deep"]},
            choice=["fast", "deep"],
        )
        log.log(
            "tournament",
            f"t-{i}",
            candidates=[
                {"profile": "fast", "outcome": "success", "usage": {"cost_usd": 0.01}},
                {"profile": "deep", "outcome": "success", "usage": {"cost_usd": 0.05}},
            ],
        )


def test_json_flag_reports_the_incumbent_and_the_profiles(temp_dir, capsys):
    _tape(temp_dir)
    args = argparse.Namespace(
        data_path=str(temp_dir),
        point="competitors",
        history="",
        candidate=None,
        delivery_value=1.0,
        hour_value=0.0,
        token_price=0.0,
        json=True,
    )
    assert cmd_policy_replay(args) == 0

    out = json.loads(capsys.readouterr().out)
    assert out["episodes"] == 5
    assert out["incumbent"]["delivered"] == 5
    assert set(out["profiles"]) == {"fast", "deep"}
    assert out["profiles"]["fast"]["runs"] == 5
