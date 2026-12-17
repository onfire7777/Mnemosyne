"""Focused regressions for the pipeline-ranking batch (fusion, rerank, bridge, dedup)."""

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Assertion, Evidence, Hit
from mnemosyne.policy import OperatingPolicy
from mnemosyne.retrieval import LocalSimilarityReranker
from mnemosyne.sqlite_engine import SqliteEngine


AT = "2026-10-22T12:00:00Z"
ROLES = {
    "dentist": "Okafor", "plumber": "Brandvold", "landlord": "Ishikawa", "accountant": "Petrakis",
    "barber": "Lindqvist", "mechanic": "Oyelaran", "tutor": "Castellanos", "vet": "Hargreave",
}


def append(engine, text, **kwargs):
    return engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="document",
        content=text, trust_tier=0, access_policy={"tenant": "t"}, **kwargs,
    ))


def assertion(engine, subject, predicate, obj, cid):
    return engine.upsert_assertion(Assertion(
        tenant_id="t", user_id="u", subject=subject, predicate=predicate, object=obj,
        status="active", source_evidence_cids=[cid], access_policy={"tenant": "t"},
    ))


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    policy = OperatingPolicy(top_k=5)
    value = (SqliteEngine(tmp_path / "db", policy=policy) if request.param == "sqlite"
             else LocalMemoryEngine(policy=policy))
    yield value
    if request.param == "sqlite":
        value.close()


def retrieve(engine, query, **kwargs):
    filt = {"evaluated_at": AT, **kwargs.pop("filt", {})}
    return engine.retrieve(query, tenant_id="t", filt=filt, record_access=False, **kwargs)


def hit(hit_id, text, score=1.0, **metadata):
    return Hit(id=hit_id, kind="evidence", tenant_id="t", branch="main", text=text, score=score,
               channel="lexical", provenance=[hit_id], metadata=metadata)


def test_mixed_route_rerank_keeps_the_rare_answer_term_first(engine):
    gold = {}
    for index, (role, name) in enumerate(ROLES.items()):
        cid = append(engine, f"My {role} is Dr {name}, whose office is on the far side of town.")
        gold[role] = {cid}
        if index % 2 == 0:
            gold[role].add(assertion(engine, f"my {role}", "is", f"Dr {name}", cid))
    for number in range(24):
        append(engine, f"What is the name of the file, and what is my plan for the name tags on day {number}?")
    pet = append(engine, "The name of my pet is Miso.")
    assertion(engine, "user pet name", "is", "Miso", pet)
    for role, expected in gold.items():
        result = retrieve(engine, f"What is the name of my {role}?")
        assert "source_only_local_fallback" not in result.explain
        assert result.hits[0].id in expected, role
        assert result.abstained is False, role


def test_local_reranker_cosine_beats_one_generic_lexical_match():
    class Stub:
        def embed(self, text):
            return [1.0, 0.0] if "semantic" in text or "dentist" in text else [0.0, 1.0]

        def embed_many(self, texts):
            return [self.embed(text) for text in texts]

    ranked = LocalSimilarityReranker(embedding_provider=Stub()).rerank(
        "what is the name of my dentist",
        [hit("generic", "the name tags are in a drawer"), hit("near", "semantic neighbour without overlap")],
        k=2,
    )
    assert [item.id for item in ranked] == ["near", "generic"]


def test_rerank_seats_bridge_hit_after_its_seed_with_descending_scores():
    from mnemosyne.pipeline import _rerank_seating_bridges

    fused = [hit("seed", "Ilromisa reports to Bemimivul"), hit("hop2", "Bemimivul moved to Tarsenko"),
             *(hit(f"echo{n}", f"the manager will live stream now {n}") for n in range(5))]
    bridged = fused[1]
    ranked = _rerank_seating_bridges(
        LocalSimilarityReranker(), "Ilromisa manager live now", fused, k=2,
        bridge_after={("evidence", "seed"): [bridged]},
    )
    ids = [item.id for item in ranked]
    assert "hop2" not in [item.id for item in LocalSimilarityReranker().rerank("Ilromisa manager live now", fused, k=4)]
    assert ids[ids.index("seed") + 1] == "hop2"
    assert ranked[ids.index("hop2")].metadata["rerank_order"] == "after_bridge_seed"
    assert [item.score for item in ranked] == sorted((item.score for item in ranked), reverse=True)
    assert all("rerank" in item.channel for item in ranked)


