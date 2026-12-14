"""Wave-3 erasure regressions: derived layers must not keep erased text."""

from __future__ import annotations

import hashlib
import sqlite3

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.knowledge_pages import KnowledgePage
from mnemosyne.models import Evidence, dt_to_json, utc_now
from mnemosyne.observations import Observation, ProofQuote
from mnemosyne.sqlite_engine import SqliteEngine

TENANT = "tenant"
MARKER = "zebra-cardiology-7731"


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    if request.param == "local":
        return LocalMemoryEngine(store_path=tmp_path / "memory.json")
    return SqliteEngine(tmp_path / "sqlite")


def _evidence(engine, text):
    return engine.append_evidence(Evidence(TENANT, "alice", "user", "chat", text, trust_tier=1))


def test_forget_retracts_observations_and_retires_manual_pages(engine, tmp_path):
    secret = _evidence(engine, f"My diagnosis code is {MARKER}.")
    other = _evidence(engine, "I like hiking on weekends.")
    quote = f"diagnosis code is {MARKER}"
    engine.observation_upsert(Observation(
        tenant_id=TENANT, user_id="alice", subject="alice", topic="health", observation_id="obs-quoted",
        content=f"Alice has {MARKER}.", source_evidence_cids=[secret],
        proof_quotes=[ProofQuote(cid=secret, quote=quote, sha256=hashlib.sha256(quote.encode()).hexdigest())],
    ))
    engine.observation_upsert(Observation(
        tenant_id=TENANT, user_id="alice", subject="alice", topic="health2", observation_id="obs-plain",
        content=f"Alice mentioned {MARKER}.", source_evidence_cids=[secret, other],
    ))
    engine.observation_upsert(Observation(
        tenant_id=TENANT, user_id="alice", subject="alice", topic="hobby", observation_id="obs-other",
        content="Alice hikes.", source_evidence_cids=[other],
    ))
    page_id = engine.knowledge_page_create(KnowledgePage(
        tenant_id=TENANT, user_id="alice", path="people/alice", title=f"Alice {MARKER}",
        content_markdown=f"Alice has {MARKER}.", source_evidence_cids=[secret, other],
    ))

    report = engine.forget(TENANT, secret)

    assert report["erased"] is True
    assert sorted(report["propagated"]["retracted_observations"]) == ["obs-plain", "obs-quoted"]
    assert report["propagated"]["erased_knowledge_pages"] == [page_id]
    assert [o.observation_id for o in engine.observation_list(TENANT)] == ["obs-other"]
    for obs in engine.observation_list(TENANT, status="all"):
        if obs.observation_id != "obs-other":
            assert obs.status == "retracted" and obs.content == "[erased]" and not obs.proof_quotes
    assert MARKER not in repr(engine.observation_list(TENANT, status="all"))
    assert engine.knowledge_page_list(TENANT) == []
    pages = engine.knowledge_page_list(TENANT, status="all")
    assert [p.status for p in pages] == ["stale"]
    assert MARKER not in repr(pages)
    assert MARKER not in repr(engine.knowledge_page_get(TENANT, page_id=page_id))
    if isinstance(engine, SqliteEngine):
        for db in (tmp_path / "sqlite").rglob("*.db"):
            with sqlite3.connect(db) as conn:
                for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
                    for row in conn.execute(f'SELECT * FROM "{table}"'):
                        assert MARKER not in repr(row), table


def test_active_listings_hide_rows_whose_sources_were_lost(engine):
    gone = _evidence(engine, "Temporary note about the migration.")
    engine.observation_upsert(Observation(
        tenant_id=TENANT, user_id="alice", subject="ops", topic="migration", observation_id="obs-legacy",
        content="Migration note.", source_evidence_cids=[gone],
    ))
    engine.knowledge_page_create(KnowledgePage(
        tenant_id=TENANT, user_id="alice", path="ops/migration", title="Migration",
        content_markdown="Migration note.", source_evidence_cids=[gone],
    ))
    # Simulate a source lost without the cascade (e.g. rows written before it existed).
    now = utc_now()
    if isinstance(engine, LocalMemoryEngine):
        engine.evidence[engine._evidence_key(TENANT, "main", gone)].retired_at = now
    else:
        with engine._lock:
            conn = engine._connect(TENANT)
            conn.execute("UPDATE evidence SET retired_at = ? WHERE cid = ?", (dt_to_json(now), gone))
            conn.commit()
    assert engine.observation_list(TENANT) == []
    assert engine.knowledge_page_list(TENANT) == []


