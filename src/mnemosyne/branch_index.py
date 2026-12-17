"""Branch-scoped indexes for the in-memory engine's evidence, assertion and relation maps.

``LocalMemoryEngine`` keeps every item of every tenant and branch in one flat ``dict`` keyed
``"tenant:branch:id"``, and almost every operation used to walk the whole dict to find the
few items of one tenant/branch, or the peers of one assertion. With batch consolidation
creating a canary branch per fact, those walks made ingest super-linear.

``BranchIndexedStore`` is that same dict - same keys, same values, same iteration order -
that also maintains ordered sub-views:

* ``in_branch(tenant, branch)``  items of one tenant on one branch;
* ``in_any_branch(branch)``      items of every tenant on one branch;
* ``of_tenant(tenant)``          items of one tenant on every branch;
* ``peers(*key)``                assertions sharing tenant/branch/subject/predicate key
                                 (``assertion_group_key``: every spelling and polarity of one
                                 attribute, the set one upsert can revise), relations sharing
                                 tenant/branch/source/predicate/target, or preferences sharing
                                 tenant/user/category and a possible statement match.

Every view lists its items in the SAME relative order as iterating the full dict and
filtering, so replacing a filtered scan with a view is byte-for-byte equivalent. Index keys
are read from the item at insertion; the engine sets ``branch`` before it stores an item and
never reassigns tenant, branch, subject, predicate, source or target afterwards.

Views are live and must not be mutated; copy them (``list(...)``) before mutating the store
while iterating.
"""

from __future__ import annotations

import copy
import json
from bisect import bisect_right
from collections.abc import Iterable, Iterator, Mapping
from itertools import batched, count
from operator import itemgetter
from typing import Any
from weakref import WeakValueDictionary

from mnemosyne.assertion_semantics import assertion_predicate_key
from mnemosyne.cid_lists import (
    CidList, bump_evidence_epoch, visibility_epoch, evidence_caching_safe, track_evidence, untrack_evidence,
)

_MISSING = object()
_EMPTY: dict[str, Any] = {}


def scope_of(meta, tenant):
    """Single-owner and older global branches keep their compact registry format."""
    return meta.get("scopes", {}).get(tenant, meta)


def change_scope(meta, tenant, details=None):
    """Keep a separate fork time, parent and kind for each tenant sharing a name."""
    scopes = dict(meta.get("scopes", {}))
    if not scopes:
        for key in meta.get("tenants") or ():
            scopes[key] = {k: v for k, v in meta.items() if k != "tenants"}
    if details is None:
        scopes.pop(tenant, None)
    else:
        scopes[tenant] = details
    if not scopes:
        return None
    base = {**next(iter(scopes.values())), "tenants": sorted(scopes)}
    if len(scopes) > 1:
        base["scopes"] = scopes
    return base


def restore_branch_scopes(registry, audits):
    """Old shared names kept the first fork's metadata. Recover the others from their own receipts."""
    missing = {name: meta for name, meta in registry.items()
               if not meta.get("scopes") and len(meta.get("tenants") or ()) > 1 and name != "main"}
    if not missing:
        return
    forks = {(row["target_id"], row.get("tenant_id")): row for row in audits
             if row.get("op") == "branch" and row.get("actor") == "engine"
             and row.get("target_id") in missing and isinstance(row.get("diff"), dict)}
    for name, meta in missing.items():
        scopes = {}
        for tenant in meta["tenants"]:
            row = forks.get((name, tenant), {})
            diff = row.get("diff", {})
            scopes[tenant] = {"from": diff.get("from"), "kind": diff.get("kind") or "scratch",
                              "created_at": row.get("at") or meta.get("created_at")}
        meta["scopes"] = scopes


def branch_rows(registry, owners):
    for name, meta in registry.items():
        tenants = set(meta.get("tenants") or ()) | owners.get(name, set())
        for tenant in sorted(tenants) or [None]:
            info = scope_of(meta, tenant)
            yield {"tenant_id": tenant, "name": name, "from_branch": info.get("from"),
                   "kind": info.get("kind"), "head": None, "created_at": info.get("created_at")}


def merge_payload(report):
    return {k: v for k, v in report.items() if k != "tenant_id"}