def test_failing_reranker_keeps_the_fused_order(engine):
    class Broken:
        name = "http-reranker"

        def __init__(self, error):
            self.error = error

        def rerank(self, query, hits, k):
            raise self.error

    from dataclasses import replace

    cid = append(engine, "The quasar observatory is in Cedar Valley.")
    adapters = engine.adapters
    for error in (ValueError("stalled"), TimeoutError("slow")):
        engine.adapters = replace(adapters, reranker=Broken(error))
        result = retrieve(engine, "Where is the quasar observatory?")
        assert cid in {item.id for item in result.hits}
        assert result.explain["rerank"] == {"skipped": type(error).__name__}
    engine.adapters = replace(adapters, reranker=Broken(PermissionError("denied")))
    with pytest.raises(PermissionError):
        retrieve(engine, "Where is the quasar observatory?")


def test_timed_out_pooled_request_is_not_sent_twice():
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from mnemosyne.network_safety import clear_network_caches
    from mnemosyne.retrieval import HttpReranker

    seen = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(time.monotonic())
            if len(seen) > 1:
                time.sleep(1.5)
            body = b'{"results": [{"index": 0, "relevance_score": 1.0}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    clear_network_caches()
    try:
        reranker = HttpReranker(url=f"http://127.0.0.1:{server.server_address[1]}/rerank",
                                timeout_seconds=0.5, loopback_only=True)
        assert reranker.rerank("q", [hit("a", "alpha")], k=1)
        started = time.monotonic()
        with pytest.raises(ValueError):
            reranker.rerank("q", [hit("a", "alpha")], k=1)
        assert time.monotonic() - started < 0.75
        assert len(seen) == 2
    finally:
        server.shutdown()
        clear_network_caches()


def test_lowercase_possessive_bridges_and_contractions_do_not():
    from mnemosyne.mcp_tools import MemoryTools

    engine = LocalMemoryEngine(policy=OperatingPolicy(top_k=5))
    seed = append(engine, "My landlord Xorvani reports to Ybelmor at the agency.")
    answer = append(engine, "Ybelmor moved to Zantrevo in March.")
    for number in range(40):
        append(engine, f"The weekly market {number} sells bread, cheese and apples.")
    tools = MemoryTools(engine)
    result = tools.search("t", "Where does my landlord's manager live now?", user_id="u",
                          evaluated_at=AT)
    assert [item["id"] for item in result["hits"][:2]] == [seed, answer]
    assert result["explain"]["bridge_expansion"]["applied"]
    plain = tools.search("t", "What's the agency Xorvani works for?", user_id="u", evaluated_at=AT)
    assert "bridge_expansion" not in plain["explain"]
    forced = tools.search("t", "What's the agency Xorvani works for?", user_id="u", evaluated_at=AT,
                          multi_hop=True)
    assert forced["explain"]["bridge_expansion"]["applied"]


@pytest.fixture(params=["local", "sqlite"])
def engine8(request, tmp_path):
    policy = OperatingPolicy(top_k=8)
    value = (SqliteEngine(tmp_path / "db", policy=policy) if request.param == "sqlite"
             else LocalMemoryEngine(policy=policy))
    yield value
    if request.param == "sqlite":
        value.close()


def test_bridge_seeds_from_passages_when_facts_fill_the_top(engine8):
    engine = engine8
    source = append(engine, "My sister Rilosmo reports to Minekril at the firm.")
    for predicate in ("has_family", "has_sister"):
        assertion(engine, "user", predicate, "Rilosmo", source)
    hop2 = append(engine, "Minekril moved to Tarsenko last spring.")
    fillers = ("The manager asked about invoice {n}.", "Plants {n} live longer with sunlight.",
               "I bought apples at stall {n}.", "Our printer jammed on page {n}.")
    for number in range(60):
        append(engine, fillers[number % len(fillers)].format(n=number))
    result = retrieve(engine, "Where does Rilosmo's manager live now?")
    ids = [item.id for item in result.hits[:8]]
    assert source in ids and hop2 in ids
    assert result.explain["bridge_expansion"]["applied"]


