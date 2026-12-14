from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from mnemosyne.access_policy import (
    AccessDecision, apply_text_redactions, filter_export_for_context, may_read_item, may_use_stored_embedding,
    merge_access_policies, vector_partition_for_item,
)
from mnemosyne.consolidation import ConsolidationJob, ConsolidationWorker
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Assertion, Preference, Relation
from mnemosyne.prefetch import AnticipatoryPrefetcher, PrefetchCandidate
from mnemosyne.workspace import ShadowWorkspaceController, WorkspaceItem
from tests.records import seed_assertion, seed_evidence, seed_relation


TENANT = "tenant-access-policy"
USER = "user-access-policy"


def _append(
    engine: LocalMemoryEngine,
    content: str,
    *,
    sensitivity: int = 0,
    access_policy: dict[str, object] | None = None,
    trust_tier: int = 0,
) -> str:
    return seed_evidence(
        engine, TENANT, USER, content,
        source_type="policy-test", trust_tier=trust_tier, sensitivity=sensitivity,
        access_policy=access_policy or {"tenant": TENANT},
    )


def test_local_writes_take_ownership_of_nested_policy_values() -> None:
    engine = LocalMemoryEngine()
    principals = [USER]
    policy = {"allow_principals": principals}
    cid = _append(engine, "Project Solstice uses Rust.", access_policy=policy)
    engine.upsert_assertion(Assertion(
        TENANT, "Solstice", "uses", "Rust", status="active", user_id=USER,
        source_evidence_cids=[cid], access_policy=policy,
    ))
    engine.add_relation(Relation(
        TENANT, "Solstice", "uses", "Rust", source_evidence_cids=[cid], access_policy=policy,
    ))

    principals.append("later-reader")
    assert engine.retrieve("Solstice", TENANT, filt={"principal": USER}).hits
    assert not engine.retrieve("Solstice", TENANT, filt={"principal": "later-reader"}).hits
    snapshot = engine.export_tenant(TENANT)
    for kind in ("evidence", "assertions", "relations"):
        [record] = snapshot[kind]
        assert record["access_policy"]["allow_principals"] == [USER]


def test_role_ceiling_defaults_to_reader_and_agent_reads_s2() -> None:
    engine = LocalMemoryEngine()
    _append(engine, "Policy secret alpha belongs to the agent support memory.", sensitivity=2)

    default_reader = engine.retrieve("policy secret alpha", TENANT)
    agent = engine.retrieve("policy secret alpha", TENANT, filt={"role": "agent"})

    assert default_reader.hits == []
    assert [hit.text for hit in agent.hits] == ["Policy secret alpha belongs to the agent support memory."]
    assert agent.hits[0].metadata["privacy"]["effective_max_sensitivity"] == 2


