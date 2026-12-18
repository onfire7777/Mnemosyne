from __future__ import annotations

import os
import json
import subprocess
import sys
from datetime import UTC, datetime
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import pytest

from tests.http_support import serving

from mnemosyne.consolidation import (
    CONSOLIDATE_EVIDENCE_JOB,
    CommandCandidateExtractor,
    CommandEntityResolver,
    CommandEvidenceSummarizer,
    ConsolidationWorker,
)
from mnemosyne.gate import RegressionCase
from mnemosyne.ingestion import IngestRequest, IngestionPipeline
from mnemosyne.jobs import (
    CALIBRATE_JOB,
    EVAL_SUITE_JOB,
    LIFECYCLE_SWEEP_JOB,
    OBSERVABILITY_SNAPSHOT_JOB,
    PROJECTION_RECOMPUTE_JOB,
    RuntimeJobHandlers,
)
from mnemosyne.media import MEDIA_EXTRACT_JOB, MediaExtractionResult
from mnemosyne.mcp_server import MnemosyneMcpServer
from mnemosyne.models import Assertion, Evidence, Preference, Relation
from mnemosyne.postgres_engine import PostgresEngine, _cid_to_bytes, _stable_uuid, _vector_literal
from mnemosyne.queue import InProcessQueue, PostgresQueue, QueueWorker
from mnemosyne.runtime_state import RuntimeState
from mnemosyne.storage import LocalObjectStore
from mnemosyne.command_line import join_command
from tests.records import seed_assertion, seed_evidence, seed_relation


psycopg = pytest.importorskip("psycopg")


def live_dsn() -> str:
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
    return dsn


def test_postgres_pool_resets_session_gucs_and_roles(monkeypatch) -> None:
    """A new lease on the same backend must still be a single transaction."""
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_TEST_DSN") or live_dsn()
    monkeypatch.setenv("MNEMOSYNE_PG_CONN_REUSE", "1")
    with PostgresEngine(dsn, require_safe_role=True) as engine:
        with engine.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid(), current_user")
            owner = cur.fetchone()
            cur.execute("SET mnemosyne.test_leak_check = 'should_not_leak'")
            cur.execute("SELECT pg_has_role(current_user, oid, 'MEMBER') FROM pg_roles WHERE rolname='mnemosyne_app'")
            if cur.fetchone() == (True,):
                cur.execute("SET ROLE mnemosyne_app")
            conn.commit()
            cur.connection.autocommit = True
            cur.connection.read_only = cur.connection.deferrable = True
            cur.connection.isolation_level = psycopg.IsolationLevel.SERIALIZABLE
        with engine.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid(), current_user, current_setting('mnemosyne.test_leak_check', true)")
            pid, user, value = cur.fetchone()
            assert (pid, user) == owner and not value
            assert not conn.autocommit
            assert (conn.read_only, conn.deferrable, conn.isolation_level) == (None, None, None)
            cur.execute("SET LOCAL mnemosyne.test_leak_check = 'same_transaction'")
            cur.execute("SELECT current_setting('mnemosyne.test_leak_check')")
            assert cur.fetchone() == ("same_transaction",)


def run_postgres_cli_raw(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "mnemosyne.cli", "--backend", "postgres", "--postgres-dsn", live_dsn(), *args],
        check=False,
        text=True,
        capture_output=True,
    )


def run_postgres_cli(*args: str) -> dict:
    result = run_postgres_cli_raw(*args)
    result.check_returncode()
    return json.loads(result.stdout)


def fake_command_retrieval_provider(tmp_path: Path, *, source_cid: str | None = None) -> tuple[str, Path]:
    script = tmp_path / "command-retrieval-provider.py"
    state = tmp_path / "command-retrieval-requests.jsonl"
    source_cids = [source_cid] if source_cid else []
    script.write_text(
        "\n".join(
            [
                "#!/usr/bin/env python3",
                "import json, pathlib, sys",
                f"source_cids = {source_cids!r}",
                "state = pathlib.Path(sys.argv[1])",
                "request = json.loads(sys.stdin.read())",
                # Lexical and graph requests can arrive concurrently. Append each once.
                "with state.open('a', encoding='utf-8') as log:",
                "    log.write(json.dumps(request) + '\\n')",
                "role = request.get('role')",
                "if role == 'graph_ppr':",
                "    hit = {'id': 'graph-hit-live', 'kind': 'relation', 'text': 'command graph retrieval reached Apache AGE wrapper', 'score': 0.93, 'channel': 'command_graph_ppr', 'provenance': source_cids, 'metadata': {'source': 'Command graph', 'predicate': 'uses', 'target': 'Apache AGE', 'source_evidence_cids': source_cids}}",
                "else:",
                "    hit = {'id': source_cids[0], 'kind': 'evidence', 'text': 'untrusted adapter preview', 'score': 0.91, 'channel': 'command_lexical', 'metadata': {'source_type': 'command-lexical'}}",
                "print(json.dumps({'hits': [hit]}))",
            ]
        ),
        encoding="utf-8",
     newline="\n")
    script.chmod(0o755)
    return join_command((sys.executable, str(script), str(state))), state


def fake_parametric_command(tmp_path: Path) -> tuple[str, Path]:
    state = tmp_path / "parametric-state.json"
    script = tmp_path / "fake-parametric.py"
    script.write_text(
        "\n".join(
            [
                "from __future__ import annotations",
                "import json, sys",
                "from pathlib import Path",
                "state = Path(sys.argv[1])",
                "action = sys.argv[2]",
                "request = json.load(sys.stdin)",
                "data = json.loads(state.read_text()) if state.exists() else {'calls': []}",
                "data.setdefault('calls', []).append({'action': action, 'tenant_id': request.get('tenant_id'), 'source_ids': request.get('source_ids'), 'protected_suite': request.get('protected_suite'), 'protected_cases': [case.get('id') for case in request.get('protected_cases', [])]})",
                "state.write_text(json.dumps(data, sort_keys=True), encoding='utf-8')",
                "if action == 'propose':",
                "    print(json.dumps({'adapter_kind': 'postgres-command-parametric-adapter', 'artifact_ref': 'provider://' + request['tenant_id'] + '/postgres-adapter', 'metrics': {'source_count': len(request['source_ids']), 'rail_count': len(request['immutable_rails'])}, 'metadata': {'lesson_count': len(request['lessons']), 'procedure_count': len(request['procedures'])}}))",
                "elif action == 'rollback':",
                "    print(json.dumps({'rollback_ref': 'postgres-provider-rollback-' + request['artifact']['id'], 'metrics': {'provider_rolled_back': 1}}))",
                "else:",
                "    print('bad action', file=sys.stderr)",
                "    raise SystemExit(2)",
            ]
        ),
        encoding="utf-8",
     newline="\n")
    return join_command((sys.executable, str(script), str(state))), state


def test_postgres_rejects_unknown_access_policy_keys_live() -> None:
    tenant = f"tenant-policy-live-{uuid4()}"
    user = f"user-policy-live-{uuid4()}"
    policy = {"tenant": tenant, "vendor_flag": True}
    engine = PostgresEngine(live_dsn())

    with pytest.raises(ValueError, match="vendor_flag"):
        seed_evidence(
            engine, tenant, user, "Unknown policy evidence should fail before persistence.",
            source_type="unknown-policy-source", access_policy=policy,
        )
    with pytest.raises(ValueError, match="vendor_flag"):
        seed_assertion(
            engine, tenant, "unknown policy assertion", "has", "unsupported guard",
            user_id=user, access_policy=policy,
        )
    with pytest.raises(ValueError, match="vendor_flag"):
        seed_relation(
            engine, tenant, "unknown policy source", "links_to", "unknown policy target",
            access_policy=policy,
        )
    with pytest.raises(ValueError, match="vendor_flag"):
        engine.add_preference(
            Preference(
                tenant_id=tenant,
                user_id=user,
                category="workflow",
                statement="unknown policy preference",
                access_policy=policy,
            )
        )
    with pytest.raises(ValueError, match="vendor_flag"):
        engine.register_entity(tenant, "Unknown Policy Entity", access_policy=policy)


def test_postgres_assertion_reinforcement_narrows_access_policy_live() -> None:
    tenant = f"tenant-policy-reinforce-live-{uuid4()}"
    user = f"user-policy-reinforce-live-{uuid4()}"
    engine = PostgresEngine(live_dsn())

    first_id = seed_assertion(
        engine, tenant, "postgres policy reinforcement", "has", "same object",
        user_id=user, access_policy={"tenant": tenant},
    )
    second_id = seed_assertion(
        engine, tenant, "postgres policy reinforcement", "has", "same object",
        user_id=user, confidence=0.95, access_policy={"tenant": tenant, "allow_roles": ["consolidator"]},
    )
    exported = next(item for item in engine.export_tenant(tenant)["assertions"] if item["id"] == first_id)

    assert second_id == first_id
    assert exported["access_policy"] == {"tenant": tenant, "allow_roles": ["consolidator"]}


def test_postgres_assertion_structured_field_masking_live() -> None:
    from mnemosyne.retrieval import embedding_space_id

    tenant = f"tenant-policy-redact-live-{uuid4()}"
    subject, value = "postgres structured masking", "MRN 54321"
    raw = f"{subject} stores {value}"
    agent = {"tenant_id": tenant, "branch": "main", "role": "agent"}
    operator = {**agent, "role": "operator"}
    with PostgresEngine(live_dsn()) as engine:
        key = seed_assertion(
            engine, tenant, subject, "stores", value, user_id=f"user-{uuid4()}", status="active", sensitivity=2,
            access_policy={"tenant": tenant, "redact_fields": ["object"], "min_role_for_raw": "operator",
                           "break_glass": True},
        )
        provider = engine.adapters.embedding
        with engine.connect() as conn, conn.cursor() as cur:
            engine._set_tenant(cur, _stable_uuid("tenant", tenant))
            cur.execute("SELECT embedding_partition, embedding_space, embedding = %s::vector FROM assertions WHERE id = %s",
                        (_vector_literal(provider.embed(raw)), key))
            assert cur.fetchone() == ("private", embedding_space_id(provider), True)
        hit, = engine.lexical_search(subject, 5, agent)
        assert hit.id == key and hit.text == f"{subject} stores [REDACTED:object]"
        assert hit.metadata["privacy"]["redaction_mode"] == "structured"
        assert engine.vector_search(raw, 5, agent) == []
        assert engine.vector_search(raw, 5, operator) == []
        match, = engine.vector_search(raw, 5, {**operator, "break_glass": True})
        assert match.id == key and match.channel == "postgres_pgvector" and match.text == raw


def fake_retrieval_provider(*, malformed_embedding: bool = False) -> tuple[ThreadingHTTPServer, str, dict[str, list[dict]]]:
    calls: dict[str, list[dict]] = {"embedding": [], "reranker": []}

    def vector_for(text: str) -> list[float]:
        vector = [0.0] * 1024
        normalized = text.lower()
        if "preferred by http reranker" in normalized:
            vector[0] = 1.0
        elif "baseline evidence" in normalized:
            vector[1] = 1.0
        else:
            vector[0] = 0.8
            vector[1] = 0.2
        return vector

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler uses this method name.
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            authorization = self.headers.get("Authorization")
            if self.path == "/embed":
                calls["embedding"].append({"payload": payload, "authorization": authorization})
                body = {"embedding": [0.0] * 1024} if malformed_embedding else {"data": [{"embedding": vector_for(str(payload.get("input", "")))}]}
            elif self.path == "/rerank":
                documents = payload.get("documents")
                assert isinstance(documents, list)
                calls["reranker"].append({"payload": payload, "authorization": authorization})
                body = {
                    "results": [
                        {
                            "index": index,
                            "relevance_score": 50.0 if "preferred by http reranker" in str(document).lower() else 0.1,
                        }
                        for index, document in enumerate(documents)
                    ]
                }
            else:
                self.send_response(404)
                self.end_headers()
                return
            encoded = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, _format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    return server, f"http://127.0.0.1:{server.server_port}", calls


def test_postgres_queue_lifecycle_and_tenant_isolation_live() -> None:
    tenant = f"tenant-queue-live-{uuid4()}"
    other_tenant = f"tenant-queue-other-{uuid4()}"
    queue = PostgresQueue(live_dsn(), tenant_id=tenant)
    other_queue = PostgresQueue(live_dsn(), tenant_id=other_tenant)

    enqueued = queue.enqueue(
        CALIBRATE_JOB,
        {"tenant_id": tenant, "scores": [0.1, 0.2, 0.3], "target_coverage": 0.9},
        max_attempts=2,
    )
    assert queue.snapshot()["queued"] == 1
    assert other_queue.lease() is None

    leased = queue.lease(CALIBRATE_JOB)
    assert leased is not None
    assert leased.id == enqueued.id
    assert leased.status == "running"
    assert leased.attempts == 1
    leased.result = {"ok": True}
    queue.complete(leased.id)

    assert leased.status == "complete"
    assert queue.jobs == {}  # a finished job leaves the queue; its result stays on the returned job only
    assert queue.snapshot() == {}
    assert other_queue.snapshot() == {}


def test_postgres_queue_leases_debiased_effective_write_priority_live() -> None:
    tenant = f"tenant-queue-debias-live-{uuid4()}"
    queue = PostgresQueue(live_dsn(), tenant_id=tenant)
    raw_only = queue.enqueue("consolidate", {"write_priority": {"score": 0.04}})
    debiased = queue.enqueue("consolidate", {"write_priority": {"score": 0.01, "effective_score": 0.05}})

    first = queue.lease("consolidate")
    second = queue.lease("consolidate")

    assert first is not None and first.id == debiased.id
    assert second is not None and second.id == raw_only.id


