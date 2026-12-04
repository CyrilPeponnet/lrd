"""`Weights.from_config` refuses negative prices"""

import pytest

from lrd.runtime.replay import Weights


def test_a_negative_price_is_refused():
    with pytest.raises(ValueError):
        Weights.from_config({"delivery_value": -1.0})
    with pytest.raises(ValueError):
        Weights.from_config({"hour_value": -5})


def test_zero_and_positive_are_fine():
    assert Weights.from_config({"hour_value": 0}).hour_value == 0.0
    assert Weights.from_config({"delivery_value": 2.5}).delivery_value == 2.5
