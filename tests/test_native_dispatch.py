"""Dispatch contract: native active by default when installed; MNEMOSYNE_PURE=1
forces pure; results byte-identical either way (spot-checked here; the full
guarantee is the parity suite run in both modes, Task 6 Step 4)."""
from __future__ import annotations

import os
import struct  # noqa: F401 - used inside the subprocess CODE strings
import subprocess
import sys
from collections import Counter

import pytest

native = pytest.importorskip("mnemosyne_native")


def _run(code: str, pure: bool) -> str:
    env = dict(os.environ)
    if pure:
        env["MNEMOSYNE_PURE"] = "1"
    else:
        env.pop("MNEMOSYNE_PURE", None)
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True
    ).stdout.strip()


CODE = (
    "import struct; from mnemosyne import text;"
    "v = text.hashing_embedding('alpha beta x1.2.3', 256);"
    "s = text.lexical_score('alpha beta', 'alpha gamma beta beta');"
    "print(text.NATIVE is not None, struct.pack('<d', s).hex(), ''.join(struct.pack('<d', x).hex() for x in v[:8]))"
)


def test_native_active_by_default_and_pure_forced():
    active = _run(CODE, pure=False).split()
    forced = _run(CODE, pure=True).split()
    assert active[0] == "True" and forced[0] == "False"
    assert active[1:] == forced[1:]  # byte-identical outputs


def test_latin_text_can_use_native_tokenization_after_folding(monkeypatch):
    from mnemosyne import text

    if not hasattr(text.NATIVE, "tokenize_terms"):
        pytest.skip("requires native tokenization with sub-terms")
    calls = []
    tokenize_terms = text.NATIVE.tokenize_terms
    monkeypatch.setattr(text.NATIVE, "tokenize_terms", lambda s: calls.append(s) or tokenize_terms(s))
    latin = ["Résumé_API—cafe\u0301", "Fußball:Straße", "NAÏVE 💡 façade", "İzmir"]
    for value in latin + ["Край", "café 東京", "ไทย"]:
        calls.clear()
        assert text.tokenize(value) == text._tokenize_pure(value)
        assert len(calls) == int(value in latin)
        if calls:
            assert calls[0].isascii()


MMR_CODE = (
    "from mnemosyne import text;"
    "from mnemosyne.algorithms import mmr_select;"
    "from mnemosyne.models import Hit;"
    "hits = [Hit(id=str(i), kind='evidence', tenant_id='t', branch='main',"
    " text=f'alpha beta gamma {i} delta-{i % 3}', score=i / 7.0, channel='dense')"
    " for i in range(6)];"
    "q = text.hashing_embedding('alpha beta', 64);"
    "sel = mmr_select(hits, 3, query_vec=q,"
    " embed_hit=lambda h: text.hashing_embedding(h.text, 64), mmr_lambda=0.7);"
    "print(text.NATIVE is not None, ','.join(h.id for h in sel))"
)


def test_mmr_select_identical_selection_both_modes():
    active = _run(MMR_CODE, pure=False).split()
    forced = _run(MMR_CODE, pure=True).split()
    assert active[0] == "True" and forced[0] == "False"
    assert active[1] == forced[1]  # same hits selected, same order


def test_tokenize_and_cosine_route_through_dispatch():
    code = (
        "import struct; from mnemosyne import text;"
        "t = text.tokenize('Hello, WORLD... v1.2.3 data-only');"
        "c = text.cosine([1.0, 2.0, 3.0], [4.0, 5.0]);"
        "print(text.NATIVE is not None, '|'.join(t), struct.pack('<d', c).hex())"
    )
    active = _run(code, pure=False).split()
    forced = _run(code, pure=True).split()
    assert active[0] == "True" and forced[0] == "False"
    assert active[1:] == forced[1:]


PPR_CODE = (
    "import struct; from mnemosyne import text;"
    "from mnemosyne.algorithms import ppr_power_iteration;"
    # Deliberate shape stressors: an empty neighbor list ('d'), duplicate
    # neighbors + a self-loop ('c'), and an out-of-adjacency neighbor that is
    # itself a seed ('x') — the external-teleport and key-order edge cases.
    "adjacency = {'a': ['b', 'c'], 'b': ['a'], 'c': ['d', 'd', 'c'], 'd': [], 'e': ['x']};"
    "ranks = ppr_power_iteration(adjacency, lambda n: n in {'a', 'x'});"
    "print(text.NATIVE is not None, ';'.join("
    "node + '=' + struct.pack('<d', score).hex() for node, score in ranks.items()))"
)