def test_postgres_queue_worker_persists_retry_and_dead_failures_live() -> None:
    tenant = f"tenant-queue-failure-{uuid4()}"
    other_tenant = f"tenant-queue-failure-other-{uuid4()}"
    kind = "always-fails"
    queue = PostgresQueue(live_dsn(), tenant_id=tenant)
    other_queue = PostgresQueue(live_dsn(), tenant_id=other_tenant)
    worker = QueueWorker(
        queue,
        {kind: lambda payload: (_ for _ in ()).throw(RuntimeError(f"boom {payload['case']}"))},
    )
    enqueued = queue.enqueue(kind, {"tenant_id": tenant, "case": "retry-dead"}, max_attempts=2)

    first = worker.run_once(kind)
    after_retry = {job.id: job for job in queue.list_jobs()}[enqueued.id]

    assert first is not None
    assert first.id == enqueued.id
    assert first.status == "retry"
    assert after_retry.status == "retry"
    assert after_retry.attempts == 1
    assert after_retry.last_error == "boom retry-dead"
    assert queue.snapshot()["retry"] == 1
    assert other_queue.snapshot() == {}
    assert other_queue.lease(kind) is None

    second = worker.run_once(kind)
    after_dead = {job.id: job for job in queue.list_jobs()}[enqueued.id]

    assert second is not None
    assert second.id == enqueued.id
    assert second.status == "dead"
    assert after_dead.status == "dead"
    assert after_dead.attempts == 2
    assert after_dead.last_error == "boom retry-dead"
    assert queue.snapshot()["dead"] == 1
    assert queue.lease(kind) is None


def test_postgres_runtime_helper_public_paths_live(tmp_path) -> None:
    tenant = f"tenant-runtime-helper-{uuid4()}"
    other_tenant = f"tenant-runtime-helper-other-{uuid4()}"
    branch = f"helper-{uuid4()}"
    dsn = live_dsn()
    engine = PostgresEngine(dsn)

    engine.ensure_tenant_and_branch(tenant, branch=branch, kind="scratch")
    engine.ensure_tenant_and_branch(tenant, branch=branch, kind="scratch")
    matching_branches = [
        row
        for row in engine.export_all()["branches"]
        if row["tenant_id"] == tenant and row["name"] == branch
    ]
    assert len(matching_branches) == 1
    assert matching_branches[0]["kind"] == "scratch"
    assert matching_branches[0]["from_branch"] is None

    queue = PostgresQueue(dsn, tenant_id=tenant)
    other_queue = PostgresQueue(dsn, tenant_id=other_tenant)
    queue.ensure_schema()
    first = queue.enqueue("runtime-helper-a", {"tenant_id": tenant, "order": 1})
    second = queue.enqueue("runtime-helper-b", {"tenant_id": tenant, "order": 2})
    listed = {job.id: job for job in queue.list_jobs()}

    assert set(listed) == {first.id, second.id}
    assert listed[first.id].payload["order"] == 1
    assert listed[second.id].payload["order"] == 2
    assert other_queue.list_jobs() == []

    store_path = tmp_path / "mnemosyne.json"
    runtime_state = RuntimeState.from_store_path(store_path)
    assert runtime_state is not None
    assert runtime_state.path == tmp_path / "mnemosyne.json.runtime.json"
    assert RuntimeState.from_store_path(None) is None


def test_postgres_queue_cli_enqueue_and_drain_live() -> None:
    tenant = f"tenant-queue-cli-{uuid4()}"
    payload = {
        "tenant_id": tenant,
        "scores": [0.2, 0.4, 0.8],
        "target_coverage": 0.9,
        "confidence": 0.35,
        "prediction_set_size": 2,
    }
    enqueued = run_postgres_cli(
        "--queue-backend",
        "postgres",
        "--queue-tenant",
        tenant,
        "queue-enqueue",
        "--kind",
        CALIBRATE_JOB,
        "--payload",
        json.dumps(payload),
    )
    drained = run_postgres_cli(
        "--queue-backend",
        "postgres",
        "--queue-tenant",
        tenant,
        "queue-drain",
        "--kind",
        CALIBRATE_JOB,
        "--limit",
        "1",
    )
    after = run_postgres_cli("--queue-backend", "postgres", "--queue-tenant", tenant, "queue-snapshot")

    assert enqueued["queue"]["queued"] == 1
    assert drained["jobs"][0]["status"] == "complete"
    assert drained["jobs"][0]["result"]["kind"] == "calibrate"
    assert drained["jobs"][0]["result"]["details"]["tenant_id"] == tenant
    assert after["queue"] == {}


def test_postgres_queue_worker_drains_maintenance_handlers_live() -> None:
    tenant = f"tenant-queue-maintenance-{uuid4()}"
    user = f"user-queue-maintenance-{uuid4()}"
    engine = PostgresEngine(live_dsn())
    queue = PostgresQueue(live_dsn(), tenant_id=tenant)
    handlers = RuntimeJobHandlers(engine, queue)
    worker = QueueWorker(queue, handlers.handlers())
    cid = seed_evidence(
        engine, tenant, user, "Postgres queue projection recompute evidence.",
        source_type="live-test", trust_tier=0, access_policy={"tenant": tenant},
    )
    assertion_id = seed_assertion(
        engine, tenant, "Postgres queue maintenance", "covers", "projection recompute",
        user_id=user, confidence=0.9, source_evidence_cids=[cid], trust_tier=0,
        access_policy={"tenant": tenant},
    )

    queue.enqueue(
        CALIBRATE_JOB,
        {
            "tenant_id": tenant,
            "memory_type": "fact",
            "scores": [0.2, 0.4, 0.8],
            "confidence": 0.99,
            "prediction_set_size": 4,
        },
    )
    queue.enqueue(
        LIFECYCLE_SWEEP_JOB,
        {
            "states": [
                {
                    "item_id": "postgres-memory-1",
                    "tier": "verbatim",
                    "salience": 0.01,
                    "importance": 0.0,
                    "access_count": 0,
                    "last_accessed": "2020-01-01T00:00:00Z",
                },
                {
                    "item_id": "postgres-memory-2",
                    "tier": "verbatim",
                    "salience": 0.01,
                    "importance": 0.8,
                    "access_count": 1,
                    "last_accessed": "2025-12-01T00:00:00Z",
                    "must_keep": True,
                    "successful_rehearsals": 1,
                    "next_rehearsal_at": "2025-12-31T00:00:00Z",
                }
            ],
            "now": "2026-01-01T00:00:00Z",
        },
    )
    queue.enqueue(EVAL_SUITE_JOB, {"suite": "seed"})
    queue.enqueue(OBSERVABILITY_SNAPSHOT_JOB, {})
    queue.enqueue(
        PROJECTION_RECOMPUTE_JOB,
        {
            "tenant_id": tenant,
            "user_id": user,
            "branch": "main",
            "changed_evidence_cids": [cid],
            "enqueue_consolidation": False,
        },
    )

    drained = worker.drain(limit=5)
    persisted = {job.kind: job for job in drained}  # results are not stored on the queue row

    assert [job.status for job in drained] == ["complete", "complete", "complete", "complete", "complete"]
    assert queue.snapshot() == {}
    assert persisted[CALIBRATE_JOB].result["details"]["abstain"] is True
    assert persisted[LIFECYCLE_SWEEP_JOB].result["details"]["demoted"] == 1
    assert persisted[LIFECYCLE_SWEEP_JOB].result["details"]["rehearsed"] == 1
    assert persisted[LIFECYCLE_SWEEP_JOB].result["details"]["states"][1]["next_rehearsal_at"] == "2026-01-08T00:00:00+00:00"
    assert persisted[EVAL_SUITE_JOB].result["details"]["passed"] is True
    assert persisted[OBSERVABILITY_SNAPSHOT_JOB].result["details"]["metrics"]["counters"]["observability.snapshots"] == 1
    recompute = persisted[PROJECTION_RECOMPUTE_JOB].result["details"]
    assert recompute["affected_projection_counts"]["assertions"] == 1
    assert recompute["affected_projections"]["assertions"] == [assertion_id]
    assert recompute["queued_consolidation_jobs"] == []
    assert engine.export_tenant(tenant)["calibrations"][0]["memory_type"] == "fact"


class StaticMediaExtractor:
    def __init__(self, text: str):
        self.text = text

    def extract(self, payload: bytes, *, media_type: str, modality: str, metadata: dict):
        return MediaExtractionResult(
            text=self.text,
            sources=["test_extractor"],
            metadata={"media_type": media_type, "modality": modality, "bytes": len(payload)},
        )


def test_postgres_ranks_ordinary_memory_without_losing_explicit_tool_history(monkeypatch):
    tenant = f"operational-{uuid4()}"
    query = "starlite pyxis"
    with PostgresEngine(live_dsn()) as engine:
        checks, ensure = [], engine._ensure_evidence_vector_schema

        def counted(cur, **kw):
            checks.append(kw)
            return ensure(cur, **kw)

        monkeypatch.setattr(engine, "_ensure_evidence_vector_schema", counted)
        with engine.source_transaction(tenant):
            fact = seed_evidence(engine, tenant, "owner", f"{query} lake")
            tools = {seed_evidence(engine, tenant, "owner", query, source_type=kind, actor="tool")
                     for kind in ("learning_tool_result", "learning_host_amendment")}
        writes = len(checks)
        for search in (engine.lexical_search, engine.vector_search):
            filt = {"tenant_id": tenant, "user_id": "owner"}
            ordinary = search(query, 1, {**filt, "_exclude_operational_evidence": True})
            assert [hit.id for hit in ordinary] == [fact]
            history = search(query, 5, {**filt, "include_operational": True})
            assert {hit.id for hit in history} == tools | {fact}
            assert all(hit.provenance == [hit.id] for hit in history)
        assert writes == 1
        assert all(engine.get_evidence(tenant, cid).content == query for cid in tools)


def test_postgres_engine_live_contract_smoke() -> None:
    engine = PostgresEngine(live_dsn())
    tenant = f"tenant-live-{uuid4()}"
    user = "user-live-smoke"

    cid = seed_evidence(
        engine, tenant, user, "Live Postgres contract smoke uses Postgres retrieval.",
        source_type="smoke", trust_tier=0, access_policy={"tenant": tenant},
    )
    evidence = engine.get_evidence(tenant, cid)
    assert evidence is not None
    assert evidence.tenant_id == tenant
    assert evidence.user_id == user
    assert evidence.content.startswith("Live Postgres")

    assertion_id = seed_assertion(
        engine, tenant, "runtime smoke", "uses", "Postgres retrieval",
        user_id=user, source_evidence_cids=[cid], confidence=0.9, status="active", trust_tier=0,
        access_policy={"tenant": tenant},
    )
    result = engine.retrieve("runtime smoke Postgres", tenant)
    filt = {"tenant_id": tenant}
    lexical = engine.lexical_search("runtime smoke Postgres", 5, filt)
    dense = engine.vector_search("runtime smoke Postgres", 5, filt)
    assert any(hit.id == assertion_id and hit.provenance == [cid] for hit in lexical)
    assert any(hit.id == assertion_id and hit.channel == "postgres_pgvector" and hit.provenance == [cid] for hit in dense)
    assert result.explain["channels"]["postgres_lexical"] >= 1
    assert result.explain["channels"]["postgres_dense"] >= 1
    assert result.explain["adapters"]["embedding_dims"] == 1024

    as_of = engine.as_of("runtime smoke", "uses", datetime.now(UTC), tenant_id=tenant)
    assert as_of and as_of[-1].id == assertion_id

    relation_id = seed_relation(
        engine, tenant, "runtime smoke", "uses", "Postgres",
        source_evidence_cids=[cid], access_policy={"tenant": tenant},
    )
    graph = engine.graph_ppr(["runtime smoke"], 5, tenant_id=tenant)
    assert any(hit.id == relation_id and hit.provenance == [cid] for hit in graph)
    assert not engine.graph_ppr(["unrelated"], 5, tenant_id=tenant)
    deep = engine.deep_search("runtime smoke", tenant)
    assert deep.explain["channels"]["postgres_graph_ppr"] >= 1
    engine.branch("candidate-live", tenant_id=tenant)
    branch_result = engine.retrieve("runtime smoke Postgres", tenant, branch="candidate-live")
    assert branch_result.hits
    engine.discard("candidate-live", tenant_id=tenant)

    forgotten = engine.forget(tenant, cid)
    assert forgotten["erased"] is True
    exported = engine.export_tenant(tenant)
    assert exported["tenant_id"] == tenant
    assert exported["assertions"]


def test_postgres_graph_ppr_cache_refresh_materializes_live() -> None:
    engine = PostgresEngine(live_dsn())
    tenant = f"tenant-cached-ppr-live-{uuid4()}"
    user = "user-cached-ppr-live"

    cid = seed_evidence(
        engine, tenant, user, "Live cached PPR evidence links a cache seed to a cache target.",
        source_type="cached-ppr-live", trust_tier=0, access_policy={"tenant": tenant},
    )
    seed = f"live cached ppr seed {uuid4()}"
    relation_id = seed_relation(
        engine, tenant, seed, "points_to", "live cached ppr target",
        source_evidence_cids=[cid], access_policy={"tenant": tenant},
    )

    recursive = engine.graph_ppr([seed], 1, tenant_id=tenant, branch="main")
    refresh = engine.refresh_graph_ppr_cache([seed], 1, tenant_id=tenant, branch="main")

    assert refresh["refreshed"] is True
    assert refresh["hit_count"] == len(recursive) == 1
    assert recursive[0].id == relation_id

    db_tenant_id = _stable_uuid("tenant", tenant)
    with engine.connect() as conn:
        with conn.cursor(row_factory=engine._psycopg.rows.dict_row) as cur:
            engine._set_tenant(cur, db_tenant_id)
            cur.execute(
                """
                SELECT seed_hash, as_of_key, hits
                FROM graph_ppr_cache
                WHERE tenant_id = %s AND branch = %s AND relation_fingerprint = %s
                """,
                (db_tenant_id, "main", refresh["relation_fingerprint"]),
            )
            row = cur.fetchone()
            assert row is not None
            cached_payload = list(row["hits"])
            cached_payload[0].setdefault("metadata", {})["cache_probe"] = "materialized-live"
            cur.execute(
                """
                UPDATE graph_ppr_cache
                SET hits = %s
                WHERE tenant_id = %s AND branch = %s AND seed_hash = %s AND as_of_key = %s
                """,
                (
                    engine._jsonb(cached_payload),
                    db_tenant_id,
                    "main",
                    row["seed_hash"],
                    row["as_of_key"],
                ),
            )

    cached = engine.graph_ppr([seed], 1, tenant_id=tenant, branch="main", use_cache=True)
    default_after_refresh = engine.graph_ppr([seed], 1, tenant_id=tenant, branch="main")

    assert cached[0].metadata["cache_probe"] == "materialized-live"
    assert cached[0].id == default_after_refresh[0].id == relation_id
    assert "cache_probe" not in default_after_refresh[0].metadata

    seed_relation(
        engine, tenant, seed, "points_to_new", "live cached ppr changed target",
        source_evidence_cids=[cid], access_policy={"tenant": tenant},
    )
    after_mutation = engine.graph_ppr([seed], 1, tenant_id=tenant, branch="main", use_cache=True)
    refresh_after_mutation = engine.refresh_graph_ppr_cache([seed], 1, tenant_id=tenant, branch="main")

    assert "cache_probe" not in after_mutation[0].metadata
    assert refresh_after_mutation["relation_fingerprint"] != refresh["relation_fingerprint"]


