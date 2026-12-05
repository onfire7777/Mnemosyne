from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from mnemosyne.benchmarks import retrieval_latency_benchmark
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.ingestion import IngestionPipeline, IngestRequest
from mnemosyne.models import Assertion, Evidence
from mnemosyne.observability import MetricsRegistry
from mnemosyne.privacy import ErasureMode, classify_privacy, redact_pii_text
from mnemosyne.provenance import HowProvenance, how_provenance_for_sources
from mnemosyne.queue import InProcessQueue
from mnemosyne.source_truth import SOURCE_TRUTH_FENCE, parse_markdown_git_blocks
from mnemosyne.storage import LocalObjectStore


TENANT = "tenant-g"
USER = "user-g"


def seeded_engine() -> LocalMemoryEngine:
    engine = LocalMemoryEngine()
    cid = engine.append_evidence(
        Evidence(
            tenant_id=TENANT,
            user_id=USER,
            actor="user",
            source_type="seed",
            content="Fast retrieval should stay below the local benchmark budget.",
            trust_tier=0,
            access_policy={"tenant": TENANT},
        )
    )
    engine.upsert_assertion(
        Assertion(
            tenant_id=TENANT,
            subject="fast retrieval",
            predicate="stays below",
            object="local benchmark budget",
            confidence=0.9,
            source_evidence_cids=[cid],
            status="active",
            trust_tier=0,
            access_policy={"tenant": TENANT},
        )
    )
    return engine


def test_fast_retrieval_latency_benchmark_runs_under_blueprint_budget() -> None:
    engine = seeded_engine()
    result = retrieval_latency_benchmark(engine, TENANT, ["fast retrieval", "benchmark budget"] * 5)

    assert result.query_count == 10
    assert result.p95_ms < 300.0


def test_observability_registry_records_required_memory_metrics() -> None:
    registry = MetricsRegistry()
    registry.record_retrieval({"lexical": 2, "dense_hash": 1, "graph_ppr": 0}, latency_ms=12.5, abstained=True)
    registry.record_gate(promoted=True, rolled_back=False)
    snapshot = registry.snapshot()

    assert snapshot.counters["retrieval.channel.lexical.hits"] == 2
    assert snapshot.counters["retrieval.abstentions"] == 1
    assert snapshot.counters["gate.promotions"] == 1
    assert snapshot.gauges["retrieval.p95_ms.latest_sample"] == 12.5


def test_privacy_classifier_tags_pii_and_erasure_mode() -> None:
    normal = classify_privacy("Reach me at user@example.com or 415-555-0100.", residency="us")
    legal = classify_privacy("Legal erasure request for user@example.com", legal_erasure=True)

    assert normal.pii_tags == ["email", "phone"]
    assert normal.residency == "us"
    assert normal.erasure_mode == ErasureMode.TOMBSTONE_RECOMPUTE
    assert legal.erasure_mode == ErasureMode.HARD_DELETE_LEGAL


def test_privacy_classifier_detects_and_redacts_broader_pii() -> None:
    text = (
        "DOB: 1990-04-03, SSN 123-45-6789, card 4111 1111 1111 1111, "
        "passport A1234567, IP 192.168.1.50, address 742 Evergreen St."
    )
    classification = classify_privacy(text)
    redacted = redact_pii_text(text)

    assert set(classification.pii_tags) >= {
        "date-of-birth",
        "ssn",
        "payment-card",
        "passport",
        "ip-address",
        "street-address",
    }
    assert "123-45-6789" not in redacted
    assert "4111 1111 1111 1111" not in redacted
    assert "192.168.1.50" not in redacted


