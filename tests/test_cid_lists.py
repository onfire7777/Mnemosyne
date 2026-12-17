"""Shared source lists and the evidence epoch (mnemosyne.cid_lists)."""

from __future__ import annotations

import copy
import pickle
from dataclasses import asdict

import pytest

from mnemosyne.cid_lists import CidList, evidence_epoch, intern_cids
from mnemosyne.engine import LocalMemoryEngine
from tests.records import reference_relation_security
from mnemosyne.models import Assertion, Evidence, Relation


def test_interned_lists_are_shared_read_only_and_copy_free() -> None:
    first = intern_cids(["b", "a", "c"])
    again = intern_cids(iter(["b", "a", "c"]))
    assert type(first) is CidList and first is again and first == ["b", "a", "c"]
    assert intern_cids(["a", "b", "c"]) is not first  # order is part of the content
    assert intern_cids(first) is first
    assert copy.copy(first) is first and copy.deepcopy(first) is first
    for mutate in (
        lambda x: x.append("d"), lambda x: x.extend(["d"]), lambda x: x.insert(0, "d"),
        lambda x: x.remove("a"), lambda x: x.pop(), lambda x: x.clear(), lambda x: x.sort(),
        lambda x: x.reverse(), lambda x: x.__setitem__(0, "d"), lambda x: x.__delitem__(0),
        lambda x: x.__iadd__(["d"]), lambda x: x.__imul__(2),
    ):
        with pytest.raises(TypeError):
            mutate(first)
    assert first == ["b", "a", "c"]
    # Built directly (as asdict and copy helpers do), it is an ordinary list.
    assert type(CidList(["x"])) is list
    assert type(first + ["d"]) is list and type(sorted(first)) is list and type(list(first)) is list
    restored = pickle.loads(pickle.dumps(first))
    assert restored is first
    assert intern_cids([["unhashable"]]) == [["unhashable"]] and type(intern_cids([["unhashable"]])) is list


def test_shared_maps_are_read_only_copy_free_and_serialise_plain() -> None:
    from mnemosyne.cid_lists import SharedMap, shared_map

    shared = shared_map({"a": "grounded", "b": "unknown"})
    assert type(shared) is SharedMap and shared == {"a": "grounded", "b": "unknown"}
    assert copy.copy(shared) is shared and copy.deepcopy({"x": shared})["x"] is shared
    for mutate in (lambda m: m.__setitem__("c", 1), lambda m: m.__delitem__("a"), lambda m: m.clear(),
                   lambda m: m.pop("a"), lambda m: m.popitem(), lambda m: m.setdefault("c", 1),
                   lambda m: m.update(c=1), lambda m: m.__ior__({"c": 1})):
        with pytest.raises(TypeError):
            mutate(shared)
    assert type(SharedMap({"x": 1})) is dict
    assert type(pickle.loads(pickle.dumps(shared))) is dict


def test_export_detaches_nested_shared_values_without_mutating_sibling_records():
    from mnemosyne.cid_lists import shared_map
    from mnemosyne.models import snapshot_value
    from mnemosyne.semantic_memory import SourceSpan

    sources = intern_cids(["first", "second"])
    span = SourceSpan("first", 0, 3, "Ada")
    shared = shared_map({"proof": [span], "references": sources})
    row = Assertion("t", "user", "knows", "Ada", calibration={"sources": shared}, source_evidence_cids=sources)
    exported = row.to_dict()
    proof = exported["calibration"]["sources"]
    assert type(proof) is dict and proof == {"proof": [asdict(span)], "references": list(sources)}
    proof["proof"][0]["quote"] = "Eve"
    proof["references"].reverse()
    exported["source_evidence_cids"].clear()
    assert row.to_dict()["calibration"]["sources"] == {"proof": [asdict(span)], "references": ["first", "second"]}
    assert snapshot_value(shared, export=False) is shared
    assert snapshot_value(sources, export=False) is sources


def test_rows_store_shared_lists_and_serialise_plain_lists() -> None:
    engine = LocalMemoryEngine()
    sources = ["c2", "c1"]
    engine.upsert_assertion(Assertion(tenant_id="t", subject="s", predicate="p", object="o", source_evidence_cids=sources))
    engine.add_relation(Relation(tenant_id="t", source="s", predicate="p", target="o", source_evidence_cids=list(sources)))
    stored = next(iter(engine.assertions.values()))
    relation = next(iter(engine.relations.values()))
    assert type(stored.source_evidence_cids) is CidList and stored.source_evidence_cids is relation.source_evidence_cids
    assert type(stored.to_dict()["source_evidence_cids"]) is list
    assert type(asdict(relation)["source_evidence_cids"]) is list
    sources.append("c3")  # the caller's own list is never shared
    assert stored.source_evidence_cids == ["c2", "c1"]
    # Reinforcing replaces the list with a new shared one instead of mutating it.
    engine.upsert_assertion(Assertion(tenant_id="t", subject="s", predicate="p", object="o", source_evidence_cids=["c0"]))
    assert stored.source_evidence_cids == ["c0", "c1", "c2"] and type(stored.source_evidence_cids) is CidList
    assert relation.source_evidence_cids == ["c2", "c1"]


