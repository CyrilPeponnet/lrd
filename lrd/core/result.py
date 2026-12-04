"""Result type for explicit success/failure handling.

Provides a consistent way to handle operations that can fail
without relying on exceptions for control flow.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass
class Result[T]:
    """Explicit success/failure container.

    Example:
        def load_config() -> Result[Config]:
            if not path.exists():
                return Result.fail("Config not found")
            return Result.ok(Config.from_file(path))

        result = load_config()
        if result.success:
            config = result.value
        else:
            print(f"Error: {result.error}")
    """

    success: bool
    value: T | None = None
    error: str | None = None

    @classmethod
    def ok(cls, value: T) -> "Result[T]":
        """Create a successful result.

        Args:
            value: The success value.

        Returns:
            Result with success=True and the value.
        """
        return cls(success=True, value=value)

    @classmethod
    def fail(cls, error: str) -> "Result[T]":
        """Create a failed result.

        Args:
            error: Error message describing the failure.

        Returns:
            Result with success=False and the error.
        """
        return cls(success=False, error=error)

    def map(self, fn: Callable[[Any], Any]) -> "Result[Any]":
        """Apply a function to the value if successful.

        Args:
            fn: Function to apply to the value.

        Returns:
            New Result with transformed value or same error.
        """
        if not self.success:
            return Result.fail(self.error or "Unknown error")
        try:
            return Result.ok(fn(self.value))
        except Exception as e:
            return Result.fail(str(e))

    def __bool__(self) -> bool:
        """Allow Result to be used in boolean context.

        Returns:
            True if successful, False otherwise.
        """
        return self.success
