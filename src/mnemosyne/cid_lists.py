"""Shared source-evidence lists and the evidence-change epoch.

A consolidated batch stamps every fact and relation it promotes with the batch's source list
(consolidation unions the work CIDs into every candidate, so a batch of N documents gives
every one of its facts all N sources). Thousands of rows then hold the same thousands of CIDs.

``CidList`` lets those rows hold ONE shared, read-only list:

* copying or deep-copying a row never copies its sources (``copy``/``deepcopy`` return the
  list itself), and
* anything computed purely from a list and the evidence rows it names - access decisions,
  reality classes, independent-corroboration reports - can be computed once per list and
  reused for as long as no evidence row changes (``evidence_epoch``).

A shared list is read-only: mutating it raises ``TypeError``, so no row can change another
row's sources; a row that needs different sources is assigned a new list. Building a
``CidList`` directly (as ``dataclasses.asdict`` and copy helpers do) returns a plain ``list``;
only ``intern_cids`` makes shared lists, and it returns the same object for equal content.

The evidence epoch is a process-wide counter that moves whenever an evidence row that sits in
an engine store is added, replaced, removed or has any attribute assigned. Its policy,
tags and metadata also track edits inside their JSON collections.
"""

from __future__ import annotations

import weakref
from copy import deepcopy
from collections.abc import Iterable
from functools import partial
from typing import Any

__all__ = [
    "JSON_LISTS", "JSON_MAPS", "JSON_SCALARS", "TrackedEvidence", "copy_field", "watch_field",
    "CidList",
    "SharedMap",
    "intern_cids",
    "shared_map",
    "shared_or_copy",
    "evidence_epoch",
    "visibility_epoch",
    "bump_evidence_epoch",
    "track_evidence",
    "untrack_evidence",
    "evidence_tracked",
    "evidence_caching_safe",
]