def test_access_policy_purpose_role_capability_and_expiry_narrow_reads() -> None:
    engine = LocalMemoryEngine()
    _append(
        engine,
        "Purpose-bound beta support record.",
        sensitivity=2,
        access_policy={
            "tenant": TENANT,
            "allow_roles": ["agent"],
            "require_capabilities": ["pii:read"],
            "purpose": ["support"],
        },
    )
    _append(
        engine,
        "Expired gamma support record.",
        sensitivity=1,
        access_policy={
            "tenant": TENANT,
            "purpose": ["support"],
            "expires_at": (datetime.now(UTC) - timedelta(days=1)).isoformat().replace("+00:00", "Z"),
        },
    )
    _append(
        engine,
        "Residency lambda support record.",
        sensitivity=1,
        access_policy={"tenant": TENANT, "residency": "us"},
    )
    _append(
        engine,
        "Lawful-basis mu support record.",
        sensitivity=1,
        access_policy={"tenant": TENANT, "purpose": ["support"], "lawful_basis": ["consent"]},
    )
    _append(
        engine,
        "Transfer nu support record.",
        sensitivity=1,
        access_policy={
            "tenant": TENANT,
            "residency": "us",
            "allowed_residency_transfers": ["eu"],
        },
    )
    _append(
        engine,
        "No-transfer xi support record.",
        sensitivity=1,
        access_policy={
            "tenant": TENANT,
            "residency": "us",
            "allowed_residency_transfers": ["eu"],
            "cross_region_transfer": False,
        },
    )

    missing_cap = engine.retrieve("Purpose-bound beta", TENANT, filt={"role": "agent", "purpose": "support"})
    wrong_purpose = engine.retrieve(
        "Purpose-bound beta",
        TENANT,
        filt={"role": "agent", "purpose": "analytics", "capability_tags": ["pii:read"]},
    )
    wrong_role = engine.retrieve(
        "Purpose-bound beta",
        TENANT,
        filt={"role": "consolidator", "purpose": "support", "capability_tags": ["pii:read"]},
    )
    allowed = engine.retrieve(
        "Purpose-bound beta",
        TENANT,
        filt={"role": "agent", "purpose": "support", "capability_tags": ["pii:read"]},
    )
    expired = engine.retrieve("Expired gamma", TENANT, filt={"role": "agent", "purpose": "support"})
    wrong_residency = engine.retrieve("Residency lambda", TENANT, filt={"role": "agent", "residency": "eu"})
    right_residency = engine.retrieve("Residency lambda", TENANT, filt={"role": "agent", "residency": "us"})
    missing_basis = engine.retrieve("Lawful-basis mu", TENANT, filt={"role": "agent", "purpose": "support"})
    matching_basis = engine.retrieve(
        "Lawful-basis mu",
        TENANT,
        filt={"role": "agent", "purpose": "support", "lawful_basis": "consent"},
    )
    allowed_transfer = engine.retrieve("Transfer nu", TENANT, filt={"role": "agent", "runtime_residency": "eu"})
    denied_transfer = engine.retrieve("Transfer nu", TENANT, filt={"role": "agent", "runtime_residency": "apac"})
    no_transfer = engine.retrieve("No-transfer xi", TENANT, filt={"role": "agent", "runtime_residency": "eu"})

    assert missing_cap.hits == []
    assert wrong_purpose.hits == []
    assert wrong_role.hits == []
    assert [hit.text for hit in allowed.hits] == ["Purpose-bound beta support record."]
    assert expired.hits == []
    assert wrong_residency.hits == []
    assert [hit.text for hit in right_residency.hits] == ["Residency lambda support record."]
    assert missing_basis.hits == []
    assert [hit.text for hit in matching_basis.hits] == ["Lawful-basis mu support record."]
    assert [hit.text for hit in allowed_transfer.hits] == ["Transfer nu support record."]
    assert denied_transfer.hits == []
    # Another accessible transfer record can legitimately match the shared word.
    assert all("No-transfer xi" not in hit.text for hit in no_transfer.hits)


def test_redact_fields_masks_raw_text_below_min_role_for_raw() -> None:
    engine = LocalMemoryEngine()
    _append(
        engine,
        "Support ticket delta includes ssn: 123-45-6789 for follow-up.",
        sensitivity=2,
        access_policy={
            "tenant": TENANT,
            "redact_fields": ["ssn"],
            "min_role_for_raw": "operator",
        },
    )

    result = engine.retrieve("Support ticket delta follow-up", TENANT, filt={"role": "agent"})

    assert len(result.hits) == 1
    assert "123-45-6789" not in result.hits[0].text
    assert "[REDACTED:ssn]" in result.hits[0].text
    assert result.hits[0].metadata["privacy"]["redacted"] is True


def test_redacted_callers_do_not_rank_against_raw_stored_embedding() -> None:
    engine = LocalMemoryEngine()
    cid = _append(
        engine,
        "Support ticket vector-redaction includes ssn: 123-45-6789 for follow-up.",
        sensitivity=2,
        access_policy={
            "tenant": TENANT,
            "redact_fields": ["ssn"],
            "min_role_for_raw": "operator",
            "break_glass": True,
        },
    )
    raw_vector_only_query = "raw-vector-only-omega"
    vector = engine.adapters.embedding.embed(raw_vector_only_query)

    assert engine.set_evidence_embedding(TENANT, cid, vector) is True

    redacted_hits = engine.vector_search(
        raw_vector_only_query,
        5,
        {"tenant_id": TENANT, "branch": "main", "role": "agent"},
    )
    raw_hits = engine.vector_search(
        raw_vector_only_query,
        5,
        {"tenant_id": TENANT, "branch": "main", "role": "operator", "break_glass": True},
    )

    # Hashing the redacted view may produce weak collisions, but raw stored
    # embeddings must never be used to rank a redacted caller's candidates.
    assert all(not hit.metadata.get("stored_embedding_used") for hit in redacted_hits)
    assert all("123-45-6789" not in hit.text for hit in redacted_hits)
    assert [hit.id for hit in raw_hits] == [cid]
    assert raw_hits[0].metadata["stored_embedding_used"] is True
    assert raw_hits[0].metadata["embedding_partition"] == "private"


