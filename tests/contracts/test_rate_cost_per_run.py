"""`Rate.cost_per_run` — the CLI computes it inline in three places"""

import pytest

from lrd.runtime.replay import Rate


def test_cost_per_run_divides_by_runs():
    assert Rate(runs=4, cost=1.0).cost_per_run == pytest.approx(0.25)


def test_no_runs_is_zero_not_a_crash():
    assert Rate().cost_per_run == 0.0
