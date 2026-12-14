"""Persistent runtime side-state for local CLI and MCP tools."""

from __future__ import annotations

import json
import os
import logging
import weakref
import threading
from contextlib import nullcontext
from collections import defaultdict, deque
from functools import cached_property
from math import ceil
from pathlib import Path
from typing import Any

from mnemosyne._file_lock import exclusive_file_lock, file_stamp
from mnemosyne.gate import RegressionCase
from mnemosyne.learning import LearningSystem
from mnemosyne.models import snapshot_value
from mnemosyne.observability import MetricsRegistry
from mnemosyne.queue import InProcessQueue
from mnemosyne.user_model import LatentUserProfile, SupportStrategy, UserMistakeEvent, UserModel, UserModelEntry


_LOG = logging.getLogger(__name__)


class _PersistentMetricsRegistry(MetricsRegistry):
    """Track new observations even when an equal-valued sample rolls off a window."""

    def __init__(self, snapshot=None):
        super().__init__(snapshot)
        self.persistence_lock = threading.RLock()
        self.pending_samples = defaultdict(lambda: deque(maxlen=200))
        self.changed_gauges = set()

    def increment(self, name, amount=1):
        with self.persistence_lock:
            super().increment(name, amount)

    def observe(self, name, value):
        with self.persistence_lock:
            super().observe(name, value)
            self.pending_samples[name].append(float(value))

    def gauge(self, name, value):
        with self.persistence_lock:
            super().gauge(name, value)
            self.changed_gauges.add(name)

    def snapshot(self):
        with self.persistence_lock:
            return super().snapshot()


def _support_strategy_threshold(value: Any) -> int:
    try:
        return max(2, int(value))
    except (TypeError, ValueError):
        return 2


def new_runtime_payload() -> dict[str, Any]:
    return {
        "user_model": {
            "entries": [],
            "latent_profiles": [],
            "mistake_events": [],
            "support_strategies": [],
            "support_strategy_threshold": 2,
        },
        "learning": {"trajectories": [], "attributions": [], "lessons": [], "procedures": []},
        "queue": {"order": [], "jobs": []},
        "metrics": {"counters": {}, "gauges": {}, "samples": {}},
    }


def _scoped_support(profile: dict[str, Any]) -> None:
    """Keep only event links for this user, pattern and scope, on both read and write."""
    def scope(row):
        return row["user_id"], row["pattern"], row.get("scope", {})

    events = {row["id"]: scope(row) for row in profile["mistake_events"]}
    for strategy in profile["support_strategies"]:
        expected = scope(strategy)
        strategy["supporting_event_ids"] = [
            key for key in strategy.get("supporting_event_ids", []) if events.get(key) == expected
        ]


def user_model_from_payload(user_data: dict[str, Any], *, tenant_id: str | None = None) -> UserModel:
    """Restore the saved state. Replaying add_entry would corroborate or retire records again."""
    def rows(key):
        for row in user_data.get(key, []):
            if tenant_id is None or row["tenant_id"] == tenant_id:
                # The dataclass constructors take ownership of nested containers.
                # Detach a row at a time so a live edit cannot change the saved baseline.
                yield snapshot_value(row)

    threshold = _support_strategy_threshold(user_data.get("support_strategy_threshold", 2))
    model = UserModel(support_strategy_threshold=threshold)
    for row in rows("entries"):
        entry = UserModelEntry.from_dict(row)
        model.entries[entry.id] = entry
    for row in rows("latent_profiles"):
        model.set_latent_profile(LatentUserProfile.from_dict(row))
    support = {key: list(rows(key)) for key in ("mistake_events", "support_strategies")}
    if tenant_id is not None:
        _scoped_support(support)
    model.mistake_events = [UserMistakeEvent.from_dict(row) for row in support["mistake_events"]]
    for row in support["support_strategies"]:
        strategy = SupportStrategy.from_dict(row)
        model.support_strategies[strategy.id] = strategy
    return model


def replace_live_profile(model: UserModel, payload: dict, *, tenant_id: str | None = None) -> None:
    """Refresh in place without unbinding the live evidence authority."""
    fresh = vars(user_model_from_payload(payload, tenant_id=tenant_id))
    fresh.pop("_source_custody")
    vars(model).update(fresh)


