"""PostgreSQL-backed runtime side-state for CLI and MCP tools."""

from __future__ import annotations

import json
from typing import Any
from contextlib import nullcontext

from mnemosyne.gate import RegressionCase
from mnemosyne.learning import LearningSystem, Lesson, Procedure, Trajectory
from mnemosyne.observability import MetricsRegistry
from mnemosyne.postgres_engine import (
    _bytes_list_to_cids,
    _cid_list_to_bytes,
    _preference_insert,
    _projection_owner,
    _require_psycopg,
    _stable_uuid,
    _vector_literal,
)
from mnemosyne.postgres_security import (
    TENANT_POLICY_PRESENT, _PostgresConnections, bind_tenant, enforce_runtime_tenant_policy, postgres_safe_role_required,
)
from mnemosyne.queue import InProcessQueue
from mnemosyne.retrieval import HashingEmbeddingProvider
from mnemosyne.runtime_state import (
    _merge_state, new_runtime_payload, replace_live_profile, user_model_from_payload, user_model_payload,
)
from mnemosyne.user_model import (
    LatentUserProfile,
    UserMemoryKind,
    UserModel,
    UserModelEntry,
)


_PREFERENCE_CATEGORIES = {"format", "tone", "workflow", "tooling", "domain", "constraint"}


def _gate_case_db_id(db_tenant_id: str, case_id: str) -> str:
    return _stable_uuid("eval-case", f"{db_tenant_id}:{case_id}")


