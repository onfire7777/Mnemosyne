"""Engine-native learning records with one serialized transaction per mutation."""

from __future__ import annotations

import copy
import hashlib
import json
import operator
import os
import sqlite3
import threading
import weakref
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from uuid import uuid4

from mnemosyne.postgres_security import bind_tenant
from mnemosyne.sqlite_schema import AUDIT_TABLES, save_audit_map

from .receipts import digest

TABLES = {
    "receipts": "learning_receipts",
    "episodes": "learning_episodes",
    "credit": "learning_credit",
    "stats": "learning_stats",
    "artifacts": "learning_artifacts",
    "defects": "learning_defects",
    "policy": "learning_policy_state",
}
_SQLITE_TABLES = TABLES | AUDIT_TABLES
_LAZY_EVENTS = 16 * 1024
_LARGE_RECORD = 256 * 1024


def empty_state() -> dict:
    return {key: {} for key in TABLES}


def _large_record(raw):
    # MCP installs this Rust decoder. Never cache another owner's keys or values.
    if os.environ.get("MNEMOSYNE_PURE") != "1":
        try:
            from pydantic_core import from_json

            return from_json(raw, allow_inf_nan=False, cache_strings=False)
        except (ImportError, TypeError, ValueError):
            pass  # Optional dependency, older decoder, or Python-only JSON (e.g. lone surrogate).
    return json.loads(raw)


def _decode_episode(raw):
    # The standard decoder shares repeated field names within one record.
    return json.loads(raw) if len(raw) <= _LARGE_RECORD else _large_record(raw)


class _Snapshot(dict):
    """Outcome ceilings belong to one committed snapshot and never enter the ledger."""

    __slots__ = ("bounds",)

    def __reduce__(self):
        # A rollback copy, export or defect record must recompute any derived state.
        return dict, (dict(self),)


class _EventArray:
    """Share one immutable transcript across views, including the first decode."""

    __slots__ = ("data", "may_have_experiments")

    def __init__(self, raw):
        self.data = raw
        self.may_have_experiments = None

    def read(self):
        raw = self.data
        if type(raw) is bytes:
            value = _decode_episode(raw)
            self.data = value["tool_events"] if isinstance(value, dict) else value
        return self.data

    def __repr__(self):
        return repr(self.read())

    def __eq__(self, other):
        return self is other or self.read() == other

    def __deepcopy__(self, memo):
        return copy.deepcopy(self.read(), memo)


class _StoredEpisode(Mapping):
    """Private snapshot. A read never has to reopen a row that a peer may have replaced."""

    __slots__ = ("fields",)

    def __init__(self, raw, start, end):
        header = raw[:start] + b"null" + raw[end:]
        self.fields = _decode_episode(header)
        # Avoid a second transcript-sized allocation. Keep at most 1/32 of the
        # row as extra encoded metadata, otherwise retain only the array.
        self.fields["tool_events"] = _EventArray(raw if len(header) * 32 < len(raw) else raw[start:end])

    def __len__(self):
        return len(self.fields)

    def __iter__(self):
        return iter(self.fields)

    def __contains__(self, key):
        return key in self.fields

    def __getitem__(self, key):
        value = self.fields[key]
        return value.read() if type(value) is _EventArray else value

    def copy(self):
        return dict(self)

    def __deepcopy__(self, memo):
        return copy.deepcopy(dict(self), memo)


def experiment_events(episode):
    """Skip encoded transcripts only when the ASCII key cannot occur."""
    if type(episode) is _StoredEpisode or type(episode) is _CowDict:
        fields = episode.fields if type(episode) is _StoredEpisode else episode
        events = dict.get(fields, "tool_events")
        if type(events) is _EventArray and type(raw := events.data) is bytes:
            # Any JSON escape for a letter or underscore in this key starts
            # with \u00. A possible match always goes through the normal parser.
            if events.may_have_experiments is None:
                events.may_have_experiments = b'"experiment_environment"' in raw or b"\\u00" in raw
            if not events.may_have_experiments:
                return ()
    return [event for event in episode.get("tool_events", ()) if event.get("experiment_environment")]


def _episode(raw):
    from mnemosyne.text import NATIVE

    locate = getattr(NATIVE, "tool_events_range", None)
    span = locate and locate(raw)
    if span and span[1] - span[0] > _LAZY_EVENTS:
        return _StoredEpisode(raw, *span)
    return _decode_episode(raw)


def _sqlite_json(conn, table, where, args, *, limit, decode):
    # octet_length reads the record header. Within this snapshot, open large
    # values by rowid to avoid materializing a second full copy as SQL text.
    key, field = ("seq", "record") if table == "audit_log" else ("record_key", "payload")
    inline = field
    if sqlite3.sqlite_version_info >= (3, 43):
        inline = f"CASE WHEN octet_length({field}) <= {limit} THEN {field} END"
    for name, rowid, raw in conn.execute(f"SELECT {key},rowid,{inline} FROM {table} WHERE {where}", args):
        if raw is None:
            with conn.blobopen(table, field, rowid, readonly=True) as blob:
                record = decode(blob.read())
        else:
            record = json.loads(raw)
        yield name, record


def _sqlite_rows(conn, tenant, table, keys=()):
    from mnemosyne.text import NATIVE

    episode = table == TABLES["episodes"]
    limit = _LAZY_EVENTS if episode and getattr(NATIVE, "tool_events_range", None) else _LARGE_RECORD
    where = "tenant_id = ?"
    if keys:
        where += f" AND record_key IN ({','.join('?' * len(keys))})"
    return _sqlite_json(conn, table, where, (tenant, *keys), limit=limit, decode=_episode if episode else _large_record)


class _HistoryKeys:
    """Only open keys cited by this history request, inside its read transaction."""

    def __init__(self, conn, tenant):
        self.conn, self.tenant, self.keys = conn, tenant, {}

    def get(self, key):
        if not isinstance(key, str):  # SQLite text affinity would turn an integer into a valid key.
            return None
        if key not in self.keys:
            rows = _sqlite_rows(self.conn, self.tenant, AUDIT_TABLES["audit_keys"], (key,))
            self.keys[key] = next((value for _, value in rows), None)
        return self.keys[key]


