"""Focused regressions for the passages batch (ranking, relevance floor, graph cache, windows)."""

from __future__ import annotations

import pytest

from mnemosyne import passages as passages_module
from mnemosyne.models import Hit
from mnemosyne.passages import rank_passages
from tests.records import sample_hit


def _passage(hit_id: str, text: str, created_at: str) -> Hit:
    return sample_hit(
        hit_id, text, 0.0, tenant_id="tenant-test", channel="evidence",
        metadata={"source_type": "session", "_candidate_created_at": created_at},
    )


_UNRELATED = [
    "Booked the dentist appointment for next Thursday morning.",
    "The sourdough starter needs feeding twice a day in summer.",
    "Renewed the car insurance and saved the policy document.",
    "Planted tomatoes and basil along the south fence.",
    "The book club picked a historical novel for April.",
    "Replaced the bicycle chain and adjusted the rear brake.",
    "Paid the quarterly water bill online.",
    "Ordered new running shoes in a half size larger.",
]


def test_newer_same_topic_chatter_does_not_outrank_the_older_answer() -> None:
    answer = _passage(
        "answer",
        "The router admin password for the garage network is on a card taped under the workbench drawer.",
        "2024-01-05T10:00:00+00:00",
    )
    # Newer notes on the same topic that lack the question's distinguishing term (password).
    chatter = [
        _passage("c1", "Rebooted the garage network router from its admin page after the storm.", "2024-06-01T10:00:00+00:00"),
        _passage("c2", "The garage network router admin page shows a stronger signal since I moved it higher.", "2024-06-20T10:00:00+00:00"),
        _passage("c3", "Updated the garage network router firmware from the admin page overnight.", "2024-07-10T10:00:00+00:00"),
    ]
    other = [_passage(f"o{i}", text, f"2024-03-{i + 10}T10:00:00+00:00") for i, text in enumerate(_UNRELATED)]
    ranked = rank_passages(
        object(), "Where is the router admin password for the garage network?", [answer, *chatter, *other], k=5
    )
    assert ranked[0].id == "answer"


def test_earliest_tied_passage_survives_the_search_cutoff() -> None:
    notes = [
        _passage("a", "I visited silver station.", "2024-07-12T10:00:00Z"),
        _passage("b", "I visited purple station.", "unknown"),
        _passage("z", "I visited yellow station.", "2024-06-01T08:00:00Z"),
    ]
    hits = rank_passages(object(), "Which station did I visit first?", notes, k=1)
    assert [h.id for h in hits] == ["z"]


def test_same_coverage_update_still_surfaces_newest_first() -> None:
    older = _passage("old", "I swim laps every Tuesday and Thursday at the community pool.", "2023-01-10T10:00:00+00:00")
    newer = _passage("new", "I swim laps at the community pool only on the first Sunday of each month.", "2023-06-15T10:00:00+00:00")
    ranked = rank_passages(object(), "How often do I swim laps at the community pool?", [older, newer], k=2)
    assert [hit.id for hit in ranked] == ["new", "old"]


@pytest.mark.parametrize("native", [True, False])
def test_passages_sharing_only_function_words_are_not_returned(monkeypatch, native: bool) -> None:
    if not native:
        monkeypatch.setattr(passages_module.text_kernels, "NATIVE", None)
    elif passages_module.text_kernels.NATIVE is None:
        pytest.skip("native kernel not built")
    notes = [_passage(f"n{i}", f"{text} It is the one for the week.", "2024-03-01T10:00:00+00:00") for i, text in enumerate(_UNRELATED)]
    answer = _passage("answer", "The rsync cron entry runs at 02:30 and mirrors the photo archive.", "2024-03-02T10:00:00+00:00")
    uk = _passage("uk", "Flew back to the UK for the holidays.", "2024-03-03T10:00:00+00:00")
    drink = _passage("drink", "Had a cold drink on the porch.", "2024-03-04T10:00:00+00:00")
    corpus = [answer, uk, drink, *notes]

    def ids(query: str) -> list[str]:
        return [hit.id for hit in rank_passages(object(), query, corpus, k=20)]

    assert ids("What did you tell me about the rsync cron entry?") == ["answer"]
    assert ids("What is the tax code for the zeppelin?") == []
    assert ids("What drink did Priya choose?") == ["drink"]
    assert ids("When were we in the UK for the conference?") == ["uk"]
    # No content/filler split in the query: nothing is filtered.
    assert len(ids("Is it the one for the")) > 3