def test_redact_fields_masks_json_and_dotted_paths_below_raw_role() -> None:
    engine = LocalMemoryEngine()
    _append(
        engine,
        json.dumps(
            {
                "ticket": "structured-json-delta",
                "profile": {"name": "Ada", "ssn": "123-45-6789"},
                "dob": "2000-01-01",
                "notes": [{"ssn": "987-65-4321"}],
            }
        ),
        sensitivity=2,
        access_policy={
            "tenant": TENANT,
            "redact_fields": ["profile.ssn", "dob"],
            "min_role_for_raw": "operator",
        },
    )

    result = engine.retrieve("structured-json-delta", TENANT, filt={"role": "agent"})

    assert len(result.hits) == 1
    assert "123-45-6789" not in result.hits[0].text
    assert "2000-01-01" not in result.hits[0].text
    assert "[REDACTED:profile.ssn]" in result.hits[0].text
    assert "[REDACTED:dob]" in result.hits[0].text
    assert result.hits[0].metadata["privacy"]["redaction_mode"] == "structured"


def test_redact_fields_missing_json_path_fails_closed() -> None:
    engine = LocalMemoryEngine()
    _append(
        engine,
        json.dumps({"ticket": "structured-json-missing", "profile": {"ssn": "123-45-6789"}}),
        sensitivity=2,
        access_policy={
            "tenant": TENANT,
            "redact_fields": ["profile.mrn"],
            "min_role_for_raw": "operator",
        },
    )

    result = engine.retrieve("profile.mrn", TENANT, filt={"role": "agent"})

    assert len(result.hits) == 1
    assert result.hits[0].text == "[REDACTED fields: profile.mrn]"
    assert "123-45-6789" not in result.hits[0].text
    assert result.hits[0].metadata["privacy"]["redaction_mode"] == "placeholder"
    assert result.hits[0].metadata["privacy"]["missing_redact_fields"] == ["profile.mrn"]


def test_assertion_structured_field_masking_hides_object() -> None:
    engine = LocalMemoryEngine()
    seed_assertion(
        engine, TENANT, "structured assertion", "stores", "MRN 12345",
        status="active", sensitivity=2,
        access_policy={
            "tenant": TENANT,
            "redact_fields": ["object"],
            "min_role_for_raw": "operator",
        },
    )

    result = engine.retrieve("structured assertion", TENANT, filt={"role": "agent"})

    assert len(result.hits) == 1
    assert result.hits[0].text == "structured assertion stores [REDACTED:object]"
    assert "MRN 12345" not in result.hits[0].text
    assert result.hits[0].metadata["privacy"]["redaction_mode"] == "structured"


def test_relation_structured_field_masking_hides_text_and_metadata() -> None:
    engine = LocalMemoryEngine()
    cid = _append(engine, "Relation masking source evidence.")
    seed_relation(
        engine, TENANT, "relation masking subject", "links_to", "MRN 888 target",
        source_evidence_cids=[cid],
        access_policy={
            "tenant": TENANT,
            "redact_fields": ["target"],
            "min_role_for_raw": "operator",
        },
    )

    [hit] = engine.graph_ppr(
        ["relation masking subject", "MRN 888 target"],
        1,
        tenant_id=TENANT,
        filt={"role": "agent"},
    )

    assert hit.text == "relation masking subject links_to [REDACTED:target]"
    assert hit.metadata["target"] == "[REDACTED:target]"
    assert "MRN 888" not in hit.text
    assert "MRN 888" not in hit.metadata["target"]
    assert hit.metadata["privacy"]["redaction_mode"] == "structured"


def test_required_redaction_without_fields_fails_closed() -> None:
    text, metadata = apply_text_redactions(
        "Unfielded raw sensitive value.",
        {"tenant": TENANT},
        AccessDecision(True, "allowed", "agent", 2, redacted=True),
    )

    assert text == "[REDACTED fields: unspecified]"
    assert metadata["redacted"] is True
    assert metadata["redaction_mode"] == "placeholder"
    assert metadata["missing_redact_fields"] == []


def test_denied_relation_policy_does_not_bridge_graph_traversal() -> None:
    engine = LocalMemoryEngine()
    cid = _append(engine, "Denied relation bridge source evidence.")
    seed_relation(
        engine, TENANT, "denied bridge alpha", "links_to", "denied bridge beta",
        source_evidence_cids=[cid], access_policy={"tenant": TENANT, "allow_roles": ["operator"]},
    )
    seed_relation(
        engine, TENANT, "denied bridge beta", "links_to", "denied bridge gamma",
        source_evidence_cids=[cid], access_policy={"tenant": TENANT},
    )

    hits = engine.graph_ppr(["denied bridge alpha"], 5, tenant_id=TENANT, filt={"role": "agent"})

    assert hits == []


def test_operator_raw_s2_requires_item_and_request_break_glass() -> None:
    engine = LocalMemoryEngine()
    _append(
        engine,
        "Operator epsilon break-glass record.",
        sensitivity=2,
        access_policy={"tenant": TENANT, "break_glass": True},
    )

    ordinary = engine.retrieve("Operator epsilon", TENANT, filt={"role": "operator"})
    break_glass = engine.retrieve("Operator epsilon", TENANT, filt={"role": "operator", "break_glass": True})

    assert ordinary.hits == []
    assert [hit.text for hit in break_glass.hits] == ["Operator epsilon break-glass record."]