def test_canonical_schema_includes_all_blueprint_core_tables() -> None:
    schema = Path("sql/schema.sql").read_text(encoding="utf-8")
    required_tables = {
        "evidence",
        "documents",
        "assertions",
        "justifications",
        "entities",
        "relations",
        "branches",
        "procedures",
        "lessons",
        "preferences",
        "user_latent",
        "trajectories",
        "self_model",
        "eval_cases",
        "audit_log",
        "entity_aliases",
        "contradictions",
        "resources",
        "merges",
        "deletion_log",
        "conformal_calibration",
        "runtime_jobs",
        "runtime_state",
    }

    for table in required_tables:
        assert f"CREATE TABLE IF NOT EXISTS {table}" in schema


def test_canonical_schema_partitions_sensitive_vector_indexes() -> None:
    schema = Path("sql/schema.sql").read_text(encoding="utf-8")

    assert "embedding_partition TEXT NOT NULL DEFAULT 'none'" in schema
    assert "CHECK (embedding_partition IN ('public', 'private', 'none'))" in schema
    assert "evidence_embedding_public_hnsw" in schema
    assert "evidence_embedding_private_hnsw" in schema
    assert "evidence_embedding_none_btree" in schema
    assert "evidence_null_embedding_fallback_idx" in schema
    assert "WHERE embedding IS NULL AND embedding_partition <> 'none' AND erased = false" in schema
    assert "assertions_embedding_public_hnsw" in schema
    assert "assertions_embedding_private_hnsw" in schema
    assert "assertions_embedding_none_btree" in schema
    assert "evidence_embedding_none_hnsw" not in schema
    assert "assertions_embedding_none_hnsw" not in schema
    assert "CREATE INDEX IF NOT EXISTS evidence_embedding_hnsw" not in schema
    assert "CREATE INDEX IF NOT EXISTS assertions_embedding_hnsw" not in schema


def test_postgres_perf_tuning_file_is_versioned_but_evidence_gated() -> None:
    tuning = Path("infra/postgres/postgresql-perf.conf").read_text(encoding="utf-8")

    for key in [
        "shared_buffers",
        "maintenance_work_mem",
        "work_mem",
        "effective_cache_size",
        "max_parallel_workers_per_gather",
        "jit",
    ]:
        assert f"{key} =" in tuning
    assert "Do not apply silently" in tuning
    assert "before/after" in tuning
    assert "hnsw.ef_search stays query-local" in tuning


def test_schema_has_single_preference_valid_to_column() -> None:
    schema = Path("sql/schema.sql").read_text(encoding="utf-8")
    match = re.search(r"CREATE TABLE IF NOT EXISTS preferences \((.*?)\);", schema, re.S)

    assert match is not None
    assert len(re.findall(r"\bvalid_to\b", match.group(1))) == 1


def test_section7_c_pg_residual_pins_evidence_collapse_and_relation_preference_columns() -> None:
    """Lease C residual for BLUEPRINT §7 [C] items #2/#3/#4 (Postgres DDL truth).

    #2 — Evidence bitemporal collapse is **documented**: evidence carries a
    single ``created_at`` custody clock (no ``event_time``/``recorded_time``).
    Assertion bitemporality remains on valid_from/valid_to/transaction_time/
    recorded_time.

    #3 — ``relations`` keeps weight + recorded/expired + justification + status
    (CREATE body + migration-safe ALTER).

    #4 — ``preferences.superseded_by`` is present (CREATE + ALTER).
    """
    schema = Path("sql/schema.sql").read_text(encoding="utf-8")
    evidence = re.search(
        r"CREATE TABLE IF NOT EXISTS evidence \((.*?)\);", schema, re.S
    )
    assert evidence is not None
    body = evidence.group(1)
    assert re.search(r"\bcreated_at\b", body)
    assert not re.search(r"\bevent_time\b", body)
    assert not re.search(r"\brecorded_time\b", body)

    assertions = re.search(
        r"CREATE TABLE IF NOT EXISTS assertions \((.*?)\);", schema, re.S
    )
    assert assertions is not None
    abody = assertions.group(1)
    for col in ("valid_from", "valid_to", "transaction_time", "recorded_time"):
        assert re.search(rf"\b{col}\b", abody), col

    relations = re.search(
        r"CREATE TABLE IF NOT EXISTS relations \((.*?)\);", schema, re.S
    )
    assert relations is not None
    rbody = relations.group(1)
    for col in ("weight", "recorded_at", "expired_at", "justification_id", "status"):
        assert re.search(rf"\b{col}\b", rbody), col
    assert "ALTER TABLE relations ADD COLUMN IF NOT EXISTS weight" in schema
    assert "ALTER TABLE relations ADD COLUMN IF NOT EXISTS recorded_at" in schema
    assert "ALTER TABLE relations ADD COLUMN IF NOT EXISTS expired_at" in schema
    assert "ALTER TABLE relations ADD COLUMN IF NOT EXISTS justification_id" in schema
    assert "ALTER TABLE relations ADD COLUMN IF NOT EXISTS status" in schema

    preferences = re.search(
        r"CREATE TABLE IF NOT EXISTS preferences \((.*?)\);", schema, re.S
    )
    assert preferences is not None
    assert re.search(r"\bsuperseded_by\b", preferences.group(1))
    assert "ALTER TABLE preferences ADD COLUMN IF NOT EXISTS superseded_by" in schema