def read_audit_maps(conn, tenant, policy, tables=_SQLITE_TABLES.values(), *, selective=False):
    """Reassemble the portable policy shape without creating absent maps."""
    for name, table in AUDIT_TABLES.items():
        if table not in tables:
            if name in policy and not isinstance(policy[name], dict):
                raise ValueError(f"invalid learning {name} map")
        elif name not in policy:
            if conn.execute(f"SELECT 1 FROM {table} WHERE tenant_id=? LIMIT 1", (tenant,)).fetchone():
                raise ValueError(f"missing learning {name} marker")
        elif policy[name] is not None:
            raise ValueError(f"unexpected inline learning {name}")
        elif selective:
            if name == "audit_keys":
                policy[name] = _HistoryKeys(conn, tenant)
        else:
            policy[name] = dict(_sqlite_rows(conn, tenant, table))


class _CowView:
    """Copy on write over a private, immutable snapshot. Each child invalidates its parent."""

    __slots__ = ("__weakref__",)

    def __init__(self, origin, on_mutate=None):
        # Iterating through the mapping would decode every historical transcript
        # just to inspect a status or timestamp. Wrap events only on access.
        super().__init__(origin.fields if type(origin) is _StoredEpisode else origin)
        self._origin = origin
        self._dirty = self._wrapped_all = False
        self._on_mutate = on_mutate

    def _mark_dirty(self) -> None:
        node = self
        while node is not None and not node._dirty:
            node._dirty = True
            # A parent's weak reference returns the next view. A root edit
            # callback (used by the compatibility API) returns None.
            node = node._on_mutate() if node._on_mutate is not None else None

    def _child(self, value):
        # One retained record should never pin an entire ledger. Siblings
        # share their parent's weakref, and dropping a view leaves no cycles.
        if type(value) is _EventArray:
            value = value.read()
        child = _CowList if type(value) is list else _CowDict
        return child(value, weakref.ref(self))

    def __reduce__(self):
        # Export just the selected data, without snapshot or parent references.
        data = self.copy()
        return type(data), (data,)

    def __eq__(self, other):
        if not self._dirty and (
            other is self._origin or isinstance(other, _CowView) and not other._dirty and self._origin is other._origin
        ):
            return True
        return super().__eq__(other)

    def __ne__(self, other):
        equal = self.__eq__(other)
        return equal if equal is NotImplemented else not equal


_MISSING = object()
_COW_VALUES = (dict, list, _StoredEpisode, _EventArray)


class _CowDict(_CowView, dict):
    """Expose a normal dict while leaving untouched records and large tool outputs shared."""

    __slots__ = ("_origin", "_dirty", "_on_mutate", "_wrapped_all", "_touched")

    def __init__(self, origin, on_mutate=None):
        super().__init__(origin, on_mutate)
        # A key may change through a retained child long after it was read.
        # Bulk edits or removals fall back to the full, insertion-ordered diff.
        self._touched = {} if type(origin) is dict and len(origin) >= 64 else None

    def __iter__(self):
        # Force dict(view), unpacking and unions through __getitem__ rather than
        # copying CPython's raw table, which contains private snapshot children.
        return dict.__iter__(self)

    def _wrap_entry(self, key, value, *, detached=False):
        if self._wrapped_all or type(value) not in _COW_VALUES:
            return value
        # Only snapshot children need a private view. Replacing a newly inserted
        # dict on read disconnects the caller's reference (e.g. setdefault).
        if self._dirty and type(value) in (list, dict):
            origin = self._origin
            if (origin.fields if type(origin) is _StoredEpisode else origin).get(key) is not value:
                return value
        child = self._child(value)
        if not detached:
            if self._touched is not None:
                self._touched[key] = None
            dict.__setitem__(self, key, child)
        return child

    def _ensure_wrapped_all(self) -> None:
        if not self._wrapped_all:
            self._touched = None
            for key, value in dict.items(self):
                self._wrap_entry(key, value)
            self._wrapped_all = True

    def __getitem__(self, key):
        value = dict.__getitem__(self, key)
        return self._wrap_entry(key, value)

    def get(self, key, default=None):
        value = dict.get(self, key, _MISSING)
        return default if value is _MISSING else self._wrap_entry(key, value)

    def values(self):
        self._ensure_wrapped_all()
        return dict.values(self)

    def items(self):
        self._ensure_wrapped_all()
        return dict.items(self)

    def __setitem__(self, key, value) -> None:
        self._mark_dirty()
        dict.__setitem__(self, key, value)
        if self._touched is not None:
            self._touched[key] = None

    def _edit_all(self):
        self._touched = None
        self._mark_dirty()

    def __delitem__(self, key) -> None:
        self._edit_all()
        dict.__delitem__(self, key)

    def pop(self, key, *args):
        if not dict.__contains__(self, key):
            return dict.pop(self, key, *args)
        value = dict.pop(self, key, *args)
        self._edit_all()
        return self._wrap_entry(key, value, detached=True)

    def popitem(self):
        key, value = dict.popitem(self)
        self._edit_all()
        return key, self._wrap_entry(key, value, detached=True)

    def clear(self) -> None:
        if dict.__len__(self):
            self._edit_all()
            self._wrapped_all = True
            dict.clear(self)

    def update(self, *args, **kwargs) -> None:
        if args or kwargs:
            self._edit_all()
            dict.update(self, *args, **kwargs)

    def setdefault(self, key, default=None):
        if dict.__contains__(self, key):
            return self[key]
        self[key] = default
        return default

    def __ior__(self, other):
        if other:
            self._edit_all()
            return dict.__ior__(self, other)
        return self

    def copy(self) -> dict:
        self._ensure_wrapped_all()
        return dict(dict.items(self))

    def __deepcopy__(self, memo) -> dict:
        out: dict = {}
        memo[id(self)] = out
        for k, v in dict.items(self):
            out[copy.deepcopy(k, memo)] = copy.deepcopy(v, memo)
        return out