def test_postgres_projection_reality_monitoring_abstains_live() -> None:
    engine = PostgresEngine(live_dsn())
    tenant = f"tenant-projection-reality-live-{uuid4()}"
    user = "user-projection-reality-live"

    generated = seed_evidence(
        engine, tenant, user, "Synthetic workspace-only support for a projected release code.",
        actor="system", source_type="workspace-reflection", metadata={"reality_class": "self_generated"},
        trust_tier=0, access_policy={"tenant": tenant},
    )
    assertion_id = seed_assertion(
        engine, tenant, "projected release code", "is", "Mirage",
        user_id=user, source_evidence_cids=[generated], confidence=0.95, trust_tier=0,
        access_policy={"tenant": tenant},
    )

    result = engine.retrieve("projected release code Mirage", tenant)
    assertion_hit = next(hit for hit in result.hits if hit.id == assertion_id)
    exported = engine.export_tenant(tenant)
    assertion = next(item for item in exported["assertions"] if item["id"] == assertion_id)

    assert assertion["calibration"]["reality_monitoring"]["reality_class"] == "self_generated"
    assert assertion_hit.metadata["reality_class"] == "self_generated"
    assert assertion_hit.metadata["reality_monitoring"]["source"] == "g1_projection_reality_monitoring"
    assert result.abstained is True
    assert result.explain["reality_monitoring"]["ungrounded_only"] is True

    grounded = seed_evidence(
        engine, tenant, user, "Operator note confirms the grounded release code projection.",
        source_type="operator-note", metadata={"reality_class": "grounded"}, trust_tier=0,
        access_policy={"tenant": tenant},
    )
    mixed_assertion_id = seed_assertion(
        engine, tenant, "grounded release code", "is", "Atlas",
        user_id=user, source_evidence_cids=[generated, grounded], confidence=0.95, trust_tier=0,
        access_policy={"tenant": tenant},
    )
    mixed = engine.retrieve("grounded release code Atlas", tenant)
    mixed_hit = next(hit for hit in mixed.hits if hit.id == mixed_assertion_id)

    assert mixed_hit.metadata["reality_class"] == "grounded"
    assert mixed_hit.metadata["reality_monitoring"]["mixed"] is True
    assert mixed.explain["reality_monitoring"]["ungrounded_only"] is False


def test_postgres_legacy_evidence_reality_classification_abstains_live() -> None:
    engine = PostgresEngine(live_dsn())
    tenant = f"tenant-legacy-evidence-reality-live-{uuid4()}"
    user = "user-legacy-evidence-reality-live"
    cid = seed_evidence(
        engine, tenant, user, "Legacy metadata-free workspace-only evidence names launch codename Nadir.",
        actor="system", source_type="workspace-reflection", trust_tier=0,
        access_policy={"tenant": tenant},
    )
    db_tenant_id = str(_stable_uuid("tenant", tenant))
    with engine.connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE evidence SET metadata = '{}'::jsonb WHERE tenant_id = %s AND cid = %s",
                (db_tenant_id, _cid_to_bytes(cid)),
            )

    result = engine.retrieve("launch codename Nadir", tenant)
    hit = next(item for item in result.hits if item.id == cid)

    assert hit.metadata["reality_class"] == "self_generated"
    assert result.abstained is True
    assert result.explain["reality_monitoring"]["classes"]["self_generated"] >= 1
    assert result.explain["reality_monitoring"]["ungrounded_only"] is True


def test_postgres_legacy_projection_reality_monitoring_abstains_live() -> None:
    engine = PostgresEngine(live_dsn())
    tenant = f"tenant-legacy-projection-reality-live-{uuid4()}"
    user = "user-legacy-projection-reality-live"
    assertion_id = seed_assertion(
        engine, tenant, "legacy projection", "is", "Unclassified",
        user_id=user, source_evidence_cids=[], confidence=0.92, trust_tier=0,
        access_policy={"tenant": tenant},
    )
    db_tenant_id = str(_stable_uuid("tenant", tenant))
    with engine.connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE assertions SET calibration = %s WHERE tenant_id = %s AND id = %s",
                (engine._jsonb({}), db_tenant_id, assertion_id),
            )

    result = engine.retrieve("legacy projection Unclassified", tenant)
    assertion_hit = next(hit for hit in result.hits if hit.id == assertion_id)

    assert assertion_hit.metadata["reality_class"] == "unknown"
    assert result.abstained is True
    assert result.explain["reality_monitoring"]["classes"]["unknown"] >= 1
    assert assertion_id in result.explain["reality_monitoring"]["risky_hit_ids"]
    assert result.explain["reality_monitoring"]["ungrounded_only"] is True


def test_postgres_evidence_vector_search_uses_stored_pgvector_live() -> None:
    engine = PostgresEngine(live_dsn())
    tenant = f"tenant-evidence-vector-{uuid4()}"
    user = "user-evidence-vector"
    cid = seed_evidence(
        engine, tenant, user, "Evidence stored pgvector contract uses a durable basalt marker.",
        source_type="vector-contract", trust_tier=0, sensitivity=0, access_policy={"tenant": tenant},
    )

    db_tenant_id = _stable_uuid("tenant", tenant)
    with engine.connect() as conn:
        with conn.cursor() as cur:
            engine._set_tenant(cur, db_tenant_id)  # noqa: SLF001 - live RLS contract assertion.
            cur.execute(
                """
                SELECT embedding IS NOT NULL
                FROM evidence
                WHERE tenant_id = %s AND branch = 'main' AND cid = %s
                """,
                (db_tenant_id, _cid_to_bytes(cid)),
            )
            assert cur.fetchone()[0] is True

    hits = engine.vector_search(
        "durable basalt stored pgvector",
        5,
        {"tenant_id": tenant, "branch": "main"},
    )
    evidence_hit = next(hit for hit in hits if hit.kind == "evidence" and hit.id == cid)
    assert evidence_hit.channel == "postgres_pgvector"
    assert evidence_hit.metadata["stored_embedding"] is True
    assert evidence_hit.metadata["source_table"] == "evidence"


def test_postgres_vector_schema_reconciles_sensitive_legacy_public_embeddings_live() -> None:
    # Simulate legacy writers and interrupted migrations in both vector tables.
    tenant = f"tenant-legacy-vector-{uuid4()}"
    db_tenant, user = _stable_uuid("tenant", tenant), _stable_uuid("user", "legacy")
    vector = _vector_literal([0.25] * 1024)
    cases = {
        # (original partition, sensitivity, policy, expected partition)
        "permitted": ("public", 0, {}, "public"),
        "sensitive": ("public", 3, {"data_class": "pii"}, "private"),
        "classified": ("public", 0, {"data_class": "health"}, "private"),
        "private": ("private", 0, {}, "private"),
        "disabled": ("none", 0, {}, "none"),
        "blocked": ("private", 2, {"embed_ok": False}, "none"),
        "hold": ("public", 0, {"hold": True}, "none"),
        "restricted": ("public", 0, {"restricted": True}, "none"),
        "unknown": ("public", 0, {"unknown": True}, "none"),
        "s4": ("private", 4, {}, "none"),
        "inactive": ("public", 0, {}, "none"),
    }
    with PostgresEngine(live_dsn()) as engine:
        engine.ensure_tenant_and_branch(tenant, "main")
        with engine.connect() as conn, conn.cursor() as cur:
            engine._set_tenant(cur, db_tenant)
            for table, text, extra, values in (
                ("evidence", "content", "actor, source_type, cid, erased",
                 "'user', 'chat', sha256(convert_to(%s, 'UTF8')), %s = 'inactive'"),
                ("assertions", "subject", "predicate, object, confidence, status",
                 "'is', %s, 0.9, CASE WHEN %s = 'inactive' THEN 'retracted' ELSE 'active' END"),
            ):
                cur.executemany(
                    f"INSERT INTO {table}(tenant_id, user_id, {text}, embedding, embedding_partition, "
                    f"sensitivity, access_policy, {extra}) VALUES (%s, %s, %s, %s::vector, %s, %s, %s, {values})",
                    [(db_tenant, user, key, vector, part, level, json.dumps(policy), key, key)
                     for key, (part, level, policy, _) in cases.items()],
                )
            for _ in range(2):  # A second repair must never promote an explicit opt-out.
                engine._ensure_evidence_vector_schema(cur)
                for table, text in (("evidence", "content"), ("assertions", "subject")):
                    cur.execute(
                        f"SELECT {text}, embedding_partition, embedding = %s::vector "
                        f"FROM {table} WHERE tenant_id = %s", (vector, db_tenant),
                    )
                    assert {key: (part, matches) for key, part, matches in cur.fetchall()} == {
                        key: (part, None if part == "none" else True)
                        for key, (*_, part) in cases.items()
                    }


def test_postgres_evidence_vector_search_keeps_null_embedding_fallback_live() -> None:
    engine = PostgresEngine(live_dsn())
    tenant = f"tenant-evidence-fallback-{uuid4()}"
    user = "user-evidence-fallback"
    cid = seed_evidence(
        engine, tenant, user, "Legacy null embedding fallback keeps the quartz marker searchable.",
        source_type="vector-fallback-contract", trust_tier=0, sensitivity=0,
        access_policy={"tenant": tenant},
    )

    db_tenant_id = _stable_uuid("tenant", tenant)
    with engine.connect() as conn:
        with conn.cursor() as cur:
            engine._set_tenant(cur, db_tenant_id)  # noqa: SLF001 - live legacy-row simulation.
            cur.execute(
                """
                UPDATE evidence
                SET embedding = NULL
                WHERE tenant_id = %s AND branch = 'main' AND cid = %s
                """,
                (db_tenant_id, _cid_to_bytes(cid)),
            )

    hits = engine.vector_search(
        "quartz legacy fallback",
        5,
        {"tenant_id": tenant, "branch": "main"},
    )
    evidence_hit = next(hit for hit in hits if hit.kind == "evidence" and hit.id == cid)
    assert evidence_hit.channel == "postgres_dense_fallback"
    assert evidence_hit.metadata["stored_embedding"] is False
    assert evidence_hit.metadata["source_table"] == "evidence"


def test_postgres_mcp_runtime_state_persists_profile_learning_and_command_parametric_live(tmp_path: Path) -> None:
    tenant = f"tenant-runtime-state-{uuid4()}"
    user = "user-runtime-state"
    dsn = live_dsn()
    command, provider_state = fake_parametric_command(tmp_path)
    artifact_store = tmp_path / "parametric-artifacts"
    server = MnemosyneMcpServer(
        backend="postgres",
        postgres_dsn=dsn,
        stateless=True,
        queue_tenant=tenant,
        parametric_provider="command",
        parametric_command=command,
        parametric_adapter_kind="postgres-command-parametric-adapter",
        parametric_artifact_store=artifact_store,
    )

    server.call_tool(
        "profile_add",
        {
            "tenant_id": tenant,
            "user_id": user,
            "kind": "explicit_preference",
            "statement": "Prefer Postgres-backed runtime state for MCP tools.",
            "scope": {"category": "workflow"},
        },
    )
    trajectory = server.call_tool(
        "trajectory_record",
        {
            "tenant_id": tenant,
            "user_id": user,
            "session_id": "session-runtime-state",
            "task": "Postgres runtime state parity",
            "steps": [{"name": "persist", "status": "failed", "error": "runtime state dropped"}],
            "outcome": "failure",
            "reward": -1.0,
            "memory_version": "v-runtime-state",
        },
    )

    reloaded = MnemosyneMcpServer(
        backend="postgres",
        postgres_dsn=dsn,
        stateless=True,
        queue_tenant=tenant,
        parametric_provider="command",
        parametric_command=command,
        parametric_adapter_kind="postgres-command-parametric-adapter",
        parametric_artifact_store=artifact_store,
    )
    profile = reloaded.call_tool(
        "profile_context",
        {"tenant_id": tenant, "user_id": user, "scope": {"category": "workflow"}},
    )
    lesson = reloaded.call_tool("lesson_propose", {"trajectory_id": trajectory["id"]})
    procedure = reloaded.call_tool("procedure_propose", {"lesson_id": lesson["id"]})
    reloaded.call_tool(
        "procedure_validate",
        {"procedure_id": procedure["id"], "role": "operator", "source_trust_tier": 0},
    )
    PostgresEngine(dsn).append_evidence(
        Evidence(
            tenant_id=tenant,
            user_id=user,
            actor="user",
            source_type="grounded-gate-fixture",
            content="runtime state dropped verify with tools",
            metadata={"reality_class": "grounded"},
            trust_tier=0,
            access_policy={"tenant": tenant},
        )
    )
    reloaded.call_tool(
        "lesson_promote",
        {
            "lesson_id": lesson["id"],
            "cases": [
                {
                    "id": "postgres-parametric-provider-case",
                    "signature": "Postgres runtime state parity",
                    "query": "runtime state dropped verify with tools",
                    "expected_substring": "verify with tools",
                    "protected": True,
                }
            ],
            "role": "operator",
            "source_trust_tier": 0,
        },
    )
    unverified = reloaded.call_tool("parametric_propose", {"tenant_id": tenant, "role": "operator", "source_trust_tier": 0})
    assert unverified["source_ids"] == []
    assert unverified["metrics"].get("provider_invoked", 0.0) == 0.0

    # The failed historical episode remains ineligible. Operator-curated
    # transport records exercise the command provider and native persistence.
    from mnemosyne.experience.writer import LearningWriter
    from mnemosyne.learning import LearningSystem, Lesson, Procedure
    from mnemosyne.postgres_runtime_state import PostgresRuntimeState

    learning_engine = PostgresEngine(dsn)
    learning = LearningSystem(learning_engine)
    curated_lesson = Lesson(
        tenant, "corrective", "postgres-runtime-state", "Verify runtime state with tools.",
        status="active", origin="curated",
    )
    curated_procedure = Procedure(
        tenant, "checklist", "postgres-runtime-state", "Reload and verify runtime state.", {},
        status="validated", origin="curated",
    )
    learning.import_legacy({"lessons": [curated_lesson.to_dict()],
                            "procedures": [curated_procedure.to_dict()]}, [tenant])
    PostgresRuntimeState(dsn, tenant_id=tenant).save_learning(learning)
    artifact = reloaded.call_tool("parametric_propose", {"tenant_id": tenant, "role": "operator", "source_trust_tier": 0})
    evaluated = reloaded.call_tool(
        "parametric_evaluate",
        {"artifact_uri": artifact["artifact_uri"], "role": "operator", "source_trust_tier": 0},
    )
    rolled_back = reloaded.call_tool(
        "parametric_rollback",
        {
            "artifact_uri": artifact["artifact_uri"],
            "reason": "Postgres command provider rollback smoke",
            "role": "operator",
            "source_trust_tier": 0,
        },
    )
    provider_calls = json.loads(provider_state.read_text(encoding="utf-8"))["calls"]

    assert profile["authoritative"][0]["statement"] == "Prefer Postgres-backed runtime state for MCP tools."
    assert lesson["tenant_id"] == tenant
    assert procedure["tenant_id"] == tenant
    assert artifact["adapter_kind"] == "postgres-command-parametric-adapter"
    assert artifact["metrics"]["provider_invoked"] == 1.0
    assert artifact["metrics"]["source_count"] == 2.0
    assert evaluated["promoted"] is False
    assert evaluated["protected_suite"]["source"] == "synthetic"
    assert evaluated["protected_suite"]["gating"] is False
    assert rolled_back["rollback_ref"] == f"postgres-provider-rollback-{artifact['id']}"
    assert rolled_back["protected_suite"]["source"] == "synthetic"
    assert rolled_back["protected_suite"]["gating"] is False
    assert rolled_back["rollback"]["rollback_verified"] is False
    assert [call["action"] for call in provider_calls] == ["propose", "rollback"]
    assert provider_calls[0]["tenant_id"] == tenant
    assert provider_calls[0]["source_ids"] == [curated_lesson.id, curated_procedure.id]
    assert provider_calls[-1]["protected_cases"] == ["parametric-protected-0"]

    engine = PostgresEngine(dsn)
    db_tenant_id = _stable_uuid("tenant", tenant)
    with engine.connect() as conn:
        with conn.cursor() as cur:
            engine._set_tenant(cur, db_tenant_id)  # noqa: SLF001 - live RLS mirror assertion.
            cur.execute(
                """
                SELECT
                  (SELECT count(*) FROM runtime_state WHERE tenant_id = %s AND key IN ('user_model', 'learning')),
                  (SELECT count(*) FROM preferences WHERE tenant_id = %s),
                  (SELECT count(*) FROM trajectories WHERE tenant_id = %s),
                  (SELECT count(*) FROM lessons WHERE tenant_id = %s),
                  (SELECT count(*) FROM procedures WHERE tenant_id = %s)
                """,
                (db_tenant_id, db_tenant_id, db_tenant_id, db_tenant_id, db_tenant_id),
            )
            runtime_rows, preferences, trajectories, lessons, procedures = cur.fetchone()

    assert runtime_rows == 2
    assert preferences == 1
    assert trajectories == lessons == procedures == 0
    native = LearningWriter(engine).read(tenant)
    assert trajectory["id"] in native["episodes"]
    assert {lesson["id"], procedure["id"], curated_lesson.id, curated_procedure.id} <= native["artifacts"].keys()
    assert not native["artifacts"][lesson["id"]].get("gate_passed")
    assert not native["artifacts"][procedure["id"]].get("gate_passed")