def user_model_payload(model: UserModel, *, tenant_id: str | None = None) -> dict[str, Any]:
    def rows(items):
        return [item.to_dict() for item in items if tenant_id is None or item.tenant_id == tenant_id]

    data = {
        "entries": rows(model.entries.values()),
        "latent_profiles": rows(model.latent_profiles.values()),
        "mistake_events": rows(model.mistake_events),
        "support_strategies": rows(model.support_strategies.values()),
        "support_strategy_threshold": model.support_strategy_threshold,
    }
    if tenant_id is not None:
        _scoped_support(data)
    return data


def migrate_legacy_learning(runtime, learning: LearningSystem, tenant_id: str) -> dict[str, int]:
    """Import compatibility objects into their canonical records exactly once."""
    before = runtime.writer.read(tenant_id)
    if learning.engine is runtime.engine:
        # Without compatibility edits since the last clean walk, nothing can be pending.
        view_unchanged = getattr(learning, "_view_unchanged", None)
        pending = False
        at_baseline = True
        for name, collection in () if view_unchanged and view_unchanged(tenant_id) else (
                                ("episodes", learning.trajectories),
                                ("artifacts", learning.lessons),
                                ("artifacts", learning.procedures)):
            unmodified_check = getattr(learning, "_item_unmodified_from_baseline", None)
            for item in collection.values():
                if item.tenant_id != tenant_id:
                    continue
                if unmodified_check is not None and unmodified_check(tenant_id, name, item):
                    continue
                at_baseline = False
                row = item.to_record()
                if name == "episodes" and item.id in learning.attributions:
                    row["failure_attribution"] = learning.attributions[item.id].to_dict()
                if row != getattr(learning, "_baselines", {}).get((tenant_id, name, item.id)):
                    pending = True
                    break
            if pending:
                break
        if not pending:
            # A fresh host normally has nothing to migrate. Still refresh its
            # compatibility view from the current owner, but avoid a no-op
            # guarded write and two additional full learning-state copies.
            learning._refresh(tenant_id, before)
            mark = learning._view_mark(tenant_id, before) if at_baseline and view_unchanged else None
            if mark is not None:
                learning.__dict__.setdefault("_unchanged_views", {})[tenant_id] = mark
            return {"archived": 0}
        learning.persist_native([tenant_id])
    else:
        destination = LearningSystem(runtime.engine)
        destination.import_legacy({
            "trajectories": [item.to_dict() for item in learning.trajectories.values()],
            "attributions": [item.to_dict() for item in learning.attributions.values()],
            "lessons": [item.to_dict() for item in learning.lessons.values()],
            "procedures": [item.to_dict() for item in learning.procedures.values()],
        }, [tenant_id])
    after = runtime.writer.read(tenant_id)
    return {"archived": len(after["episodes"].keys() - before["episodes"].keys())}


