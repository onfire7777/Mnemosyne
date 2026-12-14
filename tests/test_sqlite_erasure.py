"""SqliteEngine.forget — full erasure wiring (Phase-2 Task 9).

Mode matrix (tombstone_recompute vs hard_delete_legal) across journal
tombstone/purge, embedding-cache purge, targeted projection invalidation,
deletion_log HMAC (spec §7 invariant 13), and erased-replay blocklist survival;
plus ledger-rebuild ≡ journal-rebuild, the min_corroboration guard vs the
legal-blind bypass, cascade-asymmetry parity, and forget return-shape parity —
all against the ``LocalMemoryEngine`` oracle.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.journal import CIDJournal, journal_filename
from mnemosyne.models import Assertion, Evidence, Hit, Preference
from mnemosyne.privacy import ErasureMode
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import seed_relation

TOMBSTONE = ErasureMode.TOMBSTONE_RECOMPUTE
HARD = ErasureMode.HARD_DELETE_LEGAL


def _ev(tenant: str, content: str, **over) -> Evidence:
    base = dict(
        tenant_id=tenant,
        user_id="user-1",
        actor="user",
        source_type="chat",
        content=content,
        access_policy={"tenant": tenant},
    )
    base.update(over)
    return Evidence(**base)


def _make(root: Path, journal: Path | None = None) -> SqliteEngine:
    return SqliteEngine(root, journal_dir=journal)


def _build_cascade(engine, tenant: str) -> tuple[str, str]:
    """Single-source target ``c`` + independent corroborator ``c2``; assertions,
    a relation, a preference and an entity all reference ``c`` (some solely)."""
    c = engine.append_evidence(_ev(tenant, "Alpha grounding fact about the orchid."))
    c2 = engine.append_evidence(_ev(tenant, "Beta independent corroborator fact."))
    engine.upsert_assertion(
        Assertion(tenant_id=tenant, user_id="user-1", subject="orchid", predicate="is",
                  object="rare", confidence=0.9, status="active", source_evidence_cids=[c])
    )
    engine.upsert_assertion(
        Assertion(tenant_id=tenant, user_id="user-1", subject="garden", predicate="has",
                  object="orchid", confidence=0.9, status="active", source_evidence_cids=[c, c2])
    )
    seed_relation(engine, tenant, "orchid", "in", "garden", source_evidence_cids=[c])
    engine.add_preference(
        Preference(tenant_id=tenant, user_id="user-1", category="tone", statement="be terse",
                   source_evidence_cids=[c])
    )
    engine.register_entity(tenant, "Orchid", source_evidence_cids=[c], access_policy={"tenant": tenant})
    return c, c2


def _journal_records(journal_dir: Path, tenant: str) -> list[dict]:
    return list(CIDJournal(journal_dir / journal_filename(tenant)).records())


def _ledger_state(engine: SqliteEngine, tenant: str, branch: str = "main") -> dict[str, dict]:
    """Read the evidence TABLE directly (export hides erased rows, Local-parity),
    so tombstone rows are visible for ledger-vs-journal rebuild equivalence."""
    conn = engine._connect(tenant)
    return {
        row["cid"]: {"content": row["content"], "erased": bool(row["erased"])}
        for row in conn.execute(
            "SELECT cid, content, erased FROM evidence WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
            (tenant, branch),
        )
    }


def _embedding_cache_count(engine: SqliteEngine, tenant: str, cid: str) -> int:
    conn = engine._connect(tenant)
    row = conn.execute(
        "SELECT COUNT(*) FROM embedding_cache WHERE tenant_id = ? AND cache_key = ?", (tenant, cid)
    ).fetchone()
    return int(row[0])


def _ppr_cache_count(engine: SqliteEngine, tenant: str, branch: str = "main") -> int:
    conn = engine._connect(tenant)
    row = conn.execute(
        "SELECT COUNT(*) FROM graph_ppr_cache WHERE tenant_id = ? AND branch = ?", (tenant, branch)
    ).fetchone()
    return int(row[0])


# --- return-shape parity -----------------------------------------------------


def test_forget_evidence_not_found_shape_matches_local(tmp_path: Path):
    sqlite = _make(tmp_path / "root")
    local = LocalMemoryEngine()
    missing = "a" * 64
    s = sqlite.forget("t", missing)
    ell = local.forget("t", missing)
    assert s == ell == {"erased": False, "reason": "evidence_not_found", "cid": missing,
                        "erasure_mode": "tombstone_recompute"}


@pytest.mark.parametrize("mode", [TOMBSTONE, HARD])
def test_forget_success_return_shape_matches_local(tmp_path: Path, mode: ErasureMode):
    sqlite = _make(tmp_path / "root")
    local = LocalMemoryEngine()
    cs = sqlite.append_evidence(_ev("t", "Return-shape parity evidence."))
    cl = local.append_evidence(_ev("t", "Return-shape parity evidence."))
    rs = sqlite.forget("t", cs, requested_by="legal", erasure_mode=mode)
    rl = local.forget("t", cl, requested_by="legal", erasure_mode=mode)
    assert set(rs) == set(rl) == {"erased", "cid", "erasure_mode", "propagated"}
    assert rs["erased"] is rl["erased"] is True
    assert rs["erasure_mode"] == rl["erasure_mode"] == mode.value
    assert set(rs["propagated"]) == set(rl["propagated"])


# --- tombstone_recompute -----------------------------------------------------


def test_tombstone_hides_evidence_keeps_row_and_journal_marker(tmp_path: Path):
    jdir = tmp_path / "j"
    engine = _make(tmp_path / "root", jdir)
    cid = engine.append_evidence(_ev("t", "Tombstone me but keep the row."))
    result = engine.forget("t", cid, erasure_mode=TOMBSTONE)

    assert result["erased"] is True
    assert engine.get_evidence("t", cid) is None  # hidden from reads
    export = engine.export_tenant("t")
    assert all(item["cid"] != cid for item in export["evidence"])  # export hides erased rows
    # ...but the tombstone row is retained in the ledger table (content shredded);
    # that surviving erased row IS the replay blocklist.
    ledger = _ledger_state(engine, "t")
    assert ledger[cid]["erased"] is True and ledger[cid]["content"] == ""
    # deletion_log keeps the cid (the tombstone row still exists).
    entry = export["deletion_log"][-1]
    assert entry["evidence_cid"] == cid and entry["erasure_mode"] == "tombstone_recompute"
    # journal line is a salted-hash marker, no plaintext.
    recs = {r["cid"]: r for r in _journal_records(jdir, "t")}
    assert recs[cid].get("erased") is True
    assert "salted_hash" in recs[cid] and "content" not in recs[cid]


def test_tombstone_blocklist_survives_replay(tmp_path: Path):
    engine = _make(tmp_path / "root")
    content = "Erased-replay blocklist content."
    cid = engine.append_evidence(_ev("t", content))
    engine.forget("t", cid, erasure_mode=TOMBSTONE)
    # Re-ingesting the identical content is blocked and reuses the erased cid.
    replay = engine.append_evidence(_ev("t", content))
    assert replay == cid
    assert engine.get_evidence("t", cid) is None  # still erased, never resurrected
    assert _ledger_state(engine, "t")[cid]["erased"] is True


# --- hard_delete_legal -------------------------------------------------------


def test_hard_delete_removes_row_and_purges_journal(tmp_path: Path):
    jdir = tmp_path / "j"
    engine = _make(tmp_path / "root", jdir)
    cid = engine.append_evidence(_ev("t", "Legal shred target."))
    result = engine.forget("t", cid, requested_by="legal", erasure_mode=HARD)

    assert result["erased"] is True
    assert engine.get_evidence("t", cid) is None
    export = engine.export_tenant("t")
    assert all(item["cid"] != cid for item in export["evidence"])  # row gone
    assert _journal_records(jdir, "t") == []  # journal line purged


def test_hard_delete_deletion_log_uses_hmac_not_cid(tmp_path: Path):
    engine = _make(tmp_path / "root")
    cid = engine.append_evidence(_ev("t", "HMAC deletion-id target."))
    engine.forget("t", cid, requested_by="legal", erasure_mode=HARD)
    entry = engine.export_tenant("t")["deletion_log"][-1]
    assert entry["erasure_mode"] == "hard_delete_legal"
    assert entry["evidence_cid"] != cid  # cid replaced by the HMAC id
    assert len(entry["evidence_cid"]) == 64


def _walk_strings(value) -> "list[str]":
    """Every string anywhere in a nested dict/list/tuple structure."""
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            out.extend(_walk_strings(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            out.extend(_walk_strings(item))
    return out


def _source_plus_derived(engine, tenant: str, content: str) -> tuple[str, str]:
    """A source cid + a derived note (source_evidence_cids=[source]) that the
    cascade erases, so ``propagated`` carries an erased-derived cid to redact."""
    cid = engine.append_evidence(_ev(tenant, content))
    derived = engine.append_evidence(
        _ev(tenant, f"Derived note about: {content}", source_type="derived-note",
            metadata={"source_evidence_cids": [cid]})
    )
    return cid, derived


def test_class13_sha256_guess_finds_no_cid_in_deletion_log(tmp_path: Path):
    """Spec §7 invariant 13: after a hard delete, no retained deletion record
    exposes the cid, nor any sha256 of guessable inputs that could confirm it."""
    engine = _make(tmp_path / "root")
    content = "Confidential SSN 123-45-6789 to be legally shredded."
    cid = engine.append_evidence(_ev("t", content))
    engine.forget("t", cid, requested_by="legal", erasure_mode=HARD)
    deletion_log = engine.export_tenant("t")["deletion_log"]
    guesses = {
        cid,
        hashlib.sha256(content.encode()).hexdigest(),
        hashlib.sha256(cid.encode()).hexdigest(),
    }
    [entry] = deletion_log
    assert (entry["erasure_mode"], entry["requested_by"]) == (HARD, "legal")
    assert entry["evidence_cid"] not in guesses


def test_class13_no_erased_cid_in_deletion_log_propagated_or_audit(tmp_path: Path):
    """Spec §7 invariant 13: NO retained record — the deletion_log record's WHOLE
    nested ``propagated`` structure and the forget audit row — exposes the erased
    source cid, any erased-derived cid, or sha256(guess) of either."""
    engine = _make(tmp_path / "root")
    cid, derived = _source_plus_derived(engine, "t", "Legally shredded fact.")
    result = engine.forget("t", cid, requested_by="legal", erasure_mode=HARD)
    assert derived in result["propagated"]["erased_derived_evidence"]

    export = engine.export_tenant("t")
    erased = {cid, derived}
    guesses = {hashlib.sha256(item.encode()).hexdigest() for item in erased}

    for entry in export["deletion_log"]:
        strings = set(_walk_strings(entry))
        assert not (erased & strings), "erased/derived cid leaked into deletion_log propagated"
        assert not (guesses & strings), "sha256(guess) leaked into deletion_log"

    forget_rows = [row for row in export["audit_log"] if row["op"] == "forget"]
    assert forget_rows
    for row in forget_rows:
        strings = set(_walk_strings(row))
        assert not (erased & strings), "erased/derived cid leaked into the forget audit row"
        assert not (guesses & strings), "sha256(guess) leaked into the forget audit row"


def test_hard_delete_audit_target_is_placeholder_tombstone_keeps_cid(tmp_path: Path):
    """The hard-delete forget audit row uses a placeholder target_id (invariant 13),
    while a tombstone_recompute forget KEEPS target_id == cid (its ledger row is
    the replay blocklist, so no confirmation oracle is created)."""
    engine = _make(tmp_path / "root")
    hard_cid = engine.append_evidence(_ev("t", "Hard-delete target."))
    engine.forget("t", hard_cid, requested_by="legal", erasure_mode=HARD)
    hard_forget = next(r for r in engine.export_tenant("t")["audit_log"] if r["op"] == "forget")
    assert hard_forget["target_id"] != hard_cid
    assert len(hard_forget["target_id"]) == 64  # HMAC placeholder

    tomb_cid = engine.append_evidence(_ev("t", "Tombstone target."))
    engine.forget("t", tomb_cid, erasure_mode=TOMBSTONE)
    tomb_forget = next(
        r for r in engine.export_tenant("t")["audit_log"]
        if r["op"] == "forget" and r["target_id"] == tomb_cid
    )
    assert tomb_forget["target_id"] == tomb_cid


def test_hard_delete_referential_consistency_and_caller_return_truth(tmp_path: Path):
    """Within the retained record the erased source cid maps to ONE stable
    placeholder wherever it is referenced (still internally analyzable), and
    forget's RETURN value keeps the real cids (the caller sees the truth)."""
    engine = _make(tmp_path / "root")
    cid, derived = _source_plus_derived(engine, "t", "Consistency target.")
    result = engine.forget("t", cid, requested_by="legal", erasure_mode=HARD)

    # Caller sees real cids.
    assert result["cid"] == cid
    assert derived in result["propagated"]["erased_derived_evidence"]

    export = engine.export_tenant("t")
    entry = next(e for e in export["deletion_log"] if e.get("erasure_mode") == "hard_delete_legal")
    cascade = entry["propagated"]["standing_cascade"]
    source_placeholder = cascade["source_cid"]
    assert source_placeholder != cid
    assert source_placeholder in cascade["affected_cids"]
    forget_rows = [r for r in export["audit_log"] if r["op"] == "forget"]
    assert forget_rows and all(r["target_id"] == source_placeholder for r in forget_rows)