def test_ppr_power_iteration_identical_both_modes():
    active = _run(PPR_CODE, pure=False).split()
    forced = _run(PPR_CODE, pure=True).split()
    assert active[0] == "True" and forced[0] == "False"
    # Joined in dict order: same nodes, same INSERTION ORDER, same score bits.
    assert active[1] == forced[1]


# --- Task 7: engine batch call sites (single FFI crossing per scan) ---------

TENANT = "t-dispatch"

# Canonical public capture path (append_evidence), ~20 items: every 3rd gets a
# stored embedding (so the stored-embedding gate path fires) and every 6th is
# non-text modality (so the dense_media channel fires); the rest fall back to
# the hashing embedding (dense_hash). Shared verbatim between the in-process
# tests (exec) and the subprocess equivalence code so both seed identically.
SEED_SRC = """
from mnemosyne import text
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence

engine = LocalMemoryEngine()
tenant = "t-dispatch"
for i in range(20):
    engine.append_evidence(
        Evidence(
            tenant_id=tenant,
            user_id="user-a",
            actor="user",
            source_type="chat",
            content=f"alpha beta gamma item {i} delta-{i % 5}",
            trust_tier=0,
            access_policy={"tenant": tenant},
            modality="image" if i % 6 == 0 else "text",
            embedding=text.hashing_embedding(f"alpha beta stored {i}", 256) if i % 3 == 0 else None,
        )
    )
"""

ENGINE_SCANS_CODE = SEED_SRC + """
import struct

rows = ["native=" + str(text.NATIVE is not None)]
for hit in engine.vector_search("alpha beta", 12, {"tenant_id": tenant}):
    rows.append("|".join((hit.id, struct.pack("<d", hit.score).hex(), hit.channel)))
rows.append("--")
for hit in engine.lexical_search("alpha beta item", 12, {"tenant_id": tenant}):
    rows.append("|".join((hit.id, struct.pack("<d", hit.score).hex(), hit.channel)))
print("\\n".join(rows))
"""


def _seed_engine():
    ns: dict[str, object] = {}
    exec(SEED_SRC, ns)  # noqa: S102 - our own constant; keeps seeds identical
    return ns["engine"]


def test_engine_scans_byte_identical_both_modes():
    active = _run(ENGINE_SCANS_CODE, pure=False).splitlines()
    forced = _run(ENGINE_SCANS_CODE, pure=True).splitlines()
    assert active[0] == "native=True" and forced[0] == "native=False"
    assert active[1:] == forced[1:]  # full (id, score-bits, channel) tuples
    body = active[1:]
    # 20 candidates all score > 0, so both scans truncate to k=12: the
    # score>0 filter, sort, and truncation paths are all exercised.
    assert len(body) == 25  # 12 dense + "--" separator + 12 lexical
    channels = {line.rsplit("|", 1)[-1] for line in body if "|" in line}
    assert {"dense_media", "dense_hash", "lexical"} <= channels


def test_vector_search_native_single_dense_scan_crossing(monkeypatch):
    """Native vector_search makes exactly ONE dense_scan FFI crossing covering
    every candidate row (embeddings stay per-hit in Python for the security
    gate + metadata side effects) - for a PROVIDER embedding.

    With the local hashing provider the exact sparse path wins end to end (it scores the
    memoized candidates themselves and clones only the hits it keeps, where the kernel needs
    every candidate cloned up front), so vector_search prefers it and crosses the FFI not at
    all. test_engine_scans_byte_identical_both_modes proves the two score identically.
    """
    from mnemosyne import text as text_mod
    from mnemosyne.retrieval import HashingEmbeddingProvider

    if text_mod.NATIVE is None:
        pytest.skip("pure mode active (MNEMOSYNE_PURE=1); no batch path")

    engine = _seed_engine()
    calls: list[int] = []
    real = native.dense_scan

    def counting(query_vec, rows):
        calls.append(len(rows))
        return real(query_vec, rows)

    monkeypatch.setattr(native, "dense_scan", counting)
    assert type(engine.adapters.embedding) is HashingEmbeddingProvider
    hits = engine.vector_search("alpha beta", 12, {"tenant_id": TENANT})
    assert len(hits) == 12
    assert calls == []  # the exact sparse path: no crossing, no whole-list clone

    class Provider(HashingEmbeddingProvider):
        """Not the hashing provider by type: the sparse path does not apply to it."""

    import dataclasses

    engine.adapters = dataclasses.replace(
        engine.adapters, embedding=Provider(dims=engine.adapters.embedding.dims)
    )
    engine._candidate_memo.clear()
    hits = engine.vector_search("alpha beta", 12, {"tenant_id": TENANT})
    assert len(hits) == 12
    assert calls == [20]  # one crossing, all 20 candidates in the batch