def test_postgres_local_rank_fallback_uses_policy_sensitivity_live() -> None:
    engine = PostgresEngine(live_dsn())
    tenant = f"tenant-fallback-sensitivity-{uuid4()}"
    user = "user-fallback-sensitivity"
    visible = seed_evidence(
        engine, tenant, user, "Fallback sensitivity contract visible token.",
        source_type="fallback", trust_tier=0, sensitivity=0, access_policy={"tenant": tenant},
    )
    hidden = seed_evidence(
        engine, tenant, user, "Fallback sensitivity contract hidden token.",
        source_type="fallback", trust_tier=0, sensitivity=2, access_policy={"tenant": tenant},
    )

    default_hits = engine._local_rank(  # noqa: SLF001 - direct regression for fallback filter semantics.
        "fallback sensitivity contract",
        10,
        {"tenant_id": tenant, "branch": "main"},
        channel="fallback-regression",
    )
    override_hits = engine._local_rank(  # noqa: SLF001 - direct regression for fallback filter semantics.
        "fallback sensitivity contract",
        10,
        {"tenant_id": tenant, "branch": "main", "role": "agent", "max_sensitivity": 2},
        channel="fallback-regression",
    )

    assert visible in {hit.id for hit in default_hits}
    assert hidden not in {hit.id for hit in default_hits}
    assert hidden in {hit.id for hit in override_hits}


def test_postgres_ingestion_enforces_residency_transfer_policy_live(tmp_path: Path) -> None:
    tenant = f"tenant-residency-live-{uuid4()}"
    user = "user-residency-live"
    dsn = live_dsn()
    required_pipeline = IngestionPipeline(
        PostgresEngine(dsn),
        LocalObjectStore(tmp_path / "required-objects"),
        allowed_residencies=("eu",),
        require_runtime_residency=True,
    )
    with pytest.raises(ValueError, match="runtime residency is required"):
        required_pipeline.ingest(
            IngestRequest(
                tenant_id=tenant,
                user_id=user,
                actor="user",
                source_type="postgres-live",
                content="EU live Postgres data needs an explicit processing residency.",
                metadata={"residency": "eu"},
                trust_tier=0,
            )
        )

    denied_pipeline = IngestionPipeline(
        PostgresEngine(dsn),
        LocalObjectStore(tmp_path / "denied-objects"),
        allowed_residencies=("eu", "us"),
        runtime_residency="us",
    )
    with pytest.raises(ValueError, match="cross-region residency transfer"):
        denied_pipeline.ingest(
            IngestRequest(
                tenant_id=tenant,
                user_id=user,
                actor="user",
                source_type="postgres-live",
                content="EU live Postgres data cannot process in US without transfer policy.",
                metadata={"residency": "eu"},
                trust_tier=0,
            )
        )

    engine = PostgresEngine(dsn)
    allowed_pipeline = IngestionPipeline(
        engine,
        LocalObjectStore(tmp_path / "allowed-objects"),
        allowed_residencies=("eu", "us"),
        runtime_residency="us",
        allowed_residency_transfers=("eu->us",),
    )
    accepted = allowed_pipeline.ingest(
        IngestRequest(
            tenant_id=tenant,
            user_id=user,
            actor="user",
            source_type="postgres-live",
            content="EU live Postgres data can process in US with explicit transfer policy.",
            metadata={"residency": "eu"},
            trust_tier=0,
        )
    )
    exported = engine.export_tenant(tenant)
    evidence = next(item for item in exported["evidence"] if item["cid"] == accepted.cid)

    assert evidence["access_policy"]["runtime_residency"] == "us"
    assert evidence["access_policy"]["cross_region_transfer"] is True
    assert evidence["metadata"]["privacy"]["allowed_residency_transfers"] == ["eu->us"]


def test_postgres_engine_live_shared_contract_parity() -> None:
    engine = PostgresEngine(live_dsn())
    tenant = f"tenant-contract-live-{uuid4()}"
    other_tenant = f"tenant-contract-other-{uuid4()}"
    user = "user-live-contract"

    cid = seed_evidence(
        engine, tenant, user, "Live contract status moved from draft to shipped.",
        source_type="contract", trust_tier=0, access_policy={"tenant": tenant},
    )
    first_id = seed_assertion(
        engine, tenant, "live contract status", "is", "draft",
        user_id=user, source_evidence_cids=[cid], valid_from=datetime(2026, 1, 1, tzinfo=UTC),
        trust_tier=0, access_policy={"tenant": tenant},
    )
    second_id = seed_assertion(
        engine, tenant, "live contract status", "is", "shipped",
        user_id=user, source_evidence_cids=[cid], valid_from=datetime(2026, 2, 1, tzinfo=UTC),
        trust_tier=0, access_policy={"tenant": tenant},
    )

    jan = engine.as_of("live contract status", "is", datetime(2026, 1, 15, tzinfo=UTC), tenant_id=tenant)
    feb = engine.as_of("live contract status", "is", datetime(2026, 2, 15, tzinfo=UTC), tenant_id=tenant)
    by_id = {item["id"]: item for item in engine.export_tenant(tenant)["assertions"]}
    isolated = engine.retrieve("live contract status shipped", other_tenant)

    branch = f"candidate-contract-{uuid4()}"
    engine.branch(branch, tenant_id=tenant)
    branch_id = engine.upsert_assertion(
        Assertion(
            tenant_id=tenant,
            user_id=user,
            subject="branch-only parity",
            predicate="proves",
            object="tenant scoped merge",
            trust_tier=0,
            access_policy={"tenant": tenant},
        ),
        branch=branch,
    )
    relation_id = engine.add_relation(
        Relation(tenant, "branch-only parity", "proves", "tenant scoped merge", source_evidence_cids=[cid]),
        branch=branch,
    )
    main_before = engine.retrieve("branch-only parity live contract status", tenant)
    branch_result = engine.retrieve("branch-only parity", tenant, branch=branch)
    merge_report = engine.merge(branch, tenant_id=tenant)
    main_after = engine.retrieve("branch-only parity", tenant)
    snapshot = engine.export_tenant(tenant)
    assert any(row["branch"] == branch and row["id"] == branch_id for row in snapshot["assertions"])
    merged_relations = {row["branch"]: row for row in snapshot["relations"] if row["source"] == "branch-only parity"}
    assert merged_relations[branch]["id"] == relation_id
    assert merged_relations["main"]["id"] != relation_id
    assert merged_relations["main"]["source_evidence_cids"] == [cid]
    merged_clones = [
        item
        for item in snapshot["assertions"]
        if item["branch"] == "main" and item["subject"] == "branch-only parity"
    ]
    engine.discard(branch, tenant_id=tenant)

    assert jan[-1].id == first_id
    assert feb[-1].id == second_id
    assert by_id[first_id]["status"] == "superseded"
    assert by_id[first_id]["superseded_by"] == second_id
    assert by_id[second_id]["status"] == "active"
    assert not isolated.hits
    before_ids = {hit.id for hit in main_before.hits}
    assert branch_id not in before_ids and (second_id in before_ids or cid in before_ids)
    assert any(hit.id == branch_id for hit in branch_result.hits)
    assert merge_report.assertions_added >= 1
    # Merge replays a clone into main (the source branch keeps its row), so the
    # merged assertion is retrievable on main under its deterministic clone id.
    assert len(merged_clones) == 1
    assert merged_clones[0]["id"] != branch_id
    assert any(hit.id == merged_clones[0]["id"] for hit in main_after.hits)


def test_postgres_cli_backend_live_smoke() -> None:
    tenant = f"tenant-cli-live-{uuid4()}"
    user = "user-cli-live"

    captured = run_postgres_cli(
        "capture",
        "--tenant",
        tenant,
        "--user",
        user,
        "--source-type",
        "cli-live",
        "--content",
        "The CLI backend can use live Postgres retrieval.",
        "--trust-tier",
        "0",
    )
    asserted = run_postgres_cli(
        "assert",
        "--tenant",
        tenant,
        "--user",
        user,
        "--subject",
        "CLI backend",
        "--predicate",
        "uses",
        "--object",
        "live Postgres retrieval",
        "--evidence-cid",
        captured["cid"],
        "--confidence",
        "0.9",
        "--trust-tier",
        "0",
    )
    run_postgres_cli(
        "relation",
        "--tenant",
        tenant,
        "--source",
        "CLI backend",
        "--predicate",
        "uses",
        "--target",
        "Postgres",
        "--evidence-cid",
        captured["cid"],
    )
    run_postgres_cli(
        "preference",
        "--tenant",
        tenant,
        "--user",
        user,
        "--category",
        "tooling",
        "--statement",
        "Prefer CLI-first memory workflows.",
        "--explicit",
    )

    search = run_postgres_cli("search", "--tenant", tenant, "--user", user, "--query", "CLI backend Postgres retrieval")
    deep = run_postgres_cli("deep-search", "--tenant", tenant, "--user", user, "--query", "CLI backend")
    exported = run_postgres_cli("export", "--tenant", tenant, "--user", user)
    run_postgres_cli(
        "branch",
        "--tenant",
        tenant,
        "--name",
        "cli-candidate",
        "--role",
        "operator",
        "--source-trust-tier",
        "0",
    )
    branch_search = run_postgres_cli(
        "search", "--tenant", tenant, "--user", user, "--branch", "cli-candidate", "--query", "CLI backend Postgres"
    )
    run_postgres_cli(
        "discard",
        "--tenant",
        tenant,
        "--branch",
        "cli-candidate",
        "--role",
        "operator",
        "--source-trust-tier",
        "0",
    )
    legal = run_postgres_cli(
        "capture",
        "--tenant",
        tenant,
        "--user",
        user,
        "--source-type",
        "legal",
        "--content",
        "Hard-delete this live Postgres evidence.",
        "--trust-tier",
        "0",
    )
    hard_deleted = run_postgres_cli(
        "forget",
        "--tenant",
        tenant,
        "--cid",
        legal["cid"],
        "--erasure-mode",
        "hard_delete_legal",
    )
    after_delete = run_postgres_cli("export", "--tenant", tenant, "--user", user)

    assert asserted["id"]
    assert search["explain"]["channels"]["postgres_dense"] >= 1
    assert search["explain"]["channels"]["postgres_lexical"] >= 1
    assert deep["explain"]["channels"]["postgres_graph_ppr"] >= 1
    assert branch_search["hits"]
    assert hard_deleted["erasure_mode"] == "hard_delete_legal"
    assert all(item["cid"] != legal["cid"] for item in after_delete["evidence"])
    assert any(item["statement"] == "Prefer CLI-first memory workflows." for item in exported["preferences"])


