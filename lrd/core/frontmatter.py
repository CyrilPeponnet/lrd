"""YAML frontmatter parsing and writing for markdown files.

Nodes are markdown files with YAML frontmatter containing metadata.
"""

import re
from pathlib import Path
from typing import Any

import yaml

# libyaml's C parser where it is available, pure Python where it is not. This
# is the single cheapest thing in the codebase: `search_memory` over 272 nodes
# measured 264ms, of which 174ms was PyYAML's pure-Python SafeLoader. The same
# parses take 55ms through CSafeLoader — 8x, measured, for one import. Every
# memory read, skill load and card parse goes through here, so it is also the
# most-travelled path LRD owns.
#
# The fallback is not theoretical: a wheel built without libyaml has no
# CSafeLoader at all, and a daemon that will not start because of a speed
# optimisation is a worse outcome than a slow one.
try:
    from yaml import CSafeDumper as _Dumper
    from yaml import CSafeLoader as _Loader
except ImportError:  # pragma: no cover - depends on how PyYAML was built
    from yaml import SafeDumper as _Dumper  # type: ignore[assignment]
    from yaml import SafeLoader as _Loader  # type: ignore[assignment]

FRONTMATTER_PATTERN = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.DOTALL)


def load_node(path: str | Path) -> tuple[dict[str, Any], str]:
    """Load a markdown file with YAML frontmatter.

    Args:
        path: Path to markdown file.

    Returns:
        Tuple of (metadata dict, content string).

    Raises:
        FileNotFoundError: If file doesn't exist.
    """
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Node not found: {path}")

    return parse_node(path.read_text())


def parse_node(text: str) -> tuple[dict[str, Any], str]:
    """Split markdown with YAML frontmatter into (metadata, content).

    The same parse as `load_node`, for text that never came from a file —
    a node published by a peer, say, which arrives over the wire.

    Args:
        text: Markdown, with or without a frontmatter block.

    Returns:
        (metadata, content). No frontmatter yields empty metadata and the
        text unchanged, which is what a plain markdown file should do.
    """
    match = FRONTMATTER_PATTERN.match(text)
    if not match:
        return {}, text
    return yaml.load(match.group(1), Loader=_Loader) or {}, match.group(2)


def save_node(
    path: str | Path,
    metadata: dict[str, Any],
    content: str,
) -> None:
    """Save a markdown file with YAML frontmatter.

    Args:
        path: Path to save to.
        metadata: YAML frontmatter metadata.
        content: Markdown content.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    # Format frontmatter
    frontmatter = yaml.dump(
        metadata,
        Dumper=_Dumper,
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
    )

    # Ensure content starts with newline
    if content and not content.startswith("\n"):
        content = "\n" + content

    text = f"---\n{frontmatter}---{content}"
    path.write_text(text)
