import json
import os
import stat
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from mnemosyne.client_catalog import CLIENTS, _clean_jsonc, client_recipe, install_client


COMMAND = sys.executable
ARGS = ["-m", "mnemosyne.owner_mcp", "--profile", "Memory profiles/archive 🪶", "--agent", "example"]
STANDARD = {"command": COMMAND, "args": ARGS}


@pytest.mark.parametrize("client,keys,entry", [
    ("codex", ("mcp_servers",), STANDARD),
    ("claude-code", ("mcpServers",), {**STANDARD, "type": "stdio"}),
    ("claude-desktop", ("mcpServers",), STANDARD),
    ("gemini-cli", ("mcpServers",), STANDARD),
    ("antigravity", ("mcpServers",), STANDARD),
    ("hermes", ("mcp_servers",), STANDARD),
    ("cursor", ("mcpServers",), STANDARD),
    ("openclaw", ("mcp", "servers"), {**STANDARD, "transport": "stdio"}),
    ("cline", ("mcpServers",), {**STANDARD, "type": "stdio"}),
    ("continue", ("mcpServers",), {**STANDARD, "type": "stdio"}),
    ("kiro", ("mcpServers",), STANDARD),
    ("devin", ("mcpServers",), STANDARD),
    ("windsurf", ("mcpServers",), STANDARD),
    ("copilot-cli", ("mcpServers",), {**STANDARD, "type": "local", "tools": ["*"]}),
    ("vscode", ("mcpServers",), {**STANDARD, "type": "local", "tools": ["*"]}),
    ("vscode-local", ("servers",), {**STANDARD, "type": "stdio"}),
    ("opencode", ("mcp", "servers"), {"command": [COMMAND, *ARGS], "type": "local"}),
    ("opencode-v1", ("mcp",), {"command": [COMMAND, *ARGS], "type": "local"}),
    ("zed", ("context_servers",), STANDARD),
    ("generic", ("mcpServers",), STANDARD),
])
def test_repeated_install_writes_host_schema_once(tmp_path, client, keys, entry):
    cfg = tmp_path / "personal config"
    assert install_client(client, COMMAND, ARGS, path=cfg)["status"] == "configured"
    first = cfg.read_bytes()
    if client == "codex":
        data = tomllib.loads(first.decode())
    elif client == "hermes":
        from ruamel.yaml import YAML
        data = YAML(typ="safe").load(first.decode())
    else:
        data = json.loads(first)
    for k in keys:
        data = data[k]
    assert data == {"mnemosyne": entry}
    assert install_client(client, COMMAND, ARGS, path=cfg)["status"] == "already-configured"
    assert cfg.read_bytes() == first


