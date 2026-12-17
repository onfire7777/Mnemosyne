from __future__ import annotations

import pytest

from mnemosyne.dreamer import SandboxedDreamer
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.providers import ProviderRegistry, SpecialistBudget, SpecialistModuleSpec
from mnemosyne.workspace import ShadowWorkspaceController, WorkspaceItem
from tests.records import seed_evidence


def test_sandboxed_dreamer_generates_low_trust_candidates_without_mutating_engine() -> None:
    engine = LocalMemoryEngine()
    tenant = "tenant-dreamer"
    user = "user-dreamer"
    first = seed_evidence(
        engine, tenant, user, "Alpha planning evidence links consolidation priorities to durable recall.",
        source_type="operator-evidence", access_policy={"tenant": tenant},
    )
    second = seed_evidence(
        engine, tenant, user, "Omega runtime evidence links workspace focus to calibrated retrieval.",
        source_type="operator-evidence", access_policy={"tenant": tenant},
    )
    before = engine.export_tenant(tenant)

    report = SandboxedDreamer(max_candidates=2).dream(
        [engine.get_evidence(tenant, first), engine.get_evidence(tenant, second)],
        tenant_id=tenant,
    )
    after = engine.export_tenant(tenant)

    assert before == after
    assert report.shadow_only is True
    assert report.production_mutation is False
    assert report.critical_path is False
    assert report.promotion_gate_required is True
    assert len(report.candidates) == 1
    candidate = report.candidates[0]
    assert candidate.reality_class == "self_generated"
    assert candidate.trust_tier == 5
    assert candidate.shadow_only is True
    assert candidate.promotion_required is True
    assert candidate.critical_path is False
    assert candidate.source_evidence_cids == (first, second)
    assert candidate.id.startswith("dream:")


def _note(cid, text, tenant="t"):
    return {"cid": cid, "tenant_id": tenant, "access_policy": {"tenant": tenant}, "content": text}


def test_sandboxed_dreamer_requires_multiple_cid_backed_sources() -> None:
    report = SandboxedDreamer().dream([_note("a", "single source evidence")], tenant_id="t")
    assert report.candidates == () and report.source_count == 1


@pytest.mark.parametrize("denied", [
    _note("b", "Archive disabled.", "other"),
    {**_note("b", "Archive disabled."), "access_policy": {"tenant": "other"}},
    {"cid": "b", "tenant_id": "t", "content": "Archive disabled."},
    Evidence("t", "u", "user", "operator-evidence", "Archive disabled.", cid="b"),
    _note("", "Archive disabled."),
    {**_note("b", "Archive disabled."), "erased": True},
    {**_note("b", "Archive disabled."), "retired_at": "2020-01-01"},
    {**_note("b", "Archive disabled."), "metadata": {"summary": {"status": "superseded"}}},
    {**_note("b", "Archive disabled."), "metadata": {"quarantine_reason": "pending review"}},
    {**_note("b", "Archive disabled."), "metadata": {"valid_until": "2020-01-01"}},
    {**_note("b", "Archive disabled."), "access_policy": {"tenant": "t", "expires_at": "invalid"}},
], ids=["other-tenant", "forged-tenant", "no-policy", "unscoped-evidence", "missing-cid",
        "erased", "retired", "superseded", "quarantine", "expired", "invalid-expiry"])
def test_only_retained_sources_can_corroborate_a_conflict(denied):
    replay = SandboxedDreamer(max_sources=2)
    rows = [_note("a", "Archive enabled."), denied, _note("c", "Archive disabled.")]
    assert replay.dream([denied], tenant_id="t").source_count == 0
    report = replay.dream(rows, tenant_id="t")
    assert report.source_count == 1 and not report.candidates
    assert not replay.detect_contradictions(rows, tenant_id="t")
    assert not replay.detect_contradictions(rows[::2], tenant_id=None)
    conflict, = replay.dream("t", rows[::2])
    assert conflict.source_evidence_cids == ("a", "c") and conflict.candidate_kind == "contradiction"


