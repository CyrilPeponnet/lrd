"""`lrd evolution list --json` emits the experiments as JSON"""

import argparse
import json

from lrd.capabilities.evolution import propose_experiment
from lrd.cli.commands.evolution import cmd_evolution_list


def test_json_flag_lists_experiments(instance, capsys):
    propose_experiment(instance, "try-a-thing", "a hypothesis")
    args = argparse.Namespace(data_path=str(instance), json=True)
    assert cmd_evolution_list(args) == 0

    rows = json.loads(capsys.readouterr().out)
    assert [r["name"] for r in rows] == ["try-a-thing"]
    assert rows[0]["branch"] == "evolve/try-a-thing"
    assert rows[0]["hypothesis"] == "a hypothesis"


def test_no_experiments_is_an_empty_list_not_a_message(instance, capsys):
    args = argparse.Namespace(data_path=str(instance), json=True)
    assert cmd_evolution_list(args) == 0
    assert json.loads(capsys.readouterr().out) == []