def test_section7_c_sqlite_residual_pins_evidence_collapse_and_relation_columns() -> None:
    """Lease C residual #2/#3 on SQLite DDL (schema.py ENSURE_STATEMENTS).

    Evidence collapses to created_at only (same documented collapse as Postgres).
    Relations carry weight/recorded_at/expired_at/justification_id/status for
    storage parity with Postgres residual #3 (model field expansion remains CR).
    """
    from mnemosyne.sqlite_schema import ENSURE_STATEMENTS

    joined = "\n".join(ENSURE_STATEMENTS)
    evidence = re.search(
        r"CREATE TABLE IF NOT EXISTS evidence \((.*?)\);", joined, re.S
    )
    assert evidence is not None
    body = evidence.group(1)
    assert re.search(r"\bcreated_at\b", body)
    assert not re.search(r"\bevent_time\b", body)
    assert not re.search(r"\brecorded_time\b", body)

    relations = re.search(
        r"CREATE TABLE IF NOT EXISTS relations \((.*?)\);", joined, re.S
    )
    assert relations is not None
    rbody = relations.group(1)
    for col in ("weight", "recorded_at", "expired_at", "justification_id", "status"):
        assert re.search(rf"\b{col}\b", rbody), col


def test_schema_enables_tenant_row_level_security() -> None:
    schema = Path("sql/schema.sql").read_text(encoding="utf-8")

    assert "CREATE OR REPLACE FUNCTION mnemosyne_current_tenant()" in schema
    for table in [
        "branches",
        "evidence",
        "assertions",
        "relations",
        "preferences",
        "deletion_log",
        "audit_log",
        "runtime_jobs",
        "runtime_state",
    ]:
        assert f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;" in schema
        assert f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;" in schema
        assert f"CREATE POLICY {table}_tenant_isolation ON {table}" in schema


def test_schema_makes_audit_log_append_only() -> None:
    schema = Path("sql/schema.sql").read_text(encoding="utf-8")

    assert "CREATE OR REPLACE FUNCTION mnemosyne_audit_log_append_only()" in schema
    assert "RAISE EXCEPTION 'audit_log is append-only; % is not allowed', TG_OP" in schema
    assert "DROP TRIGGER IF EXISTS audit_log_append_only ON audit_log;" in schema
    assert "BEFORE UPDATE OR DELETE ON audit_log" in schema


