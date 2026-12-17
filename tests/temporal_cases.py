"""Dated retrieval scenarios with explicit source text and independent expected decisions."""
from __future__ import annotations

import os
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.postgres_engine import PostgresEngine
from mnemosyne.retrieval import HashingEmbeddingProvider, RetrievalAdapters
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import seed_evidence


def make_engine(
    backend: str, tmp_path: Path, adapters: RetrievalAdapters | None = None, *, backend_defaults: bool = False,
) -> Any:
    if backend == "local":
        return LocalMemoryEngine(adapters=adapters)
    if backend == "sqlite":
        return SqliteEngine(tmp_path / f"mem_{uuid4().hex[:8]}", adapters=adapters)
    if backend == "postgres":
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        if adapters is None and not backend_defaults:
            adapters = RetrievalAdapters(
                embedding=HashingEmbeddingProvider(dims=1024),
            )
        return PostgresEngine(dsn, adapters=adapters)
    raise ValueError(backend)


type DatedText = tuple[str, datetime]
type CalendarCase = tuple[str, str, tuple[DatedText, ...], bool, str | None, tuple[DatedText, ...]]
_ZONES = ("America/Los_Angeles", "UTC")


def answer(label: str, query: str, *docs: DatedText, evaluated_at: str | None = None,
           distractors: tuple[DatedText, ...] = ()) -> CalendarCase:
    """Require every cited document, including both sides of comparisons."""
    return label, query, docs, False, evaluated_at, distractors


def abstain(label: str, query: str, *docs: DatedText, evaluated_at: str | None = None) -> CalendarCase:
    return label, query, docs, True, evaluated_at, ()


def check_cases(
    backend: str, tmp_path: Path, group: str, cases: Iterable[CalendarCase], *,
    zones: tuple[str | None, ...] = _ZONES,
    adapters: RetrievalAdapters | None = None,
) -> None:
    with make_engine(backend, tmp_path, adapters) as engine:
        checked = False
        for case in cases:
            check_result(engine, backend, group, case, zones=zones)
            checked = True
        assert checked, f"{group} had no calendar cases"


def check_result(engine, backend, group, case: CalendarCase, *, zones=_ZONES, calibrator=None, no_reranker=False):
    assert zones, f"{group} had no query time zones"
    label, query, docs, expect_abstain, evaluated_at, distractors = case
    tenant = f"t_{group}_{label}_{backend}_{uuid4().hex[:6]}"
    if calibrator is not None:
        engine.set_isotonic_calibrator(tenant, calibrator)
    sources = {}
    required = set()
    for i, (content, created_at) in enumerate(docs + distractors):
        cid = seed_evidence(engine, tenant, "u1", content, created_at=created_at)
        sources[cid] = content
        if i < len(docs):
            required.add(cid)
    for zone in zones:
        filters = {"query_timezone": zone} if zone is not None else {}
        if evaluated_at is not None:
            filters["evaluated_at"] = evaluated_at
        result = engine.retrieve(query, tenant_id=tenant, filt=filters or None, record_access=False)
        context = f"[{backend}][{zone}] {label}"
        assert result.abstained is expect_abstain, (context, query, result.explain.get("confidence"))
        if not expect_abstain:
            missing = required.difference(hit.id for hit in result.hits)
            assert required and not missing, (context, "missing support", missing)
        if no_reranker:
            assert result.explain["adapters"]["reranker"] is None
        for hit in result.hits:
            assert hit.tenant_id == tenant and hit.kind == "evidence", context
            assert sources[hit.id] == hit.text, (context, hit.id, hit.text)
