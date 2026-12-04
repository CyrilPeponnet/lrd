"""Ephemeral index built from git history.

The index is rebuilt on startup from git log and stored
in workspace/index.json. It provides fast lookup of recent
commits and changes.
"""

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from lrd.core import git
from lrd.core.keywords import extract_keywords, jaccard_similarity


@dataclass
class IndexEntry:
    """An entry in the index."""

    hash: str
    date: datetime
    type: str
    summary: str
    outcome: str = ""
    entities: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    keywords: set[str] = field(default_factory=set)

    @classmethod
    def from_commit(cls, commit: dict[str, str]) -> "IndexEntry":
        """Create from git commit dict.

        Args:
            commit: Dict with hash, date, msg keys.

        Returns:
            IndexEntry instance.
        """
        msg = commit.get("msg", "")
        parts = msg.split(":", 1)

        commit_type = parts[0].strip() if parts else "unknown"
        summary = parts[1].strip() if len(parts) > 1 else msg

        # Parse date
        date_str = commit.get("date", "")
        try:
            date = datetime.fromisoformat(date_str.replace(" ", "T"))
        except (ValueError, TypeError):
            date = datetime.now()

        return cls(
            hash=commit.get("hash", ""),
            date=date,
            type=commit_type,
            summary=summary,
            keywords=extract_keywords(summary),
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        return {
            "hash": self.hash,
            "date": self.date.isoformat(),
            "type": self.type,
            "summary": self.summary,
            "outcome": self.outcome,
            "entities": self.entities,
            "tags": self.tags,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "IndexEntry":
        """Create from dictionary."""
        return cls(
            hash=data.get("hash", ""),
            date=(
                datetime.fromisoformat(data["date"])
                if isinstance(data.get("date"), str)
                else datetime.now()
            ),
            type=data.get("type", "unknown"),
            summary=data.get("summary", ""),
            outcome=data.get("outcome", ""),
            entities=data.get("entities", []),
            tags=data.get("tags", []),
            keywords=extract_keywords(data.get("summary", "")),
        )


def rebuild_index(
    data_path: str | Path,
    limit: int = 500,
) -> list[IndexEntry]:
    """Rebuild the index from git log.

    Args:
        data_path: Base data directory.
        limit: Maximum commits to include.

    Returns:
        List of IndexEntry.
    """
    data_path = Path(data_path)
    memory_path = data_path / "memory"
    workspace_path = data_path / "workspace"
    workspace_path.mkdir(parents=True, exist_ok=True)

    # Get git log
    commits = git.log(limit, cwd=memory_path)

    # Convert to entries
    entries = []
    for commit in commits:
        try:
            entry = IndexEntry.from_commit(commit)
            entries.append(entry)
        except Exception:
            continue

    # Save to index.json
    index_path = workspace_path / "index.json"
    index_data = [entry.to_dict() for entry in entries]
    index_path.write_text(json.dumps(index_data, indent=2))

    return entries


def load_index(index_path: str | Path) -> list[IndexEntry]:
    """Load index from JSON file.

    Args:
        index_path: Path to index.json.

    Returns:
        List of IndexEntry.
    """
    index_path = Path(index_path)

    if not index_path.exists():
        return []

    try:
        data = json.loads(index_path.read_text())
        return [IndexEntry.from_dict(entry) for entry in data]
    except (json.JSONDecodeError, Exception):
        return []


def search_index(
    index: list[IndexEntry],
    query: str,
    limit: int = 20,
    commit_types: list[str] | None = None,
) -> list[IndexEntry]:
    """Search the index by query.

    Args:
        index: Index entries to search.
        query: Search query.
        limit: Maximum results.
        commit_types: Filter by commit types.

    Returns:
        Matching entries sorted by relevance.
    """
    query_keywords = extract_keywords(query)

    if not query_keywords:
        # Return recent entries
        filtered = index
        if commit_types:
            filtered = [e for e in index if e.type in commit_types]
        return filtered[:limit]

    results: list[tuple[IndexEntry, float]] = []

    for entry in index:
        # Filter by type
        if commit_types and entry.type not in commit_types:
            continue

        # Calculate similarity
        entry_keywords = entry.keywords or extract_keywords(entry.summary)
        score = jaccard_similarity(query_keywords, entry_keywords)

        if score > 0:
            results.append((entry, score))

    # Sort by score, then by date
    results.sort(key=lambda x: (x[1], x[0].date), reverse=True)

    return [entry for entry, _ in results[:limit]]
