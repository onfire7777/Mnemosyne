"""FIX lane: candidate-scan memo must not outlive ``access_policy.expires_at``.

Adversarial-review finding (verified by live repro on both engines): the B2
candidate memo — and the sqlite scan-oracle memo, which serves scans through
the hydrated oracle's own candidate memo — keyed staleness purely on write
fingerprints. ``may_read_item`` is time-dependent through ``expires_at``, so a
scan cached pre-expiry kept serving an item after its deadline passed with no
intervening write: memo-on ``retrieve()`` returned evidence a fresh scan
denies. Entries now carry the earliest future expiry in scope and are treated
as stale once the clock crosses it (engine.py ``_candidate_hits`` /
``_candidate_memo_deadline``); the fix is proven here on the Local memo, the
sqlite scan-oracle path, and end-to-end ``retrieve()``.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from mnemosyne.access_policy import expiry_deadline
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import seed_evidence

TENANT = "t-expiry"

def _expiring_evidence(now: datetime) -> Evidence:
    expires = (now + timedelta(minutes=1)).isoformat()
    return Evidence(
        tenant_id=TENANT,
        user_id="u1",
        actor="user",
        source_type="chat",
        content="helios deadline secret fact",
        access_policy={"tenant": TENANT, "expires_at": expires},
    )


def test_expiry_deadline_parses_only_flippable_values() -> None:
    aware = expiry_deadline("2999-01-02T03:04:05+00:00")
    assert aware is not None and aware.tzinfo is not None
    assert expiry_deadline("2999-01-02T03:04:05Z") == aware
    # Naive values are pinned to UTC, matching _expired.
    assert expiry_deadline("2999-01-02T03:04:05") == aware
    # Absent never expires; unparseable is permanently expired — neither can
    # flip a decision later, so neither imposes a deadline.
    assert expiry_deadline(None) is None
    assert expiry_deadline("") is None
    assert expiry_deadline("not-a-date") is None


def test_local_memo_entry_goes_stale_at_policy_expiry(monkeypatch, expiry_clock) -> None:
    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
    engine = LocalMemoryEngine()
    cid = engine.append_evidence(_expiring_evidence(expiry_clock[0]))
    filt = {"tenant_id": TENANT, "branch": "main"}

    scans = 0
    real_scan = LocalMemoryEngine._candidate_hits_uncached

    def counting_scan(self: LocalMemoryEngine, f: dict) -> list:
        nonlocal scans
        scans += 1
        return real_scan(self, f)

    monkeypatch.setattr(LocalMemoryEngine, "_candidate_hits_uncached", counting_scan)

    pre = engine._candidate_hits(dict(filt))
    assert cid in {hit.id for hit in pre}
    # Pre-deadline repeats still HIT the memo — expiry awareness must not
    # degrade the memo into a per-call rescan.
    assert {hit.id for hit in engine._candidate_hits(dict(filt))} == {cid}
    assert [h.id for h in engine.passage_candidates(filt)] == [cid]
    assert scans == 1

    expiry_clock[0] += timedelta(minutes=1)

    assert engine.passage_candidates(filt) == []
    assert engine._candidate_hits(filt) == []
    assert scans == 2  # stale entry was discarded and rescanned
    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "0")
    assert engine._candidate_hits(dict(filt)) == []  # parity with uncached


@pytest.mark.parametrize("record", [False, True])
def test_local_memo_survives_authorization_but_not_a_new_answer(monkeypatch, tmp_path, record):
    from contextlib import closing
    from unittest.mock import patch

    from mnemosyne.mcp_tools import MemoryTools

    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
    path = tmp_path / "store.json"
    issued = set()

    def prepare():
        packet = tools.prepare_context(TENANT, "u1", "s", "Who is my employer?", record=record)
        if record:
            assert packet["receipt_id"] not in issued
            issued.add(packet["receipt_id"])
        return [h["id"] for h in packet["hits"]]

    with closing(LocalMemoryEngine(store_path=path)) as engine:
        tools = MemoryTools(engine)
        first = seed_evidence(engine, TENANT, "u1", "I work for Coast.", access_policy={"tenant": TENANT})
        with patch.object(engine, "_candidate_hits_uncached", wraps=engine._candidate_hits_uncached) as scan:
            before = prepare()
            calls = scan.call_count
            assert first in before and calls
            assert prepare() == before
            assert scan.call_count == calls
            filt = {"tenant_id": TENANT, "branch": "main"}
            snapshot = [h.to_dict() for h in engine._candidate_hits(filt)]
            assert [h.to_dict() for h in engine._candidate_hits(dict(filt))] == snapshot
            assert scan.call_count == calls + 1
        latest = seed_evidence(engine, TENANT, "u1", "I now work for Ridge.", access_policy={"tenant": TENANT})
        assert prepare()[0] == latest

    with closing(LocalMemoryEngine(store_path=path)) as reopened:
        ledger = MemoryTools(reopened)._learning_runtime().writer.read(TENANT)
        assert set(ledger["receipts"]) == issued
        receipts = [row["diff"] for row in reopened.audit_log if row["op"] == "authorize_write"]
        assert [(r["operation"], r["allowed"]) for r in receipts] == [("prepare_context", True)] * 3


def test_sqlite_scan_oracle_respects_policy_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expiry_clock
) -> None:
    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
    engine = SqliteEngine(tmp_path / "root")
    try:
        cid = engine.append_evidence(_expiring_evidence(expiry_clock[0]))
        filt = {"tenant_id": TENANT, "branch": "main"}

        oracle1 = engine._scan_oracle(dict(filt))
        assert cid in {hit.id for hit in oracle1._candidate_hits(dict(filt))}

        expiry_clock[0] += timedelta(minutes=1)

        oracle2 = engine._scan_oracle(dict(filt))
        # The finding's exact shape: the memo hands back the SAME hydrated
        # oracle (no write happened) — its internal scan must still re-gate.
        assert oracle2 is oracle1
        assert oracle2._candidate_hits(dict(filt)) == []

        monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "0")
        assert engine._scan_oracle(dict(filt))._candidate_hits(dict(filt)) == []
    finally:
        engine.close()


@pytest.mark.parametrize("record_access", [False, True])
def test_retrieve_never_serves_expired_item_from_memo(monkeypatch, expiry_clock, record_access):
    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
    engine = LocalMemoryEngine()
    cid = engine.append_evidence(_expiring_evidence(expiry_clock[0]))

    # Exercise both the untouched memo and one refreshed with access marks.
    before = engine.retrieve("helios deadline", TENANT, record_access=record_access)
    assert cid in {hit.id for hit in before.hits}

    expiry_clock[0] += timedelta(minutes=1)

    memo_on = engine.retrieve("helios deadline", TENANT)
    assert memo_on.hits == []
    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "0")
    assert engine.retrieve("helios deadline", TENANT).hits == []


@pytest.mark.parametrize("cause", ["revoke", "expire"])
def test_shared_scan_rechecks_both_readers(monkeypatch, expiry_clock, cause):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
    engine = LocalMemoryEngine()
    policy = {"allow_principals": ["alice", "bob"], "expires_at": (expiry_clock[0] + timedelta(minutes=1)).isoformat()}
    cid = seed_evidence(engine, TENANT, "alice", "helios", access_policy=policy)
    row = engine.evidence[engine._evidence_key(TENANT, "main", cid)]
    scope = {"tenant_id": TENANT, "principal": "bob", "user_id": "bob", "role": "reader"}
    scanned, waiting, release = Event(), Event(), Event()
    scan = engine._candidate_hits_uncached

    def pause(*args, **kwargs):
        rows = scan(*args, **kwargs)
        if not scanned.is_set():
            assert [hit.id for hit in rows] == [cid]
            scanned.set()
            assert release.wait(10)
        return rows

    monkeypatch.setattr(engine, "_candidate_hits_uncached", pause)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(engine.lexical_search, "helios", 1, scope)
        try:
            assert scanned.wait(10)
            [(ready, _)] = engine._candidate_memo_inflight.values()
            wait = ready.wait

            def join():
                waiting.set()
                return wait(10)

            monkeypatch.setattr(ready, "wait", join)
            second = pool.submit(engine.lexical_search, "helios", 1, scope)
            assert waiting.wait(10)
            if cause == "expire":
                expiry_clock[0] += timedelta(minutes=1)
            else:
                row.access_policy["allow_principals"].remove("bob")
        finally:
            release.set()
        assert second.result(timeout=10) == []
        assert first.result(timeout=10) == []
    assert engine.lexical_search("helios", 1, scope) == []