# --- erasure propagation: embedding cache + projections ----------------------


@pytest.mark.parametrize("mode", [TOMBSTONE, HARD])
def test_embedding_cache_purged_both_modes(tmp_path: Path, mode: ErasureMode):
    engine = _make(tmp_path / "root")
    cid = engine.append_evidence(_ev("t", "Cached-vector target evidence."))
    conn = engine._connect("t")
    with conn:  # a row as an older build's mirror left it; nothing writes the table now
        conn.execute(
            "INSERT INTO embedding_cache (tenant_id, cache_key, model_id, embedding, dims, created_at) "
            "VALUES ('t', ?, 'legacy-model', x'00', 1, '')",
            (cid,),
        )
    assert _embedding_cache_count(engine, "t", cid) == 1
    engine.forget("t", cid, requested_by="legal", erasure_mode=mode)
    assert _embedding_cache_count(engine, "t", cid) == 0  # privacy class 13


@pytest.mark.parametrize("mode", [TOMBSTONE, HARD])
def test_graph_ppr_cache_invalidated_on_forget(tmp_path: Path, mode: ErasureMode):
    engine = _make(tmp_path / "root")
    c, _c2 = _build_cascade(engine, "t")
    engine.refresh_graph_ppr_cache(["orchid"], 8, tenant_id="t", branch="main")
    assert _ppr_cache_count(engine, "t") >= 1
    engine.forget("t", c, requested_by="legal", erasure_mode=mode)
    assert _ppr_cache_count(engine, "t") == 0  # targeted invalidation of the branch's rows