class CidList(list):
    """A read-only list of evidence CIDs shared by many rows (see the module docstring)."""

    __slots__ = ("__weakref__", "_members", "_text", "_unions")

    def __new__(cls, *args: Any, _shared: bool = False) -> Any:
        if not _shared:
            # dataclasses.asdict, copy helpers and any other caller get an ordinary list.
            return list(*args)
        return super().__new__(cls)

    def __init__(self, values: Iterable[Any] = (), *, _shared: bool = False) -> None:
        if not _shared or hasattr(self, "_members"):
            self._read_only()
        list.__init__(self, values)
        self._members = self._text = self._unions = None

    def _plain_cids(self) -> bool:
        if self._text is None:
            self._text = all(type(value) is str and value for value in self)
        return self._text

    def _read_only(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("a shared source-evidence CID list is read-only; assign a new list instead")

    append = extend = insert = remove = pop = clear = sort = reverse = _read_only
    __setitem__ = __delitem__ = __iadd__ = __imul__ = _read_only

    def __copy__(self) -> CidList:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> CidList:
        return self

    def __reduce__(self) -> tuple[Any, ...]:
        return (intern_cids, (list(self),))


class SharedMap(dict):
    """A read-only dict shared by many rows (e.g. per-CID reality classes of a shared list).

    Same contract as ``CidList``: mutating it raises, ``copy``/``deepcopy`` return it, and
    building one directly (as ``dataclasses.asdict`` does) returns a plain ``dict``.
    """

    __slots__ = ("__weakref__", "_flat")

    def __new__(cls, *args: Any, _shared: bool = False, **kwargs: Any) -> Any:
        if not _shared:
            return dict(*args, **kwargs)
        return super().__new__(cls)

    def __init__(self, *args: Any, _shared: bool = False, **kwargs: Any) -> None:
        if not _shared or hasattr(self, "_flat"):
            self._read_only()
        dict.__init__(self, *args, **kwargs)
        self._flat = None

    def _plain_items(self) -> bool:
        if self._flat is None:
            self._flat = all(type(k) in JSON_SCALARS and type(v) in JSON_SCALARS for k, v in self.items())
        return self._flat

    def _read_only(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("a shared map is read-only; build a new dict instead")

    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = __ior__ = _read_only

    def __copy__(self) -> SharedMap:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> SharedMap:
        return self

    def __reduce__(self) -> tuple[Any, ...]:
        return (dict, (dict(self),))


def shared_map(values: Any) -> SharedMap:
    """A read-only shared copy of ``values``."""
    return SharedMap(values, _shared=True)


def shared_or_copy(values: Iterable[Any]) -> list[Any]:
    """A private copy of a list - or a shared read-only ``CidList`` itself, which needs none."""
    return values if type(values) is CidList else list(values)


# content hash -> weak references to the live shared lists with that hash
_INTERNED: dict[int, list[weakref.ref[CidList]]] = {}


def _forget_interned(digest: int, ref: weakref.ref[CidList]) -> None:
    bucket = _INTERNED.get(digest)
    if bucket is None:
        return
    try:
        bucket.remove(ref)
    except ValueError:
        pass
    if not bucket:
        _INTERNED.pop(digest, None)


def intern_cids(values: Iterable[Any]) -> list[Any]:
    """The shared read-only list equal to ``values`` (same elements, same order).

    Returns ``values`` itself when it already is a shared list. Members that cannot be hashed
    make the list unshareable; a private plain list is returned for those.
    """
    if type(values) is CidList:
        return values
    items = list(values)
    try:
        digest = hash(tuple(items))
    except TypeError:
        return items
    bucket = _INTERNED.get(digest)
    if bucket:
        for ref in bucket:
            existing = ref()
            if existing is not None and list.__eq__(existing, items):
                return existing
    shared = CidList(items, _shared=True)
    _INTERNED.setdefault(digest, []).append(weakref.ref(shared, partial(_forget_interned, digest)))
    return shared


# ---------------------------------------------------------------------- evidence epoch


class _Epoch:
    __slots__ = ("value", "untracked", "visibility")

    def __init__(self) -> None:
        self.value = 0
        self.visibility = 0
        # Evidence stored without being trackable: changes to it cannot be seen, so no
        # cache may trust the epoch while any such row is live in a store.
        self.untracked = {}


_EPOCH = _Epoch()


class TrackedEvidence:
    """Keep membership off the public dataclass schema and out of copies and snapshots."""
    __slots__ = ("_stores",)

    def __new__(cls, *args, **kwargs):
        row = object.__new__(cls)
        object.__setattr__(row, "_stores", 0)
        return row

    def __getstate__(self):
        attrs, slots = object.__getstate__(self)
        slots.pop("_stores", None)
        return attrs, slots


def evidence_epoch() -> int:
    return _EPOCH.value


def visibility_epoch() -> int:
    """In-place erasure and policy changes can invalidate reads without a store write."""
    return _EPOCH.visibility


def bump_evidence_epoch(*, visibility: bool = False) -> None:
    _EPOCH.value += 1
    if visibility:
        _EPOCH.visibility = _EPOCH.value


def evidence_caching_safe() -> bool:
    """False while an untrackable evidence row is stored (its changes would be invisible)."""
    return not _EPOCH.untracked


def _edits(method):
    def mutate(self, *args, **kwargs):
        try:
            result = method(self, *args, **kwargs)
        finally:
            # Even a partially failed bulk edit can change who may read the row.
            if (row := self._owner()) is not None:
                if row._stores:
                    bump_evidence_epoch(visibility=True)
                # A detached row may return to a store with the same owner reference.
                _watch_children(self, self._owner, {})
        return self[args[0]] if method is dict.setdefault else result
    return mutate


def _watched_type(base, methods):
    """Run native JSON collection operations and invalidate reads on any edit."""
    class Field(base):
        __slots__ = ("_owner",)

        def __new__(cls, *args, **kwargs):
            return base(*args, **kwargs)  # asdict and other exports are detached

        def __reduce__(self):
            return base, (self.copy(),)

        def __deepcopy__(self, memo):
            return copy_field(self, memo)

    for name in methods.split():
        setattr(Field, name, _edits(getattr(base, name)))
    return Field


_EvidenceMap = _watched_type(dict, "__init__ __setitem__ __delitem__ __ior__ clear pop popitem setdefault update")
_EvidenceList = _watched_type(
    list, "__init__ __setitem__ __delitem__ __iadd__ __imul__ append clear extend insert pop remove reverse sort",
)


JSON_MAPS = (dict, _EvidenceMap)
JSON_LISTS = (list, _EvidenceList)
JSON_SCALARS = frozenset((str, bool, int, float, bytes, type(None)))


def copy_field(value, memo):
    """Detach ordinary JSON fields in one walk while retaining aliases within a row."""
    if type(value) not in _CONTAINERS:
        return deepcopy(value, memo)
    key = id(value)
    if key in memo:
        return memo[key]
    result = memo[key] = value.copy()
    if not result:
        return result
    if type(result) is list:
        for index, item in enumerate(result):
            if type(item) not in JSON_SCALARS:
                result[index] = copy_field(item, memo)
    else:
        for k, v in result.items():
            if type(k) is not str and type(k) not in JSON_SCALARS:
                # Non-JSON keys may have their own copy protocol.
                result.clear()
                for key, child in value.items():
                    result[deepcopy(key, memo)] = deepcopy(child, memo)
                break
            if type(v) not in JSON_SCALARS:
                result[k] = copy_field(v, memo)
    return result


def _watch_children(data, owner, memo):
    base = type(data).__base__
    for key, child in data.items() if base is dict else enumerate(data):
        if type(child) in _CONTAINERS:
            base.__setitem__(data, key, _watch(child, owner, memo))


_CONTAINERS = {dict: _EvidenceMap, list: _EvidenceList, _EvidenceMap: _EvidenceMap, _EvidenceList: _EvidenceList}


def _watch(value, owner, memo):
    cls = _CONTAINERS.get(type(value))
    if cls is None or (type(value) is cls and value._owner is owner):
        return value
    key = id(value)
    if key in memo:
        return memo[key]
    base = cls.__base__
    data = memo[key] = base.__new__(cls)
    data._owner = owner
    if value:
        base.__init__(data, value)
        _watch_children(data, owner, memo)
    return data


_WATCHED = ("metadata", "access_policy", "capability_tags", "signed_provenance")


def watch_field(row, name, value):
    if name in _WATCHED:
        return _watch(value, weakref.ref(row), {})
    return value


def track_evidence(item: Any) -> None:
    """Attach once. Two stores can register the same row."""
    if not isinstance(item, TrackedEvidence):
        # Foreign objects have no mutation hook. A discarded store may never
        # remove them explicitly, so release the fallback when they die.
        key = id(item)
        try:
            ref = weakref.ref(item, lambda _: _EPOCH.untracked.pop(key, None))
        except TypeError:
            ref = None
        _EPOCH.untracked.setdefault(key, []).append(ref)
        return
    object.__setattr__(item, "_stores", item._stores + 1)
    if item._stores > 1:
        return
    ref = weakref.ref(item)
    memo = {}
    for name in _WATCHED:
        if (value := getattr(item, name)) is not None:
            object.__setattr__(item, name, _watch(value, ref, memo))
    # Vectors are normally separate. Keep a vector also referenced by metadata shared.
    if item.embedding is not None and id(item.embedding) in memo:
        object.__setattr__(item, "embedding", memo[id(item.embedding)])


def untrack_evidence(item: Any) -> None:
    if isinstance(item, TrackedEvidence):
        object.__setattr__(item, "_stores", max(0, item._stores - 1))
    elif refs := _EPOCH.untracked.get(id(item)):
        refs.pop()
        if not refs:
            del _EPOCH.untracked[id(item)]


def evidence_tracked(item: Any) -> bool:
    return isinstance(item, TrackedEvidence) and item._stores > 0
