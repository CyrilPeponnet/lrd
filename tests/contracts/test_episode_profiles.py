"""`Episode.profiles()` — the option names, sorted"""

from lrd.runtime.replay import Episode, Option


def test_it_names_every_recorded_option():
    episode = Episode(
        "t",
        "competitors",
        {},
        {
            "zeta": Option(delivered=True, cost=0.0),
            "alpha": Option(delivered=False, cost=0.0),
        },
    )
    assert episode.profiles() == ["alpha", "zeta"]


def test_no_options_is_an_empty_list():
    assert Episode("t", "competitors", {}, {}).profiles() == []
