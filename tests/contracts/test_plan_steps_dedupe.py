"""`plan_steps` drops a profile named twice"""

from lrd.runtime.policy import plan_steps


def test_a_repeated_profile_is_dropped():
    assert plan_steps(["fast", "deep", "fast"]) == [("fast", None), ("deep", None)]


def test_the_first_mention_wins_its_budget():
    assert plan_steps([{"profile": "fast", "budget": 30}, "fast"]) == [("fast", 30.0)]


def test_distinct_profiles_are_untouched():
    assert plan_steps(["fast", "deep"]) == [("fast", None), ("deep", None)]