def test_public_export_get_and_timeline_are_filtered_by_default() -> None:
    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    cid = _append(engine, "Filtered export public facade S2 secret.", sensitivity=2)
    seed_relation(
        engine, TENANT, "filtered facade subject", "mentions", "filtered facade target",
        source_evidence_cids=[cid], access_policy={"tenant": TENANT},
    )

    reader_export = tools.export(TENANT)
    agent_export = tools.export(TENANT, role="agent")
    reader_timeline = tools.graph_timeline(TENANT, "filtered facade subject")
    agent_timeline = tools.graph_timeline(TENANT, "filtered facade subject", role="agent")

    assert reader_export["evidence"] == []
    assert reader_export["disclosure"]["omitted"]["evidence"] == 1
    assert "Filtered export public facade" not in json.dumps(reader_export)
    assert [item["content"] for item in agent_export["evidence"]] == ["Filtered export public facade S2 secret."]
    with pytest.raises(KeyError):
        tools.get(TENANT, cid)
    assert tools.get(TENANT, cid, role="agent")["record"]["content"] == "Filtered export public facade S2 secret."
    assert reader_timeline["events"] == []
    assert [event["record"]["target"] for event in agent_timeline["events"]] == ["filtered facade target"]


def test_caller_context_filter_shape_preserves_legacy_positions(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    seen: list[dict[str, object]] = []
    original_retrieve = engine.retrieve
    original_deep_search = engine.deep_search

    def record_retrieve(*args: object, **kwargs: object):
        seen.append(dict(kwargs["filt"]))
        return original_retrieve(*args, **kwargs)

    monkeypatch.setattr(engine, "retrieve", record_retrieve)
    # min_trust_tier and max_trust_tier both name the least-trusted tier admitted,
    # and max_trust_tier is the one that reaches `filt` -- still asserted below.
    # The pair must be self-consistent now: `min 3 / max 1` is a contradiction and
    # is refused instead of silently collapsing to a ceiling of 1.
    tools.search(
        TENANT,
        "caller context",
        "main",
        0,
        1,
        0,
        "agent",
        user_id=USER,
        capability_tags=["pii:read"],
        purpose="support",
        residency="us",
        region="west",
        break_glass=True,
        lawful_basis="consent",
    )
    assert seen.pop() == {
        "tenant_id": TENANT,
        "tenant": TENANT,
        "role": "agent",
        "user_id": USER,
        "max_sensitivity": 0,
        "capability_tags": ["pii:read"],
        "purpose": "support",
        "residency": "us",
        "region": "west",
        "break_glass": True,
        "lawful_basis": "consent",
        "max_trust_tier": 1,
        "include_synthesized": True,
    }
    tools.search(TENANT, "omitted caller context")
    assert seen.pop() == {
        "tenant_id": TENANT, "tenant": TENANT, "role": "reader", "include_synthesized": True,
    }

    def record_deep_search(*args: object, **kwargs: object):
        seen.append(dict(kwargs["filt"]))
        return original_deep_search(*args, **kwargs)

    monkeypatch.setattr(engine, "retrieve", original_retrieve)
    monkeypatch.setattr(engine, "deep_search", record_deep_search)
    expected_context = {
        "tenant_id": TENANT,
        "tenant": TENANT,
        "role": "agent",
        "user_id": USER,
        "max_sensitivity": 0,
        "capability_tags": ["pii:read"],
        "purpose": "support",
        "residency": "us",
        "region": "us-west-2",
        "break_glass": True,
        "lawful_basis": "consent",
    }
    tools.deep_search(
        TENANT,
        "legacy role",
        "main",
        "agent",
        user_id=USER,
        max_sensitivity=0,
        capability_tags=["pii:read"],
        purpose="support",
        residency="us",
        region="us-west-2",
        break_glass=True,
        lawful_basis="consent",
    )
    assert seen.pop() == {**expected_context, "include_synthesized": True}
    tools.explain(
        TENANT,
        "caller context",
        role="agent",
        user_id=USER,
        max_sensitivity=0,
        capability_tags=["pii:read"],
        purpose="support",
        residency="us",
        region="us-west-2",
        break_glass=True,
        lawful_basis="consent",
    )
    assert seen.pop() == expected_context
    tools.explain(TENANT, "default reader")
    assert seen.pop() == {"tenant_id": TENANT, "tenant": TENANT, "role": "reader"}


@pytest.mark.parametrize("operation", ["search", "deep_search", "explain"])
def test_read_context_policy_matrix_is_fail_closed_without_leakage(operation: str) -> None:
    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    query = "caller-context-needle"
    protected = f"{query} raw-secret-payload"
    cid = _append(
        engine,
        protected,
        sensitivity=2,
        access_policy={
            "tenant": TENANT,
            "allow_roles": ["operator"],
            "allow_principals": [USER],
            "require_capabilities": ["pii:read"],
            "purpose": ["support"],
            "residency": "us",
            "lawful_basis": ["consent"],
            "break_glass": True,
        },
    )
    call = getattr(tools, operation)
    allowed_context = {
        "role": "operator",
        "user_id": USER,
        "max_sensitivity": 2,
        "capability_tags": ["pii:read"],
        "purpose": "support",
        "residency": "us",
        "region": "us",
        "break_glass": True,
        "lawful_basis": "consent",
    }

    allowed = call(TENANT, query, **allowed_context)
    assert any(hit["id"] == cid for hit in allowed["hits"])

    denied_contexts = []
    for changes in (
        {"user_id": "other-user"},
        {"role": "agent"},
        {"capability_tags": ["wrong:capability"]},
        {"purpose": "analytics"},
        {"max_sensitivity": 1},
        {"residency": "eu", "region": "eu"},
        {"lawful_basis": "contract"},
        {"break_glass": False},
    ):
        denied_context = dict(allowed_context)
        denied_context.update(changes)
        denied_contexts.append(denied_context)

    for denied_context in denied_contexts:
        denied = call(TENANT, query, **denied_context)
        encoded = json.dumps(denied, sort_keys=True)
        assert denied["hits"] == []
        assert protected not in encoded
        assert cid not in encoded
        assert denied["explain"]["gist_support"]["gist_hit_ids"] == []
        assert "denial" not in encoded
        assert "hidden" not in encoded


def test_unknown_access_policy_keys_are_rejected_at_write_time() -> None:
    engine = LocalMemoryEngine()
    policy = {"tenant": TENANT, "vendor_flag": True}

    with pytest.raises(ValueError, match="vendor_flag"):
        _append(engine, "Unknown evidence policy key.", sensitivity=1, access_policy=policy)
    with pytest.raises(ValueError, match="vendor_flag"):
        seed_assertion(
            engine, TENANT, "unknown policy assertion", "has", "unsupported guard",
            access_policy=policy,
        )
    with pytest.raises(ValueError, match="vendor_flag"):
        seed_relation(
            engine, TENANT, "unknown policy source", "links_to", "unknown policy target",
            access_policy=policy,
        )
    with pytest.raises(ValueError, match="vendor_flag"):
        engine.add_preference(
            Preference(
                tenant_id=TENANT,
                user_id=USER,
                category="workflow",
                statement="unknown policy preference",
                access_policy=policy,
            )
        )
    with pytest.raises(ValueError, match="vendor_flag"):
        engine.register_entity(TENANT, "Unknown Policy Entity", access_policy=policy)


def test_metadata_shadow_access_policy_is_rejected() -> None:
    engine = LocalMemoryEngine()
    cid = _append(engine, "Metadata shadow policy should not be accepted.")

    with pytest.raises(ValueError, match="cannot shadow"):
        engine.update_evidence_metadata(cid=cid, tenant_id=TENANT, metadata_patch={"access_policy": {"tenant": TENANT}})


def test_assertion_reinforcement_merges_access_policy_restrictively() -> None:
    engine = LocalMemoryEngine()
    first_id = seed_assertion(
        engine, TENANT, "policy reinforcement", "has", "same object",
        access_policy={"tenant": TENANT},
    )
    second_id = seed_assertion(
        engine, TENANT, "policy reinforcement", "has", "same object",
        confidence=0.95, access_policy={"tenant": TENANT, "allow_roles": ["consolidator"]},
    )
    [stored] = list(engine.assertions.values())

    assert second_id == first_id
    assert stored.access_policy == {"tenant": TENANT, "allow_roles": ["consolidator"]}


def test_entity_rewrite_validates_existing_legacy_access_policy() -> None:
    engine = LocalMemoryEngine()
    row = engine.register_entity(TENANT, "Legacy Policy Entity", access_policy={"tenant": TENANT})
    engine.entities[(TENANT, "Legacy Policy Entity")]["access_policy"] = {"tenant": TENANT, "vendor_flag": True}

    with pytest.raises(ValueError, match="vendor_flag"):
        engine.register_entity(TENANT, row["canonical"], alias="legacy policy alias")


def test_derived_access_policy_merge_rejects_unknown_source_keys() -> None:
    with pytest.raises(ValueError, match="vendor_flag"):
        merge_access_policies([{"tenant": TENANT, "vendor_flag": True}], tenant_id=TENANT)


def test_workspace_metadata_access_policy_rejects_unknown_keys() -> None:
    controller = ShadowWorkspaceController(max_workspace_items=1, max_cycles=1)

    with pytest.raises(ValueError, match="vendor_flag"):
        controller.run_shadow_stream(
            tenant_id=TENANT,
            item_ticks=[
                [
                    WorkspaceItem(
                        id="unknown-policy",
                        priority=1.0,
                        content="unknown workspace policy",
                        metadata={"access_policy": {"tenant": TENANT, "vendor_flag": True}},
                    )
                ]
            ],
        )


def test_consolidation_candidate_unknown_access_policy_fails_closed() -> None:
    engine = LocalMemoryEngine()
    result = ConsolidationWorker(engine, []).run_job(
        ConsolidationJob(
            tenant_id=TENANT,
            signature="unknown-policy-candidate",
            query="unknown policy candidate",
            candidate_subject="unknown policy candidate",
            candidate_predicate="has",
            candidate_object="unsupported guard",
            source_evidence_cids=[],
            access_policy={"tenant": TENANT, "vendor_flag": True},
        )
    )

    assert result.promoted is False
    assert result.failed_cases == ["unknown consolidation access_policy keys: vendor_flag"]
    assert engine.assertions == {}


def test_s4_and_legacy_unknown_access_policy_keys_fail_closed() -> None:
    engine = LocalMemoryEngine()
    _append(engine, "S4 zeta secret pointer.", sensitivity=4, access_policy={"tenant": TENANT, "break_glass": True})
    legacy_cid = _append(engine, "Unknown eta policy key.", sensitivity=1, access_policy={"tenant": TENANT})
    legacy = next(item for item in engine.evidence.values() if item.cid == legacy_cid)
    legacy.access_policy = {"tenant": TENANT, "vendor_flag": True}

    s4 = engine.retrieve("S4 zeta", TENANT, filt={"role": "operator", "break_glass": True})
    unknown = engine.retrieve("Unknown eta", TENANT, filt={"role": "agent"})

    assert s4.hits == []
    assert unknown.hits == []


def test_prefetch_uses_same_access_context_as_retrieval() -> None:
    engine = LocalMemoryEngine()
    _append(engine, "Prefetch theta sensitive support context.", sensitivity=2)
    prefetcher = AnticipatoryPrefetcher(engine)

    [result] = prefetcher.prefetch(
        TENANT,
        [PrefetchCandidate("Prefetch theta sensitive", 0.95, "likely next query")],
        access_context={"role": "reader"},
    )

    assert result.executed is True and result.retrieval is not None and result.retrieval.hits == []


def test_derived_access_policy_merge_is_most_restrictive() -> None:
    merged = merge_access_policies(
        [
            {
                "tenant": TENANT,
                "allow_roles": ["agent", "consolidator"],
                "require_capabilities": ["pii:read"],
                "purpose": ["support", "analytics"],
                "redact_fields": ["ssn"],
                "min_role_for_raw": "agent",
                "expires_at": "2026-12-31T00:00:00Z",
                "break_glass": True,
            },
            {
                "tenant": TENANT,
                "allow_roles": ["consolidator"],
                "require_capabilities": ["phi:read"],
                "purpose": ["support"],
                "redact_fields": ["dob"],
                "min_role_for_raw": "operator",
                "expires_at": "2026-01-01T00:00:00Z",
            },
        ],
        tenant_id=TENANT,
    )

    assert merged["allow_roles"] == ["consolidator"]
    assert merged["require_capabilities"] == ["phi:read", "pii:read"]
    assert merged["purpose"] == ["support"]
    assert merged["redact_fields"] == ["dob", "ssn"]
    assert merged["min_role_for_raw"] == "operator"
    assert merged["expires_at"] == "2026-01-01T00:00:00Z"
    assert "break_glass" not in merged


def _read(policy, **context):
    return may_read_item(
        item_tenant_id=TENANT, sensitivity=1, access_policy=policy,
        context=context, policy_max_sensitivity=3,
    )


@pytest.mark.parametrize(("left", "right", "context"), [
    ({"allow_roles": "reader"}, {"allow_roles": "agent"}, {"role": "reader"}),
    ({"allow_principals": ["ada"]}, {"allow_principals": ["bea"]}, {"user_id": "ada"}),
    ({"purposes": ["review"]}, {"purpose": "audit"}, {"purpose": "review"}),
    ({"lawful_basis": ["consent"]}, {"lawful_basis": ["contract"]}, {"lawful_basis": "consent"}),
    ({"residencies": ["eu"]}, {"region": "us"}, {"residency": "eu"}),
    ({"runtime_residency": "us"}, {"allowed_residencies": ["us", "eu"]}, {"residency": "eu"}),
    ({"scopes": ["internal"]}, {"scope": ["public"]}, {"scope": ["public"]}),
    ({"scope": {"org": "A"}}, {"scopes": {"org": "B"}}, {"scope": {"org": "A"}}),
    ({"hold:review": True}, {"tenant": TENANT}, {}),
    ({"expires_at": "bad"}, {"expires_at": "2099-01-01"}, {}),
    ({"min_role_for_raw": "agent"}, {"redact_fields": ["email"]}, {}),
])
def test_derived_item_cannot_reopen_a_denied_source(left, right, context):
    assert not (_read(left, **context).allowed and _read(right, **context).allowed)
    for pair in ((left, right), (right, left)):
        assert not _read(merge_access_policies(pair), **context).allowed


def test_policy_merge_preserves_compatible_constraints_and_earliest_instant():
    merged = merge_access_policies([
        {"scope": {"org": "A"}, "expires_at": "2090-01-01T00:00:00-08:00"},
        {"scopes": {"team": "B"}, "expires_at": "2090-01-01T03:00:00Z"},
    ])
    assert _read(merged, scope={"org": "A", "team": "B", "extra": 1}).allowed
    assert not _read(merged, scope={"org": "A"}).allowed
    assert not _read(merged, scope={"team": "B"}).allowed
    assert merged["expires_at"] == "2090-01-01T03:00:00Z"


def test_merged_scope_and_residency_aliases_narrow_but_keep_authorized_readers():
    policy = merge_access_policies([
        {"scope": ["pay", "hr"], "regions": ["us", "eu"]},
        {"scopes": ["hr"], "allowed_residencies": ["eu"]},
    ])
    assert _read(policy, scope="HR", residency="eu").allowed
    assert not _read(policy, scope="pay", residency="eu").allowed
    assert not _read(policy, scope="hr", residency="us").allowed


def test_missing_identity_and_scope_do_not_match_literal_values():
    assert not _read({"allow_principals": ["none"]}, user_id="sam").allowed
    assert _read({"allow_principals": ["none"]}, user_id="None").allowed
    assert not _read({"scope": {"team": None}}, scope={"other": "value"}).allowed
    assert _read({"scope": {"team": None}}, scope={"team": None}).allowed


@pytest.mark.parametrize("policy", [
    {"tenant": TENANT, "tenant_id": "foreign"}, {"expires_at": 0}, {"expires_at": False},
    {"max_sensitivity": float("inf")}, ["tenant"],
])
def test_malformed_policy_cannot_widen_reads_or_break_other_results(policy):
    assert not _read(policy).allowed


@pytest.mark.parametrize(("item_flag", "options"), [
    (True, {"break_glass": True, "max_sensitivity": 1}),
    (True, {"break_glass": "false"}),
    ("false", {"break_glass": True}),
])
def test_operator_get_respects_explicit_ceiling_and_requires_real_consent(item_flag, options):
    engine = LocalMemoryEngine()
    cid = _append(engine, "Operator cap.", sensitivity=2, access_policy={"break_glass": item_flag})
    tools = MemoryTools(engine)
    if item_flag is True:
        assert tools.get(TENANT, cid, role="operator", break_glass=True)["record"]["content"] == "Operator cap."
    with pytest.raises(KeyError):
        tools.get(TENANT, cid, role="operator", **options)


@pytest.mark.parametrize("policy", [{"min_role_for_raw": "agent", "redact_fields": ["email"]}, {"embed_ok": False}])
def test_current_policy_precedes_stale_public_embedding_label(policy):
    assert not may_use_stored_embedding(
        decision=_read(policy), sensitivity=1, access_policy=policy, embedding_partition="public",
    )


def test_mixed_personal_data_keeps_private_vector_partition():
    merged = merge_access_policies([{"data_class": "pii"}, {"data_class": "billing"}])
    assert vector_partition_for_item(sensitivity=1, access_policy=merged) == "private"


def test_redaction_field_is_a_literal_even_in_replacement():
    policy = {"redact_fields": [r"name\2"], "min_role_for_raw": "agent"}
    content, _ = apply_text_redactions(r"name\2: confidential, age: 30", policy, _read(policy))
    assert content == r"name\2: [REDACTED:name\2], age: 30"


@pytest.mark.parametrize("other", [{}, None, {"break_glass": "false"}])
def test_derived_operator_consent_needs_each_source(other):
    policy = merge_access_policies([{"break_glass": True}, other])
    assert not may_read_item(
        item_tenant_id=TENANT, sensitivity=2, access_policy=policy,
        context={"role": "operator", "break_glass": True}, policy_max_sensitivity=3,
    ).allowed


def test_role_requirement_survives_merge_with_a_redactable_source():
    policy = merge_access_policies([
        {"min_role_for_raw": "agent"},
        {"min_role_for_raw": "operator", "redact_fields": ["email"]},
    ])
    assert not _read(policy, role="reader").allowed
    agent = _read(policy, role="agent")
    assert agent.allowed and agent.redacted
    operator = _read(policy, role="operator")
    assert operator.allowed and not operator.redacted


@pytest.mark.parametrize("bad_field", [
    {"access_policy": ["restricted"]}, {"sensitivity": "broken"}, {"sensitivity": float("inf")},
])
def test_malformed_export_row_does_not_authorize_its_derivatives_or_hide_good_rows(bad_field):
    raw = {
        "tenant_id": TENANT,
        "evidence": [{"cid": "a", "content": "closed", **bad_field}, {"cid": "b", "content": "open"}],
        "assertions": [{"id": key, "source_evidence_cids": [key]} for key in ("a", "b")],
    }
    filtered = filter_export_for_context(raw, {}, policy_max_sensitivity=3)
    assert [row["content"] for row in filtered["evidence"]] == ["open"]
    assert [row["id"] for row in filtered["assertions"]] == ["b"]


@pytest.mark.parametrize("cids", [None, [""], [" abc "], {"abc": True}, "abc"])
def test_filtered_export_rejects_malformed_references(cids):
    filtered = filter_export_for_context({
        "tenant_id": TENANT, "evidence": [{"cid": "abc"}],
        "assertions": [{"id": "linked", "source_evidence_cids": cids}, {"id": "source-free"}],
    }, {}, policy_max_sensitivity=3)
    assert [row["id"] for row in filtered["assertions"]] == ["source-free"]


def test_explicit_branch_applies_to_branch_bound_entities_and_preferences():
    rows = [{"id": "red", "branch": "red"}, {"id": "blue", "branch": "blue"}, {"id": "shared"}]
    filtered = filter_export_for_context(
        {"tenant_id": TENANT, "preferences": rows, "entities": rows}, {"branch": "red"}, policy_max_sensitivity=3,
    )
    for collection in ("preferences", "entities"):
        assert [r["id"] for r in filtered[collection]] == ["red", "shared"]


@pytest.mark.parametrize("policy", [
    {"hold:case": True}, {"expires_at": "2000-01-01"}, {"restricted": True}, {"future_rule": True},
])
def test_cache_label_cannot_authorize_an_unusable_vector(policy):
    assert vector_partition_for_item(sensitivity=1, access_policy=policy) == "none"
    assert not may_use_stored_embedding(
        decision=_read({}), sensitivity=1, access_policy=policy, embedding_partition="public",
    )


@pytest.mark.parametrize("match_first", [True, False])
def test_conflicting_rows_on_one_branch_never_authorize_derivatives(match_first):
    public = {"cid": "dup", "content": "plain"}
    closed = {"cid": "dup", "access_policy": {"restricted": True}}
    raw = {
        "tenant_id": TENANT,
        "evidence": [public, closed] if match_first else [closed, public],
        "assertions": [{"id": "conflict", "source_evidence_cids": ["dup"]}],
    }
    filtered = filter_export_for_context(raw, {}, policy_max_sensitivity=3)
    assert [row["content"] for row in filtered["evidence"]] == ["plain"]
    assert filtered["assertions"] == []


@pytest.mark.parametrize("value", ['"Row, six; box 42"', '["Row", "box 42"]', '{"shelf": 9, "box": 42}'])
def test_label_redaction_keeps_following_field_without_trailing_fragments(value):
    policy = {"min_role_for_raw": "agent", "redact_fields": ["address"]}
    text = f"address: {value}, city: Rome"
    shown, _ = apply_text_redactions(text, policy, _read(policy))
    assert shown == "address: [REDACTED:address], city: Rome"


@pytest.mark.parametrize(("fields", "text"), [
    (["address", "pin"], "address: here, access pin is 3821"),
    (["pin"], 'pin: "first part, private suffix'),
    (["pin"], "pin: 'part, private suffix'"),
    (["pin"], "pin: 3821, private suffix"),
])
def test_partial_or_ambiguous_masks_hide_the_whole_record(fields, text):
    policy = {"min_role_for_raw": "agent", "redact_fields": fields}
    shown, privacy = apply_text_redactions(text, policy, _read(policy))
    assert privacy["redaction_mode"] == "placeholder" and privacy["redacted"]
    assert shown == f"[REDACTED fields: {', '.join(sorted(fields))}]"
