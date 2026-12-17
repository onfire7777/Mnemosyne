"""Recall server provider wrappers: hedged query embedding."""
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests.recall_host import load_recall_server, load_script


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    return load_recall_server(root=tmp_path_factory.mktemp("host"), state=tmp_path_factory.mktemp("state"))


@dataclass(frozen=True)
class Scripted:
    """Each call takes the next (outcome, delay) step."""
    plan: tuple
    timeout_seconds: float = 1.0
    calls: list = field(default_factory=list, compare=False)

    def embed(self, text):
        step = len(self.calls)
        self.calls.append(step)
        outcome, delay = self.plan[step]
        time.sleep(delay)
        if outcome == "error":
            raise ValueError("provider error")
        return [step]


def run(server, plan, deadline=2.0):
    calls = []
    embedder = server.HedgedEmbedder(Scripted(plan, calls=calls), 0.2, deadline)
    try:
        return embedder.embed("q"), len(calls)
    except Exception as error:
        return type(error).__name__, len(calls)


@pytest.mark.parametrize("local", [False, True])
def test_service_only_searches_on_request_and_honors_embedding_budgets(server, monkeypatch, tmp_path, local):
    """A restart must not send documents to a model or boost synthetic reads."""
    import contextlib
    from types import SimpleNamespace

    from mnemosyne.experience import integration
    from mnemosyne.retrieval import RetrievalAdapters

    calls = []
    from mnemosyne.hosts.query_embedding import ScopedQueryEmbeddingProvider

    @dataclass(frozen=True)
    class LocalModel:
        name: str = "unix-local-embedding"
        timeout_seconds: float = 1.5

        def embed(self, text):
            calls.append((text, self.timeout_seconds))
            return [1.0]

    provider = ScopedQueryEmbeddingProvider(LocalModel(), owner_query_cache=True)
    adapters = RetrievalAdapters() if local else RetrievalAdapters(embedding=provider)
    facade = SimpleNamespace(engine=SimpleNamespace(adapters=adapters))
    monkeypatch.setenv("MNEMOSYNE_LOCAL_RECALL", str(int(local)))
    monkeypatch.delenv("MNEMOSYNE_RECALL_EMBED_TIMEOUT", raising=False)
    monkeypatch.setattr(server, "open_facade", lambda: contextlib.nullcontext(facade))
    monkeypatch.setattr(server, "invoke", lambda *args: calls.append(args[1]))
    monkeypatch.setattr(server, "configure_warm_server_env", lambda: None)
    monkeypatch.setattr(integration, "configure_learning", lambda *args, **kwargs: None)
    monkeypatch.setattr(server, "SOCKET", tmp_path / "idle.sock")
    def serve():
        calls.append("ready")
        for word in ("first", "next"):
            _, mode = server._execute_recall(
                daemon, "search", {"query": word}, "s", "codex", daemon.default_embed_timeout,
            )
            assert mode == ("local" if local else "provider")

    daemon = SimpleNamespace(serve_forever=serve, server_close=lambda: calls.append("closed"))
    monkeypatch.setattr(server, "Server", lambda *args: daemon)
    server.main()
    expected = ["search", "search"] if local else [("first", 4.0), "search", ("next", 1.5), "search"]
    assert calls == ["ready", *expected, "closed"]


def test_fallback_restores_vector_search_and_keeps_concurrent_requests_in_provider_mode(server, monkeypatch):
    import os
    from types import SimpleNamespace

    from mnemosyne.retrieval import RetrievalAdapters

    monkeypatch.setenv("MNEMOSYNE_LOCAL_RECALL", "0")
    saved = RetrievalAdapters(passage_graph=object())
    engine = SimpleNamespace(adapters=saved, vector_search=object())
    before = engine.vector_search
    observed = []

    def failing_call(*_):
        observed.append((os.environ.get("MNEMOSYNE_LOCAL_RECALL"), engine.vector_search("q", 1, {}),
                         engine.adapters.passage_graph))
        raise RuntimeError("lookup interrupted")

    monkeypatch.setattr(server, "invoke", failing_call)
    with pytest.raises(RuntimeError, match="lookup interrupted"):
        server.local_invoke(SimpleNamespace(engine=engine), "search", {}, "s", "codex")
    assert observed == [("0", [], None)]
    assert os.environ["MNEMOSYNE_LOCAL_RECALL"] == "0"
    assert engine.adapters is saved and engine.vector_search is before


