"""BranchIndexedStore views must equal filtered scans of the full dict, in the same order."""

from __future__ import annotations

import copy
import pickle
import random
from dataclasses import dataclass

import pytest

from mnemosyne.branch_index import BranchIndexedStore, indexed
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Assertion, Evidence, Relation

TENANTS = ["t1", "t2", "t3"]
BRANCHES = ["main", "canary-a", "canary-b", "scratch"]
WORDS = ["alpha", "beta", "gamma"]


@dataclass
class Item:
    tenant_id: str
    branch: str
    subject: str
    predicate: str
    source: str
    target: str
    n: int

    @property
    def erased(self):
        return self.n % 2 == 0


def _item(rng: random.Random, n: int) -> Item:
    return Item(rng.choice(TENANTS), rng.choice(BRANCHES), rng.choice(WORDS), rng.choice(WORDS),
                rng.choice(WORDS), rng.choice(WORDS), n)


def _check(store: BranchIndexedStore, kind: str | None) -> None:
    items = list(dict.items(store))
    for tenant in TENANTS + [None]:
        for branch in BRANCHES:
            expected = [(k, v) for k, v in items if v.branch == branch and (tenant is None or v.tenant_id == tenant)]
            assert list(store.branch_view(tenant, branch).items()) == expected
            if tenant is not None:
                assert list(store.in_branch(tenant, branch).items()) == expected
                if kind == "evidence":
                    assert store.tombstone_keys(tenant, branch) == tuple(k for k, v in expected if v.erased)
        if tenant is not None:
            assert list(store.of_tenant(tenant).items()) == [(k, v) for k, v in items if v.tenant_id == tenant]
    for branch in BRANCHES:
        assert list(store.in_any_branch(branch).items()) == [(k, v) for k, v in items if v.branch == branch]
    if kind == "assertion":
        for t in TENANTS:
            for b in BRANCHES:
                for s in WORDS:
                    for p in WORDS:
                        expected = [(k, v) for k, v in items
                                    if (v.tenant_id, v.branch, v.subject, v.predicate) == (t, b, s, p)]
                        assert list(store.peers(t, b, s, p).items()) == expected
    if kind == "relation":
        for t in TENANTS:
            for b in BRANCHES:
                for s in WORDS:
                    for p in WORDS:
                        for o in WORDS:
                            expected = [(k, v) for k, v in items
                                        if (v.tenant_id, v.branch, v.source, v.predicate, v.target) == (t, b, s, p, o)]
                            assert list(store.peers(t, b, s, p, o).items()) == expected


@pytest.mark.parametrize("kind", [None, "assertion", "relation", "evidence"])
@pytest.mark.parametrize("seed", range(8))
def test_views_equal_filtered_scans_under_random_operations(kind: str | None, seed: int) -> None:
    rng = random.Random(seed)
    store = BranchIndexedStore(kind=kind)
    reference: dict[str, Item] = {}
    for step in range(400):
        op = rng.random()
        key = f"k{rng.randrange(60)}"
        if op < 0.45:
            item = _item(rng, step)
            store[key] = item
            reference[key] = item
        elif op < 0.55 and key in reference:
            # Same key, same slots: must keep its position.
            old = reference[key]
            item = Item(old.tenant_id, old.branch, old.subject, old.predicate, old.source, old.target, step)
            store[key] = item
            reference[key] = item
        elif op < 0.7:
            if key in reference:
                del store[key]
                del reference[key]
            else:
                with pytest.raises(KeyError):
                    del store[key]
        elif op < 0.78:
            assert store.pop(key, None) is reference.pop(key, None)
        elif op < 0.82 and reference:
            assert store.popitem() == reference.popitem()
        elif op < 0.88:
            batch = {f"k{rng.randrange(60)}": _item(rng, step) for _ in range(3)}
            store.update(batch)
            reference.update(batch)
        elif op < 0.93:
            item = _item(rng, step)
            assert store.setdefault(key, item) is reference.setdefault(key, item)
        elif op < 0.96:
            store = copy.deepcopy(store) if rng.random() < 0.5 else pickle.loads(pickle.dumps(store))
            reference = {k: store[k] for k in reference}
        elif op < 0.97:
            store.clear()
            reference.clear()
        assert list(dict.items(store)) == list(reference.items())
        _check(store, kind)