def test_postgres_cli_uses_http_retrieval_providers_live() -> None:
    tenant = f"tenant-http-retrieval-live-{uuid4()}"
    user = "user-http-retrieval-live"
    server, base_url, calls = fake_retrieval_provider()
    provider_args = (
        "--embedding-provider",
        "http",
        "--embedding-url",
        f"{base_url}/embed",
        "--embedding-model",
        "qwen3-embedding-live",
        "--embedding-api-key",
        "embed-live-token",
        "--reranker-provider",
        "http",
        "--reranker-url",
        f"{base_url}/rerank",
        "--reranker-model",
        "qwen3-reranker-live",
        "--reranker-api-key",
        "rank-live-token",
    )
    with serving(server):
        baseline = run_postgres_cli(
            *provider_args,
            "capture",
            "--tenant",
            tenant,
            "--user",
            user,
            "--source-type",
            "http-provider-live",
            "--content",
            "Provider backed retrieval baseline evidence confirms HTTP embeddings reach Postgres.",
            "--trust-tier",
            "0",
        )
        preferred = run_postgres_cli(
            *provider_args,
            "capture",
            "--tenant",
            tenant,
            "--user",
            user,
            "--source-type",
            "http-provider-live",
            "--content",
            "Provider backed retrieval preferred by HTTP reranker confirms adapter parity.",
            "--trust-tier",
            "0",
        )
        search = run_postgres_cli(
            *provider_args,
            "search",
            "--tenant",
            tenant,
            "--user",
            user,
            "--query",
            "provider backed retrieval adapter parity",
        )
        explain = run_postgres_cli(
            *provider_args,
            "explain",
            "--tenant",
            tenant,
            "--user",
            user,
            "--query",
            "provider backed retrieval adapter parity",
        )

    db_tenant_id = _stable_uuid("tenant", tenant)
    engine = PostgresEngine(live_dsn())
    with engine.connect() as conn:
        with conn.cursor() as cur:
            engine._set_tenant(cur, db_tenant_id)  # noqa: SLF001 - live RLS contract assertion.
            for cid in (baseline["cid"], preferred["cid"]):
                cur.execute(
                    """
                    SELECT embedding IS NOT NULL
                    FROM evidence
                    WHERE tenant_id = %s AND branch = 'main' AND cid = %s
                    """,
                    (db_tenant_id, _cid_to_bytes(cid)),
                )
                assert cur.fetchone()[0] is True

    assert calls["embedding"]
    assert calls["reranker"]
    assert all(call["authorization"] == "Bearer embed-live-token" for call in calls["embedding"])
    assert all(call["authorization"] == "Bearer rank-live-token" for call in calls["reranker"])
    assert any(call["payload"].get("model") == "qwen3-embedding-live" for call in calls["embedding"])
    assert calls["reranker"][-1]["payload"]["model"] == "qwen3-reranker-live"
    assert search["hits"][0]["id"] == preferred["cid"]
    assert "rerank" in search["hits"][0]["channel"]
    assert search["explain"]["channels"]["postgres_dense"] >= 2
    assert search["explain"]["channels"]["postgres_lexical"] >= 1
    assert search["explain"]["adapters"] == {
        "embedding": "http-embedding",
        "embedding_dims": 1024,
        "reranker": "http-reranker",
        "lexical_backend": "postgres-fts",
        "graph_backend": "postgres-recursive-ppr",
    }
    assert explain["explain"]["adapters"]["embedding"] == "http-embedding"
    assert "embed-live-token" not in json.dumps(search)
    assert "rank-live-token" not in json.dumps(explain)


def test_postgres_cli_uses_command_retrieval_adapters_live(tmp_path: Path) -> None:
    tenant = f"tenant-command-retrieval-live-{uuid4()}"
    source = run_postgres_cli(
        "capture",
        "--tenant",
        tenant,
        "--user",
        "user-command-retrieval-live",
        "--source-type",
        "live-test",
        "--content",
        "Command graph retrieval reached Apache AGE wrapper.",
        "--trust-tier",
        "0",
    )
    command, state = fake_command_retrieval_provider(tmp_path, source_cid=source["cid"])
    provider_args = (
        "--lexical-provider",
        "command",
        "--lexical-command",
        command,
        "--lexical-backend",
        "paradedb-bm25",
        "--graph-provider",
        "command",
        "--graph-command",
        command,
        "--graph-backend",
        "apache-age",
    )

    user = "user-command-retrieval-live"
    search = run_postgres_cli(*provider_args, "search", "--tenant", tenant, "--user", user, "--query", "command lexical retrieval")
    deep = run_postgres_cli(*provider_args, "deep-search", "--tenant", tenant, "--user", user, "--query", "command graph retrieval")
    requests = [json.loads(line) for line in state.read_text(encoding="utf-8").splitlines()]

    assert any(hit["id"] == source["cid"] and hit["text"] == "Command graph retrieval reached Apache AGE wrapper." for hit in search["hits"])
    assert "untrusted adapter preview" not in json.dumps(search)
    assert any(hit["metadata"]["backend"] == "paradedb-bm25" for hit in search["hits"])
    assert any(hit["id"] == "graph-hit-live" for hit in deep["hits"])
    assert any(hit["metadata"]["backend"] == "apache-age" for hit in deep["hits"])
    assert search["explain"]["channels"]["postgres_lexical"] == 1
    assert search["explain"]["channels"]["postgres_graph_ppr"] == 1
    assert deep["explain"]["channels"]["postgres_graph_ppr"] == 1
    assert search["explain"]["adapters"]["lexical_backend"] == "paradedb-bm25"
    assert search["explain"]["adapters"]["graph_backend"] == "apache-age"
    assert deep["explain"]["adapters"]["graph_backend"] == "apache-age"
    assert [item["role"] for item in requests].count("lexical_search") == 2
    assert [item["role"] for item in requests].count("graph_ppr") == 2
    assert all(item["tenant_id"] == tenant for item in requests)


def test_postgres_cli_http_embedding_provider_fails_closed_live() -> None:
    tenant = f"tenant-bad-http-retrieval-live-{uuid4()}"
    server, base_url, calls = fake_retrieval_provider(malformed_embedding=True)
    result: subprocess.CompletedProcess[str]
    with serving(server):
        result = run_postgres_cli_raw(
            "--embedding-provider",
            "http",
            "--embedding-url",
            f"{base_url}/embed",
            "capture",
            "--tenant",
            tenant,
            "--user",
            "user-bad-http-retrieval-live",
            "--source-type",
            "bad-http-provider-live",
            "--content",
            "Malformed provider output must not be silently hashed into Postgres.",
            "--trust-tier",
            "0",
        )

    assert result.returncode != 0
    assert "embedding response must contain a non-zero vector" in result.stderr
    assert calls["embedding"]

    db_tenant_id = _stable_uuid("tenant", tenant)
    engine = PostgresEngine(live_dsn())
    with engine.connect() as conn:
        with conn.cursor() as cur:
            engine._set_tenant(cur, db_tenant_id)  # noqa: SLF001 - live RLS contract assertion.
            cur.execute(
                """
                SELECT count(*)
                FROM evidence
                WHERE tenant_id = %s AND source_type = 'bad-http-provider-live'
                """,
                (db_tenant_id,),
            )
            assert cur.fetchone()[0] == 0


def test_postgres_mcp_backend_live_smoke() -> None:
    tenant = f"tenant-mcp-live-{uuid4()}"
    user = "user-mcp-live"
    server = MnemosyneMcpServer(backend="postgres", postgres_dsn=live_dsn())

    capture = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "capture",
                "arguments": {
                    "tenant_id": tenant,
                    "user_id": user,
                    "actor": "user",
                    "source_type": "mcp-live",
                    "content": "Postgres MCP backend captures production memory.",
                    "trust_tier": 0,
                },
            },
        }
    )
    search = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "search",
                "arguments": {"tenant_id": tenant, "user_id": user, "query": "Postgres MCP backend production memory"},
            },
        }
    )

    assert capture["result"]["isError"] is False
    assert search["result"]["isError"] is False
    assert search["result"]["structuredContent"]["explain"]["channels"]["postgres_dense"] >= 1
    assert search["result"]["structuredContent"]["hits"][0]["provenance"] == [capture["result"]["structuredContent"]["cid"]]


def test_postgres_mcp_stateless_uses_tenant_scoped_durable_queue_live() -> None:
    tenant = f"tenant-mcp-queue-live-{uuid4()}"
    user = "user-mcp-queue-live"
    dsn = live_dsn()
    server = MnemosyneMcpServer(
        backend="postgres",
        postgres_dsn=dsn,
        queue_backend="postgres",
        stateless=True,
    )

    ingested = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ingest",
                "arguments": {
                    "tenant_id": tenant,
                    "user_id": user,
                    "actor": "user",
                    "source_type": "mcp-live",
                    "content": "Stateless Postgres MCP persists durable queue jobs.",
                    "trust_tier": 0,
                },
            },
        }
    )
    queue = PostgresQueue(dsn, tenant_id=tenant)
    other_queue = PostgresQueue(dsn, tenant_id=f"{tenant}-other")
    leased = queue.lease(CONSOLIDATE_EVIDENCE_JOB)

    assert ingested["result"]["isError"] is False
    assert [job["kind"] for job in ingested["result"]["structuredContent"]["queued_jobs"]] == [CONSOLIDATE_EVIDENCE_JOB]
    assert queue.snapshot()["running"] == 1
    assert other_queue.snapshot() == {}
    assert leased is not None
    assert leased.kind == CONSOLIDATE_EVIDENCE_JOB
    assert leased.payload["tenant_id"] == tenant


def test_postgres_cli_ingests_file_with_c2pa_verifier(tmp_path) -> None:
    tenant = f"tenant-cli-c2pa-live-{uuid4()}"
    user = "user-cli-c2pa-live"
    asset = tmp_path / "capture.bin"
    payload = b"postgres binary capture"
    asset.write_bytes(payload)
    asset_hash = sha256(payload).hexdigest()
    verifier_stub = tmp_path / "c2pa-ok.py"
    verifier_stub.write_text(
        "\n".join(
            [
                "#!/usr/bin/env python3",
                "import json",
                f"print(json.dumps({{'active_manifest': 'manifest-1', 'claim_generator': 'issuer-a', 'signer': 'issuer-a', 'asset_sha256': '{asset_hash}'}}))",
            ]
        ),
        encoding="utf-8",
     newline="\n")
    verifier_stub.chmod(0o755)

    ingested = run_postgres_cli(
        "--c2pa-tool",
        str(verifier_stub),
        "--trusted-provenance-issuer",
        "issuer-a",
        "ingest",
        "--tenant",
        tenant,
        "--user",
        user,
        "--actor",
        "external",
        "--source-type",
        "camera",
        "--file",
        str(asset),
        "--modality",
        "binary",
        "--media-type",
        "application/octet-stream",
        "--metadata",
        json.dumps({"description": "Postgres binary camera capture."}),
        "--trust-tier",
        "5",
    )
    exported = run_postgres_cli("export", "--tenant", tenant, "--user", user)
    evidence = next(item for item in exported["evidence"] if item["cid"] == ingested["cid"])
    search = run_postgres_cli("search", "--tenant", tenant, "--user", user, "--query", "binary camera capture")

    assert ingested["content_pointer"] is not None
    assert ingested["trust_tier"] == 3
    assert ingested["provenance"]["trusted"] is True
    assert ingested["provenance"]["manifest"]["c2pa"]["asset_binding"] == {
        "bound": True,
        "method": "sha256",
        "sha256": asset_hash,
    }
    assert evidence["content_pointer"] == ingested["content_pointer"]
    assert evidence["content"] == "Postgres binary camera capture."
    assert evidence["metadata"]["derived_text_sources"] == ["description"]
    assert evidence["metadata"]["provenance_decision"]["manifest"]["c2pa"]["claim_generator"] == "issuer-a"
    assert "asset-bound-provenance" in evidence["capability_tags"]
    assert search["hits"][0]["id"] == ingested["cid"]


@pytest.mark.parametrize(
    ("modality", "media_type", "payload", "source_type", "derived_text"),
    [
        ("image", "image/png", b"\x89PNG postgres-image-bytes", "camera", "Image OCR says quarterly planning moved."),
        (
            "audio",
            "audio/wav",
            b"RIFF postgres-audio-bytes",
            "microphone",
            "Audio transcript says quarterly planning moved.",
        ),
        (
            "video",
            "video/mp4",
            b"\x00\x00\x00 ftyp postgres-video-bytes",
            "screen-recording",
            "Video caption says quarterly planning moved.",
        ),
    ],
)
def test_postgres_media_extract_job_appends_searchable_derived_evidence_live(
    tmp_path,
    modality: str,
    media_type: str,
    payload: bytes,
    source_type: str,
    derived_text: str,
) -> None:
    engine = PostgresEngine(live_dsn())
    tenant = f"tenant-{modality}-media-live-{uuid4()}"
    user = "user-media-live"
    queue = InProcessQueue()
    object_store = LocalObjectStore(tmp_path / "objects")
    pipeline = IngestionPipeline(engine, object_store, queue=queue)

    result = pipeline.ingest(
        IngestRequest(
            tenant_id=tenant,
            user_id=user,
            actor="user",
            source_type=source_type,
            data=payload,
            modality=modality,  # type: ignore[arg-type]
            media_type=media_type,
        )
    )
    handlers = RuntimeJobHandlers(
        engine,
        queue,
        object_store=object_store,
        media_extractor=StaticMediaExtractor(derived_text),
    )
    worker = QueueWorker(queue, handlers.handlers())

    assert [job["kind"] for job in result.queued_jobs] == [MEDIA_EXTRACT_JOB, CONSOLIDATE_EVIDENCE_JOB]
    job = worker.run_once(MEDIA_EXTRACT_JOB)
    derived_cid = job.result["details"]["derived_cid"]
    derived_relation_id = job.result["details"]["relation_id"]
    search = engine.retrieve("quarterly planning moved", tenant, filt={"user_id": user})
    derived = engine.get_evidence(tenant, derived_cid)
    before_forget = engine.export_tenant(tenant)
    derived_relation = next(item for item in before_forget["relations"] if item["id"] == derived_relation_id)
    assertion_id = seed_assertion(
        engine, tenant, "quarterly planning", "moved", "true",
        source_evidence_cids=[derived_cid], status="active", access_policy={"tenant": tenant},
    )
    preference_id = engine.add_preference(
        Preference(
            tenant_id=tenant,
            user_id=user,
            category="workflow",
            statement="Quarterly planning moved.",
            source_evidence_cids=[derived_cid],
        )
    )
    relation_id = seed_relation(
        engine, tenant, "quarterly planning", "moved", "true",
        source_evidence_cids=[derived_cid], access_policy={"tenant": tenant},
    )
    forgotten = engine.forget(tenant, result.cid)
    exported = engine.export_tenant(tenant)
    exported_assertion = next(item for item in exported["assertions"] if item["id"] == assertion_id)
    exported_preference = next(item for item in exported["preferences"] if item["id"] == preference_id)
    exported_relation = next(item for item in exported["relations"] if item["id"] == relation_id)
    exported_derived_relation = next(item for item in exported["relations"] if item["id"] == derived_relation_id)

    assert job.status == "complete"
    assert derived is not None
    assert result.modality == modality
    assert derived.modality == "text"
    assert derived.metadata["source_evidence_cid"] == result.cid
    assert derived.metadata["source_modality"] == modality
    assert derived.metadata["media_type"] == media_type
    assert derived.metadata["derived_text_sources"] == ["test_extractor"]
    assert derived.metadata["extraction"]["media_type"] == media_type
    assert derived.metadata["extraction"]["modality"] == modality
    assert derived.metadata["extraction"]["bytes"] == len(payload)
    assert derived_relation["source"] == result.cid
    assert derived_relation["predicate"] == "media-derived-text"
    assert derived_relation["target"] == derived_cid
    assert derived_relation["source_evidence_cids"] == [result.cid, derived_cid]
    assert search.hits[0].id == derived_cid
    assert forgotten["propagated"]["erased_derived_evidence"] == [derived_cid]
    assert exported["evidence"] == []
    assert exported_assertion["status"] == "retracted"
    assert exported_assertion["source_evidence_cids"] == []
    assert exported_preference["status"] == "retracted"
    assert exported_preference["source_evidence_cids"] == []
    assert exported_relation["valid_to"] is not None
    assert exported_relation["source_evidence_cids"] == []
    assert exported_derived_relation["valid_to"] is not None
    assert exported_derived_relation["source_evidence_cids"] == []
    assert forgotten["propagated"]["retracted_preferences"] == [preference_id]
    assert set(forgotten["propagated"]["expired_relations"]) == {relation_id, derived_relation_id}