def test_paths_follow_client_profile_and_platform(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", r"C:\Users\Anaïs")
    monkeypatch.setenv("APPDATA", r"C:\Roaming Data")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/tmp/test-xdg")
    command = r"C:\Program Files\Memory\python.exe"
    win = client_recipe("claude-desktop", command, [r"D:\my data\one"], platform="Windows")
    assert win["path"] == r"C:\Roaming Data\Claude\claude_desktop_config.json"
    assert json.loads(win["snippet"])["mcpServers"]["mnemosyne"]["command"] == command
    mac = client_recipe("claude-desktop", "/usr/bin/python", [], platform="macOS")
    assert mac["path"].endswith("/Library/Application Support/Claude/claude_desktop_config.json")
    linux = client_recipe("claude-desktop", "/usr/bin/python", [], platform="linux")
    assert linux["path"] == "/tmp/test-xdg/Claude/claude_desktop_config.json"
    for client, env, filename in [
        ("codex", "CODEX_HOME", "config.toml"), ("hermes", "HERMES_HOME", "config.yaml"),
        ("claude-code", "CLAUDE_CONFIG_DIR", ".claude.json"), ("vscode", "COPILOT_HOME", "mcp-config.json"),
        ("gemini-cli", "GEMINI_CLI_HOME", ".gemini/settings.json"),
        ("continue", "CONTINUE_GLOBAL_DIR", "mcpServers/mnemosyne.json"),
    ]:
        monkeypatch.setenv(env, str(tmp_path))
        assert Path(client_recipe(client, COMMAND, [])["path"]) == tmp_path / filename
    assert CLIENTS["copilot-cli"].agent_id == CLIENTS["vscode"].agent_id
    assert client_recipe("copilot-cli", COMMAND, [])["path"] == client_recipe("vscode", COMMAND, [])["path"]


def test_jsonc_insert_preserves_unrelated_text_and_comments(tmp_path):
    cfg = tmp_path / "opencode.jsonc"
    content = '''{
  // mcp under a nested object
  "model": "https://test/abc/,}/* x */",
  "mcp": {
    "tools": ["literal,]",],
    "servers": {
      /* current host */
      "other": {"type": "local", "command": ["another","cmd"]},
    },
  },
}'''.replace('\n', '\r\n')
    cfg.write_bytes(b"\xef\xbb\xbf" + content.encode())
    install_client("opencode", COMMAND, ARGS, path=cfg)
    data = cfg.read_bytes()
    assert data.startswith(b"\xef\xbb\xbf")
    result = data.decode("utf-8-sig")
    assert "/* current host */" in result and "// mcp under a nested object" in result
    assert b'\r\n' in data and b'\n' not in data.replace(b'\r\n', b'')
    expected = json.loads(_clean_jsonc(content))
    new = json.loads(_clean_jsonc(result))
    assert new["mcp"]["servers"].pop("mnemosyne") == {"command": [COMMAND, *ARGS], "type": "local"}
    assert new == expected


def test_preserves_host_policy_and_refuses_to_replace_other_bindings(tmp_path):
    cfg = tmp_path / "settings.json"
    existing = {"mcpServers": {"mnemosyne": {**STANDARD, "autoApprove": [], "disabled": True}}}
    original = json.dumps(existing, indent=4).encode()
    cfg.write_bytes(original)
    assert install_client("kiro", COMMAND, ARGS, path=cfg)["status"] == "already-configured"
    with pytest.raises(ValueError, match="already has a different configuration"):
        install_client("kiro", COMMAND, ["--other-owner"], path=cfg)
    assert cfg.read_bytes() == original
    install_client("kiro", COMMAND, ARGS, path=cfg, name="second-owner")
    result = json.loads(cfg.read_bytes())
    assert result["mcpServers"]["mnemosyne"] == existing["mcpServers"]["mnemosyne"]
    assert result["mcpServers"]["second-owner"] == STANDARD


@pytest.mark.parametrize("content", [
    '{"mcpServers":null}', '{"mcpServers": []}', '[]', '{"mcpServers": {"mnemosyne": null}}',
    '{"mcpServers":{"x":{}, "x":{} } }', 'bad json', '{"x":// unexpected\n 1}',
])
def test_invalid_config_is_left_byte_for_byte_intact(tmp_path, content):
    cfg = tmp_path / "settings.json"
    cfg.write_text(content)
    with pytest.raises(ValueError):
        install_client("claude-desktop", COMMAND, ARGS, path=cfg)
    assert cfg.read_text() == content


def test_concurrent_clients_keep_all_entries_and_permissions(tmp_path):
    cfg = tmp_path / "settings.json"
    cfg.write_text('{"editor":{"theme":"plain"}}')
    cfg.chmod(0o640)
    names = [f"test-{index}" for index in range(8)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda name: install_client("cursor", COMMAND, ARGS, name=name, path=cfg), names))
    data = json.loads(cfg.read_text())
    assert set(data["mcpServers"]) == set(names)
    assert data["editor"] == {"theme": "plain"}
    if os.name == "posix":
        assert stat.S_IMODE(cfg.stat().st_mode) == 0o640


@pytest.mark.parametrize("client,original,kept", [
    ("codex", '# existing settings\nmodel = "trial"\n[mcp_servers.other]\ncommand = "other"\nargs = []\n',
     '# existing settings\nmodel = "trial"'),
    ("hermes", "# notes\nmodel:\n  default: local\nmcp_servers:\n  other:  # permitted tools\n    command: other\n",
     "# permitted tools"),
])
def test_existing_toml_or_yaml_settings_and_comments(tmp_path, client, original, kept):
    cfg = tmp_path / "config"
    cfg.write_text(original)
    install_client(client, COMMAND, ARGS, path=cfg)
    result = cfg.read_text()
    assert kept in result
    assert "other" in result
    with pytest.raises(ValueError, match="different configuration"):
        install_client(client, COMMAND, ["--different"], path=cfg)
    assert result == cfg.read_text()


def test_unknown_clients_relative_launchers_and_generic_path(tmp_path):
    with pytest.raises(ValueError, match="Unknown client"):
        client_recipe("something", COMMAND, ARGS)
    with pytest.raises(ValueError, match="absolute"):
        client_recipe("codex", "python", ARGS)
    with pytest.raises(ValueError, match="server name"):
        install_client("codex", COMMAND, [], name="a.b", path=tmp_path / "bad")
    with pytest.raises(ValueError, match="Specify"):
        install_client("generic", COMMAND, [])