class _CowList(_CowView, list):
    __slots__ = ("_origin", "_dirty", "_on_mutate", "_wrapped_all")

    def _wrap_index(self, idx: int):
        idx = operator.index(idx)
        value = list.__getitem__(self, idx)
        if self._wrapped_all or type(value) not in _COW_VALUES:
            return value
        # Index-shifting operations below wrap existing entries before moving
        # them. Appends and replacements can keep using the original slots.
        if self._dirty:
            pos = idx if idx >= 0 else idx + len(self)
            if pos >= len(self._origin) or self._origin[pos] is not value:
                return value
        child = self._child(value)
        list.__setitem__(self, idx, child)
        return child

    def _ensure_wrapped_all(self) -> None:
        if self._wrapped_all:
            return
        for idx in range(list.__len__(self)):
            self._wrap_index(idx)
        self._wrapped_all = True

    def __getitem__(self, index):
        if isinstance(index, slice):
            self._ensure_wrapped_all()
            return list.__getitem__(self, index)
        return self._wrap_index(index)

    def __iter__(self):
        self._ensure_wrapped_all()
        return list.__iter__(self)

    def __setitem__(self, index, value) -> None:
        if isinstance(index, slice):
            self._ensure_wrapped_all()
        self._mark_dirty()
        list.__setitem__(self, index, value)

    def __delitem__(self, index) -> None:
        self._ensure_wrapped_all()
        self._mark_dirty()
        list.__delitem__(self, index)

    def append(self, value) -> None:
        self._mark_dirty()
        list.append(self, value)

    def extend(self, values) -> None:
        items = list(values)
        if items:
            self._mark_dirty()
            list.extend(self, items)

    def insert(self, index: int, value) -> None:
        self._ensure_wrapped_all()
        self._mark_dirty()
        list.insert(self, index, value)

    def pop(self, index: int = -1):
        index = operator.index(index)
        if index not in (-1, len(self) - 1):
            self._ensure_wrapped_all()
        value = self._wrap_index(index)
        self._mark_dirty()
        list.__delitem__(self, index)
        return value

    def remove(self, value) -> None:
        self._ensure_wrapped_all()
        self._mark_dirty()
        list.remove(self, value)

    def clear(self) -> None:
        if list.__len__(self):
            self._mark_dirty()
            self._wrapped_all = True
            list.clear(self)

    def reverse(self) -> None:
        if list.__len__(self) > 1:
            self._ensure_wrapped_all()
            self._mark_dirty()
            list.reverse(self)

    def sort(self, *args, **kwargs) -> None:
        self._ensure_wrapped_all()
        self._mark_dirty()
        list.sort(self, *args, **kwargs)

    def __iadd__(self, other):
        self.extend(other)
        return self

    def __imul__(self, n: int):
        if list.__len__(self) and n != 1:
            self._ensure_wrapped_all()
            self._mark_dirty()
        return list.__imul__(self, n)

    def copy(self) -> list:
        self._ensure_wrapped_all()
        return list(list.__iter__(self))

    # Builtin list operators bypass __iter__ and could expose raw snapshot records.
    def __reversed__(self):
        self._ensure_wrapped_all()
        return list.__reversed__(self)

    def __add__(self, other):
        self._ensure_wrapped_all()
        if isinstance(other, _CowList):
            other._ensure_wrapped_all()
        return list.__add__(self, other)

    def __radd__(self, other):
        self._ensure_wrapped_all()
        return list.__add__(other, self) if isinstance(other, list) else NotImplemented

    def __mul__(self, count):
        self._ensure_wrapped_all()
        return list.__mul__(self, count)

    __rmul__ = __mul__

    def __deepcopy__(self, memo) -> list:
        out: list = []
        memo[id(self)] = out
        for item in list.__iter__(self):
            out.append(copy.deepcopy(item, memo))
        return out


def _touched_keys(value, previous):
    return value._touched if type(value) is _CowDict and value._origin is previous else None


def _to_plain(value, previous=None):
    """Only reuse subtrees from the committed snapshot. A new clean view can wrap caller data."""
    if type(value) is _EventArray:
        value = value.read()
    if value is previous or value is None or type(value) in (str, int, float, bool):
        return value
    if isinstance(value, _CowView) and not value._dirty and value._origin is previous:
        return previous
    if (keys := _touched_keys(value, previous)) is not None:
        saved = previous.copy()
        for key in keys:
            saved[key] = _to_plain(dict.__getitem__(value, key), previous.get(key))
        return saved
    if isinstance(value, dict) and isinstance(previous, (dict, _StoredEpisode)):
        return {k: _to_plain(v, previous.get(k)) for k, v in dict.items(value)}
    if isinstance(value, list) and isinstance(previous, list):
        return [_to_plain(v, previous[i] if i < len(previous) else None)
                for i, v in enumerate(list.__iter__(value))]
    return copy.deepcopy(value)


def _changed_payloads(before, state, changed):
    """Materialize each changed row once for the commit and its audit entry."""
    return {name: {key: _to_plain(dict.get(state[name], key), before[name].get(key)) for key in keys}
            for name, keys in changed.items() if keys}


def _wrap_state_cow(snapshot: dict) -> dict:
    return {key: _CowDict(snapshot[key]) for key in TABLES}


_APPEND_FORMAT = "fernet-zlib-append-v3"
_APPEND_FIELDS = ("tool_events", "late_event_source_cids", "source_cids")


def _audit_ref(value):
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest()


