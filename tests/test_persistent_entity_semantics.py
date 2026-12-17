"""Persistent semantic identity stays scoped, evidenced and replayable."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.memory_formation import project_direct_user_memory, preview_direct_user_memory, reproject_direct_user_memory
from mnemosyne.models import Evidence
from mnemosyne.sqlite_engine import SqliteEngine


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    store = LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "store")
    yield store
    store.close()


def capture(engine, text, *, hour=0, user="alice", session="one", workspace="/work/project", policy=None, **options):
    cid = engine.append_evidence(Evidence(
        tenant_id="t", user_id=user, actor="user", source_type="chat", content=text,
        created_at=datetime(2026, 11, 9, tzinfo=UTC) + timedelta(hours=hour),
        document_segment_id=sha256(repr((text, hour, user, session, workspace)).encode()).hexdigest(),
        session_id=session, trust_tier=1, metadata={"workspace": workspace} if workspace else {},
        access_policy={"tenant": "t", "allow_principals": [user], **(policy or {})},
    ))
    return cid, project_direct_user_memory(engine, "t", cid, **options)


def rows(engine):
    return engine.export_tenant("t")["assertions"]


def test_neutral_intervening_turn_and_long_gap_preserve_focus(engine):
    intro, _ = capture(engine, "My deployment server is Atlas.")
    capture(engine, "continue", hour=1)
    current, result = capture(engine, "It runs Debian.", hour=30)
    fact = next(row for row in rows(engine) if row["predicate"] == "runs")
    assert fact["subject"] == "Atlas"
    assert set(fact["source_evidence_cids"]) == {intro, current}
    assert result["rejected_proposals"] == []


def test_cross_session_role_and_explicit_scope_focus_persist(engine):
    intro, _ = capture(engine, "My deployment server is Atlas.")
    current, result = capture(engine, "The deployment server runs Debian.", hour=30, session="two")
    fact = next(row for row in rows(engine) if row["id"] in result["assertion_ids"])
    assert fact["subject"] == "Atlas"
    assert set(fact["source_evidence_cids"]) == {intro, current}
    _, result = capture(engine, "It hosts our dashboard.", hour=40, session="three")
    fact = next(row for row in rows(engine) if row["id"] in result["assertion_ids"])
    assert fact["subject"] == "Atlas"
    assert len(fact["source_evidence_cids"]) == 3  # identity plus the explicit focus-setting source


def test_named_alias_updates_the_original_entity_without_cross_scope_conflicts(engine):
    intro, _ = capture(engine, "My deployment server is Atlas. It runs Debian.")
    capture(engine, "My deployment server is Atlas. It runs Ubuntu.", workspace="/work/other")
    rename, result = capture(engine, "I renamed Atlas to Orion.", hour=1)
    assert result["unresolved"] == []
    current, result = capture(engine, "Orion runs Fedora.", hour=30, session="two")
    fact = next(row for row in rows(engine) if row["id"] in result["assertion_ids"])
    assert (fact["subject"], fact["object"]) == ("Atlas", "Fedora")
    assert set(fact["source_evidence_cids"]) == {intro, rename, current}
    assert fact["calibration"]["source_quote"] == "Orion runs Fedora."
    assert {(row["object"], str(row["scope"])) for row in rows(engine) if row["predicate"] == "runs" and row["status"] == "active"} == {
        ("Fedora", str({"entity_scope": {"workspace": "/work/project"}})),
        ("Ubuntu", str({"entity_scope": {"workspace": "/work/other"}})),
    }


def test_unknown_project_and_ambiguous_role_never_pick_a_name(engine):
    capture(engine, "I have two servers: Atlas and Borealis.")
    _, ambiguous = capture(engine, "The server runs Debian.", hour=1)
    assert ambiguous["count"] == 0
    assert ambiguous["rejected_proposals"][0]["reason"] == "ambiguous_entity_reference"
    _, other = capture(engine, "The server runs Debian.", hour=2, workspace="/work/unknown")
    assert other["count"] == 0
    _, other_user = capture(engine, "It runs Debian.", hour=2, user="bob")
    assert other_user["count"] == 0


def test_conflicting_alias_does_not_unify_distinct_entities(engine):
    capture(engine, "I have two servers: Atlas and Borealis.")
    _, result = capture(engine, "I renamed Borealis to Atlas.", hour=1)
    assert not [row for row in rows(engine) if row["predicate"] == "entity_alias"]
    assert result["rejected_proposals"][0]["reason"] == "ambiguous_or_unknown_rename"


def test_unrelated_turn_remains_a_focus_boundary_in_preview(engine):
    capture(engine, "My server is Atlas.")
    capture(engine, "Please implement the memory audit.", hour=1)
    cid, result = capture(engine, "It runs Debian.", hour=2)
    assert result["count"] == 0
    assert preview_direct_user_memory(engine, "t", cid)["assertions"] == []


def test_replay_excludes_self_future_and_future_rename_sources(engine):
    intro, _ = capture(engine, "My server is Atlas.")
    cid, result = capture(engine, "It runs Debian.", hour=1)
    original = next(row for row in rows(engine) if row["id"] in result["assertion_ids"])
    capture(engine, "It hosts our dashboard.", hour=2)
    capture(engine, "I renamed Atlas to Orion.", hour=3)
    before = deepcopy(engine.export_tenant("t"))
    [replayed] = preview_direct_user_memory(engine, "t", cid)["assertions"]
    assert replayed["id"] == original["id"]
    assert set(replayed["source_evidence_cids"]) == {intro, cid}
    assert replayed["calibration"]["source_spans"] == original["calibration"]["source_spans"]
    assert engine.export_tenant("t") == before


def test_erased_identity_cannot_resolve_a_later_pronoun(engine):
    intro, _ = capture(engine, "My server is Atlas.")
    capture(engine, "It runs Debian.", hour=1)
    engine.forget("t", intro)
    _, result = capture(engine, "It hosts our dashboard.", hour=2)
    assert result["count"] == 0
    assert not [row for row in rows(engine) if row["status"] == "active" and row["subject"] == "Atlas"]


def test_identity_expiry_and_denial_are_rechecked(engine, monkeypatch):
    import mnemosyne.memory_formation as formation
    intro, _ = capture(engine, "My server is Atlas.", policy={"expires_at": "2999-01-01T00:00:00Z"})
    monkeypatch.setattr(formation, "utc_now", lambda: datetime(3000, 1, 1, tzinfo=UTC))
    _, result = capture(engine, "It runs Debian.", hour=1)
    assert result["count"] == 0


def test_uncited_span_cannot_supply_identity(engine):
    from mnemosyne.memory_formation import _semantic_context

    original, _ = capture(engine, "My server is Atlas.")
    extra, _ = capture(engine, "My deployment server is Meridian.", hour=1)
    current, _ = capture(engine, "Please continue.", hour=2)
    snapshot = engine.export_tenant("t")
    atlas, meridian = [next(r for r in snapshot["assertions"] if cid in r["source_evidence_cids"])
                       for cid in (original, extra)]
    # A damaged projection retains a quote but has lost the corresponding citation.
    atlas["calibration"]["source_spans"].extend(meridian["calibration"]["source_spans"])
    context = _semantic_context(engine, engine.get_evidence("t", current), snapshot)
    assert set(context["entities"]) == {"Meridian"}


def test_mixed_snapshot_cannot_supply_a_foreign_identity_or_turn(engine):
    from mnemosyne.memory_formation import _semantic_context

    capture(engine, "My project is Atlas.")
    latest, _ = capture(engine, "My server is Meridian.", hour=1)
    current, _ = capture(engine, "It runs Debian.", hour=2)
    source = engine.get_evidence("t", current)
    snapshot = engine.export_tenant("t")
    assert _semantic_context(engine, source, snapshot)["focus"] == ["Meridian"]
    # Keep real local citations. A field from a different tenant must still be ignored.
    next(row for row in snapshot["evidence"] if row["cid"] == latest)["tenant_id"] = "other"
    assert _semantic_context(engine, source, snapshot)["focus"] == ["Atlas"]
    next(row for row in snapshot["assertions"] if row["object"] == "Meridian")["tenant_id"] = "other"
    assert set(_semantic_context(engine, source, snapshot)["entities"]) == {"Atlas"}


def test_redacted_projection_cannot_supply_a_name_even_when_its_citation_is_visible(engine):
    from mnemosyne.memory_formation import _semantic_context

    capture(engine, "My project is Atlas.")
    current, _ = capture(engine, "It runs Debian.", hour=1)
    snapshot = engine.export_tenant("t")
    for row in snapshot["assertions"]:
        row["access_policy"].update(min_role_for_raw="operator", redact_fields=["object"])
    context = _semantic_context(engine, engine.get_evidence("t", current), snapshot)
    assert not context["entities"] and not context["focus"]


@pytest.mark.parametrize("blocked", ["other_tenant", "redacted", "denied", "missing_citation"])
def test_switch_cannot_infer_a_predicate_from_hidden_history(engine, blocked, monkeypatch):
    prior_cid, _ = capture(engine, "I use Vim.")
    [prior] = rows(engine)
    if blocked == "other_tenant":
        prior["tenant_id"] = "other"
    elif blocked == "redacted":
        prior["access_policy"].update(min_role_for_raw="operator", redact_fields=["object"])
    elif blocked == "denied":
        prior["access_policy"]["allow_principals"] = ["bob"]
    else:
        read = engine.get_evidence
        monkeypatch.setattr(engine, "get_evidence",
                            lambda tenant, cid, *a, **kw: None if cid == prior_cid else read(tenant, cid, *a, **kw))
    current, _ = capture(engine, "I switched from Vim to Zed.", hour=1, prior_assertions=[prior])
    derived = [(row["predicate"], row["object"]) for row in rows(engine) if current in row["source_evidence_cids"]]
    assert derived == [("switched_to", "Zed")]


def test_switch_uses_the_most_recent_statement_across_time_zones(engine):
    capture(engine, "I prefer Vim.")
    capture(engine, "I use Vim.", hour=1)
    prior = rows(engine)
    for row in prior:
        row["valid_from"] = "2026-11-09T05:00:00+05:00" if row["predicate"] == "prefer" else "2026-11-09T01:00:00Z"
    cid, _ = capture(engine, "I switched from Vim to Zed.", hour=2, prior_assertions=prior)
    assert {(row["predicate"], row["object"]) for row in rows(engine)
            if cid in row["source_evidence_cids"]} == {("not_use", "Vim"), ("use", "Zed")}


def test_entity_source_checks_batch_reads_and_respect_custom_visibility(tmp_path, monkeypatch):
    from mnemosyne.memory_formation import _semantic_context

    store = SqliteEngine(tmp_path / "store")
    try:
        cids = [capture(store, f"River{i} uses Redis.", hour=i)[0] for i in range(20)]
        current, _ = capture(store, "It runs Debian.", hour=21)
        source, snapshot = store.get_evidence("t", current), store.export_tenant("t")
        queries = []
        store._connect("t").set_trace_callback(queries.append)
        context = _semantic_context(store, source, snapshot)
        store._connect("t").set_trace_callback(None)
        assert set(context["entities"]) == {f"River{i}" for i in range(20)}
        assert context["focus"] == ["River19"]
        reads = [q.lower().split(" from ")[0] for q in queries if " evidence " in q.lower()]
        assert 0 < len(reads) <= 2
        assert all("*" not in fields and "embedding" not in fields for fields in reads)
        read = store.get_evidence
        checked = []

        def custom_reader(tenant, cid, branch):
            checked.append(cid)
            return None if cid == cids[-1] else read(tenant, cid, branch)

        monkeypatch.setattr(store, "get_evidence", custom_reader)
        hidden = _semantic_context(store, source, snapshot)
        assert not hidden["focus"] and set(hidden["entities"]) == set(context["entities"]) - {"River19"}
        assert sorted(checked) == sorted(cids)  # Verify and use the same version of each source.
    finally:
        store.close()


def test_apposition_and_causal_move_reach_the_proposer_without_inventing_a_schedule(engine):
    calls = []
    def proposer(payload):
        calls.append(payload)
        return {"claims": []}
    first, _ = capture(engine, "My deployment server, Atlas, runs Debian.", semantic_proposer=proposer)
    second, result = capture(engine, "We moved the deployment service to Atlas because Borealis was too slow.", hour=1, semantic_proposer=proposer)
    assert [call["clauses"][0]["cid"] for call in calls] == [first, second]
    assert result["unresolved"] == []
    assert engine.list_intentions("t") == []
    assert any(row["subject"] == "Atlas" and row["predicate"] == "runs" and row["object"] == "Debian" for row in rows(engine))
    assert any(row["predicate"] == "moved_to" and row["object"] == "Atlas" for row in rows(engine))
    reason = next(row for row in rows(engine) if row["predicate"] == "move_reason")
    assert reason["object"] == "Borealis was too slow"
    assert reason["calibration"]["event_time"]["status"] == "unspecified"


def _proposer(payload):
    span = payload["clauses"][0]
    return {"claims": [{"span": span, "subject": "API", "predicate": "authenticates_with", "object": "signed tokens",
                        "subject_quote": "Our API", "predicate_quote": "authenticates requests using", "object_quote": "signed tokens",
                        "epistemic_class": "inferred_proposal"}]}


def _reviewer(payload):
    return {"entailed": True, "preserves_negation": True, "preserves_time": True,
            "preserves_attribution": True, "no_added_detail": True,
            "support_spans": payload["source_spans"], "reason": "The authentication mechanism is explicit."}


def test_nonliteral_proposal_requires_a_separate_entailment_review(engine):
    cid, result = capture(engine, "Our API authenticates requests using signed tokens.", semantic_proposer=_proposer)
    assert result["pending_reviews"][0]["reason"] == "reviewer_unavailable"
    [pending] = rows(engine)
    assert pending["status"] == "quarantined"
    assert pending["calibration"]["entailment_review"]["reason"] == "reviewer_unavailable"
    result = reproject_direct_user_memory(engine, "t", cid, semantic_proposer=_proposer, semantic_reviewer=_reviewer)
    assert result["applied"]
    active = [row for row in rows(engine) if row["status"] == "active"]
    assert len(active) == 1
    assert active[0]["predicate"] == "authenticates_with"
    assert active[0]["calibration"]["proposal_validation"] == "independent_entailment_review"
    assert active[0]["source_evidence_cids"] == [cid]


def test_failed_review_is_reported_and_ordinary_projection_retry_admits_claim(engine):
    def unavailable(payload):
        raise TimeoutError("temporary failure")

    cid, first = capture(engine, "Our API authenticates requests using signed tokens.",
                         semantic_proposer=_proposer, semantic_reviewer=unavailable)
    assert first["pending_reviews"] == [{"reason": "review_failed", "method": "requires_entailment_review",
                                        "error_type": "TimeoutError"}]
    assert all(row["status"] == "quarantined" for row in rows(engine))
    second = project_direct_user_memory(engine, "t", cid, semantic_proposer=_proposer,
                                       semantic_reviewer=_reviewer)
    assert second["pending_reviews"] == []
    active = [row for row in rows(engine) if row["status"] == "active"]
    assert len(active) == 1
    assert active[0]["id"] in second["assertion_ids"]
    assert active[0]["source_evidence_cids"] == [cid]
    assert active[0]["calibration"]["entailment_review"]["entailed"] is True
    again = project_direct_user_memory(engine, "t", cid, semantic_proposer=_proposer,
                                      semantic_reviewer=_reviewer)
    assert again["created_count"] == 0
    assert again["assertion_ids"] == second["assertion_ids"]


@pytest.mark.parametrize("fault", ["false", "missing_check", "wrong_span", "invented_object", "negation"])
def test_reviewer_cannot_bypass_mechanical_claim_guards(engine, fault):
    def proposer(payload):
        result = _proposer(payload)
        if fault == "invented_object":
            result["claims"][0]["object"] = "passwords"
        return result
    def reviewer(payload):
        result = _reviewer(payload)
        if fault == "false":
            result["entailed"] = False
        if fault == "missing_check":
            result.pop("preserves_time")
        if fault == "wrong_span":
            result["support_spans"] = []
        return result
    text = "Our API authenticates requests using signed tokens."
    if fault == "negation":
        text = "Our API does not authenticate requests using signed tokens."
    capture(engine, text, semantic_proposer=proposer, semantic_reviewer=reviewer)
    assert not [row for row in rows(engine) if row["status"] == "active"]


def test_sqlite_reopen_preserves_named_alias_identity(tmp_path):
    path = tmp_path / "persistent"
    store = SqliteEngine(path)
    intro, _ = capture(store, "My server is Atlas.")
    rename, _ = capture(store, "I renamed Atlas to Orion.", hour=1)
    store.close()
    store = SqliteEngine(path)
    try:
        current, result = capture(store, "Orion runs Debian.", hour=30, session="new")
        [fact] = [row for row in rows(store) if row["id"] in result["assertion_ids"]]
        assert fact["subject"] == "Atlas"
        assert set(fact["source_evidence_cids"]) == {intro, rename, current}
    finally:
        store.close()


def test_alias_negation_withdraws_only_the_requested_name(engine):
    capture(engine, "My server is Atlas.")
    capture(engine, "I renamed Atlas to Orion.", hour=1)
    capture(engine, "Atlas is no longer called Orion.", hour=2)
    from mnemosyne.memory_formation import _semantic_context
    cid, _ = capture(engine, "continue", hour=3)
    context = _semantic_context(engine, engine.get_evidence("t", cid), engine.export_tenant("t"))
    assert "Orion" not in context["aliases"]
    assert context["aliases"]["Atlas"] == "Atlas"
    assert next(row for row in rows(engine) if row["predicate"] == "entity_alias")["status"] == "superseded"


def test_alias_contracted_negative_preserves_the_actual_predicate(engine):
    capture(engine, "My server is Atlas.")
    capture(engine, "I renamed Atlas to Orion.", hour=1)
    _, result = capture(engine, "Orion doesn’t use Redis.", hour=2)
    [fact] = [row for row in rows(engine) if row["id"] in result["assertion_ids"]]
    assert (fact["subject"], fact["predicate"], fact["object"]) == ("Atlas", "does_not_use", "Redis")
    assert fact["calibration"]["source_quote"] == "Orion doesn’t use Redis."


def test_owned_role_uses_one_canonical_scoped_projection(engine):
    capture(engine, "My deployment server is Atlas.")
    _, result = capture(engine, "My deployment server uses NATS.", hour=1)
    [fact] = [row for row in rows(engine) if row["id"] in result["assertion_ids"]]
    assert (fact["subject"], fact["predicate"], fact["object"]) == ("Atlas", "uses", "NATS")
    assert fact["scope"] == {"entity_scope": {"workspace": "/work/project"}}


@pytest.mark.parametrize("introduction, named, follow_up, subject", [
    ("I have two servers: Atlas and Borealis.", "Atlas runs Debian.", "It uses NATS.", "Atlas"),
    ("My deployment server is Atlas.", "Atlas runs Debian.", "This service uses NATS.", "Atlas"),
    ("My sister is Ana.", "Ana lives in London.", "She works at Oak.", "Ana"),
    ("My son is John.", "John studies at Yale.", "He lives in Quito.", "John"),
    ("My sister is Ana.", "Ana lives in London.", "`She` works at Oak.", "Ana"),
])
def test_follow_up_retains_the_evidence_that_selected_its_subject(engine, introduction, named, follow_up, subject):
    intro, _ = capture(engine, introduction)
    focus, _ = capture(engine, named, hour=1, policy={"max_sensitivity": 2})
    current, result = capture(engine, follow_up, hour=2)
    [fact] = [row for row in rows(engine) if row["id"] in result["assertion_ids"]]
    assert fact["subject"] == subject
    assert set(fact["source_evidence_cids"]) == {intro, focus, current}
    assert fact["access_policy"]["max_sensitivity"] == 2
    replay = reproject_direct_user_memory(engine, "t", current)
    assert replay["applied"] and replay["retired_assertion_ids"] == []
    preview = replay["preview"]
    [planned] = preview["assertions"]
    assert planned["source_evidence_cids"] == fact["source_evidence_cids"]
    assert planned["access_policy"] == fact["access_policy"]
    assert not preview["obsolete_assertion_ids"]
    engine.forget("t", focus)
    assert not [row for row in rows(engine) if row["id"] == fact["id"] and row["status"] == "active"]


def test_only_follow_ups_need_to_read_turn_history(engine, monkeypatch):
    import mnemosyne.memory_formation as formation

    def unexpected_scan(*args, **kwargs):
        pytest.fail("reading prior turns without an unresolved reference")

    with monkeypatch.context() as patch:
        patch.setattr(formation, "_user_evidence_rows", unexpected_scan)
        if hasattr(engine, "_prior_user_turns"):
            patch.setattr(engine, "_prior_user_turns", unexpected_scan)
        capture(engine, "I like quiet mornings.")
        capture(engine, "My sister is Ana.", hour=0.5)
        capture(engine, "Ana lives in Paris.", hour=0.75)
        intro, _ = capture(engine, "My deployment server is Atlas.", hour=1)
    current, _ = capture(engine, "It runs Debian.", hour=2)
    fact, = (row for row in rows(engine) if row["predicate"] == "runs")
    assert fact["subject"] == "Atlas" and set(fact["source_evidence_cids"]) == {intro, current}


def test_an_alias_never_attributes_the_speakers_tools_to_a_project(engine):
    capture(engine, "My project is Atlas.")
    capture(engine, "Atlas is also called I.", hour=1)
    current, _ = capture(engine, "I use VS Code. Atlas runs Redis.", hour=2)
    assert {(r["subject"], r["object"]) for r in rows(engine) if current in r["source_evidence_cids"]} == {
        ("user", "VS Code"), ("Atlas", "Redis")}


@pytest.mark.parametrize(("text", "values"), [
    ("I work at Fable. I use VS Code.", {"Fable", "VS Code"}),
    ("I am working at Fable. I am living in Cork.", {"Fable", "Cork"}),
    ("I do not like cheese. I do not use Redis.", {"cheese", "Redis"}),
])
@pytest.mark.parametrize("proposer", [None, pytest.fail])
def test_direct_state_and_preview_avoid_unrelated_identity_history(engine, monkeypatch, text, values, proposer):
    capture(engine, "My colleague is Ada.")
    scan = engine.knowledge_source_batch

    def scoped(*args, **kwargs):
        assert kwargs.get("citing") or kwargs.get("ids"), "unexpected history scan"
        return scan(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(engine, "knowledge_source_batch", scoped)
        cid, result = capture(engine, text, hour=1, semantic_proposer=proposer)
        report = preview_direct_user_memory(engine, "t", cid)
    assert {(f["subject"], f["object"]) for f in report["assertions"]} == {("user", v) for v in values}
    assert {f["id"] for f in report["assertions"]} == set(result["assertion_ids"])
    assert not report["obsolete_assertion_ids"]


def test_partial_speaker_state_still_gets_a_proposal_for_the_unrecognized_clause(engine):
    calls = []
    text = "I prefer to sketch after lunch because it helps me notice my surroundings."
    cid, result = capture(engine, "I prefer tea. " + text,
                          semantic_proposer=lambda payload: calls.append(payload) or {"claims": []})
    assert result["count"] and len(calls) == 1
    assert [(span["cid"], span["quote"]) for span in calls[0]["clauses"]] == [(cid, text)]


@pytest.mark.parametrize(("quote", "expected"), [
    ("I dİdn't like tea.", ("user", "did_not_like", "tea")),
    ("I dıdn’t like tea.", ("user", "did_not_like", "tea")),
    ("It doeſn’t use Redis.", ("Atlas", "does_not_use", "Redis")),
])
def test_unicode_contraction_keeps_negation_and_exact_source(engine, quote, expected):
    capture(engine, "My server is Atlas.")
    cid, _ = capture(engine, quote, hour=1)
    [fact] = [row for row in rows(engine) if cid in row["source_evidence_cids"]]
    assert (fact["subject"], fact["predicate"], fact["object"]) == expected
    assert fact["calibration"]["source_quote"] == quote


def test_neutral_local_turn_blocks_unrelated_cross_session_focus(engine):
    capture(engine, "My deployment server is Atlas.")
    capture(engine, "ok", session="new", hour=1)
    cid, result = capture(engine, "It runs Debian.", session="new", hour=2)
    assert not result["assertion_ids"] and not preview_direct_user_memory(engine, "t", cid)["assertions"]


def test_preview_reads_the_named_turn_without_copying_unrelated_conversations(engine, monkeypatch):
    unrelated = {capture(engine, f"Note number {i}.", hour=i, session="other")[0] for i in range(8)}
    intro, _ = capture(engine, "My colleague is Ada.", hour=10)
    named, _ = capture(engine, "Ada lives in Oslo.", hour=11)
    current, _ = capture(engine, "She works at Cedar.", hour=12)
    original = engine.get_evidence

    def read(tenant_id, cid, *args, **kwargs):
        assert cid not in unrelated, "preview copied an unrelated conversation"
        return original(tenant_id, cid, *args, **kwargs)

    monkeypatch.setattr(engine, "get_evidence", read)
    [planned] = preview_direct_user_memory(engine, "t", current)["assertions"]
    assert set(planned["source_evidence_cids"]) == {intro, named, current}


def test_focus_respects_time_scope_session_and_neutral_turns_out_of_order(engine):
    # None of insertion order, a later turn in another session, or a simultaneous
    # statement is enough to establish the antecedent for an earlier question.
    capture(engine, "My colleague is Bea.", hour=2, session="other")
    capture(engine, "My manager is Max.", hour=3, workspace="/elsewhere")
    capture(engine, "My brother is Eli.", hour=4)
    intro, _ = capture(engine, "My sister is Eve.", hour=1)
    capture(engine, "please continue", hour=3.9)
    capture(engine, "I like oranges.", hour=0)
    current, result = capture(engine, "She works at Oak.", hour=4)
    [fact] = [row for row in rows(engine) if row["id"] in result["assertion_ids"]]
    assert (fact["subject"], set(fact["source_evidence_cids"])) == ("Eve", {intro, current})


def test_sqlite_resolving_a_recent_reference_does_not_walk_the_entire_chat(tmp_path):
    from mnemosyne.memory_formation import _scoped_user_evidence, _semantic_context

    engine = SqliteEngine(tmp_path / "chat")
    try:
        for i in range(600):
            engine.append_evidence(Evidence(
                tenant_id="t", user_id="alice", actor="user", content=f"Old turn {i}", source_type="chat",
                created_at=datetime(2026, 1, 1, tzinfo=UTC), session_id="one", metadata={"workspace": "/work/project"},
            ))
        capture(engine, "My deployment server is Atlas.")
        cid, _ = capture(engine, "It runs Debian.", hour=1)
        source = engine.get_evidence("t", cid)
        snapshot = {"assertions": rows(engine), "evidence": _scoped_user_evidence(engine, source, "main")}
        ticks = []
        conn = engine._connect("t")
        conn.set_progress_handler(lambda: ticks.append(1), 10)
        try:
            context = _semantic_context(engine, source, snapshot)
        finally:
            conn.set_progress_handler(None, 0)
        assert context["focus"] == ["Atlas"]
        assert 0 < len(ticks) < 200
    finally:
        engine.close()
