"""Unit & integration tests for integrations/codex/install.py local embedding setup."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import plistlib
import tomllib

import pytest

from mnemosyne.hosts.query_embedding import inspect_store_vector_space
from mnemosyne.models import Evidence
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import seed_evidence

INSTALL_PATH = Path(__file__).resolve().parents[1] / "integrations/codex/install.py"
EMB_PATH = Path(__file__).resolve().parents[1] / "integrations/codex/embedding_service.py"


def _load_install():
    spec = importlib.util.spec_from_file_location("install_under_test", INSTALL_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_emb():
    spec = importlib.util.spec_from_file_location("emb_for_install_test", EMB_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_install_fresh_defaults_local_and_existing_requires_confirm(tmp_path):
    installer = _load_install()
    dest = tmp_path / "mnemosyne/codex"
    dest.mkdir(parents=True)
    (dest / "reader.json").write_text('{"provider": "openrouter", "model": "haiku"}\n')

    # Fresh install without retrieval_config.py defaults to local and deploys media_embedding.py.
    manifest = installer.install(dest, tmp_path / "bak1", state_dir=tmp_path / "state")
    assert manifest["embedding_mode"] == "local"
    assert (dest / "media_embedding.py").is_file()
    assert (dest / "retrieval_config.py").is_file()
    assert "UnixSocketEmbeddingProvider" in (dest / "retrieval_config.py").read_text()

    # Existing install keeps retrieval_config.py when embedding_mode is omitted/keep.
    (dest / "retrieval_config.py").write_text("SENTINEL = 'old'\n")
    manifest_keep = installer.install(dest, tmp_path / "bak2")
    assert "embedding_mode" not in manifest_keep
    assert (dest / "retrieval_config.py").read_text() == "SENTINEL = 'old'\n"

    # Switching an existing install requires confirm_vector_space_switch=True.
    with pytest.raises(ValueError, match="confirm_vector_space_switch"):
        installer.install(dest, tmp_path / "bak3", embedding_mode="local")

    manifest_switch = installer.install(
        dest,
        tmp_path / "bak4",
        embedding_mode="local",
        embedding_model="BAAI/bge-small-en-v1.5",
        embedding_dims=384,
        confirm_vector_space_switch=True,
        state_dir=tmp_path / "state",
    )
    assert manifest_switch["embedding_mode"] == "local"
    assert (tmp_path / "bak4/retrieval_config.py").read_text() == "SENTINEL = 'old'\n"


def test_install_launchagents_and_host_configs_surgical(tmp_path):
    installer = _load_install()
    dest = tmp_path / "mnemosyne/codex"
    dest.mkdir(parents=True)
    (dest / "reader.json").write_text('{"provider": "openrouter", "model": "haiku"}\n')
    (dest / "retrieval_config.py").write_text("OLD = 1\n")

    launchd_dir = tmp_path / "LaunchAgents"
    launchd_dir.mkdir()
    recall_plist = launchd_dir / "com.jake.mnemosyne-recall.plist"
    recall_plist.write_bytes(
        plistlib.dumps(
            {
                "Label": "com.jake.mnemosyne-recall",
                "EnvironmentVariables": {
                    "MNEMOSYNE_AGENT_ID": "claude",
                    "MNEMOSYNE_EMBEDDING_URL": "https://openrouter.ai/api/v1/embeddings",
                    "MNEMOSYNE_EMBEDDING_MODEL": "qwen/qwen3-embedding-8b",
                    "MNEMOSYNE_EMBEDDING_DIMS": "4096",
                    "MNEMOSYNE_RERANKER_URL": "http://127.0.0.1:8766/rerank",
                    "MNEMOSYNE_RECALL_EMBED_HEDGE_AFTER": "0.5",
                },
            }
        )
    )

    codex_toml = tmp_path / "codex_config.toml"
    codex_toml.write_text(
        'model = "gpt-5"\n\n'
        '[mcp_servers.other]\ncommand = "echo"\n\n'
        '[mcp_servers.mnemosyne]\ncommand = "py"\n\n'
        '[mcp_servers.mnemosyne.env]\n'
        'PATH = "/usr/bin"\n'
        'MNEMOSYNE_EMBEDDING_URL = "https://openrouter.ai/api/v1/embeddings"\n'
        'MNEMOSYNE_EMBEDDING_MODEL = "qwen/qwen3-embedding-8b"\n'
        'MNEMOSYNE_EMBEDDING_DIMS = "4096"\n'
        'MNEMOSYNE_RERANKER_URL = "http://127.0.0.1:8766/rerank"\n\n'
        '[hooks.state."test"]\ntrusted_hash = "sha256:abc"\n',
        encoding="utf-8",
    )
    claude_json = tmp_path / "claude.json"
    claude_json.write_text(
        json.dumps(
            {
                "unrelated": {"keep": True},
                "mcpServers": {
                    "mnemosyne": {
                        "command": "py",
                        "env": {
                            "MNEMOSYNE_AGENT_ID": "claude",
                            "MNEMOSYNE_EMBEDDING_URL": "https://openrouter.ai/api/v1/embeddings",
                            "MNEMOSYNE_EMBEDDING_MODEL": "qwen/qwen3-embedding-8b",
                            "MNEMOSYNE_EMBEDDING_DIMS": "4096",
                        },
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    ag_json = tmp_path / "mcp_config.json"
    ag_json.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "memory": {
                        "command": "py",
                        "env": {
                            "MNEMOSYNE_AGENT_ID": "antigravity",
                            "MNEMOSYNE_EMBEDDING_URL": "https://openrouter.ai/api/v1/embeddings",
                            "MNEMOSYNE_EMBEDDING_MODEL": "qwen/qwen3-embedding-8b",
                            "MNEMOSYNE_EMBEDDING_DIMS": "4096",
                        },
                    }
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    state_dir = tmp_path / "state"
    providers_py = tmp_path / "providers/venv/bin/python"
    manifest = installer.install(
        dest,
        tmp_path / "bak",
        embedding_mode="local",
        embedding_model="BAAI/bge-small-en-v1.5",
        embedding_dims=384,
        confirm_vector_space_switch=True,
        install_launchagents_flag=True,
        launchd_dir=launchd_dir,
        state_dir=state_dir,
        providers_python=providers_py,
        update_host_configs_flag=True,
        codex_config=codex_toml,
        claude_config=claude_json,
        antigravity_config=ag_json,
    )
    assert "com.jake.mnemosyne-embedding.plist" in manifest["launchagents"]
    assert "com.jake.mnemosyne-recall.plist" in manifest["launchagents"]

    emb_plist = plistlib.loads((launchd_dir / "com.jake.mnemosyne-embedding.plist").read_bytes())
    assert emb_plist["ProgramArguments"][0] == str(providers_py)
    assert emb_plist["EnvironmentVariables"] == {"HF_HUB_OFFLINE": "1", "TOKENIZERS_PARALLELISM": "false"}
    assert "--model" in emb_plist["ProgramArguments"] and "BAAI/bge-small-en-v1.5" in emb_plist["ProgramArguments"]

    rec_plist = plistlib.loads(recall_plist.read_bytes())
    rec_env = rec_plist["EnvironmentVariables"]
    assert rec_env["MNEMOSYNE_EMBEDDING_PROVIDER"] == "local"
    assert rec_env["MNEMOSYNE_EMBEDDING_DIMS"] == "384"
    assert rec_env["MNEMOSYNE_AGENT_ID"] == "claude"
    assert "MNEMOSYNE_EMBEDDING_URL" not in rec_env
    assert "MNEMOSYNE_RECALL_EMBED_HEDGE_AFTER" not in rec_env

    parsed_toml = tomllib.loads(codex_toml.read_text())
    assert parsed_toml["model"] == "gpt-5"
    assert parsed_toml["hooks"]["state"]["test"]["trusted_hash"] == "sha256:abc"
    assert parsed_toml["mcp_servers"]["mnemosyne"]["env"]["MNEMOSYNE_EMBEDDING_PROVIDER"] == "local"
    assert parsed_toml["mcp_servers"]["mnemosyne"]["env"]["MNEMOSYNE_EMBEDDING_DIMS"] == "384"
    assert "MNEMOSYNE_EMBEDDING_URL" not in parsed_toml["mcp_servers"]["mnemosyne"]["env"]

    parsed_claude = json.loads(claude_json.read_text())
    assert parsed_claude["unrelated"] == {"keep": True}
    assert parsed_claude["mcpServers"]["mnemosyne"]["env"]["MNEMOSYNE_AGENT_ID"] == "claude"
    assert parsed_claude["mcpServers"]["mnemosyne"]["env"]["MNEMOSYNE_EMBEDDING_PROVIDER"] == "local"
    assert "MNEMOSYNE_EMBEDDING_URL" not in parsed_claude["mcpServers"]["mnemosyne"]["env"]

    parsed_ag = json.loads(ag_json.read_text())
    assert parsed_ag["mcpServers"]["memory"]["env"]["MNEMOSYNE_AGENT_ID"] == "antigravity"
    assert parsed_ag["mcpServers"]["memory"]["env"]["MNEMOSYNE_EMBEDDING_DIMS"] == "384"
    assert "MNEMOSYNE_EMBEDDING_URL" not in parsed_ag["mcpServers"]["memory"]["env"]


def test_install_reembed_flow_and_gate(tmp_path):
    installer = _load_install()
    emb = _load_emb()
    root = tmp_path / "mnemosyne"
    dest = root / "codex"
    dest.mkdir(parents=True)
    (dest / "reader.json").write_text('{"provider": "openrouter", "model": "haiku"}\n')
    (dest / "retrieval_config.py").write_text("OLD = 1\n")

    store = root / "codex-memory"
    engine = SqliteEngine(store)
    seed_evidence(engine, "personal", "jake", "Main evidence", embedding=[1.0, 0.0, 0.0, 0.0], branch="main")
    engine.branch("gbrain-history", frm="main", tenant_id="personal")
    engine.append_evidence(
        Evidence(
            tenant_id="personal",
            user_id="jake",
            actor="import",
            source_type="gbrain_fact",
            content="History evidence",
            embedding=[1.0, 0.0, 0.0, 0.0],
            branch="gbrain-history",
        ),
        branch="gbrain-history",
    )
    engine.close()

    with pytest.raises(ValueError, match="confirm_vector_space_switch"):
        installer.install(dest, tmp_path / "bak_fail", reembed=True, store_path=store)

    provider = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384)
    manifest = installer.install(
        dest,
        tmp_path / "bak_ok",
        embedding_mode="local",
        embedding_model="BAAI/bge-small-en-v1.5",
        embedding_dims=384,
        confirm_vector_space_switch=True,
        state_dir=tmp_path / "state",
        reembed=True,
        store_path=store,
        reembed_provider=provider,
    )
    assert manifest["reembed"]["after_space"]["dimensions"] == [384]
    assert (tmp_path / "bak_ok/personal.db.bak").is_file()

    verify_engine = SqliteEngine(store)
    try:
        assert inspect_store_vector_space(verify_engine, "personal", branch="ALL")["dimensions"] == [384]
    finally:
        verify_engine.close()


def test_install_reembed_openrouter_uses_openrouter_provider(tmp_path, monkeypatch):
    installer = _load_install()
    emb = _load_emb()
    root = tmp_path / "mnemosyne"
    dest = root / "codex"
    dest.mkdir(parents=True)
    (dest / "reader.json").write_text('{"provider": "openrouter", "model": "haiku"}\n')
    (dest / "retrieval_config.py").write_text("OLD = 1\n")

    store = root / "codex-memory"
    engine = SqliteEngine(store)
    seed_evidence(engine, "personal", "jake", "Main evidence", embedding=[1.0, 0.0, 0.0, 0.0], branch="main")
    engine.close()

    calls = []

    def fake_build_openrouter_mrl_provider(*, api_key, dims, model, tenant_id="personal", **_kwargs):
        calls.append({"api_key": api_key, "dims": dims, "model": model, "tenant_id": tenant_id})
        return emb.DeterministicTestBackend(model, dims), object()

    import mnemosyne.hosts.query_embedding as qe

    monkeypatch.setattr(qe, "build_openrouter_mrl_provider", fake_build_openrouter_mrl_provider)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-openrouter")

    manifest = installer.install(
        dest,
        tmp_path / "bak_or",
        embedding_mode="openrouter-1024",
        confirm_vector_space_switch=True,
        reembed=True,
        store_path=store,
    )
    assert calls == [
        {
            "api_key": "sk-test-openrouter",
            "dims": 1024,
            "model": "qwen/qwen3-embedding-8b",
            "tenant_id": "personal",
        }
    ]
    assert manifest["reembed"]["after_space"]["dimensions"] == [1024]
    assert "qwen/qwen3-embedding-8b" in (dest / "retrieval_config.py").read_text()


@pytest.mark.parametrize(("mode", "model", "dims"), [
    ("openrouter", "qwen/qwen3-embedding-8b", 4096), ("local", "BAAI/bge-small-en-v1.5", 384),
])
def test_keep_reembedding_obeys_the_installed_provider(tmp_path, monkeypatch, mode, model, dims):
    installer, emb = _load_install(), _load_emb()
    dest = tmp_path / "codex"
    dest.mkdir()
    (dest / "reader.json").write_text("{}")
    config = emb.render_retrieval_config(mode=mode, model=model, dims=dims, root=tmp_path, state=tmp_path)
    (dest / "retrieval_config.py").write_text(config)
    if mode == "openrouter":
        (dest / "openrouter-api-key").write_text("test-only")
    store = tmp_path / "codex-memory"
    engine = SqliteEngine(store)
    cid = engine.append_evidence(Evidence(tenant_id="personal", user_id="jake", actor="user", source_type="chat",
                                          content="Keep the configured space.", embedding=[1.0, 0.0]))
    engine.close()
    backup = tmp_path / "backup"
    wrong = emb.DeterministicTestBackend("other-model", dims)
    with pytest.raises(ValueError, match="retained vector space"):
        installer.install(dest, backup, reembed=True, confirm_vector_space_switch=True, store_path=store,
                          reembed_provider=wrong)
    assert not backup.exists()
    engine = SqliteEngine(store)
    assert engine.get_evidence("personal", cid).embedding == [1.0, 0.0]
    engine.close()

    from mnemosyne.hosts.query_embedding import UnixSocketEmbeddingProvider
    from mnemosyne.retrieval import HttpEmbeddingProvider

    calls = []
    def embed_many(provider, texts):
        calls.append((provider.model, provider.dims))
        return [[1.0] + [0.0] * (provider.dims - 1) for text in texts]

    monkeypatch.setattr(HttpEmbeddingProvider if mode == "openrouter" else UnixSocketEmbeddingProvider,
                        "embed_many", embed_many)
    manifest = installer.install(dest, backup, reembed=True, confirm_vector_space_switch=True, store_path=store)
    assert calls and set(calls) == {(model, dims)}
    assert manifest["reembed"]["model"] == model and manifest["reembed"]["after_space"]["dimensions"] == [dims]
    assert (dest / "retrieval_config.py").read_text() == config


def test_keep_updates_local_services_and_clients_with_the_retained_space_and_socket(tmp_path, monkeypatch):
    dest = tmp_path / "codex"
    dest.mkdir()
    (dest / "reader.json").write_text("{}")
    model, dims = "Qwen/Qwen3-Embedding-0.6B", 1024
    socket = tmp_path / "retained-state" / "retained.sock"
    config = _load_emb().render_retrieval_config(mode="local", model=model, dims=dims, root=tmp_path, state=socket.parent)
    config = config.replace("SOCKET = STATE / 'embedding.sock'", "SOCKET = STATE / 'retained.sock'")
    (dest / "retrieval_config.py").write_text(config)
    monkeypatch.setenv("MNEMOSYNE_LOCAL_EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5")
    launchd = tmp_path / "LaunchAgents"
    launchd.mkdir()
    recall = launchd / "com.jake.mnemosyne-recall.plist"
    recall.write_bytes(plistlib.dumps({"Label": "com.jake.mnemosyne-recall", "EnvironmentVariables": {}}))
    clients = tmp_path / "antigravity.json"
    clients.write_text(json.dumps({"mcpServers": {"memory": {"command": "test", "env": {}}}}))
    _load_install().install(dest, tmp_path / "backup", install_launchagents_flag=True, update_host_configs_flag=True,
                            state_dir=tmp_path / "logs", launchd_dir=launchd, providers_python=tmp_path / "python",
                            codex_config=tmp_path / "absent.toml", claude_config=tmp_path / "absent.json",
                            antigravity_config=clients)
    args = plistlib.loads((launchd / "com.jake.mnemosyne-embedding.plist").read_bytes())["ProgramArguments"]
    assert all(args[args.index(flag)+1] == value for flag, value in
               (("--model", model), ("--dims", str(dims)), ("--socket", str(socket))))
    for env in (plistlib.loads(recall.read_bytes())["EnvironmentVariables"],
                json.loads(clients.read_text())["mcpServers"]["memory"]["env"]):
        assert (env["MNEMOSYNE_EMBEDDING_MODEL"], env["MNEMOSYNE_EMBEDDING_DIMS"],
                env["MNEMOSYNE_EMBEDDING_SOCKET"]) == (model, str(dims), str(socket))
    assert (dest / "retrieval_config.py").read_text() == config


def test_keep_remote_configuration_rejects_local_host_rewiring_before_writes(tmp_path):
    dest = tmp_path / "codex"
    dest.mkdir()
    (dest / "reader.json").write_text("{}")
    config = _load_emb().render_retrieval_config(mode="openrouter", root=tmp_path)
    (dest / "retrieval_config.py").write_text(config)
    with pytest.raises(ValueError, match="requires a local vector space"):
        _load_install().install(dest, tmp_path / "backup", install_launchagents_flag=True, launchd_dir=tmp_path / "daemons")
    assert not (tmp_path / "backup").exists()
    assert not (tmp_path / "daemons").exists()
    assert (dest / "retrieval_config.py").read_text() == config


def test_shared_host_updates_match_only_local_clients_and_are_repeatable(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    clients = {
        ".gemini/settings.json": "gemini-cli",
        ".gemini/config/mcp_config.json": "antigravity",
        "Library/Application Support/Claude/claude_desktop_config.json": "claude-desktop",
    }
    original = json.dumps({"mcpServers": {
        "mnemosyne": {"command": "py", "args": ["runtime.py"], "env": {"PATH": "keep"}, "trust": False},
        "other": {"command": "keep"},
    }, "other": True})
    for rel in clients:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(original)
    remote = tmp_path / ".claude.json"
    endpoint = '{"mcpServers":{"mnemosyne":{"url":"https://example.test/mcp"}}}'
    remote.write_text(endpoint)
    codex = tmp_path / ".codex/config.toml"
    codex.parent.mkdir()
    hosted = '[mcp_servers.mnemosyne]\nurl = "https://example.test/mcp"\n[mcp_servers.mnemosyne.env]\n'
    codex.write_text(hosted)
    plugin = tmp_path / ".gemini/config/plugins/mnemosyne/mcp_config.json"
    plugin.parent.mkdir(parents=True)
    plugin.touch()
    update = _load_install().update_host_configs
    changed = update(tmp_path / "backup")
    assert codex.read_text() == hosted
    assert set(changed) == {str(tmp_path / rel) for rel in clients}
    for rel, agent in clients.items():
        config = json.loads((tmp_path / rel).read_text())
        env = config["mcpServers"]["mnemosyne"].pop("env")
        assert env["MNEMOSYNE_AGENT_ID"] == agent and env["PATH"] == "keep"
        assert env["MNEMOSYNE_EMBEDDING_PROVIDER"] == "local"
        config["mcpServers"]["mnemosyne"]["env"] = {"PATH": "keep"}
        assert config == json.loads(original)
    copies = list((tmp_path / "backup/host-configs").iterdir())
    assert len(copies) == len(clients) and all(p.read_text() == original for p in copies)
    assert update(tmp_path / "again") == {}
    assert remote.read_text() == endpoint and plugin.read_bytes() == b""
