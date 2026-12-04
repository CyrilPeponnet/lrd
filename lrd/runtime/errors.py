"""Error handling and failure tracking.

Captures failures and helps find similar past failures.
"""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from lrd.core import git
from lrd.core.frontmatter import load_node, save_node
from lrd.core.keywords import extract_keywords, jaccard_similarity


@dataclass
class Failure:
    """A recorded failure."""

    goal: str
    error: str
    timestamp: datetime
    iteration: int = 0
    action: str = ""
    context: str = ""
    resolution: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Failure":
        """Create from dictionary."""
        return cls(
            goal=data.get("goal", ""),
            error=data.get("error", ""),
            timestamp=(
                datetime.fromisoformat(data["timestamp"])
                if isinstance(data.get("timestamp"), str)
                else datetime.now()
            ),
            iteration=data.get("iteration", 0),
            action=data.get("action", ""),
            context=data.get("context", ""),
            resolution=data.get("resolution", ""),
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        return {
            "goal": self.goal,
            "error": self.error,
            "timestamp": self.timestamp.isoformat(),
            "iteration": self.iteration,
            "action": self.action,
            "context": self.context,
            "resolution": self.resolution,
        }


def handle_failure(
    data_path: str | Path,
    goal: str,
    error: str,
    action: str = "",
    context: str = "",
    iteration: int = 0,
) -> Failure:
    """Record a failure.

    Args:
        data_path: Base data directory.
        goal: Goal that failed.
        error: Error message.
        action: Action that caused failure.
        context: Additional context.
        iteration: Loop iteration when failed.

    Returns:
        Recorded Failure.
    """
    data_path = Path(data_path)
    failures_path = data_path / "workspace" / "failures"
    failures_path.mkdir(parents=True, exist_ok=True)

    failure = Failure(
        goal=goal,
        error=error,
        timestamp=datetime.now(),
        iteration=iteration,
        action=action,
        context=context,
    )

    # Generate failure ID
    failure_id = failure.timestamp.strftime("%Y%m%d_%H%M%S")

    # Save failure record
    failure_file = failures_path / f"{failure_id}.md"
    save_node(
        failure_file,
        failure.to_dict(),
        f"# Failure: {goal[:50]}\n\n## Error\n{error}\n\n## Context\n{context}",
    )

    # Commit to memory
    memory_path = data_path / "memory"
    if (memory_path / ".git").exists():
        git.commit(
            f"fail: {error[:40]}",
            cwd=memory_path,
            allow_empty=True,
        )

    return failure


def find_similar_failures(
    data_path: str | Path,
    goal: str,
    limit: int = 5,
) -> list[Failure]:
    """Find failures similar to current goal.

    Args:
        data_path: Base data directory.
        goal: Current goal.
        limit: Maximum failures to return.

    Returns:
        List of similar Failures.
    """
    data_path = Path(data_path)
    failures_path = data_path / "workspace" / "failures"

    if not failures_path.exists():
        return []

    goal_keywords = extract_keywords(goal)
    results: list[tuple[Failure, float]] = []

    for path in failures_path.glob("*.md"):
        try:
            metadata, _ = load_node(path)
            failure = Failure.from_dict(metadata)

            # Calculate similarity
            failure_keywords = extract_keywords(f"{failure.goal} {failure.error}")
            score = jaccard_similarity(goal_keywords, failure_keywords)

            if score > 0:
                results.append((failure, score))
        except Exception:
            continue

    # Sort by similarity
    results.sort(key=lambda x: x[1], reverse=True)

    return [f for f, _ in results[:limit]]
