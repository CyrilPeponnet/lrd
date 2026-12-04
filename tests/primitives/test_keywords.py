"""Tests for keywords module."""

from lrd.core.keywords import (
    extract_keywords,
    jaccard_similarity,
    keyword_match_score,
)


class TestExtractKeywords:
    """Tests for keyword extraction."""

    def test_simple_extraction(self) -> None:
        """Test basic keyword extraction."""
        result = extract_keywords("Debug Redis connection timeout")
        assert "debug" in result
        assert "redis" in result
        assert "connection" in result
        assert "timeout" in result

    def test_filters_short_words(self) -> None:
        """Test that short words are filtered."""
        result = extract_keywords("a to the test")
        assert "the" not in result
        assert "test" in result

    def test_filters_stopwords(self) -> None:
        """Test that stopwords are filtered."""
        result = extract_keywords("The quick and brown fox")
        assert "the" not in result
        assert "and" not in result
        assert "quick" in result
        assert "brown" in result

    def test_handles_hyphenated(self) -> None:
        """Test handling of hyphenated terms - splits into parts."""
        result = extract_keywords("checkout-service")
        # Implementation splits on non-alphanumeric
        assert "checkout" in result
        assert "service" in result

    def test_lowercase(self) -> None:
        """Test that results are lowercase."""
        result = extract_keywords("Redis MySQL PostgreSQL")
        assert all(kw.islower() for kw in result)

    def test_empty_string(self) -> None:
        """Test empty string returns empty set."""
        result = extract_keywords("")
        assert result == set()


class TestJaccardSimilarity:
    """Tests for Jaccard similarity."""

    def test_identical_sets(self) -> None:
        """Test identical sets have similarity 1.0."""
        set_a = {"redis", "debug", "timeout"}
        assert jaccard_similarity(set_a, set_a) == 1.0

    def test_disjoint_sets(self) -> None:
        """Test disjoint sets have similarity 0.0."""
        set_a = {"redis", "debug"}
        set_b = {"mysql", "query"}
        assert jaccard_similarity(set_a, set_b) == 0.0

    def test_partial_overlap(self) -> None:
        """Test partial overlap gives expected similarity."""
        # From Appendix C test vector
        set_a = {"debug", "redis", "timeout", "errors"}
        set_b = {"debug", "redis", "connection", "timeout"}
        # Intersection: {debug, redis, timeout} = 3
        # Union: {debug, redis, timeout, errors, connection} = 5
        assert jaccard_similarity(set_a, set_b) == 3 / 5

    def test_empty_sets(self) -> None:
        """Test empty sets return 0.0 (undefined case)."""
        assert jaccard_similarity(set(), set()) == 0.0

    def test_one_empty_set(self) -> None:
        """Test one empty set returns 0.0."""
        assert jaccard_similarity({"a"}, set()) == 0.0
        assert jaccard_similarity(set(), {"a"}) == 0.0


class TestKeywordMatchScore:
    """Tests for keyword match scoring."""

    def test_exact_match(self) -> None:
        """Test exact keyword match."""
        query = "Debug Redis timeout"
        candidates = ["Debug Redis timeout issue", "Unrelated text"]
        results = keyword_match_score(query, candidates)
        # Should return list of (candidate, score) tuples sorted by score
        assert len(results) >= 1
        # First result should be the matching candidate
        assert results[0][1] > 0.5

    def test_no_match(self) -> None:
        """Test no keyword match."""
        query = "Redis connection"
        candidates = ["MySQL database query"]
        results = keyword_match_score(query, candidates)
        # Should return empty list when no matches
        assert results == []

    def test_multiple_candidates(self) -> None:
        """Test scoring multiple candidates."""
        query = "debug redis error"
        candidates = [
            "debug redis connection error",  # High match
            "mysql database query",  # No match
            "redis timeout",  # Partial match
        ]
        results = keyword_match_score(query, candidates)
        # Should return 2 results (2 candidates have matches)
        assert len(results) == 2
        # First should be highest scoring
        assert "redis" in results[0][0].lower()