def test_replay_bounds_input_and_never_uses_a_source_to_corroborate_itself():
    first = _note("a", "Archive enabled.")

    def stream():
        yield first
        yield first.copy()
        pytest.fail("replay read beyond max_sources")

    report = SandboxedDreamer(max_sources=2).dream(stream())
    assert report.source_count == 1 and not report.candidates
    report = SandboxedDreamer().dream([first, _note("a", "Archive disabled."), first, _note("b", "Archive disabled.")])
    assert report.source_count == 1 and not report.candidates


def test_replay_preserves_cross_session_bridges_after_serialization():
    rows = [Evidence("t", "u", "user", "chat", text, cid=cid, session_id=cid,
                     access_policy={"tenant": "t"}) for cid, text in (("a", "cedar port"), ("b", "cedar harbor"))]
    replay = SandboxedDreamer()
    report = replay.dream(rows)
    assert report == replay.dream([row.to_dict() for row in rows])
    bridge, = report
    assert bridge.metadata["bridge_term"] == "cedar"


def test_numeric_replay_only_compares_values_missing_from_the_other_source():
    rows = [_note("a", "Server 1 listens on port 443."), _note("b", "Server 1 listens on port 444.")]
    replay = SandboxedDreamer()
    conflict, = replay.detect_contradictions(rows, tenant_id="t")
    assert conflict.metadata["conflict"] == "numeric value 443 vs 444"
    rows[1]["content"] = "Server 1 listens on a port."
    assert not replay.detect_contradictions(rows, tenant_id="t")


@pytest.mark.parametrize("first,other,opposite", [
    ("encrypted", "private", "unencrypted"), ("public", "light", "private"),
    ("sync", "private", "async"), ("dark", "async", "light"),
])
def test_replay_distinguishes_oppositions_from_unrelated_properties(first, other, opposite):
    notes = [_note(word, f"Archive is {word}.") for word in (first, other, opposite)]
    replay = SandboxedDreamer()
    assert not replay.detect_contradictions(notes[:2], tenant_id="t")
    conflict, = replay.detect_contradictions(notes[::2], tenant_id="t")
    assert conflict.metadata["conflict"] == f"{first} vs {opposite}"


def test_replay_keeps_the_first_tied_bridge_and_prefers_distinct_conflicts():
    rows = [_note("a", "cedar lighthouse"), _note("b", "quartz village"),
            _note("c", "cedar quartz harbor"), _note("d", "cedar quartz inland")]
    replay = SandboxedDreamer(max_candidates=2)
    holes = {h.source_evidence_cids: h.metadata for h in replay.discover_structural_holes(rows, tenant_id="t")}
    assert holes["a", "b"]["bridge_cid"] == "c"
    assert holes["a", "b"]["bridge_term"] == "cedar/quartz"
    assert holes["a", "c"]["hop_count"] == 1 and holes["a", "c"]["bridge_term"] == "cedar"
    rows += [_note("x", "Archive enabled."), _note("y", "Archive disabled.")]
    report = replay.dream(rows + rows[-2:], tenant_id="t")
    assert [item.candidate_kind for item in report] == ["contradiction", "structural_hole"]
    assert set(report[0].source_evidence_cids) == {"x", "y"}


def test_bounded_replay_matches_full_ranking_even_at_ties():
    rows = [_note(str(i), f"Archive unit{i} is {'disabled' if i % 2 else 'enabled'} in region{i}.")
            for i in range(10)]
    replay = SandboxedDreamer()
    conflicts = replay.detect_contradictions(rows, tenant_id="t")
    full = replay.dream(rows, max_candidates=100).candidates
    assert len(full) == 45 and len(conflicts) == 25 and list(full[:25]) == conflicts
    for limit in (0, 1, 3, 21, 44, 60):
        assert replay.detect_contradictions(rows, tenant_id="t", limit=limit) == conflicts[:limit]
        assert replay.dream(rows, max_candidates=limit).candidates == full[:limit]


