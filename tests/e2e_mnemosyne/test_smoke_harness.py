"""Smoke tests verifying E2E_M1 harness contracts, zero-egress guards, doubles, engines, and sockets."""

from __future__ import annotations

from dataclasses import replace
import importlib.util
import json
import math
from pathlib import Path
import socket
import subprocess
import threading
import urllib.request

import pytest

from mnemosyne.models import Evidence, Hit
from mnemosyne.observations import Observation
from mnemosyne.project_observations import _provider_claims, project_observed_memory
from mnemosyne.quantized_vectors import (
    discover_local_embedding_provider,
    discover_local_reranker,
)
from mnemosyne.retrieval import HttpEmbeddingProvider
from mnemosyne.semantic_memory import build_semantic_projection
from tests.e2e_mnemosyne.harness import (
    DeterministicCandidateExtractor,
    DeterministicEmbeddingProvider,
    DeterministicEvidenceSummarizer,
    DeterministicGroundedStub,
    DeterministicLessonStub,
    DeterministicProcedureStub,
    DeterministicReranker,
    EgressBlockedError,
    LoopbackRerankerServer,
    build_codex_hook_payload,
    build_git_diff_payload,
    build_git_log_payload,
    build_git_show_payload,
    build_host_config_dir,
    build_longmemeval_dataset,
    build_sample_repo,
    cosine_similarity,
    make_evidence,
    observation_upsert,
    resolve_pg_dsn,
    short_unix_socket_path,
)


def test_zero_egress_blocks_external_tcp_and_urllib() -> None:
    """Autouse zero_egress fixture must block external TCP sockets and HTTP/HTTPS URLs."""
    with pytest.raises(EgressBlockedError):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            sock.connect(("192.0.2.1", 80))

    with pytest.raises(EgressBlockedError):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            sock.connect_ex(("93.184.216.34", 443))

    with pytest.raises(EgressBlockedError):
        socket.create_connection(("example.com", 443), timeout=0.5)

    with pytest.raises(EgressBlockedError):
        urllib.request.urlopen("https://example.com/health", timeout=0.5)