# --- ledger-rebuild ≡ journal-rebuild ---------------------------------------


@pytest.mark.parametrize("mode", [TOMBSTONE, HARD])
def test_ledger_rebuild_equals_journal_rebuild(tmp_path: Path, mode: ErasureMode):
    """The journal and the ledger agree on which cids are live vs erased/absent
    after erasure, in both modes (a rebuild from either yields the same state)."""
    jdir = tmp_path / "j"
    engine = _make(tmp_path / "root", jdir)
    c, c2 = _build_cascade(engine, "t")
    engine.forget("t", c, requested_by="legal", erasure_mode=mode)

    # Ledger view: the evidence table (tombstone rows retained, erased flagged).
    ledger = {cid: state["erased"] for cid, state in _ledger_state(engine, "t").items()}
    # Journal view: a purged cid is absent; a tombstoned cid carries erased=True.
    journal = {r["cid"]: bool(r.get("erased")) for r in _journal_records(jdir, "t")}

    assert set(journal) == set(ledger)  # same cids present in both
    live_ledger = {cid for cid, erased in ledger.items() if not erased}
    live_journal = {cid for cid, erased in journal.items() if not erased}
    assert live_ledger == live_journal == {c2}
    if mode is HARD:
        assert c not in ledger and c not in journal  # both dropped the row entirely