def test_scope_delimiters_keep_evidence_and_assertions_separate_after_reload(tmp_path):
    path = tmp_path / "store.json"
    scopes = [("team:blue", "notes"), ("team", "blue:notes"), ("team%3Ablue", "notes")]
    with LocalMemoryEngine(store_path=path) as engine:
        for tenant, branch in scopes:
            engine.branch(branch, tenant_id=tenant)
        cid = engine.append_evidence(Evidence("team:blue", "u", "user", "chat", "Private note"), "notes")
        for tenant, branch in scopes[1:]:
            assert engine.get_evidence(tenant, cid, branch) is None
        for tenant, branch in scopes:
            engine.upsert_assertion(Assertion(tenant, "room", "colour", tenant, id="shared"), branch)
    with LocalMemoryEngine(store_path=path) as engine:
        for tenant, branch in scopes:
            row = engine._get_projection_for_adapter(tenant, branch, "assertion", "shared")
            assert (row.tenant_id, row.branch, row.object) == (tenant, branch, tenant)
            assert bool(engine.get_evidence(tenant, cid, branch)) == (tenant == "team:blue")


def test_engine_wraps_assigned_maps_and_keeps_their_order() -> None:
    engine = LocalMemoryEngine()
    a = Assertion(tenant_id="t", subject="s", predicate="p", object="o")
    b = Assertion(tenant_id="t", subject="s", predicate="p", object="q", branch="x")
    engine.assertions = {"t:main:1": a, "t:x:2": b}
    assert isinstance(engine.assertions, BranchIndexedStore)
    assert list(engine.assertions) == ["t:main:1", "t:x:2"]
    assert list(engine.assertions.peers("t", "main", "s", "p").values()) == [a]
    engine.relations = {}
    engine.relations["t:main:r"] = Relation(tenant_id="t", source="s", predicate="p", target="o")
    assert list(engine.relations.peers("t", "main", "s", "p", "o"))== ["t:main:r"]
    assert indexed(engine.evidence, "evidence") is engine.evidence


def test_citation_lookup_scans_a_shared_batch_once_and_follows_revisions(monkeypatch):
    from mnemosyne.cid_lists import CidList, intern_cids

    engine = LocalMemoryEngine()
    batch = intern_cids(f"batch-{i}" for i in range(200))
    for i in range(100):
        engine.assertions[str(i)] = Assertion(
            "t", "record", "value", str(i), id=str(i), status="active", source_evidence_cids=batch,
        )
    old, new = engine.assertions["0"], engine.assertions["1"]
    old.source_evidence_cids, old.status, old.superseded_by = ["wanted"], "superseded", new.id
    new.source_evidence_cids = ["updated"]
    visits = 0

    def visit(values):
        nonlocal visits
        if values is batch:
            visits += 1
        return list.__iter__(values)

    monkeypatch.setattr(CidList, "__iter__", visit)
    assert [row.id for row in engine.assertions_citing("t", ["wanted"])] == [old.id, new.id]
    assert visits <= 1
    new.source_evidence_cids.append("added")
    assert [row.id for row in engine.assertions_citing("t", ["added"])] == [new.id]


