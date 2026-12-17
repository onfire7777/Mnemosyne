"""Parse numeric evidence from JSON reports and their string-valued exports."""

from math import isfinite
from numbers import Real
from typing import Any, overload


def is_finite_number(value: Any) -> bool:
    """Reject booleans and nonnumeric/nonfinite values before any clipping."""
    if type(value) is float:
        return isfinite(value)
    if isinstance(value, bool) or not isinstance(value, Real):
        return False
    try:
        return isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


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


@overload
def bounded_unit(value: Any, *, default: float = 0.0) -> float: ...
@overload
def bounded_unit(value: Any, *, default: None) -> float | None: ...


def bounded_unit(value: Any, *, default: float | None = 0.0) -> float | None:
    """Clamp a signal to [0, 1], preserving its own fallback for missing or invalid input."""
    if value is None:
        return default
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return default
    if not isfinite(number):
        return default
    return 0.0 if number <= 0.0 else 1.0 if number >= 1.0 else number


def finite_vector(values):
    # A finite sum rules out NaN and either infinity in a list of real scalars.
    # Overflow can also come from finite extremes, so check those individually.
    try:
        return isfinite(sum(values)) or all(map(isfinite, values))
    except (TypeError, ValueError, OverflowError):
        return False
