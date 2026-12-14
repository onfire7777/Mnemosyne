"""Feature detection for engines with optional keyword arguments."""

import inspect
from types import FunctionType, MethodType
from weakref import WeakKeyDictionary

# Keep no instances, closures, defaults or annotations alive between calls.
_METHODS: WeakKeyDictionary[FunctionType, tuple[frozenset[str], bool]] = WeakKeyDictionary()


def accepts_keywords(fn, *names: str, explicit: bool = False) -> bool:
    """Require named parameters for capabilities that a generic wrapper might silently ignore."""
    method = fn.__func__ if isinstance(fn, MethodType) else None
    cached = _METHODS.get(method) if isinstance(method, FunctionType) else None
    if cached is None:
        try:
            params = inspect.signature(fn).parameters.values()
        except (TypeError, ValueError):
            return False
        allowed = frozenset(p.name for p in params if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY))
        cached = allowed, any(p.kind == p.VAR_KEYWORD for p in params)
        if isinstance(method, FunctionType):
            _METHODS[method] = cached
    allowed, variadic = cached
    return (variadic and not explicit) or allowed.issuperset(names)


def call_for_tenant(operation, tenant_id, /, *args, **kwargs):
    """Adapt legacy single-tenant APIs before calling. Never retry a failed write unscoped."""
    if accepts_keywords(operation, "tenant_id"):
        kwargs["tenant_id"] = tenant_id
    return operation(*args, **kwargs)