class RuntimeState:
    """JSON-backed side-state for non-core local runtime surfaces.

    The core memory engine persists evidence, assertions, relations, and audit
    data. This side-state keeps user-profile and learning-loop objects durable
    for the local CLI/MCP process without changing the canonical schema.
    """

    def __init__(self, path: str | Path, tenant_id: str | None = None):
        self.path = Path(path).expanduser()
        # The tenant this runtime serves (as PostgresRuntimeState's): only it reads its own ``tenant_gate_cases``.
        self.tenant_id = tenant_id
        self._baseline = new_runtime_payload()
        self._state_stamp = self._profile_stamp = self._queue_stamp = file_stamp(self.path)
        if self._state_stamp is not None:
            self._baseline.update(json.loads(self.path.read_bytes()))
        self._metrics_baselines = weakref.WeakKeyDictionary()
        self._metrics_save_lock = threading.RLock()

    @cached_property
    def data(self) -> dict[str, Any]:
        """Readers that only need a detached profile have no use for a second copy of all state."""
        return vars(self).setdefault("data", snapshot_value(self._baseline))

    @classmethod
    def from_store_path(cls, store_path: str | Path | None, tenant_id: str | None = None) -> "RuntimeState | None":
        if not store_path:
            return None
        path = Path(store_path).expanduser()
        return cls(path.with_suffix(path.suffix + ".runtime.json"), tenant_id=tenant_id)

    def save(self) -> dict[str, Any]:
        # Merge independent writers under a short file lock; provider work has
        # already finished. Never resurrect a concurrently erased profile row.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with exclusive_file_lock(self.path.with_suffix(self.path.suffix + ".lock"), timeout=1.0):
            current = self._baseline
            stamp = file_stamp(self.path)
            if stamp is not None and stamp != self._state_stamp:
                # Older files can lack sections. Missing sections remain unchanged.
                current = {**current, **json.loads(self.path.read_bytes())}
            merged = _merge_state(self._baseline, self.data, current)
            del current
            self._publish(merged)
            for key in ("gate_cases", "tenant_gate_cases"):  # read lazily from self.data, no live owner:
                if key in merged:  # keep seeing other writers' cases
                    self.data[key] = merged[key]
            # Baseline = what THIS process wrote. The other sections are rebuilt from live objects that never
            # saw other writers' rows; adopting the merged file here would turn "never saw" into "deleted".
            self._baseline = snapshot_value(self.data)
            stamp = file_stamp(self.path)
            self._state_stamp = stamp if merged == self.data else None
            self._queue_stamp = stamp if merged.get("queue") == self.data.get("queue") else None
            self._profile_stamp = stamp if merged.get("user_model") == self.data.get("user_model") else None
        return merged

    def _publish(self, data) -> None:
        """Publish under the caller's file lock, leaving an intact prior file on failure."""
        # A fixed name is safe because every caller holds the state's .lock; a kill leaves at most one copy.
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(descriptor, "w") as stream:
                stream.write(json.dumps(data, indent=2, sort_keys=True))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def load_user_model(self) -> UserModel:
        return user_model_from_payload(vars(self).get("data", self._baseline).get("user_model", {}))

    def refresh_user_model(self, model: UserModel) -> None:
        """Fold the profile another process saved into a live model, in place: its holders keep the object."""
        stamp = file_stamp(self.path)
        if stamp is None or stamp == self._profile_stamp:
            return
        saved = json.loads(self.path.read_bytes()).get("user_model")
        if saved is not None and saved != self._baseline["user_model"]:
            replace_live_profile(model, saved)
            if "data" in vars(self):
                self.data["user_model"] = snapshot_value(saved)
            self._baseline["user_model"] = saved
        self._profile_stamp = stamp

    def save_user_model(self, model: UserModel) -> None:
        payload = user_model_payload(model)
        if (payload == self._baseline["user_model"] and vars(self).get("data", self._baseline) == self._baseline
                and self._state_stamp is not None and self._state_stamp == file_stamp(self.path, private=True)):
            return
        self.data["user_model"] = payload
        self.save()

    def load_learning(self, learning: LearningSystem) -> LearningSystem:
        learning_data = self.data.get("learning", {})
        if "engine_tenants" in learning_data:
            checkpoint = learning_data.get("engine_path")
            if checkpoint is not None:
                from mnemosyne.engine import LocalMemoryEngine
                path = self.path.with_suffix(self.path.suffix + ".learning.json").resolve()
                if checkpoint != path.name:
                    raise ValueError("learning checkpoint must be adjacent to its runtime state")
                current = getattr(learning.engine, "store_path", None)
                if current is not None and Path(current).resolve() != path:
                    raise ValueError("learning checkpoint belongs to another engine")
                if current is None:
                    if (not isinstance(learning.engine, LocalMemoryEngine)
                            or learning.engine.evidence or getattr(learning.engine, "_learning_data", {})):
                        raise ValueError("load a learning checkpoint with an empty local engine")
                    if not path.is_file():
                        # Fail soft: the process still starts, with no learning records, and says what is missing.
                        _LOG.error("Learning checkpoint %s named by %s is missing; learning starts empty. "
                                   "Restore the file beside the runtime state to recover it.", path.name, self.path.name)
                        return learning
                    learning.engine = LocalMemoryEngine.shared_writer(path)
            learning.load_native(learning_data["engine_tenants"])
            return learning
        learning.import_legacy(learning_data)
        if learning._native_tenants:
            self.save_learning(learning)
        return learning

    def migrate_learning(self, runtime, tenant_id: str) -> dict[str, int]:
        from mnemosyne.runtime_state import migrate_legacy_learning
        legacy = self.load_learning(LearningSystem(runtime.engine))
        return migrate_legacy_learning(runtime, legacy, tenant_id)

    def save_learning(self, learning: LearningSystem) -> None:
        from mnemosyne.engine import LocalMemoryEngine
        checkpoint = self.path.with_suffix(self.path.suffix + ".learning.json").resolve()
        engine = learning.engine
        if (isinstance(engine, LocalMemoryEngine) and not getattr(engine, "store_path", None)
                and not getattr(engine, "root_dir", None)):
            # Explicitly saving an ephemeral engine gives its native records,
            # evidence and audit trail one durable home, rather than reserializing
            # a second, lossy compatibility model into runtime side-state.
            engine.attach_store(checkpoint)
        tenants = learning.persist_native()
        self.data["learning"] = {"engine_tenants": tenants}
        if getattr(engine, "store_path", None) and Path(engine.store_path).resolve() == checkpoint:
            self.data["learning"]["engine_path"] = checkpoint.name
        self.save()

    def load_queue(self) -> InProcessQueue:
        saved = vars(self).get("data", self._baseline).get("queue")
        return InProcessQueue.from_dict(snapshot_value(saved))

    def save_queue(self, queue: InProcessQueue) -> None:
        if vars(self).get("data", self._baseline) == self._baseline and queue.matches(self._baseline["queue"]):
            stamp = file_stamp(self.path)
            if stamp is None or stamp == self._queue_stamp:
                return
            merged = json.loads(self.path.read_bytes()).get("queue", self._baseline["queue"])
            if merged == self._baseline["queue"]:
                self._queue_stamp = stamp
                return
        else:
            self.data["queue"] = queue.to_dict()
            merged = self.save()["queue"]
            stamp = self._state_stamp
        # Adopt other processes' jobs in place (workers and pipelines hold this object), and the baseline
        # with them. This run's finished jobs stay in memory only, for its own report.
        fresh = InProcessQueue.from_dict(merged)
        done = {job.id: job for job in queue.jobs.values() if job.status == "complete"}
        queue.jobs, queue._order = {**done, **fresh.jobs}, fresh._order
        # The live jobs own nested payloads from merged. Preserve each reader's private snapshot.
        if "data" in vars(self) and self.data["queue"] != merged:
            self.data["queue"] = snapshot_value(merged)
        if self._baseline["queue"] != merged:
            self._baseline["queue"] = snapshot_value(merged)
        self._queue_stamp = stamp

    def load_metrics(self) -> MetricsRegistry:
        metrics = _PersistentMetricsRegistry(self.data.get("metrics"))
        self._metrics_baselines[metrics] = metrics.snapshot().to_dict()
        return metrics

    def save_metrics(self, metrics: MetricsRegistry) -> None:
        """Merge advisory telemetry independently from strict profile state.

        Counters contribute each registry's unsaved delta. Observations append
        in commit order and retain the latest 200 samples. Explicit gauge writes
        use last-committing-writer semantics; derived p95 gauges use the merged
        sample window. Failed telemetry persistence cannot fail a memory write.
        """
        registry_lock = metrics.persistence_lock if isinstance(metrics, _PersistentMetricsRegistry) else nullcontext()
        with self._metrics_save_lock, registry_lock:
            self._save_metrics(metrics)

    def _save_metrics(self, metrics: MetricsRegistry) -> None:
        desired = metrics.snapshot().to_dict()
        base = self._metrics_baselines.get(metrics, {})
        pending = ({name: list(values) for name, values in metrics.pending_samples.items()}
                   if isinstance(metrics, _PersistentMetricsRegistry) else None)
        changed = metrics.changed_gauges if isinstance(metrics, _PersistentMetricsRegistry) else None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with exclusive_file_lock(self.path.with_suffix(self.path.suffix + ".lock"), timeout=1.0):
                current = json.loads(self.path.read_text()) if self.path.exists() else snapshot_value(self._baseline)
                merged = _merge_metrics(base, desired, current.get("metrics", {}), pending, changed)
                self._publish({**current, "metrics": merged})
            self.data["metrics"] = snapshot_value(merged)
            self._baseline["metrics"] = snapshot_value(merged)
            self._metrics_baselines[metrics] = desired
            if isinstance(metrics, _PersistentMetricsRegistry):
                metrics.pending_samples.clear()
                metrics.changed_gauges.clear()
        except (OSError, ValueError, TypeError):
            # Retain deltas/journal for a subsequent save; never log source data.
            _LOG.warning("Advisory metrics persistence deferred", exc_info=False)

    def _own_gate_cases(self) -> list[dict[str, Any]] | None:
        """This runtime's tenant's own cases (a multi-tenant store migrated from Postgres keeps them apart)."""
        scoped = self.data.get("tenant_gate_cases")
        return scoped.get(self.tenant_id) if isinstance(scoped, dict) and self.tenant_id is not None else None

    def load_gate_cases(self) -> list[RegressionCase]:
        rows = list(self.data.get("gate_cases", []))
        known = {row.get("id") for row in rows}
        rows += [row for row in self._own_gate_cases() or [] if row.get("id") not in known]
        return [RegressionCase.from_dict(row) for row in rows]

    def save_gate_cases(self, cases: list[RegressionCase]) -> None:
        rows = [case.to_dict() for case in cases]
        own = self._own_gate_cases()
        if own is not None:  # a tenant's case stays in its scope, never joins the store-wide suite
            # An id the store-wide suite also holds is served from that suite: it stays there for every tenant, and
            # the tenant's shadowed copy stays as stored.
            shared = {row.get("id") for row in self.data.get("gate_cases", [])}
            ids = {row.get("id") for row in own} - shared
            self.data["tenant_gate_cases"] = {**self.data["tenant_gate_cases"], self.tenant_id: [
                *(row for row in own if row.get("id") in shared), *(row for row in rows if row["id"] in ids)]}
            rows = [row for row in rows if row["id"] not in ids]
        self.data["gate_cases"] = rows
        self.save()


