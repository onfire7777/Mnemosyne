from __future__ import annotations

import os
from uuid import uuid4

import pytest

from mnemosyne.models import Evidence


def _postgres_engine():
    pytest.importorskip("psycopg")
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
    from mnemosyne.postgres_engine import PostgresEngine

    return PostgresEngine(dsn)


def test_postgres_passage_search_and_capture_never_export_the_tenant() -> None:
    from mnemosyne.mcp_tools import MemoryTools

    engine = _postgres_engine()
    tenant, user = f"tenant-w3ep2-{uuid4()}", "user-w3ep2"

    def add(content: str, branch: str = "main", **extra) -> str:
        return engine.append_evidence(Evidence(
            tenant_id=tenant, user_id=user, actor="user", source_type="chat", content=content,
            trust_tier=0, access_policy={"tenant": tenant}, **extra,
        ), branch=branch)

    good = add("The kayak is stored in the blue garage.")
    quarantined = add("The kayak hides in the attic.", metadata={"quarantine_reason": "poison"})
    sensitive = add("The kayak lock code is private.", sensitivity=3)
    erased = add("The kayak was sold last spring.")
    engine.forget(tenant, erased)
    engine.ensure_tenant_and_branch(tenant, "side", "protected")
    foreign = add("The kayak on the side branch.", branch="side")

    calls: list[str] = []
    original = engine.export_tenant
    engine.export_tenant = lambda *a, **k: calls.append("export") or original(*a, **k)  # type: ignore[method-assign]

    ids = {hit.id for hit in engine.passage_candidates({"tenant_id": tenant, "branch": "main", "max_sensitivity": 1})}
    assert good in ids
    assert not ids & {quarantined, sensitive, erased, foreign}

    tools = MemoryTools(engine)
    tools.capture(tenant, user, "user", "chat", "I keep my canoe next to the kayak.")
    tools.search(tenant, "where is the kayak", user_id=user)
    assert calls == []
