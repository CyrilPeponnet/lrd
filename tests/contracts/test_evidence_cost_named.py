"""`evidence_cost` returns a named result, not a bare tuple"""

from lrd.runtime.replay import Episode, Option, evidence_cost


def _episode():
    return Episode(
        "t",
        "competitors",
        {"default_profile": "cheap"},
        {
            "cheap": Option(delivered=True, cost=0.05, quality=1.0),
            "dear": Option(delivered=True, cost=0.10, quality=1.0),
        },
    )


def test_the_result_has_names():
    spent = evidence_cost([_episode(), _episode()])
    assert spent.spent > 0
    assert spent.episodes == 2


def test_it_still_unpacks_like_a_tuple():
    spent, counted = evidence_cost([_episode()])
    assert counted == 1