def test_postgres_roles_keep_audit_log_insert_only() -> None:
    roles = Path("infra/postgres/roles.sql").read_text(encoding="utf-8")

    assert (
        "REVOKE UPDATE, DELETE, TRUNCATE ON audit_log "
        "FROM mnemosyne_app, mnemosyne_consolidator;"
    ) in roles
    assert "GRANT SELECT, INSERT ON audit_log TO mnemosyne_app, mnemosyne_consolidator;" in roles
    assert "GRANT SELECT, INSERT, UPDATE ON audit_log" not in roles
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON audit_log" not in roles


def test_compose_file_mounts_schema_for_postgres_parity() -> None:
    compose = Path("docker-compose.yml").read_text(encoding="utf-8")

    assert "pgvector/pgvector:pg16" in compose
    assert "./sql/schema.sql:/docker-entrypoint-initdb.d/001-schema.sql:ro" in compose


def _commit_all(root: Path) -> None:
    # Source-truth blocks are read from the commit, not the working tree.
    for args in (("init", "-q"), ("add", "-A"), ("-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-qm", "x")):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def test_markdown_git_source_blocks_parse_with_provenance_fields(tmp_path: Path) -> None:
    # Human-authored source-of-truth blocks must parse losslessly with the
    # subject/predicate/object triple and stable git-line provenance identity.
    doc = tmp_path / "notes.md"
    doc.write_text(
        "# Notes\n\n"
        f"```{SOURCE_TRUTH_FENCE}\n"
        'id = "fact-1"\n'
        'subject = "user"\n'
        'predicate = "prefers"\n'
        'object = "concise updates"\n'
        "confidence = 0.9\n"
        "```\n",
        encoding="utf-8",
     newline="\n")
    _commit_all(tmp_path)

    blocks = parse_markdown_git_blocks(tmp_path)

    assert len(blocks) == 1
    block = blocks[0]
    assert (block.subject, block.predicate, block.object_value) == (
        "user",
        "prefers",
        "concise updates",
    )
    assert block.confidence == 0.9
    assert block.relative_path == "notes.md"
    assert block.source_identity("abc123") == "git:notes.md@abc123#fact-1"


def test_markdown_git_source_rejects_unclosed_assertion_block(tmp_path: Path) -> None:
    (tmp_path / "broken.md").write_text(
        f"```{SOURCE_TRUTH_FENCE}\nsubject = \"user\"\n",
        encoding="utf-8",
     newline="\n")
    _commit_all(tmp_path)

    with pytest.raises(ValueError, match="unclosed"):
        parse_markdown_git_blocks(tmp_path)


def test_tier0_user_correction_applies_ungated_in_same_turn(tmp_path: Path) -> None:
    # Blueprint §20.7/§30.2: a tier-0 direct-user correction supersedes prior,
    # lower-trust memory immediately in the same turn, without the gated warm loop.
    engine = LocalMemoryEngine()
    pipeline = IngestionPipeline(
        engine,
        object_store=LocalObjectStore(tmp_path / "obj"),
        queue=InProcessQueue(),
    )
    engine.upsert_assertion(
        Assertion(
            tenant_id=TENANT,
            user_id=USER,
            subject=USER,
            predicate="manager",
            object="Bob",
            confidence=0.6,
            source_evidence_cids=[],
            status="active",
            trust_tier=3,
            access_policy={"tenant": TENANT},
        )
    )

    result = pipeline.ingest(
        IngestRequest(
            tenant_id=TENANT,
            user_id=USER,
            actor="user",
            source_type="chat",
            content="No, my manager is Alice now.",
            correction={"subject": USER, "predicate": "manager", "object": "Alice"},
        )
    )

    assert result.correction_applied is True
    assert result.correction_assertion_id is not None

    manager = [a for a in engine.export_tenant(TENANT)["assertions"] if a["predicate"] == "manager"]
    active = [a["object"] for a in manager if a["status"] == "active"]
    assert active == ["Alice"]


