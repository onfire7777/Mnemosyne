"""Regression tests for the wave-3 native-text batch."""
from __future__ import annotations

import struct

import pytest

from mnemosyne import passages, text as text_mod


def test_passage_stemmer_golden_stems():
    # Persisted native passage sidecars hold these stems. If this fails because
    # the stemmer changed on purpose, bump passages._PASSAGE_INDEX_VERSION.
    golden = {
        "status": "status", "class": "class", "process": "process",
        "access": "access", "running": "run", "embedding": "embed",
        "pinned": "pin", "moved": "mov", "stopped": "stop", "shipping": "ship",
        "jogging": "jog", "baking": "bak", "ran": "run", "cities": "city",
        "stories": "story", "owned": "own",
    }
    assert {w: passages._stem_passage_token(w) for w in golden} == golden


def test_passage_sidecar_rejects_damaged_terms_and_missing_stemmer_version(tmp_path):
    if text_mod.NATIVE is None:
        pytest.skip("native passage index not available")
    texts = ["user: we stopped shipping the old widget"]
    idx = passages.PassageIndex(texts, ["s1"])
    path = tmp_path / "x.mnpb"
    passages._save_passage_sidecar(path, 7, idx._native)
    assert passages._load_passage_sidecar(path, 7, ["s1"], texts) is not None
    # A damaged term can still parse and pass the digest check on the original documents.
    intact = path.read_bytes()
    assert b"widget" in intact
    # Previously saved postings could treat an assistant reply as user text.
    path.write_bytes(intact[:4] + bytes([2]) + intact[5:])
    assert passages._load_passage_sidecar(path, 7, ["s1"], texts) is None
    path.write_bytes(intact.replace(b"widget", b"widgeu", 1))
    assert passages._load_passage_sidecar(path, 7, ["s1"], texts) is None
    # Pre-stemmer-version envelope layout: MAGIC + rev + payload.
    path.write_bytes(
        passages._PASSAGE_SIDECAR_ENVELOPE_MAGIC
        + struct.pack("<q", 7)
        + idx._native.to_bytes()
    )
    assert passages._load_passage_sidecar(path, 7, ["s1"], texts) is None


