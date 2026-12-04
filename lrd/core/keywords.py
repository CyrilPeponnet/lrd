"""Keyword extraction and similarity matching.

Used for memory search and skill matching.
"""

import re
from collections.abc import Callable, Iterable

# Common stopwords to filter out
STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "in",
        "on",
        "at",
        "to",
        "for",
        "of",
        "with",
        "by",
        "from",
        "as",
        "is",
        "was",
        "are",
        "were",
        "been",
        "be",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "will",
        "would",
        "could",
        "should",
        "may",
        "might",
        "must",
        "shall",
        "can",
        "need",
        "that",
        "which",
        "who",
        "whom",
        "this",
        "these",
        "those",
        "it",
        "its",
        "my",
        "your",
        "his",
        "her",
        "our",
        "their",
        "what",
        "when",
        "where",
        "why",
        "how",
        "all",
        "each",
        "every",
        "both",
        "few",
        "more",
        "most",
        "other",
        "some",
        "such",
        "no",
        "not",
        "only",
        "same",
        "so",
        "than",
        "too",
        "very",
        "just",
        "also",
        "now",
        "here",
        "there",
        "then",
        "if",
        "else",
        "because",
        "about",
        "into",
        "through",
        "during",
        "before",
        "after",
        "above",
        "below",
        "between",
        "under",
        "again",
        "further",
    }
)


def extract_keywords(
    text: str,
    min_length: int = 3,
    max_keywords: int = 50,
) -> set[str]:
    """Extract keywords from text.

    Args:
        text: Text to extract keywords from.
        min_length: Minimum keyword length.
        max_keywords: Maximum number of keywords to return.

    Returns:
        Set of lowercase keywords.
    """
    # Normalize and split
    text_lower = text.lower()

    # Extract words (alphanumeric sequences)
    words = re.findall(r"[a-z0-9]+", text_lower)

    # Filter
    keywords = {
        word
        for word in words
        if len(word) >= min_length and word not in STOPWORDS and not word.isdigit()
    }

    # Limit size
    if len(keywords) > max_keywords:
        # Keep longer/rarer words as they're more specific
        keywords = set(sorted(keywords, key=len, reverse=True)[:max_keywords])

    return keywords


def jaccard_similarity(set_a: set[str], set_b: set[str]) -> float:
    """Calculate Jaccard similarity between two sets.

    Args:
        set_a: First set.
        set_b: Second set.

    Returns:
        Similarity score between 0 and 1.
    """
    if not set_a or not set_b:
        return 0.0

    intersection = len(set_a & set_b)
    union = len(set_a | set_b)

    return intersection / union if union > 0 else 0.0


def keyword_match_score(
    query: str,
    candidates: Iterable[str],
    min_length: int = 3,
) -> list[tuple[str, float]]:
    """Score candidates by keyword similarity to query.

    Args:
        query: Query text.
        candidates: Candidate texts to score.
        min_length: Minimum keyword length.

    Returns:
        List of (candidate, score) tuples, sorted by score descending.
    """
    query_keywords = extract_keywords(query, min_length)

    results = []
    for candidate in candidates:
        candidate_keywords = extract_keywords(candidate, min_length)
        score = jaccard_similarity(query_keywords, candidate_keywords)
        if score > 0:
            results.append((candidate, score))

    return sorted(results, key=lambda x: x[1], reverse=True)


def search_by_keywords[T](
    query: str,
    items: list[T],
    text_extractor: Callable[[T], str],
    limit: int = 20,
    min_score: float = 0.0,
) -> list[T]:
    """Generic keyword search over any item type.

    This is a DRY helper to replace duplicated search logic in
    memory.py, skills.py, and index.py.

    Args:
        query: Search query.
        items: List of items to search.
        text_extractor: Function to extract searchable text from an item.
        limit: Maximum results to return.
        min_score: Minimum similarity score to include (default 0 = any match).

    Returns:
        List of matching items, sorted by relevance (highest first).

    Example:
        # Search memory nodes
        results = search_by_keywords(
            query="kubernetes deployment",
            items=memory_nodes,
            text_extractor=lambda n: f"{n.title} {n.content}",
            limit=10,
        )
    """
    query_keywords = extract_keywords(query)

    if not query_keywords:
        return []

    results: list[tuple[T, float]] = []

    for item in items:
        item_text = text_extractor(item)
        item_keywords = extract_keywords(item_text)
        score = jaccard_similarity(query_keywords, item_keywords)

        if score > min_score:
            results.append((item, score))

    # Sort by score descending
    results.sort(key=lambda x: x[1], reverse=True)

    return [item for item, _ in results[:limit]]