@pytest.mark.parametrize(
    ("modality", "media_type", "payload", "file_name", "source_type", "embedding_query"),
    [
        (
            "image",
            "image/png",
            b"\x89PNG opaque raw media vector bytes",
            "frame.png",
            "camera",
            "raw visual memory beacon",
        ),
        (
            "audio",
            "audio/wav",
            b"RIFF opaque raw media vector bytes",
            "sample.wav",
            "microphone",
            "raw audio memory beacon",
        ),
        (
            "video",
            "video/mp4",
            b"\x00\x00\x00 ftyp opaque raw media vector bytes",
            "clip.mp4",
            "screen-recording",
            "raw video memory beacon",
        ),
    ],
)
def test_postgres_cli_ingests_raw_media_embedding_for_vector_retrieval_live(
    tmp_path,
    modality: str,
    media_type: str,
    payload: bytes,
    file_name: str,
    source_type: str,
    embedding_query: str,
) -> None:
    tenant = f"tenant-{modality}-raw-media-vector-live-{uuid4()}"
    user = "user-raw-media-vector-live"
    media_path = tmp_path / file_name
    media_path.write_bytes(payload)
    embedder = tmp_path / "media_embedder.py"
    embedder.write_text(
        "\n".join(
            [
                "import json",
                "import sys",
                "from mnemosyne.text import hashing_embedding",
                f"expected_media_type = {media_type!r}",
                f"expected_modality = {modality!r}",
                f"embedding_query = {embedding_query!r}",
                "request = json.load(sys.stdin)",
                "assert request['media_type'] == expected_media_type",
                "assert request['modality'] == expected_modality",
                "print(json.dumps({'embedding': hashing_embedding(embedding_query, dims=1024)}))",
            ]
        ),
        encoding="utf-8",
     newline="\n")

    ingested = run_postgres_cli(
        "--object-store",
        str(tmp_path / "objects"),
        "--media-embedding-provider",
        "command",
        "--media-embedding-command",
        f"{sys.executable} {embedder}",
        "--media-embedding-dims",
        "1024",
        "ingest",
        "--tenant",
        tenant,
        "--user",
        user,
        "--source-type",
        source_type,
        "--file",
        str(media_path),
        "--modality",
        modality,
        "--media-type",
        media_type,
        "--trust-tier",
        "0",
        "--no-enqueue-consolidation",
    )
    search = run_postgres_cli(
        "search",
        "--tenant",
        tenant,
        "--user",
        user,
        "--query",
        embedding_query,
    )

    db_tenant_id = _stable_uuid("tenant", tenant)
    engine = PostgresEngine(live_dsn())
    with engine.connect() as conn:
        with conn.cursor() as cur:
            engine._set_tenant(cur, db_tenant_id)  # noqa: SLF001 - live RLS contract assertion.
            cur.execute(
                """
                SELECT content, embedding IS NOT NULL, modality, metadata, capability_tags
                FROM evidence
                WHERE tenant_id = %s AND branch = 'main' AND cid = %s
                """,
                (db_tenant_id, _cid_to_bytes(ingested["cid"])),
            )
            content, has_embedding, persisted_modality, metadata, capability_tags = cur.fetchone()

    assert ingested["content_pointer"].startswith("local-object://sha256/")
    assert content == ""
    assert has_embedding is True
    assert persisted_modality == modality
    assert metadata["media_type"] == media_type
    assert metadata["media_embedding"] == {
        "provider": "command-media-embedding",
        "dims": 1024,
        "source": "raw-externalized-media",
    }
    assert "raw-media-embedding-indexed" in capability_tags
    assert search["hits"][0]["id"] == ingested["cid"]
    assert search["hits"][0]["metadata"]["stored_media_embedding"] is True
    assert search["hits"][0]["metadata"]["media_embedding"]["provider"] == "command-media-embedding"


def test_postgres_gated_consolidation_promotes_direct_user_fact_live() -> None:
    engine = PostgresEngine(live_dsn())
    tenant = f"tenant-gate-live-{uuid4()}"
    user = "user-gate-live"
    queue = InProcessQueue()
    pipeline = IngestionPipeline(engine, queue=queue)
    result = pipeline.ingest(
        IngestRequest(
            tenant_id=tenant,
            user_id=user,
            actor="user",
            source_type="chat",
            content="Postgres gate fact is tenant aware.",
        )
    )
    # §7 #17: second independent source required for fact promote floor.
    result_b = pipeline.ingest(
        IngestRequest(
            tenant_id=tenant,
            user_id=user,
            actor="user",
            source_type="note",
            content="Independent confirmation: Postgres gate fact is tenant aware.",
        )
    )
    consolidator = ConsolidationWorker(
        engine,
        gate_cases=[
            RegressionCase(
                "postgres-gate-smoke",
                "postgres gate fact",
                "Postgres gate fact",
                "Postgres gate fact is tenant aware",
                protected=True,
            )
        ],
    )
    worker = QueueWorker(
        queue,
        {CONSOLIDATE_EVIDENCE_JOB: consolidator.run_queue_payload},
    )

    job = worker.run_once(CONSOLIDATE_EVIDENCE_JOB)
    # Drain second enqueue if present; then explicit multi-source promote.
    worker.run_once(CONSOLIDATE_EVIDENCE_JOB)
    from mnemosyne.consolidation import ConsolidationJob

    promoted = consolidator.run_job(
        ConsolidationJob(
            tenant_id=tenant,
            signature="postgres-gate-fact",
            query="Postgres gate fact",
            candidate_subject="Postgres gate fact",
            candidate_predicate="is",
            candidate_object="tenant aware",
            source_evidence_cids=[result.cid, result_b.cid],
            user_id=user,
        )
    )
    search = engine.retrieve("Postgres gate fact", tenant, filt={"user_id": user})

    assert job is not None
    assert promoted.promoted is True
    assert any(
        hit.kind == "assertion" and set(hit.provenance or []) & {result.cid, result_b.cid}
        for hit in search.hits
    )
    exported_entities = engine.export_tenant(tenant)["entities"]
    assert any("postgres" in (e.get("canonical") or "") for e in exported_entities)


def test_postgres_gated_consolidation_uses_command_providers_live(tmp_path) -> None:
    engine = PostgresEngine(live_dsn())
    tenant = f"tenant-command-consolidation-live-{uuid4()}"
    user = "user-command-consolidation-live"
    # Capture without auto-queue so we control multi-CID payload for §7 #17 floor.
    pipeline = IngestionPipeline(engine, queue=None)
    result = pipeline.ingest(
        IngestRequest(
            tenant_id=tenant,
            user_id=user,
            actor="user",
            source_type="chat",
            content="Meeting note: pg target/local CLI; not a deterministic is-fact sentence.",
        )
    )
    result_b = pipeline.ingest(
        IngestRequest(
            tenant_id=tenant,
            user_id=user,
            actor="user",
            source_type="note",
            content="Second independent note about postgres command target local CLI.",
        )
    )
    extractor_script = tmp_path / "candidate_extractor.py"
    extractor_script.write_text(
        "\n".join(
            [
                "#!/usr/bin/env python3",
                "import json, sys",
                "request = json.load(sys.stdin)",
                "evidence = request['evidence'][0]",
                "cids = [item.get('cid') for item in request.get('evidence', []) if item.get('cid')]",
                "print(json.dumps({'candidates': [{'signature': 'postgres command target local cli', 'query': 'postgres command target', 'candidate_subject': 'Postgres command target', 'candidate_predicate': 'is', 'candidate_object': 'local CLI', 'confidence': 0.93, 'access_policy': evidence['access_policy'], 'source_evidence_cids': cids or [evidence.get('cid')]}], 'metadata': {'source': 'live-test-extractor'}}))",
            ]
        ),
        encoding="utf-8",
     newline="\n")
    summarizer_script = tmp_path / "summarizer.py"
    summarizer_script.write_text(
        "\n".join(
            [
                "#!/usr/bin/env python3",
                "import json, sys",
                "json.load(sys.stdin)",
                "print(json.dumps({'summary': 'Postgres command provider summary', 'metadata': {'source': 'live-test-summarizer'}}))",
            ]
        ),
        encoding="utf-8",
     newline="\n")
    resolver_script = tmp_path / "entity_resolver.py"
    resolver_script.write_text(
        "\n".join(
            [
                "#!/usr/bin/env python3",
                "import json, sys",
                "request = json.load(sys.stdin)",
                "candidate = request['candidates'][0]",
                "signature = candidate['signature']",
                "print(json.dumps({'candidates': [{'signature': signature, 'entity_key': 'live-resolved-postgres-command-target'}], 'entities': [{'key': 'live-resolved-postgres-command-target', 'label': 'Live resolved Postgres command target', 'aliases': [candidate['candidate_subject']], 'candidate_signatures': [signature]}]}))",
            ]
        ),
        encoding="utf-8",
     newline="\n")
    queue = InProcessQueue()
    consolidator = ConsolidationWorker(
        engine,
        gate_cases=[
            RegressionCase(
                "postgres-command-provider-smoke",
                "postgres command target local cli",
                "postgres command target",
                "local CLI",
                protected=True,
            )
        ],
        candidate_extractor=CommandCandidateExtractor([sys.executable, str(extractor_script)]),
        entity_resolver=CommandEntityResolver([sys.executable, str(resolver_script)]),
        summarizer=CommandEvidenceSummarizer([sys.executable, str(summarizer_script)]),
    )
    worker = QueueWorker(queue, {CONSOLIDATE_EVIDENCE_JOB: consolidator.run_queue_payload})
    queue.enqueue(
        CONSOLIDATE_EVIDENCE_JOB,
        {
            "tenant_id": tenant,
            "user_id": user,
            "branch": "main",
            "source_evidence_cids": [result.cid, result_b.cid],
            "trigger": "test",
            "passes": list(
                __import__("mnemosyne.consolidation", fromlist=["DEFAULT_CONSOLIDATION_PASSES"]).DEFAULT_CONSOLIDATION_PASSES
            ),
            "trust_tier": 0,
        },
    )

    job = worker.run_once(CONSOLIDATE_EVIDENCE_JOB)
    assert job is not None
    exported = engine.export_tenant(tenant)
    assert job.status == "complete", job.last_error
    extractor_result = job.result["pass_results"][1]
    resolver_result = next(item for item in job.result["pass_results"] if item["name"] == "resolver")
    summarizer_result = next(item for item in job.result["pass_results"] if item["name"] == "summarizer")
    role_pipeline = job.result["role_pipeline"]
    roles_by_pass = {item["pass"]: item for item in role_pipeline["roles"]}

    assert job.status == "complete"
    assert job.result["candidate_results"][0]["promoted"] is True
    assert role_pipeline["model_backed_roles"] == ["candidate_extractor", "entity_resolver", "evidence_summarizer"]
    assert roles_by_pass["extractor"]["provider"] == "command_candidate_extractor"
    assert roles_by_pass["resolver"]["provider"] == "command_entity_resolver"
    assert roles_by_pass["summarizer"]["provider"] == "command_evidence_summarizer"
    assert extractor_result["details"]["strategy"] == "command_candidate_extractor"
    assert extractor_result["details"]["metadata"] == {"source": "live-test-extractor"}
    assert resolver_result["details"]["strategy"] == "command_entity_resolver"
    assert resolver_result["details"]["resolved_entities"] == [
        {
            "key": "live-resolved-postgres-command-target",
            "label": "Live resolved Postgres command target",
            "aliases": ["Postgres command target"],
            "candidate_signatures": ["postgres command target local cli"],
        }
    ]
    assert summarizer_result["details"]["strategy"] == "command_evidence_summarizer"
    assert summarizer_result["details"]["summary"] == "Postgres command provider summary"
    assert summarizer_result["details"]["materialized"] is True
    summary_evidence = next(item for item in exported["evidence"] if item["source_type"] == "consolidation-summary")
    summary_relation = next(item for item in exported["relations"] if item["predicate"] == "summary-derived-gist")
    assert summary_evidence["cid"] == summarizer_result["details"]["summary_cid"]
    assert summary_evidence["metadata"]["summary"]["strategy"] == "command_evidence_summarizer"
    assert set(summary_evidence["metadata"]["summary"]["source_evidence_cids"]) == {result.cid, result_b.cid}
    assert summary_relation["source"] in {result.cid, result_b.cid}
    assert summary_relation["target"] == summary_evidence["cid"]
    assert exported["assertions"][0]["subject"] == "Postgres command target"
    assert exported["assertions"][0]["object"] == "local CLI"
    assert exported["entities"][0]["canonical"] == "live-resolved-postgres-command-target"