def test_passage_graph_cache_survives_noop_index_and_other_scopes(tmp_path) -> None:
    pytest.importorskip("numpy")
    from tests.test_passage_graph import TENANT, BagEmbedder, _setup

    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.models import Evidence

    engine, graph, _chat, _cids = _setup(tmp_path)
    tools = MemoryTools(engine)
    tools.index_passages(TENANT)
    embedder = BagEmbedder()
    hits = tools._reader_passages(TENANT, "main")
    assert len(hits) == 5
    first = graph._graph(TENANT, hits, embedder)
    tools.index_passages(TENANT)  # nothing new: the built graph stays cached
    assert graph._graph(TENANT, hits, embedder) is first
    # A subset (time-window route) and another scope do not evict the full graph.
    graph._graph(TENANT, hits[:2], embedder)
    graph._graph("other-scope", hits, embedder)
    assert graph._graph(TENANT, hits, embedder) is first
    # Indexing a new passage makes the scope's graphs stale; the passage is then indexed.
    engine.append_evidence(
        Evidence(
            tenant_id=TENANT, user_id="u", actor="user", source_type="document",
            content="Late note\nThe archive of Lotharingia reopened.", access_policy={"tenant": TENANT},
        )
    )
    tools.index_passages(TENANT)
    assert graph._graph(TENANT, hits, embedder) is not first
    # Stale graphs of the scope that are no larger than the rebuild are dropped, not kept in RAM.
    assert all(g is not first for g in graph._cache.values())
    graph.purge(TENANT, [hits[0].id])
    assert not graph._cache


def test_incremental_passage_graph_build_equals_a_fresh_build(tmp_path) -> None:
    np = pytest.importorskip("numpy")
    from tests.test_passage_graph import OPENIE_PROMPT, BagEmbedder

    from mnemosyne.passages import PassageGraphIndex, PassageIndexStore, text_sha

    a, b, c = "red apple", " ".join(["red"] * 5 + ["apple"] * 4), " ".join(["red"] * 3 + ["apple"] * 4)
    table = {
        "Orchard one\nThe orchard grows a red apple.": [["orchard one", "grows", a]],
        "Orchard two\nThe second orchard grows many apples.": [["orchard two", "grows", b]],
        "Market\nThe market sells cider from the orchard.": [["market", "sells", "cider"]],
        "Late orchard\nA late orchard grows apples too.": [["late orchard", "grows", c]],
    }

    class Chat:
        model = "scripted"

        def json(self, prompt: str) -> dict:
            assert prompt.startswith(OPENIE_PROMPT.split("{passage}")[0][:40])
            return {"triples": table[prompt.split("Passage:\n", 1)[1].strip()]}

    def hit(text: str) -> Hit:
        return Hit(
            id="cid-" + text_sha(text)[:12], kind="evidence", tenant_id="t", branch="main", text=text,
            score=0.0, channel="evidence", metadata={"source_type": "document"},
        )

    embedder = BagEmbedder()
    store = PassageIndexStore(tmp_path / "index.sqlite")

    def new_index() -> PassageGraphIndex:
        return PassageGraphIndex(store=store, extractor="scripted", chat=Chat(), embedder=embedder, synonym_top_k=1)

    texts = list(table)
    incremental = new_index()
    incremental.index("t", [hit(t) for t in texts[:3]], embedder)
    incremental._graph("t", [hit(t) for t in texts[:3]], embedder)
    incremental.index("t", [hit(t) for t in texts], embedder)
    requested: list[tuple[str, list[str]]] = []
    real_vectors = store.vectors

    def spy(scope, kind, model, keys, **kw):
        keys = list(keys)
        requested.append((kind, keys))
        return real_vectors(scope, kind, model, keys, **kw)

    store.vectors = spy  # type: ignore[method-assign]
    hits = [hit(t) for t in texts]
    got = incremental._graph("t", hits, embedder)
    # Only the new passage, its fact and its new entities are read back.
    assert {kind: len(keys) for kind, keys in requested} == {"passage": 1, "entity": 2, "fact": 1}
    assert got.stats["fresh_entities"] == 2
    store.vectors = real_vectors  # type: ignore[method-assign]
    want = new_index()._graph("t", hits, embedder)
    assert got.stats["synonym_edges"] == want.stats["synonym_edges"] > 0
    for name in ("passages", "indexed_passages", "entities", "facts", "temporal_edges", "causal_edges"):
        assert got.stats[name] == want.stats[name]

    def edges(graph) -> dict[tuple[int, int], float]:
        return {(s, d): w for s, d, w in zip(graph.src.tolist(), graph.dst.tolist(), graph.transition.tolist())}

    got_edges, want_edges = edges(got), edges(want)
    assert got_edges.keys() == want_edges.keys()
    assert all(abs(got_edges[e] - want_edges[e]) < 1e-5 for e in want_edges)
    assert np.allclose(got.passage_vectors, want.passage_vectors)
    reset = np.full(want.size, 1.0 / want.size)
    assert np.allclose(incremental._ppr(got, reset), incremental._ppr(want, reset), atol=1e-5)