def _merge_metrics(base, desired, current, observations=None, changed_gauges=None):
    """Merge telemetry deltas, keeping strict conflict rules out of the data path."""
    result = snapshot_value(current)
    counters = result.setdefault("counters", {})
    for name, value in desired.get("counters", {}).items():
        delta = value - base.get("counters", {}).get(name, 0)
        counters[name] = counters.get(name, 0) + delta

    gauges = result.setdefault("gauges", {})
    for name, value in desired.get("gauges", {}).items():
        if (changed_gauges is not None and name in changed_gauges) or (
                changed_gauges is None and value != base.get("gauges", {}).get(name)):
            gauges[name] = value

    samples = result.setdefault("samples", {})
    if observations is None:
        observations = {}
        for name, values in desired.get("samples", {}).items():
            previous = base.get("samples", {}).get(name, [])
            # Plain externally supplied registries lack an observation journal.
            # Match the retained window's overlap rather than appending its past.
            overlap = next((size for size in range(min(len(previous), len(values)), 0, -1)
                            if previous[-size:] == values[:size]), 0)
            observations[name] = values[overlap:]
    for name, appended in observations.items():
        if not appended:
            continue
        samples[name] = (samples.get(name, []) + list(appended))[-200:]
        ordered = sorted(samples[name])
        gauges[name + ".p95"] = ordered[max(0, ceil(len(ordered) * 0.95) - 1)]
    return result


