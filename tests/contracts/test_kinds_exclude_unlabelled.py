"""`informative_kinds` drops the unlabelled bucket when real kinds exist"""

from lrd.runtime.replay import UNLABELLED, Episode, Option, informative_kinds


def _episode(kind):
    return Episode(
        "t",
        "competitors",
        {"goal": "g", "kind": kind},
        {
            "fast": Option(delivered=True, cost=0.0, quality=1.0),
            "deep": Option(delivered=True, cost=0.0, quality=1.0),
        },
    )


def test_unlabelled_is_dropped_when_there_are_named_kinds():
    history = [
        _episode("deploy"),
        _episode("deploy"),
        _episode(""),
        _episode("triage"),
        _episode("triage"),
    ]
    kinds = informative_kinds(history)
    assert UNLABELLED not in kinds
    assert set(kinds) == {"deploy", "triage"}


def test_only_unlabelled_still_says_nothing():
    assert informative_kinds([_episode(""), _episode("")]) == {}