def _long_item() -> str:
    filler = [
        "We compared the garden hoses at the hardware store and argued about lengths and fittings.",
        "The quarterly budget review moved to Friday because the finance lead was travelling again.",
        "The cat knocked a plant off the windowsill and the soil went everywhere on the rug.",
    ]
    parts = [" ".join([line] * 12) for line in filler]
    parts.insert(2, "The backup restore key for the photo server is kept in the blue folder.")
    return "\n\n".join(parts * 4)


def test_one_long_hit_is_trimmed_to_its_best_window_under_a_policy_budget() -> None:
    from mnemosyne import pipeline
    from mnemosyne.algorithms import fit_budget
    from mnemosyne.text import approx_tokens

    class Ops:
        _fit_budget = staticmethod(fit_budget)

    long_hit = _passage("long", _long_item(), "2024-03-01T10:00:00+00:00")
    short = [_passage(f"s{i}", text, "2024-03-01T10:00:00+00:00") for i, text in enumerate(_UNRELATED[:4])]
    query = "Where is the backup restore key for the photo server?"
    assert approx_tokens(long_hit.text) > 1024

    kept, _used = pipeline._fit_budget_packed(Ops(), [long_hit, *short], 4096, query=query, cap_oversized=True)
    assert [hit.id for hit in kept] == ["long", "s0", "s1", "s2", "s3"]
    window = kept[0]
    assert approx_tokens(window.text) <= 1024
    assert "backup restore key" in window.text
    marker = window.metadata["text_window"]
    assert marker["trimmed"] is True and 0 <= marker["char_start"] < marker["char_end"] <= len(long_hit.text)
    # The span is where this window sits, even though the item repeats its paragraphs.
    body = window.text.replace("[... truncated for budget ...]", "").split()
    assert body == long_hit.text[marker["char_start"] : marker["char_end"]].split()
    # A large-budget caller (the benchmark runner) and callers without the cap see whole items.
    whole, _ = pipeline._fit_budget_packed(Ops(), [long_hit, *short], 262_144, query=query, cap_oversized=True)
    assert whole[0] is long_hit
    uncapped, _ = pipeline._fit_budget_packed(Ops(), [long_hit, *short], 4096, query=query)
    assert uncapped[0] is long_hit


