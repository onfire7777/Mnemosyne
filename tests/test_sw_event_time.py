"""Backfilled history carries when it was said (``mentioned_at``) without backdating ``created_at``."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from mnemosyne._temporal_anchors import anchor_reference_time, parse_mentioned_at
from mnemosyne.compiler_context import annotate_hit_temporal_epistemic
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.ingestion import IngestionPipeline
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Hit
from mnemosyne.postgres_engine import PostgresEngine
from mnemosyne.queue import InProcessQueue
from mnemosyne.sqlite_engine import SqliteEngine
from mnemosyne.storage import LocalObjectStore

SAID = "2025-03-10T12:00:00+00:00"


@pytest.fixture(params=["local", "sqlite", "postgres"])
def tools(request, tmp_path):
    if request.param == "local":
        engine = LocalMemoryEngine()
    elif request.param == "sqlite":
        engine = SqliteEngine(tmp_path / "db")
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("live PostgreSQL DSN not configured")
        engine = PostgresEngine(dsn)
    pipeline = IngestionPipeline(engine, LocalObjectStore(tmp_path / "objects"), queue=InProcessQueue())
    yield MemoryTools(engine=engine, ingestion=pipeline)
    if isinstance(engine, PostgresEngine):
        engine.close_connections()
    else:
        engine.close()


def _tenant() -> str:
    return f"event-time-{uuid4()}"


def test_mentioned_at_is_validated_and_bounded() -> None:
    assert parse_mentioned_at("2025-03-10T08:00:00-04:00") == datetime(2025, 3, 10, 12, tzinfo=UTC)
    for bad in ("2025-03-10T12:00:00", "yesterday", "1899-12-31T00:00:00+00:00",
                (datetime.now(UTC) + timedelta(hours=1)).isoformat(), 20250310):
        with pytest.raises(ValueError):
            parse_mentioned_at(bad)
    recorded = datetime(2026, 1, 1, tzinfo=UTC)
    # A stored value later than the record, or unreadable, never moves the reference time.
    assert anchor_reference_time(recorded, {"mentioned_at": "2026-06-01T00:00:00+00:00"}) is recorded
    assert anchor_reference_time(recorded, {"mentioned_at": "garbage"}) is recorded
    assert anchor_reference_time(recorded, {"mentioned_at": SAID}) == datetime(2025, 3, 10, 12, tzinfo=UTC)


def test_capture_and_ingest_store_mentioned_at_and_keep_the_recorded_time(tools) -> None:
    tenant, before = _tenant(), datetime.now(UTC)
    captured = tools.capture(tenant, "u1", "user", "chat", "Yesterday I adopted a cat named Miso.",
                             metadata={"source_timezone": "UTC"}, mentioned_at=SAID)
    ingested = tools.ingest(tenant, "u1", "external", "document", content="Yesterday the roof was repaired.",
                            metadata={"source_timezone": "UTC"}, mentioned_at=SAID)
    for cid in (captured["cid"], ingested["cid"]):
        evidence = tools.engine.get_evidence(tenant, cid)
        assert evidence.created_at >= before  # transaction time is never backdated
        assert evidence.metadata["mentioned_at"] == SAID
        assert evidence.metadata["mentioned_at_source"] == "caller"
    with pytest.raises(ValueError):
        tools.capture(tenant, "u1", "user", "chat", "Later note.", mentioned_at="2025-03-10T12:00:00")
    with pytest.raises(ValueError):  # metadata cannot smuggle an unchecked value past the boundary
        tools.capture(tenant, "u1", "user", "chat", "Later note.", metadata={"mentioned_at": "2999-01-01T00:00:00Z"})
    with pytest.raises(ValueError):
        tools.capture(tenant, "u1", "user", "chat", "Live turn.", mentioned_at=SAID, mirror_turn=True)
    # Relative words resolve against the day it was said, on every engine's write and read path.
    hits = tools.search(tenant, "Miso cat", user_id="u1", query_timezone="UTC")["hits"]
    miso = next(hit for hit in hits if "Miso" in hit["text"])
    assert miso["metadata"]["temporal_anchors"] == ["2025-03-09"]
    assert miso["metadata"]["mentioned_at"] == SAID
    assert miso["metadata"]["created_at"] >= before.isoformat()


def test_time_windows_date_backfilled_history_by_when_it_was_said(tools) -> None:
    dated, undated = _tenant(), _tenant()
    tools.capture(dated, "u1", "user", "chat", "I adopted a cat named Miso.", mentioned_at=SAID)
    tools.capture(undated, "u1", "user", "chat", "I adopted a cat named Miso.")
    for tenant, abstains in ((dated, False), (undated, True)):
        for query in ("What pet did I get in March 2025?", "What did I tell you in March 2025?"):
            result = tools.search(tenant, query, user_id="u1", query_timezone="UTC")
            assert result["abstained"] is abstains, (tenant == dated, query)


def test_backfilled_older_fact_becomes_history_not_current_state(tools) -> None:
    tenant = _tenant()
    tools.capture(tenant, "u1", "user", "chat", "I live in Porto.")
    old = tools.capture(tenant, "u1", "user", "chat", "I live in Lisbon.", mentioned_at="2025-01-01T10:00:00+00:00")
    rows = {row["object"]: row for row in tools.engine.export_tenant(tenant)["assertions"]
            if row["object"] in {"Porto", "Lisbon"}}
    assert rows["Porto"]["status"] == "active"
    assert rows["Lisbon"]["status"] == "superseded"
    assert rows["Lisbon"]["valid_from"].startswith("2025-01-01T10:00:00")
    assert rows["Lisbon"]["valid_to"] == rows["Porto"]["valid_from"]
    assert tools.engine.get_evidence(tenant, old["cid"]).created_at > datetime(2026, 1, 1, tzinfo=UTC)


def test_backfilled_commitment_is_not_scheduled_as_a_new_reminder(tools) -> None:
    tenant = _tenant()
    result = tools.capture(tenant, "u1", "user", "chat", "I'll call the dentist tomorrow.",
                           metadata={"timezone": "UTC"}, mentioned_at=SAID)
    assert result["memory_formation"]["intention_ids"] == []
    assert tools.engine.list_intentions(tenant) == []


def test_backfilled_statement_is_not_served_as_the_later_restatement() -> None:
    from mnemosyne.pipeline import _order_restated_statements

    now = datetime.now(UTC)
    rows = {
        "current": SimpleNamespace(content="I now live in Porto.", created_at=now - timedelta(days=1),
                                   metadata={}, actor="user", user_id="u1", trust_tier=0),
        "imported": SimpleNamespace(content="I moved and live in Lisbon.", created_at=now,
                                    metadata={"mentioned_at": SAID}, actor="user", user_id="u1", trust_tier=0),
    }
    ops = SimpleNamespace(get_evidence=lambda tenant, cid, branch: rows[cid])
    hits = [Hit(id=cid, kind="evidence", tenant_id="t", branch="main", channel="test", text=row.content,
                score=1.0, metadata={"actor": "user"}) for cid, row in rows.items()]
    ordered = _order_restated_statements(ops, hits, {"tenant_id": "t", "branch": "main"}, "where do I live")
    by_id = {hit.id: hit for hit in ordered}
    assert by_id["current"].metadata.get("later_statement_of") == ["imported"]
    assert "later_statement_of" not in by_id["imported"].metadata


def test_compiled_context_dates_the_memory_by_when_it_was_said() -> None:
    recorded = "2026-12-01T09:00:00+00:00"
    hit = Hit(id="c1", kind="evidence", tenant_id="t", branch="main", channel="test",
              text="Yesterday I adopted a cat.", score=1.0,
              metadata={"actor": "user", "created_at": recorded, "mentioned_at": SAID})
    note = annotate_hit_temporal_epistemic(hit, evaluated_at=datetime(2026, 12, 4, tzinfo=UTC))
    assert note["created_at"] == recorded
    assert note["mentioned_at"] == SAID
    assert "2025-03-10" in note["created_date"]
    assert [d["resolved_date"] for d in note["inline_dates"]] == ["2025-03-09"]


def test_owner_capture_schema_and_capture_batch_accept_mentioned_at(tmp_path) -> None:
    pytest.importorskip("mcp")
    from mnemosyne.cli import main
    from mnemosyne.owner_mcp import _FIELDS
    from mnemosyne.mcp_server import MnemosyneMcpServer

    assert "mentioned_at" in _FIELDS["capture"]
    capture_spec = next(spec for spec in MnemosyneMcpServer().tool_specs if spec["name"] == "capture")
    assert "mentioned_at" in capture_spec["inputSchema"]["properties"]

    batch, store = tmp_path / "batch.jsonl", tmp_path / "store.json"
    batch.write_text(json.dumps({"tenant": "t1", "user": "u1", "source_type": "chat",
                                 "content": "Yesterday I planted tomatoes.", "mentioned_at": SAID}) + "\n")
    main(["--store", str(store), "capture-batch", "--input-jsonl", str(batch)])
    engine = LocalMemoryEngine(store)
    [evidence] = engine.export_tenant("t1")["evidence"]
    assert evidence["metadata"]["mentioned_at"] == SAID


@pytest.mark.parametrize("projection", ["local", "postgres-projection"])
def test_hits_expose_only_a_valid_unredacted_mentioned_at(projection) -> None:
    from mnemosyne.models import Evidence

    engine = LocalMemoryEngine()
    cases = [(SAID, False), ("garbage", False), ("2027-01-01T00:00:00+00:00", False), (SAID, True)]
    for index, (mentioned, redacted) in enumerate(cases):
        engine.append_evidence(Evidence(
            tenant_id="t", user_id="u", actor="user", source_type="doc",
            content=f"launch {index} yesterday code: Secret123", created_at=datetime(2026, 10, 22, 19, tzinfo=UTC),
            metadata={"mentioned_at": mentioned, "source_timezone": "UTC"},
            access_policy={"redact_fields": ["code"], "min_role_for_raw": "operator"} if redacted else {}))
    filt = {"tenant_id": "t", "role": "reader"}
    if projection == "local":
        hits = engine.lexical_search("launch", 5, filt)
    else:
        ops = SimpleNamespace(policy=engine.policy, export_tenant_filtered=engine.export_tenant_filtered,
                              knowledge_source_batch=engine.knowledge_source_batch)
        hits = PostgresEngine.passage_candidates(ops, filt)
    seen = {hit.text.split()[1]: (hit.metadata.get("mentioned_at"), hit.metadata.get("temporal_anchors")) for hit in hits}
    assert seen["0"] == (SAID, ["2025-03-09"])
    # Unreadable, later-than-recorded and redacted values fall back to the recorded day and are never echoed.
    for index in ("1", "2", "3"):
        assert seen[index] == (None, ["2026-10-21"])
    engine.close()


def test_observed_turn_keeps_the_hosts_turn_time_and_codex_sends_it() -> None:
    from mnemosyne.hosts.codex import _turn_mentioned_at
    from mnemosyne.security import SessionIdentity

    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    identity = SessionIdentity("t", "u", "operator", 1, agent_id="codex", session_id="s")
    args = dict(tenant_id="t", user_id="u", session_id="s", user_text="Yesterday I finished the Atlas plan.",
                assistant_text="Noted.", session_identity=identity)
    with pytest.raises(ValueError):
        tools.observe_turn(**args, observation_id="late:bad", mentioned_at="2999-01-01T00:00:00+00:00")
    before = datetime.now(UTC)
    tools.observe_turn(**args, observation_id="late:one", mentioned_at=SAID)
    [user_turn] = [row for row in engine.export_tenant("t")["evidence"] if row["actor"] == "user"]
    assert user_turn["metadata"]["mentioned_at"] == SAID
    assert user_turn["metadata"]["mentioned_at_source"] == "host"
    assert datetime.fromisoformat(user_turn["created_at"]) >= before
    assert _turn_mentioned_at({"started_at": "2025-03-10T12:00:00Z"}) == {"mentioned_at": SAID}
    assert _turn_mentioned_at({"started_at": None}) == _turn_mentioned_at({"started_at": "2999-01-01T00:00:00Z"}) == {}
    assert _turn_mentioned_at({"started_at": 1e30}) == {}  # an unreadable time never loses the turn


def test_codex_mid_turn_messages_keep_their_own_times(tmp_path) -> None:
    from mnemosyne.hosts.codex import _read_transcript, _turn_mentioned_at

    def row(stamp, payload):
        return json.dumps({"type": "event_msg", "timestamp": stamp, "payload": {"thread_id": "s", **payload}})

    def message(stamp, text):
        return row(stamp, {"type": "item_completed", "turn_id": "t1",
                           "item": {"type": "UserMessage", "content": [{"type": "text", "text": text}]}})

    path = tmp_path / "rollout.jsonl"
    path.write_text("\n".join([
        json.dumps({"type": "session_meta", "payload": {"id": "s"}}),
        row("2025-03-10T12:00:00Z", {"type": "task_started", "turn_id": "t1"}),
        message("2025-03-10T12:01:00Z", "I use Python 3.11."),
        message("2025-03-10T12:05:00Z", "Actually I moved to Python 3.12."),
    ]) + "\n")
    [turn] = _read_transcript(path, "s")
    first, last = turn["exchanges"]
    # The main observation is the last prompt; an earlier exchange stays earlier, so the correction wins.
    assert _turn_mentioned_at(turn) == {"mentioned_at": "2025-03-10T12:05:00+00:00"}
    assert _turn_mentioned_at({"started_at": turn["started_at"], **first}) == {"mentioned_at": "2025-03-10T12:01:00+00:00"}
