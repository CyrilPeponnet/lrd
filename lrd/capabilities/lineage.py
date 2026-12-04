"""Lineage tracking for LRD instances.

Tracks parent-child relationships between LRD instances,
framework sources, and update history.
"""

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml


@dataclass
class LineageParent:
    """Parent LRD information."""

    name: str
    fingerprint: str
    repo: str


@dataclass
class LineageChild:
    """Child LRD information."""

    name: str
    fingerprint: str
    repo: str
    created: datetime


@dataclass
class LineageFramework:
    """Framework source tracking."""

    parent_source: str  # Immediate parent repository
    root_source: str  # Community root (lrd-core)
    subtree_prefix: str  # Usually "lrd"
    parent_commit: str  # Last synced commit from parent
    root_commit: str  # Last synced commit from root
    last_parent_sync: datetime
    last_root_sync: datetime


@dataclass
class Lineage:
    """Complete lineage record for an LRD instance."""

    id: str  # This LRD's fingerprint (SHA256:xxxxx)
    name: str  # Instance name
    created: datetime
    generation: int  # 0=root, 1=child, 2=grandchild, etc.
    parent: LineageParent | None
    framework: LineageFramework
    children: list[LineageChild] = field(default_factory=list)


def load_lineage(path: str | Path) -> Lineage | None:
    """Load lineage from YAML file.

    Args:
        path: Path to lineage.yaml.

    Returns:
        Lineage instance or None if not found.
    """
    path = Path(path)
    if not path.exists():
        return None

    with path.open() as f:
        data = yaml.safe_load(f)

    if not data or "lineage" not in data:
        return None

    lin = data["lineage"]

    # Parse parent
    parent = None
    if lin.get("parent"):
        p = lin["parent"]
        parent = LineageParent(
            name=p.get("name", ""),
            fingerprint=p.get("fingerprint", ""),
            repo=p.get("repo", ""),
        )

    # Parse framework
    fw = lin.get("framework", {})
    framework = LineageFramework(
        parent_source=fw.get("parent_source", ""),
        root_source=fw.get("root_source", ""),
        subtree_prefix=fw.get("subtree_prefix", "lrd"),
        parent_commit=fw.get("parent_commit", ""),
        root_commit=fw.get("root_commit", ""),
        last_parent_sync=_parse_datetime(fw.get("last_parent_sync")),
        last_root_sync=_parse_datetime(fw.get("last_root_sync")),
    )

    # Parse children
    children = []
    for c in lin.get("children", []):
        children.append(
            LineageChild(
                name=c.get("name", ""),
                fingerprint=c.get("fingerprint", ""),
                repo=c.get("repo", ""),
                created=_parse_datetime(c.get("created")),
            )
        )

    return Lineage(
        id=lin.get("id", ""),
        name=lin.get("name", ""),
        created=_parse_datetime(lin.get("created")),
        generation=lin.get("generation", 0),
        parent=parent,
        framework=framework,
        children=children,
    )


def save_lineage(lineage: Lineage, path: str | Path) -> None:
    """Save lineage to YAML file.

    Args:
        lineage: Lineage instance to save.
        path: Path to write lineage.yaml.
    """
    path = Path(path)

    data: dict[str, Any] = {
        "lineage": {
            "id": lineage.id,
            "name": lineage.name,
            "created": lineage.created.isoformat(),
            "generation": lineage.generation,
        }
    }

    # Add parent
    if lineage.parent:
        data["lineage"]["parent"] = {
            "name": lineage.parent.name,
            "fingerprint": lineage.parent.fingerprint,
            "repo": lineage.parent.repo,
        }

    # Add framework
    data["lineage"]["framework"] = {
        "parent_source": lineage.framework.parent_source,
        "root_source": lineage.framework.root_source,
        "subtree_prefix": lineage.framework.subtree_prefix,
        "parent_commit": lineage.framework.parent_commit,
        "root_commit": lineage.framework.root_commit,
        "last_parent_sync": lineage.framework.last_parent_sync.isoformat(),
        "last_root_sync": lineage.framework.last_root_sync.isoformat(),
    }

    # Add children
    if lineage.children:
        data["lineage"]["children"] = [
            {
                "name": c.name,
                "fingerprint": c.fingerprint,
                "repo": c.repo,
                "created": c.created.isoformat(),
            }
            for c in lineage.children
        ]
    else:
        data["lineage"]["children"] = []

    path.write_text(yaml.dump(data, default_flow_style=False, sort_keys=False))


def _parse_datetime(value: Any) -> datetime:
    """Parse datetime from string or return current time.

    Args:
        value: String datetime or None.

    Returns:
        Parsed datetime or now.
    """
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return datetime.now()


def add_child(
    lineage_path: str | Path,
    child_name: str,
    child_fingerprint: str,
    child_repo: str,
) -> bool:
    """Add a child to the lineage record.

    Args:
        lineage_path: Path to lineage.yaml.
        child_name: Child instance name.
        child_fingerprint: Child's SSH key fingerprint.
        child_repo: Child's repository URL.

    Returns:
        True if added successfully.
    """
    lineage = load_lineage(lineage_path)
    if lineage is None:
        return False

    # Check for duplicate
    for child in lineage.children:
        if child.fingerprint == child_fingerprint:
            return False  # Already exists

    lineage.children.append(
        LineageChild(
            name=child_name,
            fingerprint=child_fingerprint,
            repo=child_repo,
            created=datetime.now(),
        )
    )

    save_lineage(lineage, lineage_path)
    return True


def get_lineage_tree(lineage: Lineage, indent: int = 0) -> str:
    """Generate text representation of lineage tree.

    Args:
        lineage: Lineage to display.
        indent: Current indentation level.

    Returns:
        Formatted tree string.
    """
    prefix = "  " * indent
    lines = []

    # Show this node
    gen_str = f"(gen {lineage.generation})"
    lines.append(f"{prefix}{lineage.name} {gen_str}")
    lines.append(f"{prefix}  ID: {lineage.id[:20]}..." if lineage.id else f"{prefix}  ID: (none)")

    # Show parent
    if lineage.parent:
        lines.append(f"{prefix}  Parent: {lineage.parent.name}")

    # Show framework info
    lines.append(f"{prefix}  Framework:")
    lines.append(f"{prefix}    Parent source: {lineage.framework.parent_source}")
    if lineage.framework.root_source != lineage.framework.parent_source:
        lines.append(f"{prefix}    Root source: {lineage.framework.root_source}")
    lines.append(f"{prefix}    Parent commit: {lineage.framework.parent_commit}")
    lines.append(f"{prefix}    Last sync: {lineage.framework.last_parent_sync.date()}")

    # Show children
    if lineage.children:
        lines.append(f"{prefix}  Children ({len(lineage.children)}):")
        for child in lineage.children:
            lines.append(f"{prefix}    - {child.name} ({child.fingerprint[:15]}...)")

    return "\n".join(lines)


def get_ancestry(lineage_path: str | Path) -> list[str]:
    """Get list of ancestor names from lineage.

    Args:
        lineage_path: Path to lineage.yaml.

    Returns:
        List of ancestor names (parent, grandparent, etc.).
    """
    lineage = load_lineage(lineage_path)
    if lineage is None:
        return []

    ancestors = []
    if lineage.parent:
        ancestors.append(lineage.parent.name)
        # Note: Would need to fetch parent's lineage.yaml to get full ancestry

    return ancestors