def test_lexical_search_scores_all_candidates_in_one_bm25_batch(monkeypatch):
    """The adapterless engine scores the authorized corpus in one BM25 batch."""
    from mnemosyne import text as text_mod

    engine = _seed_engine()
    calls: list[int] = []
    real = text_mod.bm25_lexical_scan

    def counting(query, texts, **options):
        calls.append(len(texts))
        return real(query, texts, **options)

    monkeypatch.setattr(text_mod, "bm25_lexical_scan", counting)
    hits = engine.lexical_search("alpha beta item", 12, {"tenant_id": TENANT})
    assert len(hits) == 12
    assert calls == [20]  # one crossing, all 20 candidate texts in the batch


def test_mmr_native_path_calls_embed_hit_exactly_once_per_hit():
    """The native fast path materializes vectors = [embed_hit(h) for h in hits]
    exactly once per hit, index-aligned 1:1 (the kernel raises ValueError on a
    length mismatch). The pure loop deliberately recomputes per candidate loop,
    so this contract is native-path-only."""
    from mnemosyne import text as text_mod
    from mnemosyne.algorithms import mmr_select
    from mnemosyne.models import Hit

    if text_mod.NATIVE is None:
        pytest.skip("pure mode active (MNEMOSYNE_PURE=1); no materialization path")

    calls: Counter[str] = Counter()

    def embed(hit: Hit) -> list[float]:
        calls[hit.id] += 1
        return text_mod.hashing_embedding(hit.text, 32)

    hits = [
        Hit(
            id=str(i),
            kind="evidence",
            tenant_id="t",
            branch="main",
            text=f"alpha beta {i}",
            score=float(i),
            channel="dense",
        )
        for i in range(5)
    ]
    query_vec = text_mod.hashing_embedding("alpha beta", 32)
    selected = mmr_select(hits, 3, query_vec=query_vec, embed_hit=embed, mmr_lambda=0.7)
    assert len(selected) == 3
    assert calls == Counter({str(i): 1 for i in range(5)})


@pytest.mark.skipif(not hasattr(native, "NativeHashingIndex"), reason="older native wheel")
def test_local_hashing_keeps_text_out_of_the_global_sparse_cache():
    from mnemosyne import text
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence

    if text.NATIVE is None:
        pytest.skip("native dispatch disabled")
    engine = LocalMemoryEngine()
    allowed = []
    for i in range(130):
        cid = engine.append_evidence(Evidence(
            "t", "alice", "user", "chat", f"orchard garden notes {i}",
            access_policy={"allow_principals": ["alice"], "embed_ok": bool(i % 2)},
        ))
        if i % 2:
            allowed.append(cid)
    filt = {"tenant_id": "t", "user_id": "alice", "principal": "alice"}
    before = text._hashing_nonzero.cache_info()
    hits = engine.vector_search("orchard garden notes", 200, filt)
    assert {h.id for h in hits} == set(allowed)
    assert engine.vector_search("orchard garden notes", 4, filt) == hits[:4]
    assert text._hashing_nonzero.cache_info().misses == before.misses
    assert not engine.vector_search("orchard garden notes", 4, {**filt, "principal": "bob", "user_id": "bob"})
    engine.forget("t", hits[0].id)
    assert engine.vector_search("orchard garden notes", 4, filt) == hits[1:5]
    # A stored vector overrides the warm fallback index just as it does a fresh scan.
    row = next(row for row in engine.evidence.values() if row.cid == hits[-1].id)
    row.embedding = text.hashing_embedding("blueberry sundae", engine.adapters.embedding.dims)
    top = engine.vector_search("blueberry sundae", 1, filt)[0]
    assert top.id == row.cid and top.metadata["stored_embedding_used"]


def test_native_bm25_build_stems_distinct_words_once_and_keeps_repeated_rows():
    from mnemosyne import text

    if not hasattr(getattr(native, "NativeBM25Index", None), "from_ascii"):
        pytest.skip("requires native batch construction")
    docs = ["running runs run", "", "running runs run", "api_port/x:1", "paid for boxes and went"]
    queries = ["run runs", "running", "api port", "pay box go", "unseen"]
    calls = Counter()

    def stem(token):
        calls[token] += 1
        return text._bm25_stem(token)

    index = native.NativeBM25Index.from_ascii(docs, stem)
    lexicon = {t for doc in docs for t in text.tokenize(doc)}
    assert calls == Counter(t for t in lexicon if t.isalpha())
    assert all(text._bm25_stem(t) == t for t in lexicon if not t.isalpha())
    view = index.project(list(range(len(docs))))
    for query in queries:
        scores = text.bm25_lexical_scan(query, docs)
        expected = sorted(((i, s) for i, s in enumerate(scores) if s), key=lambda p: -p[1])
        assert index.top_k(view, text.bm25_query_terms(query), len(docs)) == expected
    with pytest.raises(ValueError):
        native.NativeBM25Index.from_ascii(["東京"], stem)