# --- guard vs legal-blind ----------------------------------------------------


def test_min_corroboration_guard_blocks_operator_hard_delete_parity(tmp_path: Path):
    sqlite = _make(tmp_path / "root")
    local = LocalMemoryEngine()
    cs, _ = _build_cascade(sqlite, "t")
    cl, _ = _build_cascade(local, "t")
    rs = sqlite.forget("t", cs, requested_by="operator", erasure_mode=HARD)
    rl = local.forget("t", cl, requested_by="operator", erasure_mode=HARD)
    assert rs["erased"] is rl["erased"] is False
    assert rs["reason"] == rl["reason"] == "min_corroboration_for_delete"
    assert rs["min_corroboration_for_delete"] == rl["min_corroboration_for_delete"]
    assert len(rs["blocking_assertions"]) == len(rl["blocking_assertions"]) == 1
    # Refusal has no side effects: the row is untouched.
    assert sqlite.get_evidence("t", cs) is not None


def test_legal_blind_bypasses_guard(tmp_path: Path):
    engine = _make(tmp_path / "root")
    c, _c2 = _build_cascade(engine, "t")
    # Operator is blocked; legal shreds regardless (corroboration-blind).
    assert engine.forget("t", c, requested_by="operator", erasure_mode=HARD)["erased"] is False
    result = engine.forget("t", c, requested_by="legal", erasure_mode=HARD)
    assert result["erased"] is True
    assert engine.get_evidence("t", c) is None