class PostgresRuntimeState(_PostgresConnections):
    """Tenant-scoped Postgres implementation of the RuntimeState API.

    Exact JSON payloads preserve local RuntimeState round-trip semantics while
    canonical runtime tables keep profile and learning state queryable under
    tenant RLS.
    """

    def __init__(self, dsn: str, tenant_id: str = "system", require_safe_role: bool | None = None):
        self.dsn = dsn
        self.tenant_id = tenant_id or "system"
        self.db_tenant_id = _stable_uuid("tenant", self.tenant_id)
        self.require_safe_role = (
            postgres_safe_role_required() if require_safe_role is None else bool(require_safe_role)
        )
        self._psycopg, self._jsonb = _require_psycopg()
        self.embedding = HashingEmbeddingProvider(dims=1024)
        self.data = {**new_runtime_payload(), "gate_cases": []}
        self._init_pool()
        self._ensure_schema()

    def _set_tenant(self, cur: Any) -> None:
        if bind_tenant(cur, self.tenant_id, self.db_tenant_id) is None:
            raise ValueError("runtime tenant is no longer registered")

    def _ensure_schema(self) -> None:
        with self._session() as conn:
            with conn.cursor() as cur:
                bind_tenant(cur, self.tenant_id, self.db_tenant_id, create=True)
                cur.execute(f"""
                    SELECT {TENANT_POLICY_PRESENT}, ARRAY(
                        SELECT attname::text FROM pg_attribute WHERE attrelid = to_regclass('preferences')
                          AND attname IN ('embedding', 'embedding_space', 'external_user_id')
                          AND attnum > 0 AND NOT attisdropped
                    )
                """, ("runtime_state", "runtime_state_tenant_isolation"))
                ready, columns = cur.fetchone()
                self._preference_columns = frozenset(columns)
                if ready:
                    return
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS runtime_state (
                      tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                      key TEXT NOT NULL,
                      payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                      updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                      PRIMARY KEY (tenant_id, key)
                    )
                    """
                )
                enforce_runtime_tenant_policy(cur, "runtime_state")

    def _load_payload(self, key: str, default: Any) -> Any:
        with self._session() as conn:
            with conn.cursor() as cur:
                self._set_tenant(cur)
                cur.execute(
                    "SELECT payload FROM runtime_state WHERE tenant_id = %s AND key = %s",
                    (self.db_tenant_id, key),
                )
                row = cur.fetchone()
        return row[0] if row else default

    def _save_payload(self, key: str, payload: Any) -> None:
        with self._session() as conn:
            with conn.cursor() as cur:
                self._set_tenant(cur)
                cur.execute(
                    """
                    INSERT INTO runtime_state(tenant_id, key, payload, updated_at)
                    VALUES (%s, %s, %s, now())
                    ON CONFLICT (tenant_id, key)
                    DO UPDATE SET payload = EXCLUDED.payload, updated_at = now()
                    """,
                    (self.db_tenant_id, key, self._jsonb(payload)),
                )

    def load_user_model(self) -> UserModel:
        payload = self._load_payload("user_model", None)
        if payload is None:
            self._user_model_base = new_runtime_payload()["user_model"]
            return self._load_user_model_from_tables()
        model = user_model_from_payload(payload, tenant_id=self.tenant_id)
        self._user_model_base = payload
        return model

    def refresh_user_model(self, model: UserModel) -> None:
        saved = self._load_payload("user_model", None)
        if saved is not None and saved != getattr(self, "_user_model_base", None):
            replace_live_profile(model, saved, tenant_id=self.tenant_id)
            self._user_model_base = saved

    def save_user_model(self, model: UserModel) -> None:
        # Compare in the JSON shape PostgreSQL returns. Lock the merge and
        # commit the profile and its relational mirror in one transaction.
        payload = json.loads(json.dumps(user_model_payload(model, tenant_id=self.tenant_id)))
        with self._session() as conn, conn.cursor() as cur:
            self._set_tenant(cur)
            cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{self.db_tenant_id}:user_model",))
            cur.execute("SELECT payload FROM runtime_state WHERE tenant_id = %s AND key = 'user_model'",
                        (self.db_tenant_id,))
            row = cur.fetchone()
            current = row[0] if row else new_runtime_payload()["user_model"]
            base = getattr(self, "_user_model_base", None)
            merged = payload if base is None or current == base else _merge_state(base, payload, current)
            if not row or merged != current:
                cur.execute(
                    """INSERT INTO runtime_state(tenant_id, key, payload, updated_at)
                       VALUES (%s, 'user_model', %s, now())
                       ON CONFLICT (tenant_id, key) DO UPDATE SET payload = EXCLUDED.payload, updated_at = now()""",
                    (self.db_tenant_id, self._jsonb(merged)),
                )
                self._mirror_user_model(cur, merged, current if row else None)
        # Another writer's additions aren't local deletions on this client's next save.
        self._user_model_base = payload

    def _bind_learning(self, learning: LearningSystem) -> None:
        # The supplied facade may have been constructed before the backend was
        # selected. PostgreSQL pointers must always refer to PostgreSQL records.
        if getattr(learning.engine, "dsn", None) != self.dsn:
            native = getattr(learning.engine, "_learning_data", {})
            if (getattr(learning.engine, "evidence", {})
                    or any(row.get("status") not in {"legacy", "erased"}
                           for state in native.values() for row in state["episodes"].values())
                    or any(row.get("origin") != "legacy"
                           for state in native.values() for row in state["artifacts"].values())
                    or getattr(learning.engine, "root_dir", None)
                    or getattr(learning.engine, "dsn", None)):
                raise ValueError("native learning and evidence must be saved through their owning engine")
            from mnemosyne.postgres_engine import PostgresEngine
            learning.engine = PostgresEngine(self.dsn, require_safe_role=self.require_safe_role)
            learning._baselines = {}

    def load_learning(self, learning: LearningSystem) -> LearningSystem:
        self._bind_learning(learning)
        payload = self._load_payload("learning", None)
        if payload is not None and "engine_tenants" not in payload:
            learning.import_legacy(payload, [self.tenant_id])
        self._import_learning_tables(learning.engine)
        learning.load_native([self.tenant_id])
        self._save_payload("learning", {"engine_tenants": [self.tenant_id]})
        return learning

    def migrate_learning(self, runtime, tenant_id: str) -> dict[str, int]:
        from mnemosyne.runtime_state import migrate_legacy_learning
        legacy = self.load_learning(LearningSystem(runtime.engine))
        return migrate_legacy_learning(runtime, legacy, tenant_id)

    def save_learning(self, learning: LearningSystem) -> None:
        self._bind_learning(learning)
        tenants = learning.persist_native([self.tenant_id])
        self._save_payload("learning", {"engine_tenants": [tenant for tenant in tenants if tenant == self.tenant_id]})

    def _import_learning_tables(self, engine) -> None:
        # Hold legacy row locks until the native transaction commits and the
        # imported originals are removed. A concurrent legacy update therefore
        # cannot be silently deleted after our snapshot was read.
        with self._session() as conn:
            legacy = self._load_learning_from_tables(LearningSystem(engine), connection=conn)
            imported_ids = {"trajectories": list(legacy.trajectories),
                            "lessons": list(legacy.lessons), "procedures": list(legacy.procedures)}
            legacy.persist_native([self.tenant_id])
            with conn.cursor() as cur:
                self._set_tenant(cur)
                for table, identifiers in imported_ids.items():
                    for key in identifiers:
                        cur.execute(f"DELETE FROM {table} WHERE tenant_id = %s AND id = %s", (self.db_tenant_id, key))

    def load_queue(self) -> InProcessQueue:
        return InProcessQueue.from_dict(self._load_payload("queue", {"order": [], "jobs": []}))

    def save_queue(self, queue: InProcessQueue) -> None:
        self._save_payload("queue", queue.to_dict())

    def load_metrics(self) -> MetricsRegistry:
        return MetricsRegistry(self._load_payload("metrics", {"counters": {}, "gauges": {}, "samples": {}}))

    def save_metrics(self, metrics: MetricsRegistry) -> None:
        self._save_payload("metrics", metrics.snapshot().to_dict())

    def load_gate_cases(self) -> list[RegressionCase]:
        payload = self._load_payload("gate_cases", None)
        if payload is not None:
            return [RegressionCase.from_dict(row) for row in payload]
        return self._load_gate_cases_from_tables()

    def save_gate_cases(self, cases: list[RegressionCase]) -> None:
        self._save_payload("gate_cases", [case.to_dict() for case in cases])
        with self._session() as conn:
            with conn.cursor() as cur:
                self._set_tenant(cur)
                # No DELETE for the app role: a removed case is blanked and leaves the runtime_state origin.
                cur.execute(
                    "UPDATE eval_cases SET origin = 'runtime_state_removed', signature = '', query = '', "
                    "expected = '{}'::jsonb, protected = false "
                    "WHERE tenant_id = %s AND origin = 'runtime_state' AND NOT (id = ANY(%s::uuid[]))",
                    (self.db_tenant_id, [_gate_case_db_id(self.db_tenant_id, case.id) for case in cases]),
                )
                for case in cases:
                    cur.execute(
                        """
                        INSERT INTO eval_cases(id, tenant_id, origin, signature, query, expected, tier, protected)
                        VALUES (%s, %s, 'runtime_state', %s, %s, %s, %s, %s)
                        ON CONFLICT (id) DO UPDATE SET
                          origin = EXCLUDED.origin,
                          signature = EXCLUDED.signature,
                          query = EXCLUDED.query,
                          expected = EXCLUDED.expected,
                          tier = EXCLUDED.tier,
                          protected = EXCLUDED.protected
                        """,
                        (
                            _gate_case_db_id(self.db_tenant_id, case.id),
                            self.db_tenant_id,
                            case.signature,
                            case.query,
                            self._jsonb(
                                {
                                    "case_id": case.id,
                                    "expected_substring": case.expected_substring,
                                    "case_origin": case.origin,
                                    "case_mode": case.mode,
                                }
                            ),
                            case.tier,
                            case.protected,
                        ),
                    )

    def _load_user_model_from_tables(self) -> UserModel:
        model = UserModel()
        with self._session() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur)
                owner = ", external_user_id" if "external_user_id" in self._preference_columns else ""
                cur.execute(
                    f"""
                    SELECT id, user_id{owner}, statement, scope, confidence, explicit,
                      exceptions, source_evidence_cids, valid_from, valid_to, status
                    FROM preferences
                    WHERE tenant_id = %s
                    """,
                    (self.db_tenant_id,),
                )
                for row in cur.fetchall():
                    scope = dict(row["scope"] or {})
                    runtime = dict(scope.pop("_mnemosyne_runtime", {}) or {})
                    kind = runtime.get("kind") or (
                        UserMemoryKind.EXPLICIT_PREFERENCE.value if row["explicit"] else UserMemoryKind.INFERRED_PREFERENCE.value
                    )
                    if not row.get("external_user_id"):
                        row["external_user_id"] = runtime.get("user_id")
                    key = str(runtime.get("id") or row["id"])
                    model.entries[key] = UserModelEntry(
                        tenant_id=self.tenant_id,
                        user_id=_projection_owner(row),
                        kind=UserMemoryKind(kind),
                        statement=row["statement"],
                        scope=scope,
                        confidence=float(row["confidence"]),
                        exceptions=dict(row["exceptions"] or {}),
                        source_evidence_cids=_bytes_list_to_cids(row["source_evidence_cids"]),
                        valid_from=row["valid_from"],
                        valid_to=row["valid_to"],
                        status=row["status"],
                        id=key,
                    )
        return model

    def _load_learning_from_tables(self, learning: LearningSystem, *, connection=None) -> LearningSystem:
        with (nullcontext(connection) if connection is not None else self._session()) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur)
                learning.trajectories, learning.lessons, learning.procedures = legacy_learning_from_tables(
                    cur, self.db_tenant_id, self.tenant_id, lock=True).values()
        return learning

    def _load_gate_cases_from_tables(self) -> list[RegressionCase]:
        with self._session() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur)
                cur.execute(
                    "SELECT * FROM eval_cases WHERE tenant_id = %s AND origin = 'runtime_state'",
                    (self.db_tenant_id,),
                )
                return [gate_case_from_row(row) for row in cur.fetchall()]

    def _mirror_user_model(self, cur, merged: dict, current: dict | None) -> None:
        """Update only changed records. Earlier saves may have embedded or erased other rows."""
        def changes(group, key):
            old = {r[key]: r for r in (current or {}).get(group, [])}
            rows = {r[key]: r for r in merged.get(group, [])}
            changed = [r for k, r in rows.items() if old.get(k) != r]
            return rows, changed, current is None or not old.keys() <= rows.keys()

        columns = self._preference_columns
        entries, changed, dropped = changes("entries", "id")
        if dropped:
            # The restricted app role can tombstone entries but cannot delete them.
            clear = "".join(f", {name} = NULL" for name in ("embedding", "embedding_space", "external_user_id")
                            if name in columns)
            cur.execute(
                "UPDATE preferences SET status = 'retracted', valid_to = now(), source_evidence_cids = '{}', "
                "statement = '[erased]', scope = '{}'::jsonb, exceptions = '{}'::jsonb " + clear +
                " WHERE tenant_id = %s AND scope ? '_mnemosyne_runtime' AND NOT (id = ANY(%s::uuid[]))",
                (self.db_tenant_id, list(entries)),
            )
        if changed:
            def values(row):
                entry = UserModelEntry.from_dict(row)
                runtime = {"id": entry.id, "kind": entry.kind.value, "user_id": entry.user_id}
                return (
                    entry.id, self.db_tenant_id, _stable_uuid("user", entry.user_id), _preference_category(entry),
                    entry.statement, self._jsonb({**entry.scope, "_mnemosyne_runtime": runtime}), entry.confidence,
                    entry.kind != UserMemoryKind.INFERRED_PREFERENCE, self._jsonb(entry.exceptions),
                    _cid_list_to_bytes(entry.source_evidence_cids), entry.valid_from, entry.valid_to, entry.status,
                    *((entry.user_id,) if "external_user_id" in columns else ()),
                )

            cur.executemany(_preference_insert(columns, mirror=True), map(values, changed))
            if cur.rowcount != len(changed):
                raise ValueError("preference id belongs to another owner")

        profiles, changed, dropped = changes("latent_profiles", "user_id")
        if dropped:
            cur.execute(
                "UPDATE user_latent SET embedding = NULL, summary = NULL, updated_at = now() "
                "WHERE tenant_id = %s AND NOT (user_id = ANY(%s::uuid[])) "
                "AND (summary IS NOT NULL OR embedding IS NOT NULL)",
                (self.db_tenant_id, [_stable_uuid("user", key) for key in profiles]),
            )
        if changed:
            cur.executemany(
                """INSERT INTO user_latent(tenant_id, user_id, embedding, summary, updated_at)
                   VALUES (%s, %s, %s::vector, %s, %s)
                   ON CONFLICT (tenant_id, user_id) DO UPDATE SET embedding = EXCLUDED.embedding,
                     summary = EXCLUDED.summary, updated_at = EXCLUDED.updated_at""",
                ((self.db_tenant_id, _stable_uuid("user", p.user_id),
                  _vector_literal(p.embedding) if len(p.embedding) == 1024 else None, p.summary, p.updated_at)
                 for p in map(LatentUserProfile.from_dict, changed)),
            )


def legacy_learning_from_tables(cur: Any, db_tenant_id: Any, tenant_id: str, *, lock: bool = False) -> dict[str, dict]:
    """One tenant's pre-payload ``trajectories``/``lessons``/``procedures`` rows (dict_row cursor) as learning objects."""
    lock_clause = " FOR UPDATE" if lock else ""

    def rows(table: str) -> list[dict[str, Any]]:
        cur.execute(f"SELECT * FROM {table} WHERE tenant_id = %s{lock_clause}", (db_tenant_id,))
        return cur.fetchall()

    return {
        "trajectories": {
            str(row["id"]): Trajectory(
                id=str(row["id"]),
                tenant_id=tenant_id,
                user_id=str(row["user_id"]),
                session_id=str(row["session_id"]),
                task=row["task"],
                steps=list(row["steps"] or []),
                outcome=row["outcome"],
                reward=float(row["reward"] or 0.0),
                memory_version=bytes(row["memory_version"] or b"").decode("utf-8"),
                created_at=row["created_at"],
            )
            for row in rows("trajectories")
        },
        "lessons": {
            str(row["id"]): Lesson(
                id=str(row["id"]),
                tenant_id=tenant_id,
                lesson_type=row["lesson_type"],
                failure_signature=row["failure_signature"] or "",
                content=row["content"],
                votes=row["votes"],
                status=row["status"],
            )
            for row in rows("lessons")
        },
        "procedures": {
            str(row["id"]): Procedure(
                id=str(row["id"]),
                tenant_id=tenant_id,
                kind=row["kind"],
                name=row["name"],
                body=row["body"],
                signature=dict(row["signature"] or {}),
                status=row["status"],
                success_rate=float(row["success_rate"]) if row["success_rate"] is not None else None,
                n_trials=row["n_trials"],
            )
            for row in rows("procedures")
        },
    }


def gate_case_from_row(row: dict[str, Any]) -> RegressionCase:
    """A gate case from its ``eval_cases`` mirror row (read when no ``gate_cases`` payload was saved)."""
    expected = dict(row["expected"] or {})
    return RegressionCase(
        id=str(expected.get("case_id") or row["id"]),
        signature=row["signature"],
        query=row["query"],
        expected_substring=expected.get("expected_substring", ""),
        tier=row["tier"],
        protected=row["protected"],
        origin=expected.get("case_origin", "curated"),
        mode=expected.get("case_mode", "active"),
    )


def _preference_category(entry: UserModelEntry) -> str:
    scoped = str(entry.scope.get("category", "")).lower()
    if scoped in _PREFERENCE_CATEGORIES:
        return scoped
    if entry.kind == UserMemoryKind.HARD_INSTRUCTION:
        return "constraint"
    if entry.kind == UserMemoryKind.IDENTITY:
        return "domain"
    if entry.kind == UserMemoryKind.TEMPORARY_STATE:
        return "domain"
    return "workflow"