def test_evidence_epoch_moves_on_every_change_to_a_stored_row_only() -> None:
    engine = LocalMemoryEngine()
    free = Evidence(tenant_id="t", user_id="u", actor="user", source_type="note", content="hello")
    before = evidence_epoch()
    free.metadata = {"x": 1}  # not in a store: nobody can have cached it
    assert evidence_epoch() == before
    cid = engine.append_evidence(free)
    assert evidence_epoch() > before
    row = engine.evidence[engine._evidence_key("t", "main", cid)]
    mark = evidence_epoch()
    clone = copy.deepcopy(row)
    clone.metadata = {}  # a copy is not the stored row
    assert evidence_epoch() == mark
    row.metadata = {**row.metadata, "quarantine_reason": "x"}
    assert evidence_epoch() > mark
    mark = evidence_epoch()
    engine.evidence.pop(engine._evidence_key("t", "main", cid))
    assert evidence_epoch() > mark
    mark = evidence_epoch()
    row.metadata = {}  # no longer stored
    assert evidence_epoch() == mark


def _security_inputs(engine: LocalMemoryEngine, relation: Relation) -> dict:
    return dict(branch="main", include_quarantined=False, max_trust=5, max_sensitivity=3,
                access_context={"tenant_id": "t", "branch": "main"})


def test_relation_security_memo_equals_the_computation_and_sees_evidence_changes() -> None:
    engine = LocalMemoryEngine()
    cids = [
        engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="note",
                                        content=f"source {i}", source_identity=f"s{i}"))
        for i in range(4)
    ]
    engine.add_relation(Relation(tenant_id="t", source="a", predicate="links", target="b", source_evidence_cids=cids))
    relation = next(iter(engine.relations.values()))
    inputs = _security_inputs(engine, relation)
    expected = reference_relation_security(engine, relation, **inputs)
    first = engine._relation_hit_security(relation, **inputs)
    assert first == expected
    assert engine._relation_hit_security(relation, **inputs) is first  # served from the memo
    # A canary branch name does not split the memo: the rows read are main's.
    assert engine._relation_hit_security(relation, **{**inputs, "access_context": {"tenant_id": "t", "branch": "x"}}) is first
    # Any change to a cited row invalidates it.
    row = engine.evidence[engine._evidence_key("t", "main", cids[2])]
    row.metadata = {**row.metadata, "quarantine_reason": "poisoned"}
    assert engine._relation_hit_security(relation, **inputs) is None
    assert reference_relation_security(engine, relation, **inputs) is None
    # A wall-clock dependent policy is never cached.
    row.metadata = {key: value for key, value in row.metadata.items() if key != "quarantine_reason"}
    row.access_policy = {**row.access_policy, "expires_at": "2999-01-01T00:00:00Z"}
    one = engine._relation_hit_security(relation, **inputs)
    assert one == reference_relation_security(engine, relation, **inputs)
    assert engine._relation_hit_security(relation, **inputs) is not one


