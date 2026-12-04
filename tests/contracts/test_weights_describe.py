"""`Weights.describe()` — the CLI builds this sentence by hand"""

from lrd.runtime.replay import Weights


def test_it_names_the_prices_that_are_set():
    said = Weights(delivery_value=1.0, hour_value=40.0).describe()
    assert "$1.00" in said and "$40.00" in said


def test_a_price_of_zero_is_still_reported():
    assert "$0.00" in Weights(delivery_value=1.0, hour_value=0.0).describe()


def test_token_price_appears_only_when_set():
    assert "token" not in Weights().describe().lower()
    assert "token" in Weights(token_price=0.6).describe().lower()
