"""Configuration loading with environment variable substitution.

This module handles loading YAML configuration files and substituting
environment variables in the format ${VAR_NAME}.
"""

import os
import re
from pathlib import Path
from typing import Any

import yaml


def substitute_env_vars(value: str) -> str:
    """Substitute environment variables in a string.

    Args:
        value: String potentially containing ${VAR_NAME} patterns.

    Returns:
        String with environment variables substituted.
    """
    pattern = r"\$\{([^}]+)\}"

    def replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        return os.environ.get(var_name, "")

    return re.sub(pattern, replace, value)


def substitute_in_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Recursively substitute environment variables in a dict.

    Args:
        data: Dictionary to process.

    Returns:
        Dictionary with all string values processed.
    """
    result: dict[str, Any] = {}
    for key, value in data.items():
        if isinstance(value, str):
            result[key] = substitute_env_vars(value)
        elif isinstance(value, dict):
            result[key] = substitute_in_dict(value)
        elif isinstance(value, list):
            result[key] = [
                (
                    substitute_env_vars(item)
                    if isinstance(item, str)
                    else substitute_in_dict(item) if isinstance(item, dict) else item
                )
                for item in value
            ]
        else:
            result[key] = value
    return result


def load_config(path: str | Path) -> dict[str, Any]:
    """Load YAML configuration with environment variable substitution.

    Args:
        path: Path to config file.

    Returns:
        Configuration dictionary.

    Raises:
        FileNotFoundError: If config file doesn't exist.
    """
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    with path.open() as f:
        data = yaml.safe_load(f) or {}

    return substitute_in_dict(data)


def get_nested(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    """Get a nested value from a dictionary.

    Args:
        data: Dictionary to search.
        *keys: Sequence of keys to traverse.
        default: Default value if path not found.

    Returns:
        Value at path or default.

    Example:
        get_nested(config, "llm", "api_key", default="")
    """
    current = data
    for key in keys:
        if not isinstance(current, dict):
            return default
        current = current.get(key, default)
        if current is default:
            return default
    return current
