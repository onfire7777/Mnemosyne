"""Parse numeric evidence from JSON reports and their string-valued exports."""

from math import isfinite
from typing import Any


def measurement[T: (int, float)](value: Any, convert: type[T]) -> T:
    """Do not truncate counts or let booleans and nonfinite scores satisfy thresholds."""
    if not isinstance(value, bool):
        try:
            number = convert(value)
            if convert is int:
                if not isinstance(value, float) or value.is_integer():
                    return number
            elif isfinite(number):
                return number
        except (ValueError, TypeError, OverflowError):
            pass
    raise ValueError(f"expected a finite {convert.__name__} measurement")


def as_int(value: Any) -> int | None:
    try:
        return measurement(value, int)
    except ValueError:
        return None


def as_float(value: Any) -> float | None:
    try:
        return measurement(value, float)
    except ValueError:
        return None


def finite_vector(values):
    # A finite sum rules out NaN and either infinity in a list of real scalars.
    # Overflow can also come from finite extremes, so check those individually.
    try:
        return isfinite(sum(values)) or all(map(isfinite, values))
    except (TypeError, ValueError, OverflowError):
        return False