def _model(model_id, cid):
    return {"tenant_id": TENANT, "branch": "main", "model_id": model_id, "owner_id": "alice",
            "name": model_id, "question": f"What about {model_id}?", "scope": {},
            "created_at": "2026-10-22T00:00:00+00:00", "updated_at": "2026-10-22T00:00:00+00:00",
            "status": "ready", "answer": {"text": f"{model_id} answer", "citations": []},
            "corpus_fingerprint": "abc", "revisions": [], "source_evidence_cids": [cid]}


def test_forget_and_document_save_invalidate_only_dependent_models(engine):
    first = _evidence(engine, "Launch is in Lisbon.")
    second = _evidence(engine, "Budget is ten thousand.")
    engine.save_mental_model_record(TENANT, "launch", _model("launch", first))
    engine.save_mental_model_record(TENANT, "budget", _model("budget", second))

    engine.forget(TENANT, first)
    assert engine.get_mental_model_record(TENANT, "launch")["answer"] is None
    kept = engine.get_mental_model_record(TENANT, "budget")
    assert kept["answer"] == {"text": "budget answer", "citations": []} and kept["version"] == 1

    # An unrelated document publication retires nothing the model cites.
    with engine.source_transaction(TENANT):
        cid = engine.append_evidence(Evidence(
            TENANT, "alice", "user", "document", "Unrelated handbook line.",
            document_segment_id="doc/1", session_id="doc-session"))
        engine.save_document_record(TENANT, "alice", "handbook", {
            "schema_version": 1, "tenant_id": TENANT, "branch": "main", "owner_id": "alice",
            "document_id": "handbook", "revision": 1, "created_at": "2024-01-01T00:00:00+00:00",
            "updated_at": "2024-01-01T00:00:00+00:00", "deleted": False, "settings": {},
            "segments": [{"segment_id": "doc/1", "cid": cid}], "retired_segments": [],
            "receipts": [{"operation_id": "op-1", "action": "create", "revision": 1, "request_hash": "1" * 64}],
        })
    assert engine.get_mental_model_record(TENANT, "budget")["version"] == 1


def test_mcp_forget_reads_only_the_erased_cid_across_branches(engine, monkeypatch):
    from mnemosyne.mcp_tools import MemoryTools

    tools = MemoryTools(engine)
    cid = _evidence(engine, "Vault code is 4471.")
    tools.branch("side", from_branch="main", tenant_id=TENANT, role="operator", source_trust_tier=0)
    original = engine._review_evidence
    calls = []

    def observe(tenant_id, review):
        calls.append(review.cid)
        yield from original(tenant_id, review)

    monkeypatch.setattr(engine, "_review_evidence", observe)
    result = tools.forget(tenant_id=TENANT, cid=cid, role="operator", source_trust_tier=0)
    assert result["erased"] is True and set(result["branches_erased"]) == {"main", "side"}
    assert calls and set(calls) == {cid}
    assert all(engine.get_evidence(TENANT, cid, name) is None for name in ("main", "side"))


def test_discard_removes_branch_observations_and_pages(engine):
    engine.branch("exp", tenant_id=TENANT)
    cid = engine.append_evidence(Evidence(TENANT, "alice", "user", "chat", "Scratch note.", trust_tier=1), branch="exp")
    engine.observation_upsert(Observation(
        tenant_id=TENANT, user_id="alice", subject="s", topic="t", content="Scratch.",
        source_evidence_cids=[cid], branch="exp",
    ), branch="exp")
    engine.knowledge_page_create(KnowledgePage(
        tenant_id=TENANT, user_id="alice", path="scratch/page", title="Scratch",
        content_markdown="Scratch.", source_evidence_cids=[cid], branch="exp",
    ), branch="exp")
    engine.discard("exp", tenant_id=TENANT)
    assert engine.observation_list(TENANT, branch="exp", status="all") == []
    assert engine.knowledge_page_list(TENANT, branch="exp", status="all") == []