@pytest.mark.parametrize("field,hidden", [("erased", True), ("access_policy", {"restricted": True})])
def test_warm_search_tracks_in_place_visibility_changes(monkeypatch, field, hidden):
    monkeypatch.setenv("MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE", "32")
    engine = LocalMemoryEngine()
    cid = engine.append_evidence(Evidence("t", "u", "user", "chat", "My cat loves kumquats."))
    row = engine.evidence[engine._evidence_key("t", "main", cid)]
    scope = {"tenant_id": "t", "user_id": "u"}
    original = getattr(row, field)
    for value, expected in [(original, [cid]), (hidden, []), (original, [cid])]:
        setattr(row, field, value)
        hits = engine.retrieve("kumquats", "t", filt=scope, record_access=False).hits
        assert [hit.id for hit in hits] == expected
        assert [hit.id for hit in engine.lexical_search("kumquats", 3, scope)] == expected
        assert [hit.id for hit in engine.vector_search("kumquats", 3, scope)] == expected


def test_replay_fence_sees_in_place_erasure_without_rescanning_live_rows(monkeypatch):
    engine = LocalMemoryEngine()

    def append(user, text):
        return engine.append_evidence(Evidence(
            tenant_id="t", user_id=user, actor="user", source_type="chat", content=text, sensitivity=3,
        ))

    first = append("u", "Same words")
    seed = engine.evidence[engine._evidence_key("t", "main", first)]
    seed.erased = True
    # A different owner's unsegmented replay is blocked, including after copying the ledger.
    assert append("v", "Same words") == first
    engine.evidence = engine.evidence.copy()
    assert append("v", "Same words") == first
    assert engine.get_evidence("t", first) is None

    # Appending live rows does not change the set of tombstones.
    scans = 0
    original = BranchIndexedStore.in_branch
    def counted(store, tenant, branch):
        nonlocal scans
        if store is engine.evidence:
            scans += 1
        return original(store, tenant, branch)

    monkeypatch.setattr(BranchIndexedStore, "in_branch", counted)
    for i in range(12):
        append("v", f"New memory {i}")
    assert append("v", "Same words") == first
    assert scans <= 1
    del engine.evidence[engine._evidence_key("t", "main", first)]
    restored = append("v", "Same words")
    assert restored != first and engine.get_evidence("t", restored).user_id == "v"


def test_citation_lookup_tracks_mutations_and_keeps_branch_and_successor_order():
    from mnemosyne.cid_lists import intern_cids

    engine = LocalMemoryEngine()
    rows = engine.assertions
    for i in range(3073):
        rows[str(i)] = Assertion("t", "key", "value", str(i), id=str(i), status="active",
                                 source_evidence_cids=intern_cids([f"s{i}"]))
    rows["hidden"] = Assertion("other", "key", "value", "private", id="hidden", status="active",
                               source_evidence_cids=intern_cids(["s10"]))

    def check(*ids):
        hits = engine.assertions_citing("t", ["s3072", "s10", "s520", "s10"])
        assert [h.id for h in hits] == list(ids)
        if hits:
            hits[0].source_evidence_cids.clear()
            assert rows[ids[0]].source_evidence_cids

    check("10", "520", "3072")
    rows["11"].source_evidence_cids = intern_cids(["s10", "s520"])
    check("10", "11", "520", "3072")
    rows["10"].source_evidence_cids = intern_cids(["different"])
    rows["255"] = Assertion("t", "key", "value", "new", id="255", status="active",
                            source_evidence_cids=intern_cids(["s10"]))
    rows["256"].source_evidence_cids = intern_cids(["s520"])
    check("11", "255", "256", "520", "3072")
    rows["11"].status, rows["11"].superseded_by = "superseded", "12"
    rows["12"].status, rows["12"].superseded_by = "superseded", "11"
    rows["520"].status = "candidate"
    check("11", "255", "256", "3072", "12")
    assert engine._citing("t", ["s520"], "main", listing=True) == {"256", "520"}
    original = ["s3"]
    rows["3"].source_evidence_cids = original
    check("11", "255", "256", "3072", "12")
    original.append("s520")
    check("3", "11", "255", "256", "3072", "12")
    original.clear()
    del rows["12"]
    check("11", "255", "256", "3072")
    rows.clear()
    check()
