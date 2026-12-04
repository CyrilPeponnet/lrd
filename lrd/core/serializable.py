"""Serializable mixin for dataclass serialization.

Provides consistent from_dict/to_dict with datetime handling.
"""

import contextlib
from dataclasses import fields, is_dataclass
from datetime import datetime
from enum import Enum
from typing import Any, ClassVar, Self, get_type_hints


class Serializable:
    """Mixin for dataclass serialization with datetime handling.

    Inherit from this class to get automatic from_dict/to_dict methods
    that handle datetime parsing/serialization.

    Example:
        @dataclass
        class MyData(Serializable):
            name: str
            created: datetime
            count: int = 0

        data = MyData.from_dict({"name": "test", "created": "2024-01-01T00:00:00"})
        as_dict = data.to_dict()
    """

    # Override in subclasses to specify field defaults that aren't in dataclass definition
    _field_defaults: ClassVar[dict[str, Any]] = {}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        """Create instance from dictionary.

        Handles:
        - datetime parsing from ISO format strings
        - Enum parsing from string values
        - Missing fields with defaults

        Args:
            data: Dictionary with field values.

        Returns:
            Instance of the class.
        """
        if not is_dataclass(cls):
            raise TypeError(f"{cls.__name__} must be a dataclass")

        # Get field info
        field_names = {f.name for f in fields(cls)}
        type_hints = get_type_hints(cls)

        kwargs: dict[str, Any] = {}
        for name in field_names:
            if name not in data:
                # Check for custom defaults
                if name in cls._field_defaults:
                    kwargs[name] = cls._field_defaults[name]
                continue

            value = data[name]
            field_type = type_hints.get(name)

            # Handle datetime
            if field_type is datetime or (
                hasattr(field_type, "__origin__")
                and getattr(field_type, "__args__", (None,))[0] is datetime
            ):
                if isinstance(value, str):
                    try:
                        value = datetime.fromisoformat(value)
                    except ValueError:
                        value = datetime.now()
                elif not isinstance(value, datetime):
                    value = datetime.now()

            # Handle Enum
            elif (
                isinstance(field_type, type)
                and issubclass(field_type, Enum)
                and isinstance(value, str)
            ):
                try:
                    value = field_type(value)
                except ValueError:
                    # Try by name
                    with contextlib.suppress(KeyError):
                        value = field_type[value]

            kwargs[name] = value

        return cls(**kwargs)

    def to_dict(self) -> dict[str, Any]:
        """Convert instance to dictionary.

        Handles:
        - datetime serialization to ISO format strings
        - Enum serialization to string values
        - Nested dataclass serialization

        Returns:
            Dictionary with serialized field values.
        """
        if not is_dataclass(self):
            raise TypeError(f"{type(self).__name__} must be a dataclass")

        result: dict[str, Any] = {}
        for field in fields(self):
            value = getattr(self, field.name)
            result[field.name] = _serialize_value(value)

        return result


def _serialize_value(value: Any) -> Any:
    """Serialize a single value for JSON compatibility."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        if isinstance(value, Serializable):
            return value.to_dict()
        # Fallback for non-Serializable dataclasses
        return {f.name: _serialize_value(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, (list, tuple)):
        return [_serialize_value(item) for item in value]
    if isinstance(value, dict):
        return {k: _serialize_value(v) for k, v in value.items()}
    if isinstance(value, set):
        return list(value)
    return value
