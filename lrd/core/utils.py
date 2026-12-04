"""Common utilities for LRD.

DRY helpers for serialization and common patterns.
"""

from dataclasses import fields, is_dataclass
from datetime import datetime
from enum import Enum
from typing import Any


def parse_datetime(value: Any, default: datetime | None = None) -> datetime:
    """Parse datetime from various formats.

    Args:
        value: String datetime or datetime object.
        default: Default if parsing fails (defaults to now).

    Returns:
        Parsed datetime.
    """
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return default if default is not None else datetime.now()


def serialize_datetime(dt: datetime | None) -> str | None:
    """Serialize datetime to ISO format string.

    Args:
        dt: Datetime to serialize.

    Returns:
        ISO format string or None.
    """
    return dt.isoformat() if dt else None


def dataclass_to_dict(obj: Any) -> dict[str, Any]:
    """Convert dataclass to dictionary with proper serialization.

    Handles datetime, Enum, and nested dataclasses.

    Args:
        obj: Dataclass instance.

    Returns:
        Serialized dictionary.
    """
    if not is_dataclass(obj):
        raise TypeError(f"Expected dataclass, got {type(obj)}")

    result: dict[str, Any] = {}
    for field in fields(obj):
        value = getattr(obj, field.name)
        result[field.name] = _serialize_value(value)
    return result


def _serialize_value(value: Any) -> Any:
    """Serialize a single value."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.name
    if is_dataclass(value):
        return dataclass_to_dict(value)
    if isinstance(value, list):
        return [_serialize_value(item) for item in value]
    if isinstance(value, dict):
        return {k: _serialize_value(v) for k, v in value.items()}
    return value


def extract_json(text: str) -> dict[str, Any] | None:
    """Extract the first JSON object from LLM output.

    Handles markdown code fences and surrounding prose. Returns None when
    no parseable object is found.

    Args:
        text: Raw model output.

    Returns:
        Parsed dict or None.
    """
    import json

    if not text:
        return None

    if "```json" in text:
        text = text.split("```json")[1].split("```")[0]
    elif "```" in text:
        parts = text.split("```")
        if len(parts) >= 2:
            text = parts[1]

    start = text.find("{")
    end = text.rfind("}") + 1
    if start < 0 or end <= start:
        return None

    try:
        data = json.loads(text[start:end].strip())
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def truncate(text: str, max_length: int = 100, suffix: str = "...") -> str:
    """Truncate text to maximum length.

    Args:
        text: Text to truncate.
        max_length: Maximum length.
        suffix: Suffix to add if truncated.

    Returns:
        Truncated text.
    """
    if len(text) <= max_length:
        return text
    return text[: max_length - len(suffix)] + suffix