def _audit_refs(event):
    refs = {_audit_ref(event["id"])}
    for change in event["changes"]:
        if isinstance(key := change.get("key"), str):
            refs.add(_audit_ref(key))
        # Replaying a partial episode also needs prior encrypted appends
        # under that generation of the key, never a different episode.
        if (event.get("encryption") == _APPEND_FORMAT and change["collection"] == "episodes"
                and change.get("partial")):
            refs.add(b"+" + _audit_ref(change["before"]["key_id"]))
    return refs


def _index_audit(conn):
    """Populate only dirty headers. Never take the writer lock to scan old history."""
    if not conn.audit_lookup_available():
        return False
    legacy = conn.execute("SELECT value FROM meta WHERE key='audit_lookup_legacy'").fetchone()
    where = "seq IN (SELECT seq FROM learning_audit_lookup WHERE ref=x'')"
    if legacy:
        where += " OR seq<=?"
    entries = []
    dirty = bool(legacy)
    for seq, row in _sqlite_json(conn, "audit_log", where, tuple(legacy or ()), limit=65536, decode=_large_record):
        dirty = True
        if row.get("source") == "experience":
            entries.extend((ref, seq) for ref in _audit_refs(row["diff"]))
    if not dirty:
        return True
    # A writer may have committed since the snapshot began. SQLite then
    # rejects the upgrade and this read stays on the original log.
    conn.execute("SAVEPOINT audit_index")
    try:
        conn.execute("DELETE FROM learning_audit_lookup WHERE ref=x''")
        conn.executemany("INSERT INTO learning_audit_lookup VALUES (?,?)", entries)
        if legacy:
            conn.execute("DELETE FROM meta WHERE key='audit_lookup_legacy'")
    except sqlite3.OperationalError as error:
        conn.execute("ROLLBACK TO audit_index")
        if error.sqlite_errorcode & 255 not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_READONLY):
            raise
        return False
    finally:
        conn.execute("RELEASE audit_index")
    return True


def _sqlite_events(conn, tenant, needle):
    """The index narrows the read. Check the actual envelope and key on every hit."""
    args = [tenant]
    where = "tenant_id=?"
    if isinstance(needle, str) and _index_audit(conn):
        where += """ AND seq IN (
            WITH wanted AS (SELECT seq FROM learning_audit_lookup WHERE ref=?)
            SELECT seq FROM wanted UNION
            SELECT seq FROM learning_audit_lookup WHERE ref IN (
              SELECT ref FROM learning_audit_lookup WHERE seq IN wanted AND length(ref)=33))"""
        args.append(_audit_ref(needle))
    for _, row in _sqlite_json(conn, "audit_log", where + " ORDER BY seq", args, limit=_LARGE_RECORD, decode=json.loads):
        if row.get("tenant_id") == tenant and row.get("source") == "experience":
            yield row["diff"]


def _audit_parts(name, values):
    """Bound temporary JSON to one tool result while hashing a transcript."""
    return [digest(event) for event in values] if name == "tool_events" else values


def _seal_appends(change, key):
    """Store a single encrypted anchor, then exact append-only deltas per key generation."""
    old, new = change["before"].copy(), change["after"].copy()
    bases, additions = {}, {}
    for name in _APPEND_FIELDS:
        prefix, items = old.get(name), new.get(name)
        if not isinstance(prefix, list) or not isinstance(items, list) or len(prefix) >= len(items):
            continue
        if name != "tool_events" and not all(isinstance(cid, str) for cid in (*prefix, *items)):
            continue
        parts = _audit_parts(name, prefix)
        prior = digest(parts)
        if name == "source_cids":
            extra = sorted(set(items).difference(prefix))
            if sorted(set(prefix).union(extra)) != items:
                continue
            combined = items
        else:
            # Equality alone conflates JSON true, 1 and 1.0.
            shared = all(a is b for a, b in zip(items, prefix))
            if not shared and digest(_audit_parts(name, items[:len(prefix)])) != prior:
                continue
            extra = items[len(prefix):]
            combined = parts + _audit_parts(name, extra)
        heads = key.setdefault("append_heads", {})
        # Rollback, compaction or a fresh key can all require a new anchor.
        bases[name] = {"sha256": prior} if heads.get(name) == prior else prefix
        additions[name] = extra
        heads[name] = digest(combined)
        del old[name], new[name]
    if bases:
        # Retain field names inside both sealed sides. Reference discovery
        # must see every *id and *ids on the anchor and each addition.
        change.update(before={"fields": old, "bases": bases}, after={"fields": new, "additions": additions})
    return bool(bases)


def _open_appends(change, key_id, prefixes, *, retain):
    """Never substitute live state or another episode for a missing audit prefix."""
    before, after = change["before"], change["after"]
    if "bases" not in before:
        return
    old, new = before["fields"], after["fields"]
    for name, base in before["bases"].items():
        slot = (key_id, name)
        if isinstance(base, dict):
            prior, parts = prefixes.get(slot, (None, None))
            if prior is None or digest(parts) != base["sha256"]:
                raise ValueError("missing or inconsistent learning audit prefix")
            base = copy.deepcopy(prior) if retain else prior
        else:
            parts = _audit_parts(name, base)
        extra = after["additions"][name]
        old[name] = base
        if name == "source_cids":
            items = parts = sorted(set(base).union(extra))
        else:
            items = [*(copy.deepcopy(base) if retain else base), *extra]
            parts = parts + _audit_parts(name, extra)
        new[name] = items
        prefixes[slot] = items, parts
    change.update(before=old, after=new)


_ALL = object()