def merge_receipts(reports, audits):
    """Match legacy reports to one audit event each. Branch names alone are not tenant identifiers."""
    def signature(row):
        return json.dumps({key: value for key, value in row.items()
                           if key not in {"source", "merged_at", "tenant_id", "_postgres_native"}},
                          sort_keys=True, separators=(",", ":"))

    index = {}
    if reports:
        for audit in reversed(audits):
            diff = audit.get("diff")
            if audit.get("op") == "merge" and isinstance(diff, dict) and isinstance(audit.get("target_id"), str):
                index.setdefault((audit["target_id"], signature(diff)), []).append(audit)
    for row in reports:
        name = row.get("from_branch")
        candidates = index.get((name, signature(row))) if isinstance(name, str) else None
        if candidates and row.get("tenant_id"):
            match = next((i for i in range(len(candidates) - 1, -1, -1)
                          if candidates[i].get("tenant_id") == row["tenant_id"]), None)
            yield candidates.pop(match) if match is not None else None
        else:
            yield candidates.pop() if candidates else None


def assertion_group_key(predicate: Any) -> Any:
    """The predicate slot of an assertion's peer key: its semantic attribute.

    Revision compares attributes, not spellings ("lives_in" revises "residence",
    "does_not_like" retracts "likes"), so the peers of an upsert are indexed the same way.
    """
    return assertion_predicate_key(predicate)[0] if isinstance(predicate, str) else predicate


def _assertion_peer(item: Any) -> tuple[Any, ...]:
    return (item.tenant_id, item.branch, item.subject, assertion_group_key(item.predicate))


def _relation_peer(item: Any) -> tuple[Any, ...]:
    return (item.tenant_id, item.branch, item.source, item.predicate, item.target)


def preference_group(item: Any) -> tuple[Any, ...]:
    # Keep no extra reference to the text after erasure. The replay check compares actual values.
    return item.tenant_id, item.user_id, item.category, hash(item.statement)


def contradiction_group(item: Any) -> tuple[str, str, str]:
    return item.tenant_id, min(item.a, item.b), max(item.a, item.b)


_PEER_KEYS = {"contradiction": contradiction_group, "assertion": _assertion_peer, "relation": _relation_peer, "preference": preference_group,
              "evidence": None, None: None}


def _rebuild(kind: str | None, items: list[tuple[str, Any]]) -> "BranchIndexedStore":
    return BranchIndexedStore(items, kind=kind)


# Read indexes are built on first use. A single-branch search snapshot, for
# example, never needs the potentially much larger assertion peer index.
_BRANCH, _ANY_BRANCH, _TENANT, _PEER = itemgetter(0, 1), itemgetter(1), itemgetter(0), itemgetter(2)


# Length detects appends. A replacement, removal or new store also changes this token.
_rewrites = count()