@pytest.mark.parametrize("client,expected", [
    ("codex", {"url": "URL"}), ("claude-code", {"type": "http", "url": "URL"}),
    ("gemini-cli", {"httpUrl": "URL"}), ("hermes", {"url": "URL", "auth": "oauth"}),
    ("antigravity", {"serverUrl": "URL"}), ("opencode", {"type": "remote", "url": "URL"}),
    ("kiro", {"url": "URL"}), ("vscode-local", {"type": "http", "url": "URL"}),
    ("devin", {"transport": "http", "url": "URL"}), ("zed", {"url": "URL"}),
    ("vscode", {"type": "http", "tools": ["*"], "url": "URL"}),
    ("copilot-cli", {"type": "http", "tools": ["*"], "url": "URL"}),
    ("cursor", {"url": "URL"}), ("generic", {"type": "http", "url": "URL"}),
    ("cline", {"type": "streamableHttp", "url": "URL"}), ("continue", {"type": "http", "url": "URL"}),
    ("openclaw", {"transport": "streamable-http", "url": "URL", "auth": "oauth"}),
    ("opencode-v1", {"type": "remote", "url": "URL"}),
])
def test_remote_uses_native_transport_and_protects_existing_local_binding(tmp_path, client, expected):
    from mnemosyne.client_catalog import install_remote_client

    url = "https://memory.example.test/personal/mcp"
    cfg = tmp_path / "account"
    install_client(client, COMMAND, ARGS, path=cfg)
    original = cfg.read_bytes()
    with pytest.raises(ValueError, match="different configuration"):
        install_remote_client(client, url, path=cfg)
    assert cfg.read_bytes() == original
    assert install_remote_client(client, url, name="remote", path=cfg)["status"] == "configured"
    if client == "codex":
        data = tomllib.loads(cfg.read_text())
    elif client == "hermes":
        from ruamel.yaml import YAML
        data = YAML(typ="safe").load(cfg)
    else:
        data = json.loads(cfg.read_text())
    for k in CLIENTS[client].keys:
        data = data[k]
    assert data["remote"] == {k: (url if v == "URL" else v) for k, v in expected.items()}
    assert install_remote_client(client, url, name="remote", path=cfg)["status"] == "already-configured"


@pytest.mark.parametrize("client", ["chatgpt", "claude-web", "claude-desktop", "gemini", "gemini-enterprise", "grokbot"])
def test_hosted_accounts_have_interactive_instructions_and_no_disk_edits(tmp_path, client):
    from mnemosyne.client_catalog import install_remote_client, remote_client_recipe

    url = "https://memory.example.test/mcp"
    recipe = remote_client_recipe(client, url)
    assert recipe["url"] == url and recipe["path"] is None and recipe["method"] == "interactive"
    assert recipe["instructions"]
    with pytest.raises(ValueError):
        install_remote_client(client, url, path=tmp_path / "wrong")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("url", ["not a URL", "http://memory.example/mcp", "https://user:pass@host/mcp",
                                 "https://host/mcp?token=sensitive", "https://host/mcp#fragment",
                                 "https://host:bad/mcp", "https://host/white space", "https://"])
def test_remote_endpoint_validation(tmp_path, url):
    from mnemosyne.client_catalog import install_remote_client

    with pytest.raises(ValueError):
        install_remote_client("codex", url, path=tmp_path / "config")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("client", CLIENTS)
def test_all_catalog_entries_have_a_discoverable_local_recipe(client):
    recipe = client_recipe(client, COMMAND, ARGS)
    assert recipe["client"] == client
    assert recipe["path"] or client == "generic"
    assert recipe["snippet"] and recipe["source_url"] and recipe["instructions"]


def test_remote_catalog_is_fully_discoverable():
    from mnemosyne.client_catalog import REMOTE_CLIENTS, remote_client_recipe

    for client in REMOTE_CLIENTS:
        recipe = remote_client_recipe(client, "https://memory.example.test/mcp")
        assert recipe["client"] == client and recipe["source_url"] and recipe["instructions"]
        assert recipe["path"] or recipe["method"] == "interactive" or client == "generic"


@pytest.mark.parametrize("first,second", [("opencode-v1", "opencode"), ("opencode", "opencode-v1")])
def test_open_code_refuses_to_mix_releases(tmp_path, first, second):
    cfg = tmp_path / "settings"
    install_client(first, COMMAND, ARGS, path=cfg)
    before = cfg.read_bytes()
    with pytest.raises(ValueError, match="OpenCode v"):
        install_client(second, COMMAND, ARGS, name="another", path=cfg)
    assert cfg.read_bytes() == before


def test_matching_copilot_transport_preserves_narrower_tool_policy(tmp_path):
    cfg = tmp_path / "mcp.json"
    data = {"mcpServers": {"mnemosyne": {"type": "local", "command": COMMAND, "args": ARGS, "tools": ["search"]}}}
    cfg.write_text(json.dumps(data))
    assert install_client("vscode", COMMAND, ARGS, path=cfg)["status"] == "already-configured"
    assert json.loads(cfg.read_text()) == data


def test_ambiguous_transport_is_not_accepted_as_already_configured(tmp_path):
    cfg = tmp_path / "settings"
    cfg.write_text(json.dumps({"mcpServers": {"mnemosyne": {**STANDARD, "url": "https://other.test/mcp"}}}))
    with pytest.raises(ValueError, match="different configuration"):
        install_client("cursor", COMMAND, ARGS, path=cfg)