# --- cascade-asymmetry parity vs Local --------------------------------------


def test_cascade_asymmetry_shape_parity_vs_local(tmp_path: Path):
    """The tombstone cascade shape matches Local's exactly: branch-scoped
    assertions/relations and tenant-scoped preferences/entities all cascade with
    the same category counts (exact ids/timestamps are per-instance volatile, so
    parity is on cascade shape — the meaningful invariant)."""
    sqlite = _make(tmp_path / "root")
    local = LocalMemoryEngine()
    cs, _ = _build_cascade(sqlite, "t")
    cl, _ = _build_cascade(local, "t")
    assert cs == cl  # deterministic subject-scoped cid
    ps = sqlite.forget("t", cs, erasure_mode=TOMBSTONE)["propagated"]
    pl = local.forget("t", cl, erasure_mode=TOMBSTONE)["propagated"]

    list_keys = [
        "retracted_assertions", "trimmed_assertions", "retracted_preferences",
        "trimmed_preferences", "expired_relations", "trimmed_relations",
        "removed_entities", "trimmed_entities", "erased_derived_evidence",
        "retained_derived_evidence", "trimmed_derived_evidence",
    ]
    for key in list_keys:
        assert len(ps[key]) == len(pl[key]), key
    # Concrete cascade: the sole-source assertion/relation/preference retract,
    # the co-sourced assertion trims to the surviving corroborator, the entity
    # (tenant-scoped, sole source) is removed.
    assert len(ps["retracted_assertions"]) == 1
    assert len(ps["trimmed_assertions"]) == 1
    assert len(ps["retracted_preferences"]) == 1
    assert len(ps["expired_relations"]) == 1
    assert ps["removed_entities"] == pl["removed_entities"]
    assert ps["standing_cascade"]["erasure_mode"] == pl["standing_cascade"]["erasure_mode"]


def test_forget_is_branch_scoped_leaves_other_branch(tmp_path: Path):
    """Local-match: the evidence/assertion/relation cascade is scoped to the
    ``branch`` argument, so a copy on another branch survives untouched."""
    engine = _make(tmp_path / "root")
    cid = engine.append_evidence(_ev("t", "Branch-scoped erasure evidence."))
    engine.branch("feature", frm="main", tenant_id="t")
    assert engine.get_evidence("t", cid, branch="feature") is not None
    engine.forget("t", cid, branch="main", requested_by="legal", erasure_mode=HARD)
    assert engine.get_evidence("t", cid, branch="main") is None  # erased on main
    survived = engine.get_evidence("t", cid, branch="feature")
    assert survived is not None and survived.erased is False  # feature branch intact


