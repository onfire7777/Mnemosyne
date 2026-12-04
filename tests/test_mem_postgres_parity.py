"""Postgres lexical ranking matches SQLite/Local: shared BM25 decides ORDER, not ts_rank_cd."""

from __future__ import annotations

import os
import types
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Assertion, Evidence
from mnemosyne.postgres_engine import PostgresEngine

_QUERY = "project meeting about the Zanzibar trip"
_RARE = "Zanzibar trip is booked."
# Long rows repeating the common query words: ts_rank_cd puts these first, BM25 puts the
# short row holding the one rare term first.
_COMMON = [
    " ".join(["project meeting"] * (3 + i) + [f"agenda item{i} notes"] * 4)
    for i in range(40)
]


class _FakeCursor:
    def __init__(self, page_rows: list[dict[str, Any]], term_rows: list[dict[str, Any]]):
        self._page_rows = page_rows
        self._term_rows = term_rows
        self._rows: list[dict[str, Any]] = []

    def __enter__(self) -> "_FakeCursor":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    def execute(self, sql: str, params: Any = None, *, prepare: bool | None = None) -> None:
        self._rows = []
        if "FROM evidence e" not in sql:
            return
        if "unnest(" in sql:
            self._rows = self._term_rows
        elif "(score, cid) <" not in sql:
            self._rows = self._page_rows

    def fetchall(self) -> list[dict[str, Any]]:
        return self._rows

    def fetchone(self) -> Any:
        return None


def _row(idx: int, content: str, score: float) -> dict[str, Any]:
    return {
        "cid": idx.to_bytes(32, "big"),
        "branch": "main",
        "content": content,
        "metadata": {},
        "trust_tier": 0,
        "sensitivity": 0,
        "access_policy": {},
        "actor": "user",
        "source_type": "chat",
        "document_segment_id": None,
        "retired_at": None,
        "created_at": None,
        "user_id": "u",
        "score": score,
    }


def test_postgres_lexical_rescores_candidates_like_local(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = PostgresEngine("postgresql://unit-test-fake", require_safe_role=False)
    engine._psycopg = types.SimpleNamespace(rows=types.SimpleNamespace(dict_row=object()))
    page = [_row(i + 1, text, 1.0 - i / 100) for i, text in enumerate(_COMMON)]
    # The per-term statement also returns an overlapping common row: it must be deduped.
    terms = [_row(999, _RARE, 0.0), page[0]]

    @contextmanager
    def connect() -> Any:
        yield types.SimpleNamespace(cursor=lambda **_kw: _FakeCursor(page, terms))

    monkeypatch.setattr(engine, "connect", connect)
    monkeypatch.setattr(engine, "_set_tenant", lambda *_a: None)
    monkeypatch.setattr(engine, "_ensure_evidence_lexeme_schema", lambda *_a: None)
    monkeypatch.setattr(engine, "_ensure_evidence_temporal_lexeme_schema", lambda *_a: None)
    filt = {"tenant_id": "t", "branch": "main", "max_trust_tier": 3, "max_sensitivity": 2}
    pg_hits = engine.lexical_search(_QUERY, 8, filt)

    local = LocalMemoryEngine()
    for text in [*_COMMON, _RARE]:
        local.append_evidence(
            Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat", content=text, access_policy={"tenant": "t"})
        )
    local_hits = local.lexical_search(_QUERY, 8, filt)

    assert pg_hits[0].text == _RARE
    assert [h.text for h in pg_hits] == [h.text for h in local_hits]
    assert [round(h.score, 9) for h in pg_hits] == [round(h.score, 9) for h in local_hits]
    assert {h.channel for h in pg_hits} == {"postgres_fts"}


def test_postgres_rare_term_ranks_first_like_local_live() -> None:
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
    pytest.importorskip("psycopg")
    tenant = f"tenant-pg-parity-{uuid4().hex[:12]}"
    filt = {"tenant_id": tenant, "branch": "main", "max_trust_tier": 3, "max_sensitivity": 2}
    long_common = [
        " ".join(["project meeting"] * 12 + [f"agenda item{i} discussed at length"] * 6)
        for i in range(200)
    ]
    results = {}
    for name, engine in (("local", LocalMemoryEngine()), ("postgres", PostgresEngine(dsn))):
        for text in long_common:
            engine.append_evidence(
                Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat", content=text, access_policy={"tenant": tenant})
            )
        rare_cid = engine.append_evidence(
            Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat", content=_RARE, access_policy={"tenant": tenant})
        )
        engine.upsert_assertion(
            Assertion(
                tenant_id=tenant,
                user_id="u",
                subject="Zanzibar trip",
                predicate="status",
                object="booked",
                confidence=0.4,
                source_evidence_cids=[rare_cid],
                access_policy={"tenant": tenant},
            )
        )
        hits = engine.lexical_search(_QUERY, 5, filt)
        results[name] = hits
        assert hits[0].id == rare_cid, name
        assert any(hit.kind == "assertion" for hit in hits), name
    assert [h.kind for h in results["postgres"]] == [h.kind for h in results["local"]]