class BranchIndexedStore(dict):
    """A ``dict`` of engine items that keeps ordered per-branch, per-tenant and peer views."""

    __slots__ = (
        "_kind", "_peer_of", "_views", "_where", "_erased",
        "_copies", "_ordered", "_citations", "revision", "__weakref__",
    )

    def __init__(self, items: Mapping[str, Any] | Iterable[tuple[str, Any]] = (), *, kind: str | None = None):
        super().__init__()
        self._kind = kind
        self.revision = next(_rewrites)
        self._copies: WeakValueDictionary[int, BranchIndexedStore] | None = None
        self._peer_of = _PEER_KEYS[kind]
        self._views: dict[itemgetter, dict[Any, dict[str, Any]]] = {}
        # key -> the index slots it sits in, recorded at insertion.
        self._where: dict[str, tuple[Any, ...]] = {}
        self._ordered: dict[tuple[Any, Any], list[Any]] = {}
        self._citations = {}
        self._erased: dict[tuple[Any, Any], tuple[int, tuple[str, ...]]] = {}
        source = items.items() if isinstance(items, Mapping) else items
        for key, item in source:
            self[key] = item

    # ------------------------------------------------------------------ index upkeep

    def _slots_for(self, item: Any) -> tuple[Any, ...]:
        tenant = getattr(item, "tenant_id", None)
        branch = getattr(item, "branch", None)
        peer = self._peer_of(item) if self._peer_of is not None else None
        return (tenant, branch, peer)

    def _view(self, slot: itemgetter, key: Any) -> Mapping[str, Any]:
        table = self._views.get(slot)
        if table is None:
            table = {}
            for ident, where in self._where.items():
                group = slot(where)
                if group is not None or slot is not _PEER:
                    table.setdefault(group, {})[ident] = self[ident]
            table = self._views.setdefault(slot, table)
        return table.get(key, _EMPTY)

    def _buckets(self, where: tuple[Any, ...]) -> Iterator[dict[str, Any]]:
        for slot, table in self._views.items():
            group = slot(where)
            if group is not None or slot is not _PEER:
                yield table.setdefault(group, {})

    def _drop(self, key: str, where: tuple[Any, ...]) -> None:
        if self._citations and self._where.get(key, ())[:2] != where[:2]:
            self._citations.pop(where[:2], None)
        self._erased.pop(where[:2], None)
        self._ordered.pop(where[:2], None)
        for slot, table in self._views.items():
            group = slot(where)
            bucket = table.get(group)
            if bucket is not None:
                bucket.pop(key, None)
                if not bucket:
                    del table[group]

    def _reorder(self, where: tuple[Any, ...]) -> None:
        # A key moved to new slots keeps its place in the dict, so the buckets it joined are
        # rebuilt in dict order. Never happens on the engine's own paths; kept for exactness.
        for bucket in self._buckets(where):
            ordered = {key: dict.__getitem__(self, key) for key in self if key in bucket}
            bucket.clear()
            bucket.update(ordered)

    # ------------------------------------------------------------------ dict protocol

    def _unique(self, key: str, item: Any) -> bool:
        """Structural copies share one registration until the last copy drops the row."""
        return self._copies is None or len(self._copies) == 1 or all(
            other is self or other.get(key, _MISSING) is not item for other in self._copies.values()
        )

    def __setitem__(self, key: str, item: Any) -> None:
        where = self._slots_for(item)
        old = self._where.get(key)
        if self._kind == "evidence":
            # Evidence changes invalidate per-list caches (mnemosyne.cid_lists).
            previous = dict.get(self, key, _MISSING)
            if getattr(item, "erased", False) or getattr(previous, "erased", False):
                self._erased.pop(where[:2], None)
            if previous is not item:
                if previous is not _MISSING and self._unique(key, previous):
                    untrack_evidence(previous)
                if self._unique(key, item):
                    track_evidence(item)
            bump_evidence_epoch()
        dict.__setitem__(self, key, item)
        self._where[key] = where
        if old is not None:
            self.revision = next(_rewrites)
        if self._ordered:
            self._ordered.pop(where[:2], None)
        if not self._views:
            return
        if old is None or old == where:
            for bucket in self._buckets(where):
                bucket[key] = item  # existing key: keeps its position, like the dict
        else:
            self._drop(key, old)
            for bucket in self._buckets(where):
                bucket[key] = item
            self._reorder(where)

    def __delitem__(self, key: str) -> None:
        item = dict.__getitem__(self, key)
        dict.__delitem__(self, key)
        self._removed(key, item)

    def _removed(self, key: str, item: Any) -> None:
        self._drop(key, self._where.pop(key))
        self.revision = next(_rewrites)
        if self._kind == "evidence":
            if self._unique(key, item):
                untrack_evidence(item)
            bump_evidence_epoch()

    def pop(self, key: str, default: Any = _MISSING) -> Any:
        if key in self:
            item = dict.__getitem__(self, key)
            del self[key]
            return item
        if default is _MISSING:
            raise KeyError(key)
        return default

    def popitem(self) -> tuple[str, Any]:
        key, item = dict.popitem(self)
        self._removed(key, item)
        return key, item

    def clear(self) -> None:
        if self._kind == "evidence":
            for key, item in dict.items(self):
                if self._unique(key, item):
                    untrack_evidence(item)
            bump_evidence_epoch()
        dict.clear(self)
        self.revision = next(_rewrites)
        for table in (self._views, self._where, self._erased, self._ordered, self._citations):
            table.clear()

    def setdefault(self, key: str, default: Any = None) -> Any:
        if key in self:
            return dict.__getitem__(self, key)
        self[key] = default
        return default

    def update(self, *args: Any, **kwargs: Any) -> None:
        for key, item in dict(*args, **kwargs).items():
            self[key] = item

    def __ior__(self, other: Any) -> "BranchIndexedStore":
        self.update(other)
        return self

    def copy(self) -> "BranchIndexedStore":
        # Structural clone: the views already list their items in dict order, so copying
        # them bucket by bucket equals re-inserting every item, without the per-item upkeep.
        clone = BranchIndexedStore(kind=self._kind)
        dict.update(clone, self)
        clone._where = dict(self._where)
        clone._views = {
            slot: {group: bucket.copy() for group, bucket in table.items()}
            for slot, table in tuple(self._views.items())
        }
        if self._kind == "evidence":
            if self._copies is None:
                self._copies = WeakValueDictionary({id(self): self})
            clone._copies = self._copies
            self._copies[id(clone)] = clone
            bump_evidence_epoch()
        return clone

    __copy__ = copy

    def __deepcopy__(self, memo: dict[int, Any]) -> "BranchIndexedStore":
        clone = BranchIndexedStore(kind=self._kind)
        memo[id(self)] = clone
        for key, item in dict.items(self):
            clone[copy.deepcopy(key, memo)] = copy.deepcopy(item, memo)
        return clone

    def __reduce__(self) -> tuple[Any, ...]:
        return (_rebuild, (self._kind, list(dict.items(self))))

    # ------------------------------------------------------------------ views

    def in_branch(self, tenant_id: Any, branch: Any) -> Mapping[str, Any]:
        return self._view(_BRANCH, (tenant_id, branch))

    def after(self, tenant_id: str, branch: str | None, cursor: str) -> Iterator[Any]:
        """Seek a page of maintenance records. Keep only row references, until the next mutation."""
        scope = tenant_id, branch
        field = "cid" if self._kind == "evidence" else "id"

        def identifier(row):
            return getattr(row, field) or ""

        rows = self._ordered.get(scope)
        if rows is None:
            rows = sorted(self.in_branch(*scope).values(), key=identifier)
            if rows:
                self._ordered[scope] = rows
        for i in range(bisect_right(rows, cursor, key=identifier), len(rows)):
            yield rows[i]

    def citation_candidates(self, scope, rows, wanted):
        """Amortize repeated narrow lookups without trusting a stale assertion or status.

        One bit per row preserves insertion order even when multiple sources match.
        Recheck each block's source column because callers can replace it in place.
        Long lists, dense matches and mutable inputs are cheaper to scan directly.
        """
        if len(rows) < max(2048, 768 * len(wanted)):
            return rows
        cache = self._citations.get(scope, _MISSING)
        if cache is _MISSING:
            self._citations[scope] = []  # no index cost for one-off reads
            return rows
        if cache is None:
            return rows
        selected = []
        for i, block in enumerate(batched(rows, 256)):
            if len(block) < 256:
                selected.extend(block)  # the growing tail is never rebuilt
                break
            sources = [row.source_evidence_cids for row in block]
            if i == len(cache):
                cache.append((None, None))
            prior, postings = cache[i]
            if sources != prior:
                postings = {}
                for pos, group in enumerate(sources):
                    if type(group) is not CidList or len(group) > 3:
                        self._citations[scope] = None
                        return rows
                    bit = 1 << pos
                    for cid in group:
                        if type(cid) is not str:
                            self._citations[scope] = None
                            return rows
                        postings[cid] = postings.get(cid, 0) | bit
                if len(postings) < len(block) // 2:
                    self._citations[scope] = None
                    return rows
                cache[i] = sources, postings
            mask = 0
            for cid in wanted:
                mask |= postings.get(cid, 0)
            if mask.bit_count() > len(block) // 4:
                selected.extend(block)
                continue
            while mask:
                lowest = mask & -mask
                selected.append(block[lowest.bit_length() - 1])
                mask ^= lowest
        return selected

    def tombstone_keys(self, tenant_id: str, branch: str) -> tuple[str, ...]:
        """Keep insertion order. Live appends do not change a branch's replay fence."""
        scope = tenant_id, branch
        epoch = visibility_epoch()
        cached = self._erased.get(scope)
        if cached is not None and cached[0] == epoch and evidence_caching_safe():
            return cached[1]
        keys = tuple(k for k, ev in self.in_branch(*scope).items() if ev.erased)
        if evidence_caching_safe():
            self._erased[scope] = epoch, keys
        return keys

    def in_any_branch(self, branch: Any) -> Mapping[str, Any]:
        return self._view(_ANY_BRANCH, branch)

    def of_tenant(self, tenant_id: Any) -> Mapping[str, Any]:
        return self._view(_TENANT, tenant_id)

    def peers(self, *key: Any) -> Mapping[str, Any]:
        return self._view(_PEER, key)

    def branch_view(self, tenant_id: Any, branch: Any) -> Mapping[str, Any]:
        """Items on ``branch`` for one tenant, or for every tenant when ``tenant_id`` is None."""
        return self.in_any_branch(branch) if tenant_id is None else self.in_branch(tenant_id, branch)

    def select(self, tenant_id: Any = None, branch: Any = None) -> Mapping[str, Any]:
        """Items filtered by tenant and/or branch; a None filter means every value."""
        if tenant_id is None and branch is None:
            return self
        if tenant_id is None:
            return self.in_any_branch(branch)
        if branch is None:
            return self.of_tenant(tenant_id)
        return self.in_branch(tenant_id, branch)


def indexed(value: Any, kind: str | None) -> BranchIndexedStore:
    """Wrap a plain mapping assigned to an engine store, keeping its order."""
    if isinstance(value, BranchIndexedStore) and value._kind == kind:
        return value
    return BranchIndexedStore(value if value is not None else {}, kind=kind)