def _merge_state(base, desired, current):
    """Three-way merge, rejecting simultaneous changes to the same value."""
    if desired == base:
        return snapshot_value(current)
    if current == base or current == desired:
        return snapshot_value(desired)
    if all(isinstance(value, dict) for value in (base, desired, current)):
        result = {}
        missing = object()
        for key in base.keys() | desired.keys() | current.keys():
            old, new, live = base.get(key, missing), desired.get(key, missing), current.get(key, missing)
            if new is missing:
                if old is missing:
                    if live is not missing:
                        result[key] = snapshot_value(live)
                    continue
                if live != old and live is not missing:
                    raise ValueError("concurrent runtime state conflict")
                continue
            if (old is missing and live is not missing and live != new
                    and isinstance(new, (dict, list)) and type(live) is type(new)):
                old = type(new)()  # both writers added this key (first learning save): merge them as additions
            if old is missing:
                if live is not missing and live != new:
                    raise ValueError("concurrent runtime state conflict")
                result[key] = snapshot_value(new)
            elif live is missing:
                if new != old:
                    raise ValueError("concurrent runtime state conflict")
            else:
                result[key] = _merge_state(old, new, live)
        return result
    if all(isinstance(value, list) for value in (base, desired, current)):
        if all(isinstance(row, str) for rows in (base, desired, current) for row in rows):
            # Id lists (queue order, learning tenants): keep the live order, drop what this writer removed, add what it added.
            removed, known = set(base) - set(desired), set(base) | set(current)
            return [row for row in current if row not in removed] + [row for row in desired if row not in known]
        def key(row):
            if not isinstance(row, dict):
                return None
            return row.get("id") or ((row.get("tenant_id"), row["user_id"]) if row.get("user_id") else None)
        if all(key(row) is not None for rows in (base, desired, current) for row in rows):
            mappings = [{key(row): row for row in rows} for rows in (base, desired, current)]
            if all(len(mapping) == len(rows) for mapping, rows in zip(mappings, (base, desired, current))):
                return list(_merge_state(*mappings).values())
    raise ValueError("concurrent runtime state conflict")