def test_mixed_documents_preserve_duplicate_positions_and_word_boundaries(monkeypatch):
    from mnemosyne import text
    from mnemosyne.engine import _LexicalStats

    if not hasattr(native, "NativeBM25Index"):
        pytest.skip("requires native lexical index")
    repeated = "alpha—beta “running” 🐈 Z-1 " * 32
    docs = [repeated, repeated.replace("—", " "), "東京 café", "Cafe\u0301", "Café", repeated,
            repeated + "straße", repeated + "漢字", "💡" * 600, "", repeated + "I\u0307"]
    stats = _LexicalStats()
    normalize = text._fold
    folds = Counter()

    def count(value):
        folds[value] += 1
        return normalize(value)

    monkeypatch.setattr(text, "_fold", count)
    for rows in [docs, docs[::-1] + ["alpha—東京", "running", "alpha—東京"], docs[::2]]:
        folds.clear()
        index, view = stats.project(rows, native.NativeBM25Index)
        if rows is docs and hasattr(native.NativeBM25Index, "from_projected"):
            assert folds["東京 café"] == folds[repeated + "漢字"] == 1
        counts = {s: Counter(map(text._bm25_stem, text._tokenize_pure(s))) for s in rows}
        pure = {s: (c, sum(c.values())) for s, c in counts.items()}
        for q in ["alpha", "run", "alpha-beta", "東京", "cafe", "strasse", "漢字", "i"]:
            scores = text.bm25_lexical_scan(q, rows, stats_cache=pure)
            expected = sorted(((i, s) for i, s in enumerate(scores) if s), key=lambda p: -p[1])
            assert index.top_k(view, text.bm25_query_terms(q), len(rows)) == expected


def test_lexical_index_matches_exact_scores_across_scopes_and_updates(monkeypatch):
    from mnemosyne import text
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence

    engine = LocalMemoryEngine()
    filt = {"tenant_id": "t", "user_id": "a", "principal": "a"}
    for i in range(180):
        owner = "b" if i % 11 == 0 else "a"
        words = ("read", "running runners", "東京 café", "wrote", "goes", "go", "a+b")[i % 7]
        engine.append_evidence(Evidence(
            "t", owner, "user", "note", f"{words} {i} " + "garden " * (i % 5),
            access_policy={"allow_principals": [owner]},
        ))
    cases = ("garden", "go go read", "garden 東京", "    ", "writing café", "missing", "garden running a+b")
    with monkeypatch.context() as pure:
        pure.setattr(text, "NATIVE", None)
        reference = [engine.lexical_search(q, 200, filt) for q in cases]
    assert len(reference[0]) > 100
    engine._candidate_memo.clear()
    engine._bm25_stats_cache.counts.clear()
    # Deterministically interleave a small scalar read with the first large projection.
    # Both readers share one document. The pending scalar read must still see term counts.
    if hasattr(text.NATIVE, "NativeBM25Index"):
        with monkeypatch.context() as overlap:
            scan = text.bm25_lexical_scan

            def interleaved(*args, **kwargs):
                engine.lexical_search("cold", 2, filt)
                return scan(*args, **kwargs)

            overlap.setattr(text, "bm25_lexical_scan", interleaved)
            from mnemosyne.engine import _ScanRows

            rows = _ScanRows(reference[0][:3])
            assert len(rows.lexical_hits("garden", 2, engine._bm25_stats_cache)) == 2
    engine.lexical_search("cold", 2, filt)
    with monkeypatch.context() as warm:
        if hasattr(text.NATIVE, "NativeBM25Index"):
            indexed = engine._bm25_stats_cache.ids
            assert len(indexed) == sum(i % 11 != 0 for i in range(180))
            assert not engine._bm25_stats_cache.counts
            warm.setattr(text, "bm25_lexical_scan", lambda *a, **kw: pytest.fail("rescanned corpus"))
        for query, expected in zip(cases, reference, strict=True):
            assert engine.lexical_search(query, 200, filt) == expected
            assert engine.lexical_search(query, 5, filt) == expected[:5]
    other = engine.lexical_search("garden", 200, {"tenant_id": "t", "user_id": "b", "principal": "b"})
    assert other and not {h.id for h in other}.intersection(h.id for h in reference[0])
    forgotten = reference[0][0].id
    engine.forget("t", forgotten)
    assert not engine._bm25_stats_cache
    assert [h.id for h in engine.lexical_search("garden", 200, filt)] == [h.id for h in reference[0][1:]]