def test_restated_fact_relations_fold_into_their_assertion(engine):
    from mnemosyne.models import Relation
    from mnemosyne.pipeline import _collapse_restated_facts

    source = append(engine, "My sister Ilromisa reports to Bemimivul at the firm.")
    fact = assertion(engine, "user", "has_family", "Ilromisa", source)
    for predicate in ("has_family", "has_sister"):
        engine.add_relation(Relation(tenant_id="t", source="user", predicate=predicate, target="Ilromisa",
                                     source_evidence_cids=[source], access_policy={"tenant": "t"}))
    for number in range(20):
        append(engine, f"Groceries {number}: eggs and rice.")
    result = retrieve(engine, "Who is Ilromisa?")
    facts = [item for item in result.hits if item.kind in {"assertion", "relation"}]
    assert [item.id for item in facts] == [fact]
    assert [item["predicate"] for item in facts[0].metadata["restated_relations"]] == ["has_family", "has_sister"]
    assert "has_sister" in facts[0].text
    assert source in {item.id for item in result.hits}
    assert result.explain["fact_restatements_collapsed"] == 2

    def relation(hit_id, provenance, trust=0):
        return Hit(id=hit_id, kind="relation", tenant_id="t", branch="main", text=f"user {hit_id} X", score=1.0,
                   channel="graph_ppr", provenance=provenance, trust_tier=trust,
                   metadata={"source": "user", "predicate": hit_id, "target": "X"})

    apart = [relation("a", ["c1"]), relation("b", ["c2"]), relation("c", ["c1"], trust=1)]
    assert _collapse_restated_facts(apart) == (apart, 0)


def test_budget_trim_keeps_the_rare_answer_sentence_over_a_generic_dense_region():
    from mnemosyne.pipeline import _trim_hit_window

    generic = [f"We talked about the hotel booking for the trip again, option {n}, nothing decided." for n in range(90)]
    answer = "Final answer: I booked the Seaview hotel in Zanzibar for the trip."
    text = "\n\n".join([*generic[:60], answer, *generic[60:]])
    trimmed = _trim_hit_window(hit("s", text), "Which hotel did I book for the Zanzibar trip?", max_tokens=600)
    assert answer in trimmed.text


def test_http_reranker_caps_the_sent_query_to_head_and_tail(monkeypatch):
    from mnemosyne import retrieval
    from mnemosyne.retrieval import HttpReranker

    sent = []

    def fake_post(url, payload, api_key, timeout, **kwargs):
        sent.append(payload)
        return {"results": [{"index": 0, "relevance_score": 1.0}]}

    monkeypatch.setattr(retrieval, "_post_json", fake_post)
    hits = [hit("a", "alpha beta gamma")]
    short = "where did I park the car"
    long = "opening " + " ".join(f"word{n}" for n in range(400)) + " finalask"
    for reranker in (HttpReranker(url="http://127.0.0.1:1/r", query_prefix=""),
                     HttpReranker(url="http://127.0.0.1:1/r", query_prefix="", max_query_chars=640)):
        reranker.rerank(short, hits, k=1)
        reranker.rerank(long, hits, k=1)
    assert [payload["query"] for payload in sent[::2]] == [short, short]
    assert sent[1]["query"] == long[:2000]
    capped = sent[3]["query"]
    assert len(capped) <= 640 and capped.startswith("opening ") and capped.endswith(" finalask")
    assert sent[1]["documents"] == sent[3]["documents"]


def test_repeated_window_cannot_block_a_distinct_update(monkeypatch):
    from mnemosyne import retrieval

    def block(text):
        return ("." * 70 + " " + text + " ").ljust(256, ".")

    original = block("Design review meeting in January.")
    correction = block("Correction: rescheduled to February.")

    def score(url, payload, *args, **kwargs):
        assert payload["documents"] == [original, correction, "Unrelated"]
        return {"results": [{"index": 1, "score": 0.9}, {"index": 2, "score": 0.3}]}

    monkeypatch.setattr(retrieval, "_post_json", score)
    reranker = retrieval.HttpReranker(url="http://127.0.0.1/r", max_window_chars=256)
    result = reranker.rerank("Design review meeting January correction",
                             [hit("a", original * 2 + correction), hit("b", "Unrelated")], k=1)
    assert [item.id for item in result] == ["a"]
    assert result[0].metadata["rerank_windows"] == 2