def test_fast_error_is_retried(server):
    assert run(server, (("error", 0), ("ok", 0.05))) == ([1], 2)


def test_slow_request_is_hedged(server):
    assert run(server, (("ok", 1.0), ("ok", 0.05))) == ([1], 2)


def test_at_most_three_attempts(server):
    assert run(server, (("error", 0),) * 3) == ("ValueError", 3)


def test_deadline(server):
    assert run(server, (("ok", 5), ("ok", 5)), deadline=0.5) == ("TimeoutError", 2)


def test_deadline_sets_attempt_timeout(server):
    embedder = server.HedgedEmbedder(Scripted(()), 0.2, 2.0)
    embedder.set_deadline(4.0)
    assert (embedder.deadline, embedder.inner.timeout_seconds) == (4.0, 4.0)


def test_host_agents_and_watched_files(server):
    assert {"claude", "claude-desktop", "codex", "antigravity", "gemini-cli", "grokbot"}.issubset(server.HOST_AGENTS)
    watched_names = {path.name for path in server.WATCHED}
    assert "retrieval_config.py" in watched_names
    assert "runtime.py" in watched_names


def test_unix_socket_hedged_embedder_avoids_duplicate_hedge_but_retries_oserror(monkeypatch, server):
    from mnemosyne.hosts.query_embedding import UnixSocketEmbeddingProvider

    monkeypatch.delenv("MNEMOSYNE_RECALL_EMBED_HEDGE_AFTER", raising=False)
    calls = []

    @dataclass(frozen=True)
    class FakeUnixSocket(UnixSocketEmbeddingProvider):
        fail_first: bool = False
        delay: float = 0.0

        def embed(self, text):
            calls.append(text)
            if self.fail_first and len(calls) == 1:
                raise ConnectionRefusedError("daemon restarting")
            if self.delay:
                time.sleep(self.delay)
            return [1.0, 0.0]

    # Slow socket call >0.25s must NOT fire a duplicate concurrent hedge behind MPS lock.
    slow = FakeUnixSocket(socket_path="/tmp/test.sock", model="BAAI/bge-small-en-v1.5", dims=2, delay=0.3)
    embedder = server.HedgedEmbedder(slow, 0.05, 1.5)
    assert embedder.hedge_after is None
    assert embedder.embed("hello") == [1.0, 0.0]
    assert len(calls) == 1

    # Transient OSError still retries up to 3 attempts within deadline.
    calls.clear()
    flaky = FakeUnixSocket(socket_path="/tmp/test.sock", model="BAAI/bge-small-en-v1.5", dims=2, fail_first=True)
    embedder2 = server.HedgedEmbedder(flaky, 0.5, 1.5)
    assert embedder2.embed("retry-me") == [1.0, 0.0]
    assert len(calls) == 2


def test_recall_server_handler_admits_antigravity_and_rejects_unknown(server, monkeypatch):
    import json
    import socket
    import tempfile
    import threading
    from types import SimpleNamespace

    seen_agents = []

    def fake_invoke(facade, tool, arguments, session_id=None, agent_id=None):
        seen_agents.append((tool, agent_id, session_id))
        return {"ok": True, "agent_id": agent_id}

    monkeypatch.setattr(server, "invoke", fake_invoke)

    with tempfile.TemporaryDirectory(dir="/tmp", prefix="mn-rs-") as tmp_dir:
        sock_path = Path(tmp_dir) / "recall.sock"
        srv = server.Server(str(sock_path), server.Handler)
        srv.facade = SimpleNamespace(engine=SimpleNamespace(adapters=SimpleNamespace()))
        srv.lock = threading.Lock()
        srv.embedder = None
        srv.scoped_embedder = None
        srv.default_embed_timeout = 1.5
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def rpc(payload):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(2.0)
                    client.connect(str(sock_path))
                    client.sendall((json.dumps(payload) + "\n").encode())
                    return json.loads(client.makefile("rb").readline())

            agents = ("claude", "claude-desktop", "codex", "antigravity", "gemini-cli", "grokbot")
            for agent in agents:
                resp = rpc({"tool": "prepare_context", "arguments": {}, "session_id": f"s-{agent}", "agent_id": agent})
                assert resp == {"result": {"ok": True, "agent_id": agent}, "mode": "provider"}

            bad = rpc({"tool": "prepare_context", "arguments": {"query": "secret query text"}, "agent_id": "rogue-host"})
            assert bad == {"error": "PermissionError"}
            assert "secret query text" not in json.dumps(bad)

            wrong_codex = rpc({"tool": "codex_user_prompt", "payload": {"hook_event_name": "UserPromptSubmit"}, "agent_id": "antigravity"})
            assert wrong_codex == {"error": "PermissionError"}
        finally:
            srv.shutdown()
            srv.server_close()

    assert seen_agents == [("prepare_context", agent, f"s-{agent}") for agent in agents]