class LearningStore:
    def __init__(self, engine):
        self.engine = engine
        self.lock = getattr(engine, "_lock", None) or engine.__dict__.setdefault(
            "_learning_lock", threading.RLock()
        )
        self.backend = (
            "sqlite"
            if hasattr(engine, "_tenant_db_path")
            else ("postgres" if hasattr(engine, "dsn") else "local")
        )

    @property
    def _cache(self) -> dict:
        if self.backend == "postgres" and not hasattr(self.engine, "_passage_cache_lock"):
            from mnemosyne.mental_model_sources import register_source_cache_engine
            register_source_cache_engine(self.engine)
        return self.engine.__dict__.setdefault("_learning_state_cache", {})

    @staticmethod
    def _sqlite_counter(conn, tenant, field, table):
        try:
            row = conn.execute(f"SELECT {field} FROM {table} WHERE tenant_id = ?", (tenant,)).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return None  # legacy store without change tracking
            raise
        return int(row[0] or 0) if row else 0

    @staticmethod
    def _patched_state(snapshot: dict, changed, fetch, tables=TABLES) -> dict | None:
        """Apply rows changed since ``snapshot``; None asks for a full reload.

        ``changed`` lists (table, key) pairs and ``fetch(table, keys)`` returns
        their current payloads. Unchanged rows keep their objects, so identity
        based change detection and compatibility reuse stay valid across writes
        from other connections.
        """
        if len(changed) > 5000:  # shortcut: a bulk rewrite reloads, raise if large patches beat a reload
            return None
        before, snapshot = snapshot, _Snapshot(snapshot)
        for key, table in tables.items():
            keys = sorted({record_key for name, record_key in changed if name == table})
            if not keys:
                continue
            if key in AUDIT_TABLES:
                if key not in snapshot["policy"]:
                    return None  # A missing marker needs the full consistency check.
                snapshot["policy"] = snapshot["policy"].copy()
                collection = snapshot["policy"]
            else:
                collection = snapshot
            rows = dict(collection[key])
            found = {}
            for start in range(0, len(keys), 500):
                found.update(fetch(table, keys[start:start + 500]))
            for record_key in keys:
                if record_key in found:
                    rows[record_key] = found[record_key]
                else:
                    rows.pop(record_key, None)
            collection[key] = rows
        if getattr(before, "bounds", None) is not None:
            from .guards import _carried_bounds

            snapshot.bounds = _carried_bounds(before, snapshot, changed, tables)
        return snapshot

    def _patched_sqlite_state(self, conn, tenant: str, cached: dict, seq: int | None) -> dict | None:
        if seq is None or cached.get("seq") is None or seq <= cached["seq"]:
            return None
        changed = conn.execute(
            "SELECT record_table, record_key FROM learning_changes WHERE tenant_id = ? AND seq > ?",
            (tenant, cached["seq"]),
        ).fetchall()
        # A whole map was created or removed, e.g. the tenant's first write.
        if any(table == TABLES["policy"] and key in AUDIT_TABLES for table, key in changed):
            return None
        return self._patched_state(cached["snapshot"], changed,
                                   lambda table, keys: _sqlite_rows(conn, tenant, table, keys), _SQLITE_TABLES)

    @staticmethod
    def _postgres_learning_revision(cursor, db_tenant) -> int | None:
        """The tenant's learning revision, or None before the change-log migration is applied."""
        cursor.execute("""
            SELECT to_regclass('learning_revisions'), to_regclass('learning_changes'),
                   (SELECT count(*) FROM pg_trigger WHERE tgname = 'learning_change' AND tgenabled IN ('O', 'A'))
        """)
        availability = cursor.fetchone()
        if not availability[0] or not availability[1] or availability[2] != len(TABLES):
            return None
        cursor.execute("SELECT revision FROM learning_revisions WHERE tenant_id = %s", (db_tenant,))
        row = cursor.fetchone()
        return int(row[0]) if row else 0

    def _cached_postgres_snapshot(self, cursor, tenant: str, db_tenant, rev: int | None, *, selective=False) -> dict:
        cache = self._cache
        cached = cache.get(tenant) if rev is not None else None
        if cached is not None and cached["rev"] == rev:
            return cached["snapshot"]
        if selective:
            cursor.execute("SELECT payload FROM learning_policy_state WHERE tenant_id=%s AND record_key='audit_keys'",
                           (db_tenant,))
            row = cursor.fetchone()
            return {"policy": {"audit_keys": row[0] if row else {}}}
        snapshot = None
        if cached is not None and cached["rev"] < rev:
            cursor.execute(
                "SELECT record_table, record_key FROM learning_changes WHERE tenant_id = %s AND revision > %s",
                (db_tenant, cached["rev"]),
            )

            def fetch(table, keys):
                cursor.execute(
                    f"SELECT record_key, payload FROM {table} WHERE tenant_id = %s AND record_key = ANY(%s)",
                    (db_tenant, keys),
                )
                return cursor.fetchall()

            snapshot = self._patched_state(cached["snapshot"], cursor.fetchall(), fetch)
        if snapshot is None:
            snapshot = empty_state()
            for key, table in TABLES.items():
                cursor.execute(
                    f"SELECT record_key, payload FROM {table} WHERE tenant_id=%s",
                    (db_tenant,),
                )
                for record_key, payload in cursor.fetchall():
                    snapshot[key][record_key] = payload
        if rev is not None:
            cache[tenant] = {"rev": rev, "snapshot": snapshot}
        return snapshot

    @staticmethod
    def _load_sqlite_state(conn, tenant: str) -> dict:
        snapshot = {key: dict(_sqlite_rows(conn, tenant, table)) for key, table in TABLES.items()}
        read_audit_maps(conn, tenant, snapshot["policy"])
        return snapshot

    def _sqlite_version(self, conn, tenant):
        schema = conn.tracking_schema(learning=True)
        if schema is not None:
            rev = self._sqlite_counter(conn, tenant, "revision", "learning_revisions")
            if rev and rev > 0:
                return schema, rev
        # An incomplete feed needs both this connection's writes and commits by peers.
        return None, (conn.total_changes, conn.execute("PRAGMA data_version").fetchone()[0])

    def _cached_sqlite_snapshot(self, conn, tenant: str, *, nested: bool, selective=False) -> dict:
        if nested and not selective:
            return self._load_sqlite_state(conn, tenant)
        version = None if nested else self._sqlite_version(conn, tenant)
        cache = self._cache
        cached = None if nested else cache.get(tenant)
        if cached and cached["conn_id"] != id(conn):
            cached = None
        if cached and cached["version"] == version:
            return cached["snapshot"]
        if selective:
            # A partial view must never populate the shared full-state cache.
            policy = dict(_sqlite_rows(conn, tenant, TABLES["policy"], AUDIT_TABLES))
            read_audit_maps(conn, tenant, policy, selective=True)
            return {"policy": policy}
        seq = self._sqlite_counter(conn, tenant, "MAX(seq)", "learning_changes")
        snapshot = None
        # A trigger may have been absent between schema versions. Even a valid
        # change in the new feed cannot vouch for the missing interval.
        if cached and version[0] is not None and version[0] == cached["version"][0] and version > cached["version"]:
            snapshot = self._patched_sqlite_state(conn, tenant, cached, seq)
        if snapshot is None:
            snapshot = self._load_sqlite_state(conn, tenant)
        cache[tenant] = {"conn_id": id(conn), "version": version, "seq": seq, "snapshot": snapshot}
        return snapshot

    @contextmanager
    def transaction(self, tenant: str, *, nowait: bool = False, defer_write: bool = False):
        """``nowait`` (SQLite only) raises the busy error at once instead of
        holding the engine lock while another process holds the write lock."""
        with self._transaction(tenant, nowait=nowait, defer_write=defer_write) as (before, handle):
            yield _wrap_state_cow(before), handle

    @contextmanager
    def _transaction(self, tenant, *, nowait, defer_write):
        with self.lock:
            if self.backend == "local":
                if not hasattr(self.engine, "_learning_data"):
                    self.engine._learning_data = {}
                snapshot = self.engine._learning_data.get(tenant)
                self._pending_save = None
                try:
                    yield snapshot if snapshot is not None else empty_state(), None
                finally:
                    self._pending_save = None
                return
            cache = self._cache  # A peer may detach this map at erasure commit.
            if self.backend == "sqlite":
                with self.engine._lock:
                    conn = self.engine._connect(tenant)
                    nested = conn.in_transaction
                    if nested and getattr(conn, "_source_guard", None) is None:
                        raise RuntimeError(
                            "learning cannot join an unmanaged transaction"
                        )
                    if not nested:
                        from mnemosyne.sqlite_schema import begin_immediate

                        if defer_write and not nowait:
                            conn.execute("BEGIN")
                        else:
                            begin_immediate(conn, nowait=nowait)
                    pending_snapshot = None
                    try:
                        snapshot = self._cached_sqlite_snapshot(conn, tenant, nested=nested)
                        self._pending_save = None
                        yield snapshot, conn
                        pending_snapshot = self._pending_save
                        self._pending_save = None
                        if not nested:
                            # Sample the version under the write lock. A peer can commit as
                            # soon as we release it, including on a store without revisions.
                            if pending_snapshot is not None:
                                version = self._sqlite_version(conn, tenant)
                                seq = self._sqlite_counter(conn, tenant, "MAX(seq)", "learning_changes")
                            conn.commit()
                            if pending_snapshot is not None:
                                cache[tenant] = {"conn_id": id(conn), "version": version, "seq": seq,
                                                 "snapshot": pending_snapshot}
                        elif pending_snapshot is not None:
                            # Inside a nested source_transaction: invalidate cache until committed.
                            cache.pop(tenant, None)
                    except BaseException:
                        self._pending_save = None
                        cache.pop(tenant, None)
                        if nested:
                            conn._source_guard["failed"] = True
                        else:
                            conn.rollback()
                        raise
                return
            # An outer source transaction may still roll back, so it neither reads nor fills the cache.
            nested = self.engine._source_transaction_state() is not None
            pending_snapshot = label = None
            with self.engine._source_connection(tenant, "main") as conn:
                with conn.cursor() as cursor:
                    db_tenant = bind_tenant(cursor, tenant, create=True)
                    self.engine._lock_working_tenant(cursor, tenant)
                    rev = None if nested else self._postgres_learning_revision(cursor, db_tenant)
                    self._pending_save = None
                    try:
                        yield self._cached_postgres_snapshot(cursor, tenant, db_tenant, rev), cursor
                    except BaseException:
                        self._pending_save = None
                        cache.pop(tenant, None)
                        raise
                    pending_snapshot, self._pending_save = self._pending_save, None
                    if pending_snapshot is not None and rev is not None:
                        # Label inside the transaction: the tenant lock still excludes other learning writers.
                        label = self._postgres_learning_revision(cursor, db_tenant)
                    elif pending_snapshot is not None:
                        cache.pop(tenant, None)
            if label is not None:
                cache[tenant] = {"rev": label, "snapshot": pending_snapshot}

    def save(
        self,
        tenant: str,
        before: dict,
        state: dict,
        handle,
        event: dict,
        changes: dict,
        *,
        erasure_terms=None,
        retire_slots=None,
        bounds=None,
    ) -> None:
        """Only LearningWriter calls this method, while holding transaction()."""
        if erasure_terms:
            self._revoke_audit_keys(state, erasure_terms)
            event = self._redacted(event)
        elif retire_slots:
            self._retire_audit_slots(state, retire_slots)
            event = self._retention_event(event)
        else:
            event = self._seal_event(state, event)
        from .guards import changed_records

        postgres = self.backend == "postgres"
        db_tenant = tenant
        if postgres:
            from mnemosyne.postgres_engine import _stable_uuid

            db_tenant = _stable_uuid("tenant", tenant)
        param = "%s" if postgres else "?"
        # Only the policy can change during audit sealing or key retirement.
        policy = changed_records(before, {"policy": state["policy"]})
        changes.update(_changed_payloads(before, state, policy))
        payload_param = "%s::jsonb" if postgres else "?"
        snapshot = _Snapshot(before)
        snapshot.bounds = bounds
        # The rows are independent statements in the same transaction. Flush before audit.
        pipeline = (
            postgres
            and any(len(rows) > 1 for name, rows in changes.items() if name != "policy")
            and self.engine._psycopg.Pipeline.is_supported()
        )
        with handle.connection.pipeline() if pipeline else nullcontext():
            for key, records in changes.items():
                table = TABLES[key]
                updated = snapshot[key] = before[key].copy()
                # Keep batch insertion order. Existing keys retain their previous positions.
                ordered = records
                if len(records) > 1 and any(k not in updated for k in records):
                    ordered = [k for k in records if k not in state[key]]
                    ordered.extend(k for k in state[key] if k in records)
                for record_key in ordered:
                    split = self.backend == "sqlite" and key == "policy" and record_key in AUDIT_TABLES
                    if record_key not in state[key]:
                        if split:
                            save_audit_map(handle, tenant, record_key, {}, updated[record_key])
                        del updated[record_key]
                        if handle is not None:
                            handle.execute(
                                f"DELETE FROM {table} WHERE tenant_id={param} AND record_key={param}",
                                (db_tenant, record_key),
                            )
                        continue
                    prior = updated.get(record_key)
                    payload = updated[record_key] = records[record_key]
                    if handle is not None:
                        if split:
                            value = dict.__getitem__(state[key], record_key)
                            save_audit_map(handle, tenant, record_key, payload, prior, _touched_keys(value, prior))
                            if record_key in before[key]:
                                continue
                            payload = None  # Preserve absent versus empty on export.
                        encoded = json.dumps(payload, sort_keys=True, allow_nan=False)
                        handle.execute(
                            f"INSERT INTO {table}(tenant_id,record_key,payload) VALUES ({param},{param},{payload_param}) "
                            "ON CONFLICT(tenant_id,record_key) DO UPDATE SET payload=excluded.payload",
                            (db_tenant, record_key, encoded),
                        )
        if self.backend == "local":
            old = self.engine._learning_data.get(tenant)
            audit_size = len(self.engine.audit_log)
            self.engine._learning_data[tenant] = snapshot
            try:
                self.engine._audit(tenant, "learning", event["op"], event["id"], event, source="experience")
                # Saving a context receipt does not change its evidence. A capture
                # that also writes an episode, feedback or policy still invalidates.
                if event["op"] == "learning.capture" and all(
                    key == "receipts" or key == "policy" and records.keys() <= {"revision", *AUDIT_TABLES}
                    for key, records in changes.items() if records
                ):
                    self.engine._persist(receipt_only=True)
                else:
                    self.engine._persist()
            except BaseException:
                if old is None:
                    self.engine._learning_data.pop(tenant, None)
                else:
                    self.engine._learning_data[tenant] = old
                del self.engine.audit_log[audit_size:]
                raise
        else:
            audit = self.engine._audit if postgres else self.engine._audit_row
            audit(handle, db_tenant, "learning", event["op"], event["id"], event, source="experience")
        self._pending_save = snapshot

    @contextmanager
    def _snapshot(self, tenant, *, selective=False):
        """Read all collections and audit keys at one committed revision, or join the caller's lease."""
        with self.lock:
            if self.backend == "local":
                state = getattr(self.engine, "_learning_data", {}).get(tenant)
                yield state if state is not None else empty_state(), None, tenant
                return
            if self.backend == "sqlite":
                conn = self.engine._connect(tenant)
                nested = conn.in_transaction
                with nullcontext() if nested else conn:
                    if not nested:
                        conn.execute("BEGIN")
                    yield self._cached_sqlite_snapshot(conn, tenant, nested=nested, selective=selective), conn, tenant
                return

            from mnemosyne.ids import stable_uuid

            db_tenant = stable_uuid("tenant", tenant)
            nested = (self.engine._source_transaction_state() is not None
                      or self.engine._active_mental_model_connection(tenant) is not None)
            with self.engine._source_connection(tenant, "main", read=True) as conn, conn.cursor() as cursor:
                if not nested:
                    if conn.info.transaction_status:  # finish the pool's role check on our own connection
                        conn.rollback()
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                if bind_tenant(cursor, tenant, db_tenant):
                    rev = None if nested else self._postgres_learning_revision(cursor, db_tenant)
                    state = self._cached_postgres_snapshot(cursor, tenant, db_tenant, rev, selective=selective)
                else:
                    state = empty_state()
                yield state, cursor, db_tenant

    def read(self, tenant: str) -> dict:
        with self._snapshot(tenant) as (snapshot, _, _):
            return _wrap_state_cow(snapshot)

    def history(self, tenant: str, *, audit_id=_ALL, target=_ALL) -> list[dict]:
        """Open only requested history and its encrypted dependencies in commit order."""
        selective = audit_id is not _ALL or target is not _ALL
        with self._snapshot(tenant, selective=selective) as (state, handle, owner):
            if self.backend == "postgres":
                from mnemosyne.postgres_engine import MIGRATED_RECORD_KEY

                query = ("SELECT diff FROM audit_log WHERE tenant_id=%s AND actor='learning' "
                         "AND diff->>'source'='experience'")
                args = [owner]
                if selective:
                    match = "diff->>'id'=%s" if audit_id is not _ALL else "diff->'changes' @> %s::jsonb"
                    query += f" AND (diff->>'encryption'=%s OR {match})"
                    args.extend((_APPEND_FORMAT, audit_id if audit_id is not _ALL else json.dumps([{"key": target}])))
                handle.execute(query + " ORDER BY (diff->>'revision')::bigint, at", args)
                events = ({k: v for k, v in row[0].items() if k != MIGRATED_RECORD_KEY} for row in handle)
            elif handle is None:
                events = (row["diff"] for row in self.engine.audit_log
                          if row.get("tenant_id") == tenant and row.get("source") == "experience")
            else:
                events = _sqlite_events(handle, tenant, audit_id if audit_id is not _ALL else target)
            result, prefixes, pending = [], {}, {}
            for event in events:
                wanted = ((audit_id is _ALL or event["id"] == audit_id)
                          and (target is _ALL or any(c["key"] == target for c in event["changes"])))
                if event.get("encryption") == _APPEND_FORMAT:
                    for change in event["changes"]:
                        if change["collection"] != "episodes" or not change.get("partial"):
                            continue
                        key = change["before"]["key_id"]
                        if not wanted:
                            pending.setdefault(key, []).append(change)
                        elif earlier := pending.pop(key, None):
                            for prior in earlier:
                                self._open_event(state, {"encryption": _APPEND_FORMAT, "changes": [prior]},
                                                 prefixes, retain=False)
                if wanted:
                    result.append(self._open_event(state, event, prefixes))
                    if audit_id is not _ALL:
                        break
            return result

    @staticmethod
    def _redacted(event: dict) -> dict:
        return {
            "id": event["id"],
            "op": event["op"],
            "revision": event["revision"],
            "created_at": event["created_at"],
            "erased": True,
            "changes": [],
            "redacted_payload_hash": digest(event),
        }

    @staticmethod
    def _retention_event(event: dict) -> dict:
        """Retention never re-copies dropped history into the audit log; it records counts and a hash."""
        dropped = {"episodes": 0, "receipts": 0}
        for change in event["changes"]:
            if change["collection"] in dropped and change["after"] is None:
                dropped[change["collection"]] += 1
        return {
            "id": event["id"],
            "op": event["op"],
            "revision": event["revision"],
            "created_at": event["created_at"],
            "retention": dropped,
            "changes": [],
            "redacted_payload_hash": digest(event),
        }

    @staticmethod
    def _retire_audit_slots(state: dict, records) -> None:
        """Shred earlier audit copies of dropped records: one key seals each record's history."""
        keyring = state["policy"].get("audit_keys", {})
        slots = state["policy"].get("audit_key_slots", {})
        for collection, key in records:
            key_id = slots.pop(digest([collection, key]), None)
            if key_id is not None:
                keyring.pop(key_id, None)

    @staticmethod
    def _references(value, field="", found=None) -> set[str]:
        """Collect erasure references in one set, including nested IDs in non-ID lists."""
        if found is None:
            found = set()
        if isinstance(value, dict):
            for key, item in value.items():
                LearningStore._references(item, key, found)
        elif isinstance(value, (list, tuple)):
            # A tool manifest can contain thousands of unrelated strings.
            skip_strings = isinstance(field, str) and not field.endswith(("id", "ids"))
            for item in value:
                if not (skip_strings and isinstance(item, str)):
                    LearningStore._references(item, field, found)
        elif isinstance(value, str) and field.endswith(("id", "ids")):
            found.add(digest(value))
        return found

    @staticmethod
    def _seal_event(state: dict, event: dict) -> dict:
        import zlib
        from cryptography.fernet import Fernet

        sealed = dict(event, changes=[], encryption="fernet-zlib-v2")
        keyring = state["policy"].setdefault("audit_keys", {})
        slots = state["policy"].setdefault("audit_key_slots", {})
        for change in event["changes"]:
            if change["collection"] == "policy" and change["key"] in {
                "audit_keys",
                "audit_key_slots",
            }:
                continue
            change = change.copy()
            sealed["changes"].append(change)
            slot = digest([change["collection"], change["key"]])
            key_id = slots.get(slot)
            if key_id not in keyring:
                key_id = str(uuid4())
                slots[slot] = key_id
                keyring[key_id] = {
                    "secret": Fernet.generate_key().decode(),
                    "references": [],
                }
            key = keyring[key_id]
            if (event["op"] == "learning.outcome_reprocess" and change["collection"] == "episodes"
                    and change.get("partial") and _seal_appends(change, key)):
                sealed["encryption"] = _APPEND_FORMAT
            references = LearningStore._references(change, found=set(key["references"]))
            references.add(digest(change["key"]))
            key["references"] = sorted(references)
            cipher = Fernet(key["secret"].encode())
            for side in ("before", "after"):
                value = change[side]
                if value is not None:
                    raw = json.dumps(value, sort_keys=True).encode()
                    change[side] = {
                        "sealed": cipher.encrypt(
                            zlib.compress(raw, level=6)
                        ).decode(),
                        "key_id": key_id,
                    }
        return sealed

    @staticmethod
    def _open_event(state: dict, event: dict, prefixes=None, *, retain=True) -> dict:
        import zlib
        from cryptography.fernet import Fernet

        opened = copy.deepcopy(event)
        appends = opened.get("encryption") == _APPEND_FORMAT
        compressed = appends or opened.get("encryption") == "fernet-zlib-v2"
        for change in opened.get("changes", []):
            key_id = None
            for side in ("before", "after"):
                value = change.get(side)
                if not isinstance(value, dict) or "sealed" not in value:
                    continue
                key = state["policy"].get("audit_keys", {}).get(value["key_id"])
                if key is None:
                    change[side] = None
                    change["redacted"] = True
                    opened["erased"] = True
                else:
                    key_id = value["key_id"]
                    plaintext = Fernet(key["secret"].encode()).decrypt(
                        value["sealed"].encode()
                    )
                    if compressed:
                        plaintext = zlib.decompress(plaintext)
                    change[side] = json.loads(plaintext)
            if (appends and change.get("collection") == "episodes"
                    and change.get("partial") and key_id and not change.get("redacted")):
                _open_appends(change, key_id, prefixes if prefixes is not None else {}, retain=retain)
        return opened

    @staticmethod
    def _revoke_audit_keys(state: dict, terms: list[str]) -> None:
        references = {digest(term) for term in terms}
        keyring = state["policy"].get("audit_keys", {})
        revoked = {kid for kid, key in dict.items(keyring) if not references.isdisjoint(key["references"])}
        if revoked:
            for kid in revoked:
                del keyring[kid]
            slots = state["policy"].get("audit_key_slots", {})
            for slot, generation in list(slots.items()):
                if generation in revoked:
                    del slots[slot]
