"""`kind_rates` orders kinds by how much evidence each has"""

from lrd.runtime.replay import Episode, Option, kind_rates


def _episode(kind):
    return Episode(
        "t",
        "competitors",
        {"goal": "g", "kind": kind},
        {
            "fast": Option(delivered=True, cost=0.0, quality=1.0),
        },
    )


def test_the_best_evidenced_kind_comes_first():
    """Names chosen so alphabetical order is the wrong answer."""
    history = (
        [_episode("alpha")]
        + [_episode("zulu") for _ in range(4)]
        + [_episode("mike") for _ in range(2)]
    )
    assert list(kind_rates(history)) == ["zulu", "mike", "alpha"]


def test_a_tie_falls_back_to_the_name():
    history = [_episode("beta"), _episode("alpha")]
    assert list(kind_rates(history)) == ["alpha", "beta"]