def test_zero_egress_permits_loopback_http_and_unix_sockets(
    loopback_reranker_server,
    loopback_embedding_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loopback 127.0.0.1 HTTP servers and AF_UNIX sockets must work normally under zero_egress."""
    with urllib.request.urlopen(loopback_reranker_server.health_url, timeout=2.0) as resp:
        assert resp.status == 200
        health = json.loads(resp.read().decode("utf-8"))
        assert health["status"] == "ok"
        assert health["reranker"]["backend"] == "cross-encoder"

    monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", loopback_reranker_server.url)
    discovered_rr = discover_local_reranker(probe_timeout_seconds=1.0)
    assert discovered_rr.name.startswith("local-cross-encoder:")
    hits = [
        Hit(
            id="h1",
            kind="evidence",
            tenant_id="t1",
            branch="main",
            text="unrelated shopping receipt",
            score=0.4,
            channel="lexical",
        ),
        Hit(
            id="h2",
            kind="evidence",
            tenant_id="t1",
            branch="main",
            text="postgres advisory lock ordering prevents deadlocks",
            score=0.3,
            channel="dense",
        ),
    ]
    reranked = discovered_rr.rerank("postgres advisory lock", hits, k=2)
    assert reranked[0].id == "h2"

    monkeypatch.setenv("MNEMOSYNE_LOCAL_EMBEDDING_URL", loopback_embedding_server.url)
    discovered_emb = discover_local_embedding_provider(probe_timeout_seconds=1.0)
    assert isinstance(discovered_emb, HttpEmbeddingProvider)
    vec = discovered_emb.embed("local loopback embedding test")
    assert len(vec) == loopback_embedding_server.dims
    assert math.isclose(math.sqrt(sum(v * v for v in vec)), 1.0, rel_tol=1e-5)


def test_deterministic_embedding_provider_properties_and_replace() -> None:
    """DeterministicEmbeddingProvider supports 384-d/1024-d, dataclasses.replace, and semantic similarity."""
    emb_384 = DeterministicEmbeddingProvider(dims=384)
    assert emb_384.name != "local-hashing"
    replaced = replace(emb_384, timeout_seconds=2.5)
    assert replaced.timeout_seconds == 2.5

    q_vec = emb_384.embed_query("espresso coffee cafe")
    rel_vec = emb_384.embed("morning latte at the local coffee roaster")
    unrel_vec = emb_384.embed("postgresql advisory lock transaction deadlock")
    assert len(q_vec) == 384
    assert math.isclose(math.sqrt(sum(x * x for x in q_vec)), 1.0, rel_tol=1e-6)
    assert cosine_similarity(q_vec, rel_vec) > cosine_similarity(q_vec, unrel_vec)

    emb_1024 = DeterministicEmbeddingProvider(dims=1024)
    batch = emb_1024.embed_many(["alpha", "beta"])
    assert len(batch) == 2
    assert all(len(v) == 1024 for v in batch)
    assert math.isclose(
        math.sqrt(sum(x * x for x in emb_1024.embed_sensitive("secret text"))),
        1.0,
        rel_tol=1e-6,
    )


def test_deterministic_reranker_and_grounded_consolidation_stubs() -> None:
    """DeterministicReranker and grounded/consolidation stubs preserve metadata and contracts."""
    reranker = DeterministicReranker(score_overrides={"h_boost": 4.2})
    assert reranker.name != "http-reranker"
    hits = [
        Hit(
            id="h_low",
            kind="evidence",
            tenant_id="t1",
            branch="main",
            text="irrelevant note about weather",
            score=0.9,
            channel="lexical",
            metadata={"custom": "keep-me"},
        ),
        Hit(
            id="h_boost",
            kind="evidence",
            tenant_id="t1",
            branch="main",
            text="target note",
            score=0.2,
            channel="dense",
            metadata={"dense_score": 0.81},
        ),
    ]
    out = reranker.rerank("weather", hits, k=2)
    assert out[0].id == "h_boost"
    assert out[0].channel == "dense+rerank"
    assert out[0].metadata["rerank_is_neural"] is True
    assert out[0].metadata["rerank_raw_score"] == pytest.approx(4.2)
    assert out[0].metadata["dense_score"] == pytest.approx(0.81)
    assert out[1].metadata["custom"] == "keep-me"

    stub = DeterministicGroundedStub()
    assert stub.decompose({"question": "q", "evidence": [{"cid": "c1", "content": "x"}]}) == {
        "queries": []
    }
    read_res = stub.read(
        {
            "question": "Which database does Mnemosyne use?",
            "evidence": [{"cid": "cid1", "content": "Mnemosyne uses PostgreSQL for shared storage."}],
        }
    )
    assert read_res["unresolved"] is False
    assert read_res["claims"][0]["spans"][0]["cid"] == "cid1"

    proposal = stub.propose_memory(
        {"clauses": [{"cid": "c1", "start": 0, "end": 27, "quote": "I prefer dark roast coffee."}]}
    )
    assert len(proposal["claims"]) == 1
    claim = proposal["claims"][0]
    review = stub.review_memory_entailments(
        {"items": [{"source_spans": [claim["span"]], "claim": claim}]}
    )
    assert review["reviews"][0]["entailed"] is True

    ev = [Evidence(tenant_id="t1", user_id="u1", actor="user", source_type="chat", content="Alice uses Python for analytics.")]
    cands = DeterministicCandidateExtractor().extract("t1", {}, ev)["candidates"]
    assert len(cands) == 1
    prebuilt_payload = {
        "signature": "postgres uses mvcc",
        "query": "PostgreSQL",
        "candidate_subject": "PostgreSQL",
        "candidate_predicate": "uses",
        "candidate_object": "MVCC",
    }
    passthrough = DeterministicCandidateExtractor().extract("t1", prebuilt_payload, [])
    assert passthrough["candidates"] == [prebuilt_payload]
    assert passthrough["details"]["passthrough"] is True
    assert DeterministicEvidenceSummarizer().summarize("t1", ev) is not None
    assert len(DeterministicLessonStub().distill("t1", cands)["lessons"]) == 1
    assert len(DeterministicProcedureStub().induce("t1", cands)["procedures"]) == 1

    # Unstarted loopback server .close() must return cleanly without hanging.
    unstarted_srv = LoopbackRerankerServer()
    unstarted_srv.close()


def test_grounded_stub_semantic_projection_observed_claims_and_read_abstention(
    local_engine,
    e2e_tenant_id: str,
) -> None:
    """DeterministicGroundedStub aligns with semantic_memory, project_observations, and read abstention."""
    stub = DeterministicGroundedStub()

    # Non-first-person & negated SVO clauses in build_semantic_projection (no unsupported_entity_rewrite / i_do_not).
    clauses = [
        "PostgreSQL uses MVCC.",
        "PostgreSQL supports MVCC.",
        "I do not prefer light roast.",
        "I don't use legacy XML configuration.",
        "I never eat spicy fast food.",
    ]
    src = make_evidence(e2e_tenant_id, " ".join(clauses))
    proj = build_semantic_projection(src, {}, clauses, proposer=stub, reviewer=stub)
    assert not any(r.get("reason") == "unsupported_entity_rewrite" for r in proj.rejected)
    assert all(a.subject != "i_do_not" for a in proj.assertions)
    assert all(a.status == "active" for a in proj.assertions)
    triples = {(a.subject, a.predicate, a.object) for a in proj.assertions}
    assert ("PostgreSQL", "uses", "MVCC") in triples
    assert ("PostgreSQL", "supports", "MVCC") in triples
    assert ("user", "do_not_prefer", "light roast") in triples
    assert ("user", "do_not_use", "legacy XML configuration") in triples
    assert ("user", "never_eat", "spicy fast food") in triples

    # Short negated SVO clauses directly via propose_memory (no "i_do_not" subject).
    short_neg = stub.propose_memory(
        {
            "clauses": [
                {"cid": "c1", "start": 0, "end": 28, "quote": "I do not prefer light roast."},
                {"cid": "c2", "start": 0, "end": 14, "quote": "I don't use X."},
                {"cid": "c3", "start": 0, "end": 14, "quote": "I never eat X."},
            ]
        }
    )
    assert [(c["subject"], c["predicate"], c["object"]) for c in short_neg["claims"]] == [
        ("user", "do_not_prefer", "light roast"),
        ("user", "do_not_use", "X"),
        ("user", "never_eat", "X"),
    ]

    # task="propose_observed_project_memory" emits observed_tool and passes project_observations validators.
    obs_body = "PostgreSQL supports MVCC for concurrent transactions.\n"
    obs_src = make_evidence(
        e2e_tenant_id,
        f"Command: cat architecture.txt\nExit code: 0\n{obs_body}",
        source_type="tool",
        actor="tool",
        trust_tier=1,
    )
    obs_event = {
        "tool": "bash",
        "argv": ["cat", "architecture.txt"],
        "exit_code": 0,
        "output": obs_body,
        "workspace": "/tmp/mnemosyne-e2e",
    }
    claims, rejected, _ = _provider_claims(
        obs_src,
        obs_event,
        "/tmp/mnemosyne-e2e",
        stub,
        stub,
    )
    assert not any(r.get("reason") == "invalid_observed_claim" for r in rejected)
    assert any(
        (c.subject, c.predicate, c.object) == ("PostgreSQL", "supports", "MVCC for concurrent transactions")
        for c in claims
    )
    obs_cid = local_engine.append_evidence(obs_src)
    obs_report = project_observed_memory(
        local_engine,
        e2e_tenant_id,
        obs_cid,
        event=obs_event,
        workspace="/tmp/mnemosyne-e2e",
        proposer=stub,
        reviewer=stub,
    )
    assert obs_report["provider_attempted"] is True
    assert not obs_report.get("rejected")

    direct_obs = stub.propose_memory(
        {
            "task": "propose_observed_project_memory",
            "clauses": [{"cid": "c1", "start": 0, "end": 25, "quote": "PostgreSQL supports MVCC."}],
        }
    )
    assert direct_obs["claims"][0]["epistemic_class"] == "observed_tool"

    # Unrelated queries with stopwords or short-only tokens must abstain (unresolved=True).
    assert stub.read(
        {
            "question": "Go or C?",
            "evidence": [{"cid": "c1", "content": "Alice eats pasta for dinner."}],
        }
    ) == {"claims": [], "unresolved": True}
    assert stub.read(
        {
            "question": "What is the fastest route?",
            "evidence": [{"cid": "c2", "content": "The train was delayed."}],
        }
    ) == {"claims": [], "unresolved": True}
    assert stub.read(
        {
            "question": "What is it?",
            "evidence": [{"cid": "c3", "content": "It is green."}],
        }
    ) == {"claims": [], "unresolved": True}
    # Short non-stopword content token ("Go") still matches relevant evidence.
    go_hit = stub.read(
        {
            "question": "Go or C?",
            "evidence": [{"cid": "c4", "content": "Our backend service uses Go for workers."}],
        }
    )
    assert go_hit["unresolved"] is False
    assert go_hit["claims"][0]["spans"][0]["cid"] == "c4"


def test_isolated_local_and_sqlite_engines_roundtrip(
    local_engine,
    sqlite_engine,
    e2e_tenant_id: str,
) -> None:
    """Isolated LocalMemoryEngine and SqliteEngine fixtures support store+retrieve & observations."""
    for eng in (local_engine, sqlite_engine):
        ev = Evidence(
            tenant_id=e2e_tenant_id,
            user_id="jake",
            actor="user",
            source_type="chat",
            content="Mnemosyne stores persistent architecture decisions for Python services.",
        )
        cid = eng.append_evidence(ev)
        assert len(cid) == 64

        obs = Observation(
            tenant_id=e2e_tenant_id,
            user_id="jake",
            subject="mnemosyne",
            topic="architecture",
            content="Python services persist architecture decisions in Mnemosyne.",
        )
        obs_id = observation_upsert(eng, obs)
        assert obs_id

        res = eng.retrieve("architecture decisions Python services", tenant_id=e2e_tenant_id)
        assert res.hits
        assert any(cid in h.provenance or h.id == cid for h in res.hits)


def test_short_unix_socket_path_binds_and_echoes() -> None:
    """short_unix_socket_path creates <100-byte AF_UNIX path on macOS, echoes, and cleans up."""
    captured_path = None
    with short_unix_socket_path("echo.sock") as sock_path:
        captured_path = sock_path
        assert len(str(sock_path).encode("utf-8")) < 100

        ready = threading.Event()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(sock_path))
            srv.listen(1)

            def accept_once() -> None:
                ready.set()
                conn, _ = srv.accept()
                with conn:
                    data = conn.recv(64)
                    conn.sendall(data.upper())

            thread = threading.Thread(target=accept_once, daemon=True)
            thread.start()
            ready.wait(timeout=2.0)

            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(2.0)
                client.connect(str(sock_path))
                client.sendall(b"ping")
                assert client.recv(64) == b"PING"

            thread.join(timeout=2.0)
        finally:
            srv.close()

    assert captured_path is not None
    assert not captured_path.exists()
    assert not captured_path.parent.exists()


def test_payload_builders_and_sample_repo(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opaque-box payload builders produce valid git, Codex hook, host config, LongMemEval, and repo fixtures."""
    diff_p = build_git_diff_payload()
    log_p = build_git_log_payload()
    show_p = build_git_show_payload()
    assert diff_p["argv"][:2] == ["git", "diff"]
    assert "index a1b2c3d..e4f5a6b" in diff_p["output"]
    assert log_p["argv"][:2] == ["git", "log"]
    assert show_p["argv"][:2] == ["git", "show"]

    for ev_name in ("UserPromptSubmit", "PostToolUse", "Stop", "SessionEnd", "HostCapabilities"):
        hook_p = build_codex_hook_payload(ev_name, session_id="s-1", receipt_id="r-1")
        assert hook_p["hook_event_name"] == ev_name
        assert hook_p["session_id"] == "s-1"

    host_cfg = build_host_config_dir(tmp_path, mode="local", agent_id="antigravity")
    assert host_cfg["reader_json"].is_file()
    reader_data = json.loads(host_cfg["reader_json"].read_text(encoding="utf-8"))
    assert reader_data["api_key_env"] == "OPENROUTER_API_KEY"
    assert host_cfg["retrieval_config"].is_file()
    assert "UnixSocketEmbeddingProvider" in host_cfg["retrieval_config"].read_text()

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("MNEMOSYNE_HOST_ROOT", str(host_cfg["root"]))
    monkeypatch.setenv("MNEMOSYNE_HOST_STATE", str(host_cfg["state"]))
    runtime_path = Path(__file__).resolve().parents[2] / "integrations/codex/runtime_template.py"
    spec = importlib.util.spec_from_file_location("_e2e_runtime_template", runtime_path)
    assert spec is not None and spec.loader is not None
    runtime_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime_mod)
    haiku = runtime_mod.HaikuGroundedProvider()
    assert haiku.key == "sk-e2e-isolated-dummy-key"

    cleaned_p, oracle_p = build_longmemeval_dataset(tmp_path)
    cleaned = json.loads(cleaned_p.read_text())
    oracle = json.loads(oracle_p.read_text())
    assert len(cleaned) == len(oracle) == 2
    assert {"question_id", "question_type", "question", "question_date", "answer", "haystack_sessions"} <= set(cleaned[0])

    repo_dir = build_sample_repo(tmp_path, init_git=True)
    assert (repo_dir / "README.md").is_file()
    rev = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    assert len(rev.stdout.strip()) >= 7


