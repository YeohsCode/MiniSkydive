"""Common JSON constraints for model-supplied decisions."""

from typing import Any


def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Use with json.loads so nested objects cannot replace an earlier value."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate field in model response")
    return fields