def test_runtime_template_preserves_antigravity_and_normalizes_local_unix(tmp_path, monkeypatch):
    import json
    import os
    import socket
    import tempfile
    import threading

    for key in tuple(os.environ):
        if key.startswith("MNEMOSYNE_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MNEMOSYNE_USER", "jake")  # the runtime has no default owner

    rt = load_script("runtime_template_under_test", "runtime_template.py")

    # _normalize_embedding_env turns 'local_unix' into 'local' so retrieval_adapters_from_env never crashes.
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_PROVIDER", "local_unix")
    rt._normalize_embedding_env()
    assert rt.os.environ["MNEMOSYNE_EMBEDDING_PROVIDER"] == "local"
    from mnemosyne.retrieval import retrieval_adapters_from_env
    adapters = retrieval_adapters_from_env()
    assert adapters.embedding.dims > 0

    # A client outside the warm server's allowlist must keep its own identity on the cold path.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="mn-wt-") as tmp_dir:
        sock = Path(tmp_dir) / "recall.sock"
        received = []
        agents = ["antigravity", "claude-desktop", "gemini-cli", "grokbot", "hermes"]
        ready = threading.Event()

        def serve_once():
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(sock))
                listener.listen(4)
                ready.set()
                for _ in agents:
                    conn, _ = listener.accept()
                    with conn:
                        line = conn.makefile("rb").readline()
                        received.append(json.loads(line))
                        conn.sendall((json.dumps({"result": {"ok": True}, "mode": "provider"}) + "\n").encode())

        thread = threading.Thread(target=serve_once, daemon=True)
        thread.start()
        ready.wait(timeout=2.0)
        monkeypatch.setattr(rt, "WARM_SOCKET", sock)
        monkeypatch.delenv("MNEMOSYNE_LOCAL_RECALL", raising=False)
        monkeypatch.delenv("MNEMOSYNE_HOST_AGENTS", raising=False)
        monkeypatch.setattr(rt, "AGENT", "unknown-agent")
        unknown = rt._warm_socket_read("prepare_context", {"query": "hi"}, "unknown")
        assert unknown is None
        monkeypatch.setenv("MNEMOSYNE_HOST_AGENTS", "hermes,cursor")
        for agent in agents:
            monkeypatch.setattr(rt, "AGENT", agent)
            assert rt._warm_socket_read("prepare_context", {"query": "hi"}, agent)["ok"]
        thread.join(timeout=2.0)
        assert [r["agent_id"] for r in received] == agents


def test_recall_server_concurrent_burst_no_connection_refused(server, monkeypatch):
    import json
    import socket
    import tempfile
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    assert server.Server.request_queue_size >= 128

    def fake_invoke(facade, tool, arguments, session_id=None, agent_id=None):
        return {"ok": True, "agent_id": agent_id, "session_id": session_id}

    monkeypatch.setattr(server, "invoke", fake_invoke)

    with tempfile.TemporaryDirectory(dir="/tmp", prefix="mn-rs-burst-") as tmp_dir:
        sock_path = Path(tmp_dir) / "recall.sock"
        srv = server.Server(str(sock_path), server.Handler)
        srv.facade = SimpleNamespace(engine=SimpleNamespace(adapters=SimpleNamespace()))
        srv.lock = threading.Lock()
        srv.embedder = None
        srv.scoped_embedder = None
        srv.default_embed_timeout = 1.5
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def rpc(idx: int):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(5.0)
                    client.connect(str(sock_path))
                    payload = {
                        "tool": "prepare_context",
                        "arguments": {},
                        "session_id": f"s-{idx}",
                        "agent_id": "antigravity",
                    }
                    client.sendall((json.dumps(payload) + "\n").encode())
                    return json.loads(client.makefile("rb").readline())

            with ThreadPoolExecutor(max_workers=12) as pool:
                replies = list(pool.map(rpc, range(24)))
            assert len(replies) == 24
            assert all(r.get("mode") == "provider" and r["result"]["ok"] is True for r in replies)
        finally:
            srv.shutdown()
            srv.server_close()
