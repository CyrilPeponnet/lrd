"""The `LRD-HEADLINE:` marker — the one line a listing shows per task.

The fallback (first line of the summary) is what every listing showed before
the marker existed, and is the reason it does: a model's closing message
opens the same way every time, so a hundred rows carried the same 80
characters.
"""

from lrd.engine.base import ExecutorResult, headline_from


class TestHeadlineFrom:
    def test_reads_the_marker(self) -> None:
        assert headline_from("LRD-HEADLINE: Pool raised to 400 in db.yaml") == (
            "Pool raised to 400 in db.yaml"
        )

    def test_reads_it_past_the_prose_that_precedes_it(self) -> None:
        text = (
            "I've completed the task. Here's a summary of the changes:\n\n"
            "1. Edited db.yaml\n\n"
            "LRD-VERDICT: done\n"
            "LRD-HEADLINE: Pool exhausted at 100 conns; raised to 400\n"
            "LRD-PRODUCED: db.yaml\n"
        )
        assert headline_from(text) == "Pool exhausted at 100 conns; raised to 400"

    def test_survives_the_emphasis_models_add(self) -> None:
        # Measured shapes, not hypothetical: models bold the markers and
        # quote the value often enough that rejecting these loses most of them.
        for line in (
            "**LRD-HEADLINE:** Raised the pool to 400",
            "> **LRD-HEADLINE:** `Raised the pool to 400`",
            "#  LRD-HEADLINE:   Raised the pool to 400  ",
        ):
            assert headline_from(line) == "Raised the pool to 400", line

    def test_falls_through_to_the_next_text(self) -> None:
        # The summary is a truncated final message; the marker may only
        # survive in the full output.
        assert headline_from("no marker here", "LRD-HEADLINE: found it") == "found it"

    def test_falls_back_to_the_first_line_rather_than_blanking(self) -> None:
        # The marker is a contract an executor may not honour, and a row with
        # poor text beats an empty one.
        assert headline_from("Raised the pool.\nThen ran the tests.") == "Raised the pool."

    def test_skips_an_empty_text_when_falling_back(self) -> None:
        assert headline_from("", "  \n", "third one speaks") == "third one speaks"

    def test_nothing_in_nothing_out(self) -> None:
        assert headline_from("", "") == ""

    def test_an_empty_marker_does_not_win_over_the_fallback(self) -> None:
        assert headline_from("Real first line\nLRD-HEADLINE:   ") == "Real first line"

    def test_clips_to_the_limit(self) -> None:
        assert len(headline_from("LRD-HEADLINE: " + "x" * 300)) == 80
        assert len(headline_from("LRD-HEADLINE: " + "x" * 300, limit=40)) == 40


class TestExecutorResultHeadline:
    def test_prefers_the_marker_over_the_opening_boilerplate(self) -> None:
        result = ExecutorResult(
            task_id="t",
            outcome="success",
            summary="I've completed the task. Here's a summary:",
            output="LRD-HEADLINE: Cut the retry window to 30s",
        )
        assert result.headline() == "Cut the retry window to 30s"

    def test_blocked_reads_as_what_stopped_it(self) -> None:
        result = ExecutorResult(
            task_id="t",
            outcome="failure",
            summary="LRD-VERDICT: blocked\nLRD-HEADLINE: No route to advisories.internal",
        )
        assert result.headline() == "No route to advisories.internal"