def test_pg_engine_live_or_clean_skip(
    request: pytest.FixtureRequest,
    e2e_tenant_id: str,
) -> None:
    """Live PG fixture connects with isolated tenant when available or skips cleanly when unavailable."""
    dsn = resolve_pg_dsn()
    if dsn is None:
        pytest.skip("Live PostgreSQL unavailable; clean skip verified")

    pg_eng = request.getfixturevalue("pg_engine")
    ev = Evidence(
        tenant_id=e2e_tenant_id,
        user_id="jake",
        actor="user",
        source_type="chat",
        content="PostgreSQL isolated tenant smoke verification record.",
    )
    cid = pg_eng.append_evidence(ev)
    assert len(cid) == 64
    res = pg_eng.retrieve("PostgreSQL isolated tenant smoke", tenant_id=e2e_tenant_id)
    assert res.hits


def test_engine_bundle_and_short_socket_fixture(
    engine_bundle,
    short_socket_path,
) -> None:
    """Parametrized engine_bundle and short_socket_path fixtures work cleanly across backends."""
    assert len(str(short_socket_path).encode("utf-8")) < 100
    ev = Evidence(
        tenant_id=engine_bundle.tenant_id,
        user_id="jake",
        actor="user",
        source_type="chat",
        content=f"Cross-backend smoke verification on {engine_bundle.backend}.",
    )
    cid = engine_bundle.engine.append_evidence(ev)
    assert len(cid) == 64
    obs = Observation(
        tenant_id=engine_bundle.tenant_id,
        user_id="jake",
        subject="mnemosyne",
        topic="parity",
        content=f"Observation parity check for {engine_bundle.backend}.",
    )
    obs_id = observation_upsert(engine_bundle.engine, obs)
    assert obs_id
    res = engine_bundle.engine.retrieve(
        f"Cross-backend smoke verification {engine_bundle.backend}",
        tenant_id=engine_bundle.tenant_id,
    )
    assert res.hits