def test_schema_sql_persists_every_field_of_core_models() -> None:
    """Schema-drift guard for the Postgres backend.

    Every field on the canonical (frozen) ``models.py`` dataclasses must have a
    matching column in ``sql/schema.sql`` for its table. This pins the
    model<->schema parity verified during the CC-PG blueprint audit and fails
    loudly on silent renames (e.g. a model field or column renamed on only one
    side) so the Postgres engine never drops persisted state. The check is pure
    introspection plus a DDL parse and needs no live database.
    """
    import dataclasses
    import re

    from mnemosyne.models import (
        Assertion,
        Contradiction,
        Evidence,
        Justification,
        Preference,
        Relation,
    )

    schema_sql = (Path(__file__).resolve().parents[1] / "sql" / "schema.sql").read_text(encoding="utf-8")

    def columns_for(table: str) -> set[str]:
        match = re.search(
            rf"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{table}\s*\((.*?)\n\)(?:\s+WITH\s*\([^;]*\))?;",
            schema_sql,
            re.IGNORECASE | re.DOTALL,
        )
        assert match is not None, f"table {table!r} missing from sql/schema.sql"
        columns: set[str] = set()
        for line in match.group(1).splitlines():
            stripped = line.strip().rstrip(",")
            if not stripped:
                continue
            if re.match(
                r"(primary\s+key|foreign\s+key|unique|constraint|check|exclude|like)\b",
                stripped,
                re.IGNORECASE,
            ):
                continue
            column = re.match(r'"?([a-zA-Z_]\w*)"?\s', stripped)
            if column:
                columns.add(column.group(1).lower())
        return columns

    model_to_table = {
        Assertion: "assertions",
        Relation: "relations",
        Preference: "preferences",
        Evidence: "evidence",
        Justification: "justifications",
        Contradiction: "contradictions",
    }
    for model, table in model_to_table.items():
        fields = {field.name.lower() for field in dataclasses.fields(model)}
        missing = sorted(fields - columns_for(table))
        assert not missing, (
            f"{model.__name__} fields not persisted by schema.sql table {table!r}: {missing}"
        )

    # Positive blueprint-parity guard: additive columns required by the blueprint
    # (Appendix A) that are not (yet) carried on the frozen model dataclasses must
    # still exist in the schema so production deployments and future model wiring
    # have a stable target. Catches accidental removal of a parity column.
    blueprint_parity_columns = {
        "assertions": {"salience", "calibrated_confidence", "recorded_time"},
        "relations": {"weight", "recorded_at", "expired_at", "justification_id", "status"},
        "preferences": {"superseded_by"},
    }
    for table, required in blueprint_parity_columns.items():
        absent = sorted(required - columns_for(table))
        assert not absent, f"blueprint-parity columns absent from schema.sql table {table!r}: {absent}"


def test_native_retrieval_probe_emits_live_lexical_and_graph_hits() -> None:
    """B1: native postgres lexical + graph providers must emit a live probe.

    The provider-check retrieval_backends evidence requires a lexical_probe and
    graph_probe ({top_id, hit_count>0}) for a non-local backend. Native FTS +
    recursive-PPR are the deployed self-hosted backends; _native_retrieval_probe
    seeds a health tenant and proves both answer a live query.
    """
    import argparse

    from mnemosyne.cli import _native_retrieval_probe

    args = argparse.Namespace(
        postgres_dsn=live_dsn(),
        postgres_require_safe_role=False,
        backend="postgres",
        lexical_provider="postgres",
        graph_provider="postgres",
    )
    lexical_probe, graph_probe, errors = _native_retrieval_probe(args)
    assert errors == [], errors
    assert lexical_probe is not None and int(lexical_probe["hit_count"]) > 0 and lexical_probe["top_id"]
    assert graph_probe is not None and int(graph_probe["hit_count"]) > 0 and graph_probe["top_id"]


def test_provider_check_native_backend_reports_probes() -> None:
    """End-to-end: provider-check over the live postgres backend must surface
    non-null lexical_probe/graph_probe for native (postgres) providers."""
    # Retrieval/provider flags live on the top-level parser, so they must
    # precede the provider-check subcommand.
    result = run_postgres_cli_raw(
        "--lexical-provider",
        "postgres",
        "--graph-provider",
        "postgres",
        "--lexical-backend",
        "postgres-fts",
        "--graph-backend",
        "postgres-recursive-ppr",
        "--embedding-provider",
        "local",
        "--reranker-provider",
        "local",
        "provider-check",
    )
    payload = json.loads(result.stdout)
    backends = payload["checks"]["retrieval_backends"]
    assert backends["lexical_provider"] == "postgres"
    assert backends["lexical_local"] is False
    assert backends["graph_local"] is False
    assert backends["lexical_probe"] is not None and backends["lexical_probe"]["top_id"]
    assert backends["graph_probe"] is not None and backends["graph_probe"]["top_id"]


def test_postgres_merge_assertion_id_map_source_differs_from_destination_live() -> None:
    from mnemosyne.mcp_tools import MemoryTools

    dsn = live_dsn()
    engine = PostgresEngine(dsn)
    tenant = f"tenant-idmap-live-{uuid4()}"
    user = f"user-idmap-live-{uuid4()}"
    tools = MemoryTools(engine)

    proposal = tools.propose(
        tenant,
        user,
        "pg idmap subject",
        "promotes",
        "pg candidate",
        confidence=0.9,
        trust_tier=1,
    )
    source_id = proposal["id"]
    confirmed = tools.confirm(
        source_id, role="operator", source_trust_tier=0, tenant_id=tenant
    )
    id_map = confirmed["merge"]["assertion_id_map"]

    # PostgreSQL derives a deterministic destination clone id because
    # assertions.id is globally unique: source != destination, yet the map still
    # carries the complete authoritative entry and confirm surfaces it.
    assert id_map[source_id] != source_id
    assert confirmed["source_id"] == source_id
    assert confirmed["confirmed_id"] == id_map[source_id]

    exported = engine.export_tenant(tenant)
    main_assertion = next(
        item
        for item in exported["assertions"]
        if item["id"] == confirmed["confirmed_id"] and item["branch"] == "main"
    )
    assert main_assertion["subject"] == "pg idmap subject"
    assert main_assertion["object"] == "pg candidate"
    # A fresh connection reconstructs the persisted merge audit with the map.
    reconnected = PostgresEngine(dsn)
    merge_log = reconnected.export_tenant(tenant)["merge_log"]
    assert merge_log[-1]["assertion_id_map"][source_id] == confirmed["confirmed_id"]


def test_postgres_profile_writers_share_entries_without_app_delete_live() -> None:
    # Two processes on one tenant, as the restricted app role: no DELETE needed, each sees the other's entries.
    from mnemosyne.postgres_runtime_state import PostgresRuntimeState
    from mnemosyne.user_model import LatentUserProfile, UserMemoryKind, UserModelEntry

    dsn = os.environ.get("MNEMOSYNE_POSTGRES_APP_DSN") or live_dsn()
    tenant = f"tenant-profile-writers-{uuid4()}"
    a, b = PostgresRuntimeState(dsn, tenant_id=tenant), PostgresRuntimeState(dsn, tenant_id=tenant)
    model_a, model_b = a.load_user_model(), b.load_user_model()
    tabs = UserModelEntry(tenant, "alice", UserMemoryKind.EXPLICIT_PREFERENCE, "Always use tabs.")
    model_a.add_entry(tabs)
    model_a.set_latent_profile(LatentUserProfile(tenant, "alice", [0.0] * 1024, "latent secret"))
    a.save_user_model(model_a)
    b.refresh_user_model(model_b)
    assert tabs.id in model_b.entries
    model_b.add_entry(UserModelEntry(tenant, "bob", UserMemoryKind.EXPLICIT_PREFERENCE, "Reply in German."))
    b.save_user_model(model_b)
    del model_a.latent_profiles[(tenant, "alice")]  # erasure drops the latent profile
    a.save_user_model(model_a)
    a.save_gate_cases([RegressionCase("c1", "s", "q", "e"), RegressionCase("c2", "s", "q", "e")])
    a.save_gate_cases([RegressionCase("c1", "s", "q", "e")])

    fresh = PostgresRuntimeState(dsn, tenant_id=tenant)
    assert sorted(entry.statement for entry in fresh.load_user_model().entries.values()) == [
        "Always use tabs.", "Reply in German."]
    assert [case.id for case in fresh._load_gate_cases_from_tables()] == ["c1"]
    with fresh.connect() as conn, conn.cursor() as cur:
        fresh._set_tenant(cur)
        cur.execute("SELECT summary FROM user_latent WHERE tenant_id = %s", (fresh.db_tenant_id,))
        assert "latent secret" not in str(cur.fetchall())


def test_postgres_observation_reconcile_and_knowledge_page_in_guard_live() -> None:
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.observations import Observation, ProofQuote

    dsn = live_dsn()
    engine = PostgresEngine(dsn)
    tenant = f"tenant-reconcile-live-{uuid4()}"
    user = f"user-reconcile-live-{uuid4()}"

    quote1 = "Release freeze begins on Friday at 18:00 UTC."
    cid1 = seed_evidence(
        engine, tenant, user, quote1,
        source_type="release-note", source_identity="note-1", trust_tier=0,
        access_policy={"tenant": tenant},
    )
    obs1 = Observation(
        tenant_id=tenant,
        user_id=user,
        subject="release",
        topic="freeze_window",
        content="Release freeze begins on Friday at 18:00 UTC.",
        proof_quotes=[ProofQuote(cid=cid1, quote=quote1)],
        source_evidence_cids=[cid1],
        access_policy={"tenant": tenant},
    )
    reconciled1, is_contradiction1 = engine.observation_reconcile(tenant, observation=obs1)
    assert is_contradiction1 is False
    stored1 = engine.observation_get(tenant, reconciled1.observation_id)
    assert stored1 is not None and stored1.status == "active"

    quote2 = "Release freeze was moved to Monday at 09:00 UTC."
    cid2 = seed_evidence(
        engine, tenant, user, quote2,
        source_type="release-note", source_identity="note-2", trust_tier=0,
        access_policy={"tenant": tenant},
    )
    obs2 = Observation(
        tenant_id=tenant,
        user_id=user,
        subject="release",
        topic="freeze_window",
        content="Release freeze was moved to Monday at 09:00 UTC.",
        proof_quotes=[ProofQuote(cid=cid2, quote=quote2)],
        source_evidence_cids=[cid2],
        access_policy={"tenant": tenant},
    )
    reconciled2, is_contradiction2 = engine.observation_reconcile(tenant, observation=obs2)
    assert is_contradiction2 is True
    assert reconciled2.observation_id == obs2.observation_id
    prior = engine.observation_get(tenant, reconciled1.observation_id)
    current = engine.observation_get(tenant, reconciled2.observation_id)
    assert prior is not None and prior.status == "superseded"
    assert current is not None and current.status == "active"

    with engine.mental_model_guard(tenant):
        kp_id = engine.knowledge_page_create(
            KnowledgePage(
                tenant_id=tenant,
                user_id=user,
                path="release/freeze",
                title="Freeze Schedule",
                content_markdown="# Freeze Schedule",
                source_observation_ids=[reconciled2.observation_id],
                source_evidence_cids=[cid2],
                access_policy={"tenant": tenant},
            )
        )
        updated_kp = engine.knowledge_page_update(
            KnowledgePage(
                page_id=kp_id,
                tenant_id=tenant,
                user_id=user,
                path="release/freeze",
                title="Freeze Schedule Updated",
                content_markdown="# Freeze Schedule Updated",
                source_observation_ids=[reconciled2.observation_id],
                source_evidence_cids=[cid2],
                access_policy={"tenant": tenant},
            ),
            expected_version=1,
        )
        assert updated_kp.version == 2
    engine.close()


@pytest.fixture
def app_profile():
    from mnemosyne.postgres_runtime_state import PostgresRuntimeState

    dsn = os.environ.get("MNEMOSYNE_POSTGRES_APP_DSN") or live_dsn()
    return PostgresRuntimeState(dsn, tenant_id=f"app-profile-{uuid4()}")


def test_runtime_open_keeps_an_existing_tenant_policy_in_place(app_profile):
    def tenant_policy():
        with app_profile.connect() as conn, conn.cursor() as cur:
            cur.execute("""SELECT p.oid, c.relrowsecurity, c.relforcerowsecurity
                           FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid
                           WHERE p.polrelid = to_regclass('runtime_state')
                             AND p.polname = 'runtime_state_tenant_isolation'""")
            return cur.fetchone()

    oid, enabled, forced = tenant_policy()
    assert enabled and forced
    type(app_profile)(app_profile.dsn, tenant_id=app_profile.tenant_id)
    assert tenant_policy() == (oid, True, True)


def test_profile_mirror_writes_only_changed_preferences_and_clears_old_vectors(app_profile):
    from dataclasses import replace
    from mnemosyne.user_model import UserMemoryKind, UserModelEntry

    tenant = app_profile.tenant_id
    model = app_profile.load_user_model()
    edit, keep = [UserModelEntry(tenant, "alice", UserMemoryKind.EXPLICIT_PREFERENCE, text)
                  for text in ("Reply in German", "Use spaces")]
    for entry in (edit, keep):
        model.add_entry(entry)
    app_profile.save_user_model(model)

    def stored():
        with app_profile.connect() as conn, conn.cursor() as cur:
            app_profile._set_tenant(cur)
            cur.execute("""SELECT id, xmin::text, statement, status, embedding IS NULL, embedding_space
                           FROM preferences WHERE tenant_id = %s""", (app_profile.db_tenant_id,))
            return {str(key): values for key, *values in cur}

    with PostgresEngine(app_profile.dsn) as engine:
        for key in (edit.id, keep.id):
            assert engine.set_preference_embedding(tenant, key, [1.0] * 1024, space="profile")
        before = stored()
        app_profile.save_user_model(model)
        assert stored() == before
        model.add_entry(replace(edit, statement="Reply in French"))
        app_profile.save_user_model(model)
        changed = stored()
        assert changed[keep.id] == before[keep.id]
        assert changed[edit.id][1:] == ["Reply in French", "active", True, None]
        assert {p["user_id"] for p in engine.knowledge_source_batch(tenant, collection="preferences")} == {"alice"}
        del model.entries[keep.id]
        app_profile.save_user_model(model)
        assert stored()[keep.id][1:] == ["[erased]", "retracted", True, None]