def test_bookkeeping_metadata_patches_keep_automatic_pages(engine):
    from mnemosyne.answering import AnswerReadContext
    from mnemosyne.knowledge_maintenance import KnowledgeMaintenanceWorker, read_knowledge_context
    from mnemosyne.models import Assertion

    context = AnswerReadContext(TENANT, user_id="alice", role="agent", source_trust_tier=1)
    cids = []
    for text, predicate, value in (("Atlas runs Debian.", "runs", "Debian"),
                                   ("Atlas hosts our deployment service.", "hosts", "deployment service")):
        cid = _evidence(engine, text)
        cids.append(cid)
        engine.upsert_assertion(Assertion(
            TENANT, "Atlas", predicate, value, user_id="alice", status="active", source_evidence_cids=[cid],
            trust_tier=1, calibration={"projection_kind": "direct_user", "epistemic_class": "direct_user",
                                       "source_spans": [{"cid": cid, "start": 0, "end": len(text), "quote": text}]}))
    KnowledgeMaintenanceWorker(engine, context).run_once()
    assert len(read_knowledge_context(engine, context, "Atlas")) == 1

    engine.update_evidence_metadata(TENANT, cids[0], {"retrieval_index_retry": {"attempts": 1, "error": "TimeoutError"}})
    engine.update_evidence_metadata(TENANT, cids[0], {"lifecycle": {"state": "evaluated"}})
    assert len(read_knowledge_context(engine, context, "Atlas")) == 1
    assert engine.knowledge_page_list(TENANT, status="stale") == []

    engine.update_evidence_metadata(TENANT, cids[0], {"some_unknown_key": 1})
    assert read_knowledge_context(engine, context, "Atlas") == []
    assert [p.title for p in engine.knowledge_page_list(TENANT, status="stale")] == ["Unavailable topic"]


def test_failed_retirement_restores_saved_answer(tmp_path, monkeypatch):
    with LocalMemoryEngine(tmp_path / "store.json") as store:
        cids = {name: _evidence(store, f"My {name} plan.") for name in ("launch", "travel")}
        saved = {name: store.save_mental_model_record(TENANT, name, _model(name, cid)) for name, cid in cids.items()}

        def fail():
            raise OSError("receipt failed")

        with monkeypatch.context() as patch:
            patch.setattr(store, "_persist", fail)
            with pytest.raises(OSError, match="receipt failed"):
                store.retire_evidence(TENANT, cids["launch"])
        assert {key: store.get_mental_model_record(TENANT, key) for key in saved} == saved
        assert store.retire_evidence(TENANT, cids["launch"])
        assert store.get_mental_model_record(TENANT, "launch")["answer"] is None


@pytest.mark.parametrize("legal_blind", [False, True])
def test_reverse_chain_erasure_respects_surviving_support_and_does_not_rescan_lineage(legal_blind):
    from mnemosyne._engine_custody import derived_evidence_forget_plan

    class Parents(list):
        scans = 0

        def __iter__(self):
            Parents.scans += 1
            return super().__iter__()

    path = [str(n) for n in range(1, 121)]
    rows = [(key, {"source_evidence_cids": Parents([str(int(key) - 1)])}) for key in reversed(path)]
    rows.extend([("mixed", {"source_evidence_cids": ["120", "kept"]}),
                 ("digest", {"summary": {"kind": "session_digest", "source_evidence_cids": ["120", "kept"]}}),
                 ("other", {"source_evidence_cids": ["kept"]})])
    erased, retained = derived_evidence_forget_plan("0", rows, legal_blind=legal_blind)
    assert erased == [*path, *(["mixed"] if legal_blind else []), "digest"]
    assert retained == ({} if legal_blind else {"mixed": {"source_evidence_cids": ["kept"], "derived_source_custody": "incomplete"}})
    assert Parents.scans <= 2 * len(path)