def _load_runtime_template():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "integrations" / "codex" / "runtime_template.py"
    spec = importlib.util.spec_from_file_location("_w3_runtime_template", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _reranker_daemon(monkeypatch, mps=False, fp16_typeerror=False):
    import contextlib
    import sys
    import types

    calls = []

    class Identity:
        pass

    class FakeCrossEncoder:
        def __init__(self, name, **kwargs):
            if fp16_typeerror and "model_kwargs" in kwargs:
                raise TypeError("model_kwargs")
            calls.append((name, kwargs))
            self.model = types.SimpleNamespace(eval=lambda: None, to=lambda **_: self.model)

        def predict(self, pairs, show_progress_bar=False):
            return [0.0 for _ in pairs]

    torch = types.ModuleType("torch")
    torch.set_num_threads = lambda n: None
    torch.backends = types.SimpleNamespace(mps=types.SimpleNamespace(is_available=lambda: mps))
    torch.float16 = "float16"
    torch.nn = types.SimpleNamespace(Identity=Identity)
    torch.inference_mode = contextlib.nullcontext
    fastapi = types.ModuleType("fastapi")
    fastapi.FastAPI = lambda: types.SimpleNamespace(
        get=lambda *_: (lambda f: f), post=lambda *_: (lambda f: f)
    )
    fastapi.HTTPException = RuntimeError
    st_mod = types.ModuleType("sentence_transformers")
    st_mod.CrossEncoder = FakeCrossEncoder
    for name, mod in {
        "torch": torch,
        "uvicorn": types.ModuleType("uvicorn"),
        "fastapi": fastapi,
        "sentence_transformers": st_mod,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delenv("MNEMOSYNE_RERANKER_MODEL", raising=False)
    monkeypatch.delenv("MNEMOSYNE_RERANKER_AUTO_SELECT", raising=False)
    monkeypatch.delenv("MNEMOSYNE_RERANKER_FP32", raising=False)

    rt = _load_runtime_template()
    source = rt.render_reranker_service("cross-encoder/ms-marco-MiniLM-L-6-v2")
    namespace: dict = {"__name__": "reranker_daemon"}
    exec(compile(source, "reranker_service.py", "exec"), namespace)
    return namespace, calls, Identity


@pytest.mark.parametrize("mps, fp16_typeerror", [(False, False), (True, False), (True, True)])
def test_reranker_daemon_returns_raw_logits_and_pins_configured_model(monkeypatch, mps, fp16_typeerror):
    namespace, calls, identity = _reranker_daemon(monkeypatch, mps, fp16_typeerror)
    # Configured model wins over cached "preferred" models unless auto-select is opted into.
    assert namespace["MODEL"] == "cross-encoder/ms-marco-MiniLM-L-6-v2"
    assert [name for name, _ in calls] == ["cross-encoder/ms-marco-MiniLM-L-6-v2"]
    assert all(isinstance(kw["activation_fn"], identity) for _, kw in calls)
    assert "Qwen/Qwen3-Reranker-0.6B" not in namespace["CANDIDATE_MODELS"]


def test_local_reranker_reuses_only_identical_owner_scoped_batches(monkeypatch):
    daemon, _, _ = _reranker_daemon(monkeypatch)
    calls = []

    def predict(pairs, **opts):
        calls.append(len(pairs))
        return [len(doc) - len(q) for q, doc in pairs]

    daemon["model"].predict = predict
    query = {"query": "what", "documents": ["a", "b" * 610, "cdef"], "batch_scope": "a" * 32}
    rank = daemon["rerank"]
    result = rank(query)["results"]
    assert [(r["index"], r["score"]) for r in result] == [(1, 606), (2, 0), (0, -3)]
    result[0]["score"] = 0
    assert rank({**query, "top_n": 1})["results"] == [{"index": 1, "score": 606}]
    assert len(calls) == 2
    assert rank({**query, "documents": ["cdef", "b" * 610, "a"]})["results"][1]["index"] == 0
    assert rank({**query, "query": "which"})["results"][0]["score"] == 605
    assert rank({**query, "documents": ["a", "b" * 610, "edited"]})["results"][1]["score"] == 2
    before = len(calls)
    assert rank({**query, "batch_scope": "b" * 32})["results"][0]["score"] == 606
    assert len(calls) == before + 2
    query.pop("batch_scope")
    rank(query)
    rank(query)
    assert len(calls) == before + 6
    # Same concatenated text, different boundaries and different model inputs.
    query["batch_scope"] = "a" * 32
    for docs in (["él", "an"], ["é", "lan"]):
        scores = rank({**query, "documents": docs})["results"]
        assert [s["score"] for s in scores] == sorted((len(d) - 4 for d in docs), reverse=True)


def test_model_failures_are_retried_and_old_batches_leave_memory(monkeypatch):
    daemon, _, _ = _reranker_daemon(monkeypatch)
    predictions = iter([[], [float("nan")], [1.0], *([[2.0]] * 65)])
    daemon["model"].predict = lambda *a, **kw: next(predictions)
    rank = daemon["rerank"]
    payload = {"query": "original", "documents": ["retained?"], "batch_scope": "c" * 32}
    with pytest.raises(RuntimeError, match="incomplete reranker scores"):
        rank(payload)
    assert rank(payload)["results"][0]["score"] == 0
    assert rank(payload)["results"][0]["score"] == 1
    for i in range(64):
        rank({**payload, "query": str(i)})
    assert rank(payload)["results"][0]["score"] == 2


def test_scoring_scope_never_sent_to_a_general_http_adapter(monkeypatch):
    from mnemosyne import retrieval
    from mnemosyne.models import Hit

    sent = []

    def receive(url, payload, *args, **kwargs):
        sent.append(payload)
        return {"results": [{"index": 0, "score": 0.9}]}

    monkeypatch.setattr(retrieval, "_post_json", receive)
    scope = "a" * 32
    for local in (False, True):
        provider = retrieval.HttpReranker("http://127.0.0.1:1/r", loopback_only=local, local_batch_scope=scope)
        provider.rerank("coffee", [Hit("s", "evidence", "t", "main", "coffee", 1, "lexical")], 1)
    assert "batch_scope" not in sent[0] and sent[1]["batch_scope"] == scope


@pytest.mark.parametrize("native", [True, False])
def test_profile_doctor_reports_kernel_path_and_tier(monkeypatch, tmp_path, native):
    import argparse

    from mnemosyne import capability, profile_cli
    from mnemosyne.shared_profile import initialize_profile

    initialize_profile(tmp_path / "p.json", tenant="t", user="u", store=tmp_path / "store")

    async def fake_doctor(path):
        return {"status": "connected"}

    facts = {"native": native, "pure_forced": False, "total_ram_gb": 32.0}
    monkeypatch.setattr(profile_cli, "_doctor", fake_doctor)
    monkeypatch.setattr(capability, "probe", lambda env=None: dict(facts))
    monkeypatch.delenv(capability.TIER_ENV, raising=False)
    args = argparse.Namespace(profile=tmp_path / "p.json", profile_command="doctor")
    report = profile_cli._run(args)
    assert report["kernels"] == ("native" if native else "pure-python")
    assert report["tier"] == ("standard" if native else "floor")
    assert ("hint" in report) is not native
    assert "--extra native" in report.get("hint", "--extra native")


def _load_embedding_service():
    import importlib.util
    import sys
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "services" / "embedding" / "app.py"
    spec = importlib.util.spec_from_file_location("_w3_embedding_service", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_embedding_service_fails_closed_and_never_echoes_requested_model(monkeypatch):
    import sys

    service = _load_embedding_service()
    # A model that cannot load must not silently degrade to hashing vectors.
    monkeypatch.setattr(service, "FORCE_FALLBACK", False)
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    monkeypatch.setattr(service, "BACKEND", service.Backend(embed_model_name="real-embed", rerank_model_name="real-rerank", dims=8))
    with pytest.raises(service.Unavailable):
        service.handle_embed({"input": "hello", "model": "real-embed"})
    with pytest.raises(service.Unavailable):
        service.handle_rerank({"query": "q", "documents": ["d"]})
    health = service.handle_health()
    assert health["status"] == "degraded" and service._health_status(health) == 503
    assert health["embedding"]["backend"] == "unavailable" and health["embedding"]["error"]

    monkeypatch.setattr(service, "FORCE_FALLBACK", True)
    monkeypatch.setattr(service, "BACKEND", service.Backend(embed_model_name="real-embed", rerank_model_name="real-rerank", dims=8))
    with pytest.raises(service.BadRequest, match="model mismatch"):
        service.handle_embed({"input": "hello", "model": "some-other-model"})
    with pytest.raises(service.BadRequest, match="model mismatch"):
        service.handle_rerank({"query": "q", "documents": ["d"], "model": "x"})
    embedded = service.handle_embed({"input": "hello"})
    assert (embedded["model"], embedded["backend"]) == ("real-embed", "fallback")
    reranked = service.handle_rerank({"query": "q", "documents": ["d"], "model": "real-rerank"})
    assert (reranked["model"], reranked["backend"]) == ("real-rerank", "fallback")
    assert service._health_status(service.handle_health()) == 200


def test_tokenize_splits_paths_urls_and_host_port_but_not_times_dates_versions():
    tok = text_mod.tokenize
    path = tok("in /Users/dev/acme/tests/test_invoice_rounding.py today")
    assert "test_invoice_rounding.py" in path and "users/dev/acme/tests/test_invoice_rounding.py" in path
    assert tok("https://github.com/acme/widget/pull/4182") == [
        "https://github.com/acme/widget/pull/4182", "https", "github.com", "acme", "widget", "pull", "4182",
    ]
    assert tok("localhost:8443") == ["localhost:8443", "localhost", "8443"]
    assert tok("10:30 12/04/2026 16:9 v1.2.3 main.py") == ["10:30", "12/04/2026", "16:9", "v1.2.3", "main.py"]
    for t in ("see /srv/app/queue_consumer.py", "https://github.com/acme/widget/pull/4182 Привет"):
        assert text_mod.tokenize(t) == text_mod._tokenize_pure(t)


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_exact_file_name_and_url_queries_find_the_memory(tmp_path, backend):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = LocalMemoryEngine() if backend == "local" else SqliteEngine(str(tmp_path / "m.db"))
    mems = {
        "path": "The flaky test lives in /Users/dev/acme/services/billing/tests/test_invoice_rounding.py.",
        "url": "The design review is tracked at https://github.com/acme/widget/pull/4182 and needs approvals.",
        "f1": "The billing team meets on Tuesdays to review invoices.",
        "f2": "The widget project uses pull requests with squash merges.",
        "f3": "Connection pool tuning is discussed in the database guild.",
    }
    ids = {}
    for key, content in mems.items():
        cid = engine.append_evidence(
            Evidence(tenant_id="t", user_id="u", actor="user", source_type="conversation",
                     content=content, access_policy={"tenant": "t"})
        )
        ids[cid] = key
    for gold, query in (("path", "test_invoice_rounding.py"), ("url", "github.com/acme/widget/pull/4182")):
        result = engine.retrieve(query, tenant_id="t", record_access=False)
        assert not result.abstained
        assert ids.get(result.hits[0].id) == gold


def test_composer_words_split_cjk_into_topical_bigrams():
    from mnemosyne.context_composer import _words

    words = _words("我的猫叫什么名字")
    assert {"的猫", "猫叫"} <= words and not {"我的", "什么"} & words
    assert "python" in _words("我在用 Python 写脚本")


def test_prepare_context_injects_matching_cjk_memory_only():
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.models import Evidence

    engine = LocalMemoryEngine()
    engine.policy.learning_modes["exploration"] = "off"
    mems = ["我的猫叫小白，它三岁了。", "我姐姐在北京的一家银行工作。",
            "私の車は青いトヨタのプリウスです。", "来週の火曜日に歯医者の予約があります。"]
    for content in mems:
        engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="conversation",
                                        content=content, access_policy={"tenant": "t"}))
    tools = MemoryTools(engine)
    for query, gold, other in (("我的猫叫什么名字？", mems[0], mems[1]), ("私の車は何色ですか？", mems[2], mems[3])):
        ctx = tools.prepare_context("t", "u", "s", query, source_trust_tier=0).get("_context_text") or ""
        assert gold[:6] in ctx and other[:6] not in ctx


def test_non_ascii_case_variants_share_a_stem_and_ascii_stems_are_unchanged():
    docs = ["Моя сестра живёт в Казани.", "Моя машина сломалась возле дома.", "Брат купил велосипед весной."]
    for query, gold in (("Что я знаю о моей сестре?", 0), ("Что случилось с машиной?", 1),
                        ("Расскажи о моём велосипеде", 2)):
        scores = text_mod.bm25_lexical_scan(query, docs)
        assert scores[gold] > 0 and scores[gold] == max(scores)
    assert text_mod._bm25_stem("αδελφή") == text_mod._bm25_stem("αδελφός")
    # Short non-ASCII words and non-alphabetic tokens stay whole.
    assert text_mod._bm25_stem("дом") == "дом" and text_mod._bm25_stem("улица1") == "улица1"
    ascii_golden = {"running": "run", "cities": "city", "boxes": "box", "status": "status", "stopped": "stop"}
    assert {w: text_mod._bm25_stem(w) for w in ascii_golden} == ascii_golden
    assert passages._stem_passage_token("сестре") == passages._stem_passage_token("сестра")
    from mnemosyne.context_composer import _words

    assert _words("моей сестре") & _words("Моя сестра")


def _utc_now():
    from datetime import datetime, timezone

    return datetime(2026, 12, 4, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize("spelled", ["20.11.2026", "2026/11/20", "20/11/2026", "11/20/2026", "2026年11月20日"])
def test_numeric_date_forms_anchor_on_write_and_window_on_query(spelled):
    from mnemosyne._temporal_anchors import extract_write_time_temporal_anchors
    from mnemosyne.retrieval import query_time_window

    anchors = extract_write_time_temporal_anchors(f"Release is on {spelled}.", created_at=_utc_now(), tz="UTC")
    assert anchors == ["2026-11-20"]
    window = query_time_window(f"What did I ship on {spelled}?", _utc_now(), query_timezone="UTC")
    assert window is not None and window.start.date().isoformat() == "2026-11-20"


def test_past_iso_day_in_non_english_question_gets_a_window_and_negatives_stay_none():
    from mnemosyne._temporal_anchors import extract_write_time_temporal_anchors
    from mnemosyne.retrieval import query_time_window

    window = query_time_window("¿Qué hice el 2026-11-20?", _utc_now(), query_timezone="UTC")
    assert window is not None and window.start.date().isoformat() == "2026-11-20"
    for query in ("What did I do on 03/04/2026?", "did I pin certifi 2024.08.30?",
                  "what happened at https://x.org/2026/11/20/post", "pi is 3.14",
                  "What is planned for 2026-12-20?"):
        assert query_time_window(query, _utc_now(), query_timezone="UTC") is None, query
    for content in ("We met on 03/04/2026.", "Pinned certifi 2024.08.30 for the build.", "See /2026/11/20/ notes."):
        assert extract_write_time_temporal_anchors(content, created_at=_utc_now(), tz="UTC") == [], content