@pytest.mark.parametrize("backend", ["local", "sqlite"])
@pytest.mark.parametrize("mode,requested_by", [(TOMBSTONE, "user"), (HARD, "legal")])
def test_forget_leaves_no_source_text_in_store_files(tmp_path: Path, backend, mode, requested_by):
    """Derived rows that lose their last source are scrubbed, and on SQLite the old
    pages leave the db file and the WAL while the engine is still open."""
    secret = "zanzibar-plutonium-7731"
    engine = LocalMemoryEngine(store_path=tmp_path / "store.json") if backend == "local" else _make(tmp_path)
    cid = engine.append_evidence(_ev("t", f"I live in {secret}."))
    engine.upsert_assertion(
        Assertion(tenant_id="t", user_id="user-1", subject="user", predicate="residence", object=secret,
                  status="active", source_evidence_cids=[cid], calibration={"source_quote": f"I live in {secret}."})
    )
    seed_relation(engine, "t", "user", "lives_in", secret, source_evidence_cids=[cid])
    engine.add_preference(
        Preference(tenant_id="t", user_id="user-1", category="tone", statement=f"mention {secret}",
                   source_evidence_cids=[cid])
    )
    assert engine.forget("t", cid, requested_by=requested_by, erasure_mode=mode)["erased"] is True
    leaking = [path.name for path in tmp_path.rglob("*") if path.is_file() and secret.encode() in path.read_bytes()]
    assert leaking == []
    engine.close()


def test_stale_write_back_cannot_undo_a_forget(tmp_path: Path):
    """A recall reads its rows under the write lock, and a writer that still holds a
    pre-forget snapshot cannot put the erased content back."""
    reader, other = _make(tmp_path), _make(tmp_path)  # two processes on one store
    cid = reader.append_evidence(_ev("t", "my SSN is 123-45-6789"))
    hit = Hit(id=cid, kind="evidence", tenant_id="t", branch="main", text="x", score=1.0, channel="lexical")
    # Observe actual statements on the writing connection. Reading the entire vector
    # and content to increment a counter scales poorly for large documents.
    conn = reader._connect("t")
    trace = []
    conn.set_trace_callback(lambda sql: trace.append((sql.lower(), conn.in_transaction)))
    try:
        assert reader._record_retrieval_access([hit]) == {"assertions": 0, "evidence": 1}
    finally:
        conn.set_trace_callback(None)
    reads = [sql for sql, locked in trace if locked and "from evidence " in sql and sql.startswith("select")]
    assert reads and all("*" not in sql and "embedding" not in sql and "content" not in sql for sql in reads)

    # Ask SQLite whether a competing write can begin at the instant the metadata
    # is read. A second connection with no wait makes the lock check deterministic.
    other._connect("t").execute("PRAGMA busy_timeout = 0")
    conflicts = []

    def try_forget(sql):
        if not conflicts and sql.lstrip().upper().startswith("SELECT") and "FROM EVIDENCE " in sql.upper():
            try:
                other.forget("t", cid)
            except sqlite3.OperationalError as exc:
                conflicts.append(exc.sqlite_errorcode)

    conn.set_trace_callback(try_forget)
    try:
        assert reader.update_evidence_metadata("t", cid, {"topic": "x"})
    finally:
        conn.set_trace_callback(None)
    assert conflicts == [sqlite3.SQLITE_BUSY]
    assert other.forget("t", cid)["erased"]
    assert not reader.update_evidence_metadata("t", cid, {"topic": "stale"})
    row = reader._connect("t").execute("SELECT erased, content FROM evidence WHERE cid = ?", (cid,)).fetchone()
    assert tuple(row) == (1, "")
    reader.close()
    other.close()