def test_explicit_token_budget_search_returns_the_window_and_keeps_the_parent_cid() -> None:
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence

    engine = LocalMemoryEngine()
    try:
        content = _long_item()
        cid = engine.append_evidence(
            Evidence(tenant_id="t", user_id="u", actor="user", source_type="document", content=content)
        )
        query = "Where is the backup restore key for the photo server?"
        budgeted = engine.retrieve(query, tenant_id="t", filt={"token_budget": 4096}, record_access=False)
        hit = next(h for h in budgeted.hits if h.id == cid)
        assert "backup restore key" in hit.text and len(hit.text) < len(content)
        assert hit.metadata["text_window"]["trimmed"] is True
        # Without an explicit budget the whole item comes back, as before.
        default = engine.retrieve(query, tenant_id="t", record_access=False)
        assert next(h for h in default.hits if h.id == cid).text == content
    finally:
        engine.close()


@pytest.mark.parametrize(("text", "query", "needle", "cap"), [
    ("snowfall " * 1700 + "Saturn's heliopause project went to Priya.", "heliopause", "Priya", 80),
    ("Z" * 12000 + " Orion key 4755", "Orion key", "4755", 120),
    ("k" * 670 + "The Northwind project telescope is managed by Priya." + "k" * 4000,
     "Which colleague manages the Northwind project telescope?", "Priya.", 80),
    ("海辺の天気。" * 400 + "灯台の色は緑です。" + "波の音。" * 600, "灯台の色", "灯台の色は緑", 125),
    (" ".join(f"directory-{i:05d}-exports" for i in range(300)), "directory-00271-exports", "00271", 150),
    ("background " * 500 + "Orion 4755", "Orion", "4755", 15),
    ("weather\n" * 99 + "Status: northern mission\r\n\r\nLead:\t雅美.\n" + "traffic\n" * 99,
     "northern mission", "雅美", 160),
], ids=["tail", "no-breaks", "embedded", "japanese", "identifiers", "tiny", "whitespace"])
def test_trimmed_bodies_keep_the_answer_with_exact_source_offsets(text, query, needle, cap):
    from mnemosyne.pipeline import _trim_hit_window
    from mnemosyne.text import approx_tokens

    hit = sample_hit("id", text, 1.0)
    result = _trim_hit_window(hit, query, cap)
    assert needle in result.text and approx_tokens(result.text) <= cap
    window = result.metadata["text_window"]
    body = result.text.removeprefix("[... truncated for budget ...]\n\n").removesuffix("\n\n[... truncated for budget ...]")
    assert body == text[window["char_start"]:window["char_end"]]
    assert not hit.metadata and hit.text == text


def test_repacking_session_windows_uses_original_offsets_and_only_one_set_of_markers():
    from mnemosyne.pipeline import _fit_budget_packed

    text = "\n\n".join([f"{i} route change traffic report" for i in range(280)]
                       + ["The backup antenna belongs to Yasmin."] + ["afternoon forecast"] * 150)
    hits = [sample_hit(str(i), text, 1.0) for i in range(5)]
    kept, used = _fit_budget_packed(None, hits, 1250, "backup antenna", cap_oversized=True)
    assert len(kept) == 5 and used <= 1250
    for hit in kept:
        window = hit.metadata["text_window"]
        assert window["char_start"] < text.index("Yasmin") < window["char_end"]
        assert hit.text.count("[... truncated for budget ...]") == 2 and "Yasmin" in hit.text


def test_invalid_round_score_leaves_lexical_evidence_available():
    from mnemosyne.pipeline import _trim_hit_window

    hit = sample_hit("id", "rain " * 400 + "heliopause forecast", .7, metadata={
        "multi_granularity": {"max_round_score": "unknown", "best_round_text": "rain"}})
    assert "heliopause" in _trim_hit_window(hit, "heliopause", 180).text
