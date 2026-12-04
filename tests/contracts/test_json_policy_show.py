"""`lrd policy show --json` emits the policy state as JSON"""

import argparse
import json

from lrd.cli.commands.policy import cmd_policy_show


def test_json_flag_reports_source_and_points(temp_dir, capsys):
    args = argparse.Namespace(data_path=str(temp_dir), json=True)
    assert cmd_policy_show(args) == 0

    out = json.loads(capsys.readouterr().out)
    assert out["source"] == "default"
    assert "competitors" in out["points"]
    assert out["overridden"] == []