def test_non_tier0_actor_correction_is_not_applied_ungated() -> None:
    engine = LocalMemoryEngine()
    pipeline = IngestionPipeline(engine, queue=InProcessQueue())

    result = pipeline.ingest(
        IngestRequest(
            tenant_id=TENANT,
            user_id=USER,
            actor="assistant",
            source_type="chat",
            content="Manager is Carol.",
            correction={"subject": USER, "predicate": "manager", "object": "Carol"},
        )
    )

    assert result.correction_applied is False
    assert result.correction_assertion_id is None


def test_how_provenance_semiring_combines_alternatives_and_prunes_erased() -> None:
    # Blueprint I5 (Green/Karvounarakis/Tannen 2007): semiring how-provenance
    # records how sources combine (joint vs alternative) and prunes on erasure.
    a = HowProvenance.source("cidA")
    b = HowProvenance.source("cidB")

    joint = a.combine_and(b)
    alternative = a.combine_or(b)
    assert joint.tag() == "cidA*cidB"
    assert alternative.tag() == "cidA + cidB"
    assert joint.sources() == {"cidA", "cidB"}

    # Semiring identities and positive-Boolean absorption.
    assert HowProvenance.one().combine_and(a) == a
    assert HowProvenance.zero().combine_or(a) == a
    assert a.combine_and(HowProvenance.zero()).is_zero
    assert a.combine_or(joint) == a  # A + A*B = A

    # §27 erasure: a joint derivation dies if any source is erased; an
    # independently corroborated fact survives with the erased source dropped.
    assert joint.prune({"cidA"}).is_zero
    assert alternative.prune({"cidA"}).tag() == "cidB"

    # Builder helper + lossless round-trip.
    assert how_provenance_for_sources(["cidA", "cidB"]).tag() == "cidA*cidB"
    assert how_provenance_for_sources(["cidA", "cidB"], joint=False).tag() == "cidA + cidB"
    assert HowProvenance.from_dict(alternative.to_dict()) == alternative


def test_audit_log_trigger_and_roles_allow_only_the_erasure_redaction() -> None:
    # forget() blanks source-derived audit diffs; an unconditional trigger made every such forget fail.
    from mnemosyne.erasure_ids import redact_source_audit_payload

    schema = Path("sql/schema.sql").read_text(encoding="utf-8")
    roles = Path("infra/postgres/roles.sql").read_text(encoding="utf-8")
    redacted = redact_source_audit_payload({"source_evidence_cids": ["c"]}, {"c"})

    assert redacted == {"source_payload_erased": True}
    assert "IF NEW.diff = '{\"source_payload_erased\": true}'::jsonb" in schema
    assert "AND to_jsonb(NEW) - 'diff' = to_jsonb(OLD) - 'diff' THEN" in schema
    grant = "GRANT UPDATE (diff) ON audit_log TO mnemosyne_app, mnemosyne_consolidator;"
    # a table-level REVOKE also drops column grants, so the grant must come after it
    assert roles.index("REVOKE UPDATE, DELETE, TRUNCATE ON audit_log") < roles.index(grant)


def test_canonical_schema_declares_every_column_the_postgres_runtime_adds() -> None:
    # A column the runtime only adds on demand is missing under a least-privilege role.
    schema = Path("sql/schema.sql").read_text(encoding="utf-8")
    runtime = Path("src/mnemosyne/postgres_engine.py").read_text(encoding="utf-8")
    declared: dict[str, set[str]] = {}
    for table, body in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*?)\n\);", schema, re.S):
        declared.setdefault(table, set()).update(re.findall(r"^\s+(\w+)\s+[A-Z]", body, re.M))
    for table, column in re.findall(r"ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (\w+)", schema):
        declared.setdefault(table, set()).add(column)
    added = set(re.findall(r"ALTER TABLE (\w+)\s+ADD COLUMN IF NOT EXISTS (\w+)", runtime))
    added |= {(table, "embedding_space") for table in re.findall(r'_embedding_space_column\(cur, "(\w+)"\)', runtime)}
    assert added and not {(t, c) for t, c in added if c not in declared.get(t, set())}
