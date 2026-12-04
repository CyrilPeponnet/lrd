"""`Score.better_than(other, margin)` — the gate comparison, named"""

from lrd.runtime.replay import GATE_MARGIN, Score


def test_ahead_by_more_than_the_margin():
    assert Score(value=1.0, scored=5).better_than(Score(value=0.5, scored=5), 0.02) is True


def test_inside_the_margin_is_not_better():
    assert Score(value=0.51, scored=5).better_than(Score(value=0.50, scored=5), 0.02) is False


def test_behind_is_not_better():
    assert Score(value=0.1, scored=5).better_than(Score(value=0.9, scored=5), 0.02) is False


def test_the_margin_defaults_to_the_gate_s():
    assert Score(value=1.0, scored=5).better_than(Score(value=0.5, scored=5)) is True
    assert GATE_MARGIN > 0