def test_shadow_workspace_controller_recruits_dreamer_off_critical_path() -> None:
    report = ShadowWorkspaceController(max_workspace_items=1).run_shadow_cycle(
        tenant_id="tenant-workspace",
        items=[
            WorkspaceItem(id="low", priority=0.1, content="low priority"),
            WorkspaceItem(id="high", priority=0.9, content="high priority"),
        ],
        evidence=[
            {
                "cid": "cid-workspace-a",
                "tenant_id": "tenant-workspace",
                "access_policy": {"tenant": "tenant-workspace"},
                "content": "First retained source supports replay.",
            },
            {
                "cid": "cid-workspace-b",
                "tenant_id": "tenant-workspace",
                "access_policy": {"tenant": "tenant-workspace"},
                "content": "Second retained source supports gating.",
            },
        ],
    )
    payload = report.to_dict()
    invocation = payload["specialist_invocations"][0]
    output = invocation["output_summary"]

    assert payload["shadow_only"] is True
    assert payload["critical_path"] is False
    assert payload["production_mutation"] is False
    assert payload["selected_items"][0]["id"] == "high"
    assert invocation["name"] == "dreamer.shadow"
    assert invocation["role"] == "dreamer"
    assert invocation["shadow_only"] is True
    assert invocation["critical_path"] is False
    assert invocation["critical_path_allowed"] is False
    assert output["answer_authority"] is False
    assert output["answer_authority_allowed"] is False
    assert output["candidate_count"] == 1
    assert output["production_mutation"] is False
    assert output["promotion_gate_required"] is True
    assert output["candidate_reality_classes"] == ["self_generated"]
    assert output["candidate_trust_tiers"] == [5]
    promotion = output["promotion_evidence"]
    assert promotion["schema_version"] == "specialist-promotion-evidence.v1"
    assert promotion["specialist_name"] == "dreamer.shadow"
    assert promotion["specialist_role"] == "dreamer"
    assert promotion["shadow_only"] is True
    assert promotion["answer_authority"] is False
    assert promotion["answer_authority_allowed"] is False
    assert promotion["critical_path"] is False
    assert promotion["critical_path_allowed"] is False
    assert promotion["production_mutation"] is False
    assert promotion["promotion_gate_required"] is True
    assert promotion["promoted"] is False
    assert promotion["gate_result"] is None
    assert promotion["gate_result_present"] is False
    assert promotion["candidate_count"] == 1
    assert promotion["cid_backed_candidate_count"] == 1
    assert promotion["candidates"][0]["source_evidence_ref_count"] == 2
    assert all(ref.startswith("[cid-ref:") for ref in promotion["candidates"][0]["source_evidence_refs"])
    assert "First retained source" not in str(promotion)
    assert "Second retained source" not in str(promotion)
    assert "cid-workspace-a" not in str(promotion)


def test_shadow_workspace_controller_rejects_replaced_dreamer_factory() -> None:
    registry = ProviderRegistry()
    registry.register_specialist(
        SpecialistModuleSpec(
            name="dreamer.shadow",
            role="dreamer",
            factory=lambda _config: object(),
            budget=SpecialistBudget(
                critical_path_allowed=False,
                answer_authority_allowed=False,
                promotion_gate_required=True,
            ),
            input_contract="retained evidence rows with CIDs",
            output_contract="low-trust replay candidates requiring promotion gate",
        )
    )

    try:
        ShadowWorkspaceController(registry=registry).run_shadow_cycle(
            tenant_id="tenant-workspace",
            items=[WorkspaceItem(id="focus", priority=1.0, content="focus")],
            evidence=[
                {
                    "cid": "cid-workspace-a",
                    "tenant_id": "tenant-workspace",
                    "access_policy": {"tenant": "tenant-workspace"},
                    "content": "First retained source supports replay.",
                },
                {
                    "cid": "cid-workspace-b",
                    "tenant_id": "tenant-workspace",
                    "access_policy": {"tenant": "tenant-workspace"},
                    "content": "Second retained source supports gating.",
                },
            ],
        )
    except TypeError as exc:
        assert "SandboxedDreamer" in str(exc)
    else:
        raise AssertionError("replaced dreamer factory was accepted")


def test_contradiction_with_both_states_selects_a_real_opposing_pair():
    from mnemosyne.dreamer import _detect_pair_contradiction

    result = _detect_pair_contradiction(
        "The feature was disabled and is now enabled.",
        "The feature is enabled.",
        idf_map={"feature": 2.0},
    )
    assert result is not None
    assert result[1] == "disabled vs enabled"