def test_residue_cleanup_counts_then_removes_what_older_versions_left(tmp_path: Path) -> None:
    from mnemosyne.consolidation import ConsolidationWorker
    from mnemosyne.residue import residue_cleanup
    from mnemosyne.sqlite_schema import pack_embedding

    engine = SqliteEngine(tmp_path)
    erased, kept = (engine.append_evidence(_ev("t", text)) for text in ("Vault code 4417.", "Deploys run on Fridays."))
    engine.set_evidence_embedding("t", erased, [0.1] * 8)
    engine.forget("t", erased)
    conn = engine._connect("t")
    assert conn.execute("SELECT embedding FROM evidence WHERE cid = ?", (erased,)).fetchone()[0] is None
    ConsolidationWorker(engine, gate_cases=[]).run_queue_payload(
        {"tenant_id": "t", "source_evidence_cids": [kept], "passes": ["summarizer"]})
    with conn:  # what older versions left: the erased vector, the cache mirror, a finished job with its result
        conn.execute("UPDATE evidence SET embedding = ? WHERE cid = ?", (pack_embedding([0.1] * 8), erased))
        conn.execute("INSERT INTO embedding_cache VALUES ('t', ?, 'm', ?, 8, 0, 'x')", (kept, pack_embedding([0.1] * 8)))
        conn.execute("INSERT INTO runtime_jobs(id, tenant_id, kind, status, result, created_at, updated_at) "
                     "VALUES ('j', 't', 'consolidate_evidence', 'complete', '{}', 'x', 'x')")
    expected = {"erased_rows": 1, "embedding_cache_rows": 1, "finished_jobs": 1, "single_source_gists": 1}
    dry = residue_cleanup(engine)
    assert {key: value for key, value in dry["counts"].items() if value} == expected
    assert residue_cleanup(engine)["counts"] == dry["counts"]  # the scan changes nothing
    applied = residue_cleanup(engine, apply=True)
    assert applied["ok"] and not any(applied["after"].values())
    assert not any(residue_cleanup(engine)["counts"].values())
    assert engine.retrieve(query="Deploys Fridays", tenant_id="t").hits
    engine.close()


def test_concurrent_preference_replay_keeps_one_row(tmp_path: Path, monkeypatch):
    """add_preference reads under the write lock: a second engine's replay waits, then dedups."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    def pref(pid):
        return Preference(id=pid, tenant_id="t", user_id="u", category="format", statement="terse",
                          source_evidence_cids=["c1"], access_policy={"tenant": "t"})

    with _make(tmp_path) as first, _make(tmp_path) as second, ThreadPoolExecutor(1) as pool:
        started, racing = Event(), []
        second._connect("t").set_trace_callback(lambda sql: started.set() if sql.startswith("BEGIN") else None)
        oracle = first._preference_oracle

        def oracle_then_race(*args):
            result = oracle(*args)
            racing.append(pool.submit(second.add_preference, pref("p-2")))
            assert started.wait(5)
            return result

        monkeypatch.setattr(first, "_preference_oracle", oracle_then_race)
        assert first.add_preference(pref("p-1")) == "p-1"
        assert racing[0].result(timeout=5) == "p-1"
        assert [p["id"] for p in first.export_tenant("t")["preferences"]] == ["p-1"]


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_trimmed_belief_keeps_no_text_of_the_forgotten_source(tmp_path: Path, backend):
    from mnemosyne.mcp_tools import MemoryTools

    engine = LocalMemoryEngine() if backend == "local" else _make(tmp_path)
    tools = MemoryTools(engine)
    erased = tools.capture(tenant_id="t", user_id="u", actor="user", source_type="chat",
                           content="I live in Rotterdam with my partner Xandrius.")["cid"]
    kept = tools.capture(tenant_id="t", user_id="u", actor="user", source_type="chat",
                         content="Yes, I live in Rotterdam.", session_id="s2")["cid"]
    result = engine.forget("t", erased, requested_by="user")
    assert result["propagated"]["trimmed_assertions"]
    [belief] = [row for row in engine.export_tenant("t")["assertions"] if row["status"] == "active"]
    assert belief["source_evidence_cids"] == [kept] and belief["object"] == "Rotterdam"
    assert "Xandrius" not in json.dumps(belief) and erased not in json.dumps(belief["calibration"])