def test_activation_recency_reads_ledger_time_for_evidence():
    from datetime import UTC, datetime, timedelta

    from mnemosyne.retrieval import apply_activation_scores

    now = datetime(2026, 10, 22, tzinfo=UTC)

    def dated(hit_id, kind, **metadata):
        return Hit(id=hit_id, kind=kind, tenant_id="t", branch="main", text=hit_id, score=1.0,
                   channel="lexical", provenance=[hit_id], metadata=metadata)

    def at(days):
        return (now - timedelta(days=days)).isoformat()

    hits = [dated("evidence", "evidence", _candidate_created_at=at(0)),
            dated("assertion", "assertion", created_at=at(0)),
            dated("old", "evidence", _candidate_created_at=at(200)),
            dated("mid", "evidence", _candidate_created_at=at(3)),
            dated("undated", "evidence", created_at=""),
            dated("both", "evidence", _candidate_created_at=at(200), created_at=at(0))]
    scores = {item.id: item.score for item in apply_activation_scores(hits, OperatingPolicy(), now=now)}
    assert scores["evidence"] == scores["assertion"]
    assert scores["evidence"] > scores["mid"] > scores["old"] > scores["undated"]
    assert scores["both"] == scores["old"]


def test_currency_boost_needs_a_whole_word_cue_and_the_same_subject():
    from mnemosyne.retrieval import _current_currency_hit_id, _schema_fast_path_reasons

    def dated(hit_id, text, day, score=1.0):
        return hit(hit_id, text, score=score, _candidate_created_at=f"2026-10-{day:02d}T00:00:00Z")

    old_fact = dated("old", "Dana is a member of Ironworks gym", 1)
    new_fact = dated("new", "Dana switched gym membership to Peak Climbing", 20, score=0.9)
    chatter = dated("chatter", "make sure you use the latest version", 21, score=0.9)
    for query in ("do you know my name", "how does snowflake pricing work", "unknown acknowledged"):
        assert "current currency schema support" not in _schema_fast_path_reasons(query, [old_fact, chatter]).values()
    query = "Which gym is Dana a member of now?"
    assert _schema_fast_path_reasons(query, [old_fact, new_fact])
    assert _current_currency_hit_id(query, [old_fact, chatter]) is None
    assert _current_currency_hit_id(query, [old_fact, new_fact, chatter]) == "new"


def test_recent_lower_trust_note_cannot_outvote_current_policy():
    from mnemosyne.retrieval import _schema_fast_path_reasons

    earlier = hit("archive", "The dispatch policy requires a text message.", created_at="2026-11-15")
    earlier.trust_tier = 3
    active = hit("active", "The updated dispatch policy requires a phone call.", created_at="2026-11-01")
    active.trust_tier = 1
    reasons = _schema_fast_path_reasons("What does the current dispatch policy require?", [earlier, active])
    assert set(reasons) == {"active"}
    assert not _schema_fast_path_reasons("What is the current parking policy?", [active])


@pytest.mark.parametrize("query,rows", [
    ("Which project is led by the person Lee reports to?", [
        "Lee reports to Jo.", "Project Reef is led by Jo.",
        "Leena reports to Jo.", "Project Coral is led by Joel.",
    ]),
    ("What is the deadline of the project Sal is assigned to?", [
        "Sal is assigned to project Red.", "Project Red has a delivery deadline of May 9.",
        "Sally is assigned to project Red.", "Project Redbird has a delivery deadline of June 1.",
    ]),
])
def test_relation_boost_must_follow_the_exact_two_entities(query, rows):
    from mnemosyne.retrieval import _schema_fast_path_reasons

    hits = [hit(str(i), text) for i, text in enumerate(rows)]
    assert set(_schema_fast_path_reasons(query, hits)) == {"0", "1"}
    # The right names also have to occupy the right roles in the sentence.
    wrong = [hit("other", f"{rows[0].split()[0]} heard that {rows[2]}"), *hits[1:]]
    assert not _schema_fast_path_reasons(query, wrong)
