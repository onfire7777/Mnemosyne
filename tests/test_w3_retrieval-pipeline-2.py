"""Regressions for the wave-3 retrieval-pipeline-2 batch."""
from __future__ import annotations

from datetime import UTC, datetime

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.pipeline import _bridge_entities
from mnemosyne.policy import OperatingPolicy


def _append(engine, text, created_at=datetime(2026, 1, 1, tzinfo=UTC), **kwargs):
    values = dict(tenant_id="t", user_id="u", actor="user", source_type="doc", content=text, created_at=created_at)
    values.update(kwargs)
    return engine.append_evidence(Evidence(**values), "main")


def test_bridge_entities_keep_identifiers_and_drop_dates_versions_and_lead_words():
    assert list(_bridge_entities("The auth service now talks to redis-cache on db-02.")) == ["redis-cache", "db-02"]
    found = list(_bridge_entities("Yesterday Ilromisa moved the follow-up to 2024-05-01, e.g. v1.2.3"))
    assert "Ilromisa" in found
    assert not any(e.startswith("Yesterday") or e in {"2024-05-01", "e.g", "v1.2.3"} for e in found)


def test_two_hop_bridge_follows_a_lowercase_identifier():
    engine = LocalMemoryEngine(policy=OperatingPolicy(top_k=8))
    _append(engine, "The kalomi-db component depends on ruvate-cache for storage.")
    _append(engine, "ruvate-cache is deployed in the oregon datacenter.")
    for i in range(30):
        _append(engine, f"The svc{i}-api component depends on store{i}-cache for storage.")
        _append(engine, f"store{i}-cache is deployed in the region{i} datacenter.")
    result = engine.retrieve("Which datacenter hosts the storage of the kalomi-db component?", "t", record_access=False)
    assert "ruvate-cache is deployed in the oregon datacenter." in [h.text for h in result.hits]
    assert result.explain["bridge_expansion"]["applied"]