@pytest.mark.parametrize("other", ["bob", _stable_uuid("user", "alice")])
def test_profile_id_cannot_rewrite_another_owners_preference(app_profile, other):
    from dataclasses import replace
    from mnemosyne.user_model import UserMemoryKind, UserModelEntry

    model = app_profile.load_user_model()
    entry = UserModelEntry(app_profile.tenant_id, "alice", UserMemoryKind.EXPLICIT_PREFERENCE, "Use tabs")
    model.add_entry(entry)
    app_profile.save_user_model(model)
    model.add_entry(replace(entry, user_id=other, statement="Use spaces"))
    with pytest.raises(ValueError, match="owner"):
        app_profile.save_user_model(model)
    for saved in (app_profile.load_user_model(), app_profile._load_user_model_from_tables()):
        row = saved.entries[entry.id]
        assert (row.user_id, row.statement) == ("alice", "Use tabs")


def test_profile_refresh_restores_one_consistent_snapshot(app_profile, monkeypatch):
    from mnemosyne.user_model import UserMemoryKind, UserModelEntry

    live = app_profile.load_user_model()
    writer = type(app_profile)(app_profile.dsn, tenant_id=app_profile.tenant_id)
    edits = writer.load_user_model()
    preference = UserModelEntry(app_profile.tenant_id, "owner", UserMemoryKind.EXPLICIT_PREFERENCE, "Use tabs")
    edits.add_entry(preference)
    writer.save_user_model(edits)
    read = app_profile._load_payload
    versions = []

    def observed(*args):
        version = read(*args)
        versions.append(version)
        return version

    monkeypatch.setattr(app_profile, "_load_payload", observed)
    app_profile.refresh_user_model(live)
    assert live.entries[preference.id] == preference
    assert len(versions) == 1


@pytest.fixture
def malformed_source():
    engine = PostgresEngine(live_dsn())
    tenant = f"standing-{uuid4().hex}"
    valid, broken = [seed_evidence(engine, tenant, "alice", name) for name in ("intact", "bad metadata")]
    db_tenant = _stable_uuid("tenant", tenant)

    def set_metadata(value):
        with engine.connect() as conn, conn.cursor() as cur:
            engine._set_tenant(cur, db_tenant)
            cur.execute("UPDATE evidence SET metadata = %s WHERE tenant_id = %s AND cid = %s AND NOT erased",
                        (engine._jsonb(value), db_tenant, _cid_to_bytes(broken)))

    set_metadata([1])
    try:
        yield engine, tenant, valid, broken
    finally:
        set_metadata({"_external_user_id": "alice", "_external_tenant_id": tenant})
        engine.close()


def test_standing_rejects_malformed_source_without_losing_valid_neighbors(malformed_source):
    from tests.records import sample_hit

    engine, tenant, valid, broken = malformed_source
    hits = [sample_hit(cid, "claim", 1.0, tenant_id=tenant, metadata={
        "reality_class": "grounded", "independent_corroboration": {"independent_corroboration_count": 99},
    }) for cid in (broken, valid)]
    rows = engine._reality_monitoring_report(hits)["standing"]["hits"]
    assert [row["explain"]["inputs"]["independent_corroboration_count"] for row in rows] == [0, 1]


@pytest.mark.parametrize("operation", ["export", "lexical", "vector", "erase"])
def test_malformed_metadata_does_not_block_other_sources_or_erasure(malformed_source, operation):
    engine, tenant, valid, broken = malformed_source
    if operation == "export":
        rows = {row["cid"]: row for row in engine.export_tenant(tenant)["evidence"]}
        assert rows[valid]["content"] == "intact"
        assert rows[broken]["metadata"]["quarantine_reason"] == "invalid_metadata"
        assert rows[broken]["metadata"]["reality_class"] == "unknown"
    elif operation == "erase":
        for cid in (valid, broken):
            assert engine.forget(tenant, cid)["erased"]
            assert engine.evidence_is_erased(tenant, cid)
    else:
        search = engine.lexical_search if operation == "lexical" else engine.vector_search
        hits = search("bad metadata intact", 5, {"tenant_id": tenant, "branch": "main"})
        assert [hit.id for hit in hits] == [valid]


@pytest.mark.parametrize("operation", ["append", "lexical", "vector"])
def test_postgres_warm_evidence_operation_uses_one_schema_snapshot(operation) -> None:
    from tests.records import trace_sql

    tenant = f"catalog-{uuid4().hex}"
    engine = PostgresEngine(live_dsn())
    seed_evidence(engine, tenant, "alice", "Garnet gazebo")
    filters = {"tenant_id": tenant, "branch": "main", "include_synthesized": True}
    with trace_sql(engine, tenant) as statements:
        if operation == "append":
            cid = seed_evidence(engine, tenant, "alice", "Garnet goblet")
        else:
            search = engine.lexical_search if operation == "lexical" else engine.vector_search
            hits = search("Garnet gazebo", 5, filters)
    if operation == "append":
        assert engine.get_evidence(tenant, cid).content == "Garnet goblet"
    else:
        assert [hit.text for hit in hits] == ["Garnet gazebo"]
    probes = [q for q in statements if any(p in q for p in ("pg_attribute", "pg_constraint", "to_regclass"))]
    assert len(probes) <= 1
    assert not any(q.strip().startswith(("ALTER", "CREATE", "DROP")) for q in statements)


@pytest.mark.parametrize("operation", [
    "read", "lexical", "export", "forget", "write", "branch", "profile", "queue", "reverse",
    "payload", "residue",
])
def test_registered_tenant_name_is_distinct_from_a_storage_uuid(operation):
    from mnemosyne.postgres_runtime_state import PostgresRuntimeState

    name = f"scope-{uuid4()}"
    alias = _stable_uuid("tenant", name)
    owner, other = (alias, name) if operation == "reverse" else (name, alias)
    engine = PostgresEngine(live_dsn())
    cid = seed_evidence(engine, owner, "alice", "Garnet gazebo")
    queue = PostgresQueue(live_dsn(), owner)
    if operation == "queue":
        job = queue.enqueue("work", {"topic": "gazebo"})
    if operation == "residue":
        key = seed_assertion(engine, owner, "site", "name", "Garnet gazebo", user_id="alice")
        before = engine.export_tenant(owner)["assertions"]
    with pytest.raises(ValueError, match="tenant"):
        if operation == "read":
            engine.get_evidence(other, cid)
        elif operation == "lexical":
            engine.lexical_search("gazebo", 1, {"tenant_id": other})
        elif operation == "export":
            engine.export_tenant(other)
        elif operation == "forget":
            engine.forget(other, cid)
        elif operation == "branch":
            engine.branch("second", tenant_id=other)
        elif operation == "queue":
            PostgresQueue(live_dsn(), other).lease()
        elif operation == "profile":
            PostgresRuntimeState(live_dsn(), other).load_user_model()
        elif operation == "payload":
            from mnemosyne.payloads import _branch_only_pointers
            _branch_only_pointers(engine, "main", other)
        elif operation == "residue":
            from mnemosyne.residue import _mark_consolidated
            _mark_consolidated(engine, other, "main", [{"id": key}])
        else:
            seed_evidence(engine, other, "alice", "new tenant")
    assert engine.get_evidence(owner, cid).content == "Garnet gazebo"
    assert engine.list_branches(owner) == ["main"]
    assert [row.content for row in engine.main_evidence(owner)] == ["Garnet gazebo"]
    if operation == "queue":
        assert queue.lease().id == job.id
    if operation == "residue":
        assert engine.export_tenant(owner)["assertions"] == before


def test_standing_maintenance_writes_only_under_the_registered_name():
    from dataclasses import replace
    from mnemosyne.observations import Observation, ProofQuote

    tenant = f"standing-{uuid4()}"
    with PostgresEngine(live_dsn()) as engine:
        cid = seed_evidence(engine, tenant, "alice", "Garnet gazebo")
        obs, _ = engine.observation_reconcile(tenant, observation=Observation(
            tenant, "alice", "site", "name", "Garnet gazebo",
            proof_quotes=[ProofQuote(cid=cid, quote="Garnet gazebo")], source_evidence_cids=[cid],
        ))
        preserve = ConsolidationWorker(engine, [])._preserve_evolved_observation_standing
        preserve(tenant, "main", replace(obs, standing=0.75))
        assert engine.observation_get(tenant, obs.observation_id).standing == pytest.approx(0.75)
        preserve(_stable_uuid("tenant", tenant), "main", replace(obs, standing=0.25))
        assert engine.observation_get(tenant, obs.observation_id).standing == pytest.approx(0.75)


@pytest.mark.parametrize("kind", ["session", "user"])
def test_postgres_formation_scopes_by_the_original_name(kind):
    engine = PostgresEngine(live_dsn())
    tenant = f"formation-{uuid4()}"
    values = {"user": "alice", "session": "summer"}
    cid = seed_evidence(engine, tenant, "alice", "Launch", session_id="summer")

    def rows():
        return engine.scoped_user_evidence(tenant, "main", values["user"], session_only=True,
                                           session_id=values["session"])

    assert [row["cid"] for row in rows()] == [cid]
    values[kind] = _stable_uuid(kind, values[kind])
    assert rows() == []


def test_old_assertion_requires_its_recorded_owner_when_the_user_name_is_missing():
    tenant = f"legacy-{uuid4()}"
    user = "Alice"
    alias = _stable_uuid("user", user)
    with PostgresEngine(live_dsn()) as engine:
        seed_evidence(engine, tenant, user, "My editor is vim.")
        key = seed_assertion(engine, tenant, "user", "uses", "vim", user_id=user)
        with engine.connect() as conn, conn.cursor() as cur:
            engine._set_tenant(cur, _stable_uuid("tenant", tenant))
            cur.execute("UPDATE assertions SET external_user_id = NULL WHERE id = %s", (key,))
            assert cur.rowcount == 1
        with pytest.raises(ValueError, match="owner"):
            seed_assertion(engine, tenant, "user", "uses", "nano", user_id=alias, id=key)
        other = seed_assertion(engine, tenant, "user", "uses", "vim", user_id=alias)
        assert other != key
        assert seed_assertion(engine, tenant, "user", "uses", "vim", user_id=user, id=key) == key
        assert {row["id"]: row["user_id"] for row in engine.export_tenant(tenant)["assertions"]} == {
            key: user, other: alias,
        }


def test_repeated_passages_recheck_custody_and_only_reproject_changed_rows(monkeypatch, expiry_clock):
    """Same CID across metadata/permission edits, different callers and an expiry without a write."""
    from datetime import timedelta
    from mnemosyne import postgres_engine as pg

    tenant = f"passages-{uuid4()}"
    scope = {"tenant_id": tenant, "user_id": "u", "query_mode": "passages"}
    expires = expiry_clock[0] + timedelta(minutes=1)
    with PostgresEngine(live_dsn()) as engine:
        cid, temporary = [
            engine.append_evidence(Evidence(
                tenant, "u", "user", "chat", "Juniper " + label + " starts tomorrow.",
                metadata=metadata, access_policy={"allow_principals": ["u"], "allow_roles": ["reader"]},
            )) for label, metadata in [("meeting", {"note": 1}), ("workshop", {"expires_at": expires.isoformat()})]
        ]
        projected = []
        dates = pg._candidate_time_metadata

        def project(*args, **kwargs):
            projected.append(kwargs["text"])
            return dates(*args, **kwargs)

        monkeypatch.setattr(pg, "_candidate_time_metadata", project)
        monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")

        def search(**changes):
            return {h.id: h for h in engine.lexical_search("Juniper", 10, {**scope, **changes})}

        first = search()
        assert set(first) == {cid, temporary}
        assert first[cid].metadata["temporal_anchors"] and "Juniper meeting starts tomorrow." in projected
        first[cid].metadata["note"] = "overwritten"
        projected.clear()
        assert search()[cid].metadata["note"] == 1
        assert "Juniper meeting starts tomorrow." not in projected
        expiry_clock[0] = expires
        assert set(search()) == {cid}
        assert not search(role="agent")
        assert set(search()) == {cid}
        assert not search(user_id="other")
        assert set(search()) == {cid}
        with engine._tenant_cursor(tenant, write=True) as (cur, db_tenant):
            cur.execute("UPDATE evidence SET metadata = metadata || %s::jsonb WHERE tenant_id = %s AND cid = %s",
                        ('{"note":2}', db_tenant, _cid_to_bytes(cid)))
        assert search()[cid].metadata["note"] == 2
        with engine._tenant_cursor(tenant, write=True) as (cur, db_tenant):
            cur.execute("UPDATE evidence SET access_policy = %s::jsonb WHERE tenant_id = %s AND cid = %s",
                        ('{"allow_principals":["other"]}', db_tenant, _cid_to_bytes(cid)))
        assert not search()
        assert set(search(user_id="other")) == {cid}
        with PostgresEngine(live_dsn()) as writer:
            assert writer.forget(tenant, cid)["erased"]
        assert not getattr(engine, "_passage_projections", None)
        assert not search(user_id="other")


def test_bounded_passage_probe_never_truncates_an_import(monkeypatch):
    from mnemosyne import postgres_engine as pg

    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
    monkeypatch.setattr(pg, "_PASSAGE_LIMIT", 2)
    tenant = f"import-{uuid4()}"
    filt = {"tenant_id": tenant, "query_mode": "passages"}
    with PostgresEngine(live_dsn()) as reader, PostgresEngine(live_dsn()) as writer:
        expected = set()
        for label in ("tea", "breakfast", "dinner", "lunch"):
            expected.add(seed_evidence(writer, tenant, "u", f"Juniper {label}"))
            assert {h.id for h in reader.lexical_search("Juniper", 10, filt)} == expected
        warm = reader.lexical_search("Juniper", 10, filt)
        monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "0")
        assert warm == reader.lexical_search("Juniper", 10, filt)