@pytest.mark.parametrize("edit", [
    "policy", "drop", "replace", "reattach", "detached_child", "swap_store", "clear", "popitem",
])
def test_in_place_policy_edits_apply_to_already_warmed_results(monkeypatch, edit):
    from tests.records import seed_assertion, seed_evidence, seed_relation

    monkeypatch.setenv("MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE", "32")
    engine = LocalMemoryEngine()
    text = "Denise remembers yellow daisies."
    cid = seed_evidence(engine, "t", "alice", text, access_policy={"allow_principals": ["alice", "bob"]})
    fact = "t", "Denise", "remembers", "yellow daisies"
    seed_assertion(engine, *fact, status="active", source_evidence_cids=[cid])
    seed_relation(engine, *fact, source_evidence_cids=[cid])
    row = engine.evidence[engine._evidence_key("t", "main", cid)]
    filt = {"tenant_id": "t", "user_id": "bob", "principal": "bob", "role": "reader"}

    def visible(expected):
        assert bool(engine.get_evidence_for_read("t", cid, access_context=filt)) is expected
        for hits in (engine.graph_ppr(["Denise"], 5, tenant_id="t", use_cache=True, filt=filt),
                     engine.lexical_search(text, 5, filt), engine.vector_search(text, 5, filt),
                     engine.retrieve(text, tenant_id="t", filt=filt, record_access=False).hits):
            assert bool(hits) is expected
            if expected:
                assert {h.kind for h in hits} in ({"evidence", "relation"}, {"evidence", "assertion"})

    visible(True)
    key = engine._evidence_key("t", "main", cid)
    if edit == "drop":
        engine.evidence.pop(key)
    elif edit == "clear":
        engine.evidence.clear()
    elif edit == "popitem":
        engine.evidence.popitem()
    elif edit in {"replace", "swap_store"}:
        private = copy.deepcopy(row)
        private.access_policy["allow_principals"].remove("bob")
        if edit == "replace":
            engine.evidence[key] = private
        else:
            engine.evidence = {key: private}
    elif edit in {"reattach", "detached_child"}:
        engine.evidence.pop(key)
        row.access_policy["allow_principals"] = ["alice"] if edit == "reattach" else ["alice", "bob"]
        engine.evidence[key] = row
        if edit == "detached_child":
            row.metadata.update(invalidate_before_warming_again=True)
            visible(True)
            row.access_policy["allow_principals"].remove("bob")
    if edit != "policy":
        visible(False)
        return
    readers = row.access_policy["allow_principals"]
    readers.remove("bob")
    visible(False)
    readers.append("bob")
    visible(True)
    row.metadata.update(quarantine_reason="hold")
    visible(False)
    row.metadata.pop("quarantine_reason")
    visible(True)
    # A failed bulk edit may already have restricted the first entry.
    with pytest.raises(ValueError):
        row.access_policy.update([("restricted", True), ("incomplete",)])
    visible(False)


def test_editing_a_returned_vote_cannot_rewrite_the_next_source_report():
    from tests.records import seed_evidence

    engine = LocalMemoryEngine()
    cid = seed_evidence(engine, "t", "alice", "Daisies are yellow.")

    def read():
        return engine._independent_corroboration_report(
            tenant_id="t", branch="main", source_evidence_cids=[cid, "missing"],
        )

    first = read()
    first["accepted_corroborators"][0]["weight"] = -1
    first["rejected_corroborators"][0]["reason"] = "altered"
    actual = read()
    assert actual["accepted_corroborators"][0]["weight"] > 0
    assert actual["rejected_corroborators"] == [{"cid": "missing", "reason": "missing", "reality_class": "unknown"}]


def test_in_place_source_edits_recheck_votes_without_changing_export_types():
    from tests.records import sample_hit, seed_evidence

    engine = LocalMemoryEngine()
    cid = seed_evidence(engine, "t", "alice", "Daisies are yellow.")
    row = engine.evidence[engine._evidence_key("t", "main", cid)]
    hit = sample_hit(cid, row.content, 1.0, tenant_id="t")

    def reason():
        report = next(engine._standing_sources([hit]))[1]
        return [item["reason"] for item in report["rejected_corroborators"]]

    assert not reason()
    row.metadata["valid_until"] = "2000-01-01"
    assert reason() == ["expired"]
    del row.metadata["valid_until"]
    assert not reason()
    row.capability_tags.append("data-only")
    assert reason() == ["sanitized_data_only"]
    row.capability_tags.clear()
    assert not reason()
    row.metadata.setdefault("details", {})["nested"] = [1]
    before = evidence_epoch()
    for data in (asdict(row), row.to_dict(), copy.deepcopy(row).to_dict(), pickle.loads(pickle.dumps(row)).to_dict()):
        more = data["metadata"]["details"]["nested"]
        assert type(data["metadata"]) is dict and type(more) is list
        more.append(2)
    assert row.metadata["details"]["nested"] == [1] and evidence_epoch() == before


def test_derived_citation_views_do_not_pin_an_abandoned_batch():
    from weakref import ref

    from mnemosyne._engine_common import _normalized_sources
    from mnemosyne.engine import _source_set, _union_sorted_sources

    left = intern_cids([f"released-left-{i}" for i in range(200)])
    right = intern_cids([f"released-right-{i}" for i in range(200)])
    merged = _union_sorted_sources(left, right)
    assert _normalized_sources(left) is left
    assert _source_set(right) == frozenset(right)
    assert _union_sorted_sources(left, right) is merged
    observed = [ref(batch) for batch in (left, right, merged)]
    del left, right, merged
    assert all(item() is None for item in observed)


def test_reinitializing_a_shared_value_cannot_change_other_rows():
    from mnemosyne.cid_lists import shared_map

    ids = intern_cids(["original"])
    proof = shared_map({"original": "observed"})
    with pytest.raises(TypeError):
        ids.__init__(["different"])
    with pytest.raises(TypeError):
        proof.__init__({"different": "observed"})
    assert ids == ["original"] and proof == {"original": "observed"}
