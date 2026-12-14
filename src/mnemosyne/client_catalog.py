"""User-scoped MCP setup for local clients. Generated launchers use argv, never a shell."""
from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit

from ._file_lock import exclusive_file_lock


@dataclass(frozen=True)
class Client:
    name: str
    source_url: str
    agent_id: str
    keys: tuple[str, ...] = ("mcpServers",)
    format: str = "json"


_COPILOT = "https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-mcp-servers"
_VSCODE = "https://code.visualstudio.com/docs/agents/reference/mcp-configuration"

CLIENTS = {
    "codex": Client("Codex CLI, app and IDE", "https://developers.openai.com/codex/mcp/",
                    "codex", ("mcp_servers",), "toml"),
    "claude-code": Client("Claude Code", "https://code.claude.com/docs/en/mcp", "claude-code"),
    "claude-desktop": Client("Claude Desktop", "https://modelcontextprotocol.io/docs/develop/connect-local-servers",
                             "claude-desktop"),
    "gemini-cli": Client("Gemini CLI", "https://geminicli.com/docs/tools/mcp-server/", "gemini-cli"),
    "antigravity": Client("Google Antigravity CLI and IDE", "https://antigravity.google/docs/mcp", "antigravity"),
    "hermes": Client("Hermes Agent", "https://hermes-agent.nousresearch.com/docs/reference/mcp-config-reference",
                     "hermes", ("mcp_servers",), "yaml"),
    "cursor": Client("Cursor", "https://prod.cursor.com/help/customization/mcp", "cursor"),
    "cline": Client("Cline CLI and IDE settings", "https://github.com/cline/cline/blob/main/docs/mcp/mcp-overview.mdx",
                    "cline"),
    "continue": Client("Continue Agent", "https://docs.continue.dev/customize/deep-dives/mcp", "continue"),
    "openclaw": Client("OpenClaw Gateway", "https://docs.openclaw.ai/tools/mcp", "openclaw", ("mcp", "servers")),
    "kiro": Client("Kiro CLI and IDE", "https://kiro.dev/docs/mcp/configuration/", "kiro"),
    "devin": Client("Devin CLI and Devin Local", "https://docs.devin.ai/cli/extensibility/mcp/configuration",
                    "devin"),
    "windsurf": Client("Windsurf (legacy Cascade)", _VSCODE, "windsurf"),
    "copilot-cli": Client("GitHub Copilot CLI", _COPILOT, "copilot-cli"),
    "vscode": Client("VS Code with the Copilot harness", _VSCODE, "copilot-cli"),
    "vscode-local": Client("VS Code with the Local harness", _VSCODE, "vscode-local", ("servers",)),
    "opencode": Client("OpenCode v2", "https://opencode.ai/docs/mcp-servers/", "opencode", ("mcp", "servers")),
    "opencode-v1": Client("OpenCode v1", "https://github.com/anomalyco/opencode/blob/v1.2.0/packages/web/src/content/docs/mcp-servers.mdx",
                          "opencode", ("mcp",)),
    "zed": Client("Zed Agent", "https://zed.dev/docs/ai/mcp", "zed", ("context_servers",)),
    "generic": Client("Other MCP stdio client", "https://modelcontextprotocol.io/docs/develop/connect-local-servers",
                      "generic"),
}

_CLAUDE_CONNECTORS = "https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp"
_OAUTH_GUIDE = "docs/hosted-clients.md#authorize-automatically-registered-clients"
_CLAUDE_SETUP = ("Open Customize → Connectors, select + and add a custom connector. "
                 "Enter the HTTPS URL and authorize it with the memory owner's account. "
                 "If the issuer pre-registered Claude, choose Use your own OAuth client. Enable the connector in chat.")
_HOSTED = {
    "chatgpt": (
        "ChatGPT", "https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt",
        "In Plugins, choose + → Add custom MCP server, enter the HTTPS URL, select OAuth, and install. "
        "In the older settings UI, use Settings → Apps → Create. Invoke the app by name in chat. "
        "Pro supports reads. Writing requires an eligible Business, Enterprise or Edu workspace with writes enabled.",
    ),
    "claude-web": ("Claude web", _CLAUDE_CONNECTORS, _CLAUDE_SETUP),
    "grokbot": (
        "Grok Bot", "https://docs.grok.com/grok-bot/computer-and-apps",
        "Open Connect apps and add a custom connector. Choose Remote HTTPS, name it Mnemosyne, "
        "enter the hosted MCP URL and sign in with OAuth. Use the same memory account on each client. "
        "A command connector runs on the bot's cloud computer and cannot open a database on your Mac.",
    ),
    "claude-desktop": ("Claude Desktop remote connectors", _CLAUDE_CONNECTORS, _CLAUDE_SETUP),
    "gemini": (
        "Gemini Apps", "https://support.google.com/gemini/answer/17209137",
        "On Gemini web, open Settings → Connected Apps (sometimes under Personal Intelligence) → Add a custom app. "
        "Enter the HTTPS URL, use Advanced features for pre-registered OAuth credentials, and sign in. "
        "Google lists personal accounts in the US, age 18+, English, and activity history enabled; "
        "after setup the app works on web and mobile.",
    ),
    "gemini-enterprise": (
        "Gemini Enterprise", "https://docs.cloud.google.com/gemini/enterprise/docs/connectors/custom-mcp-server/set-up-custom-mcp-server",
        "In Gemini Enterprise create a custom MCP server data store. Enter the HTTPS URL, configure the "
        "issuer's authorization and token endpoints, registered OAuth client credentials and memory scopes, "
        "and connect the data store to the app.",
    ),
}
# Cascade's remote authentication contract is not used by this installer. Devin Local has a documented one.
REMOTE_CLIENTS = {k: v for k, v in CLIENTS.items() if k != "windsurf"}
REMOTE_CLIENTS.update({k: Client(label, url, k) for k, (label, url, _) in _HOSTED.items()})
REMOTE_CLIENTS["generic"] = Client("Other Streamable HTTP MCP client", CLIENTS["generic"].source_url, "generic")


def _platform(value: str | None) -> str:
    canonical = {"macos": "darwin", "mac": "darwin", "windows": "win32", "linux": "linux",
                 "darwin": "darwin", "win32": "win32"}
    value = (value or sys.platform).lower()
    if value not in canonical:
        raise ValueError(f"Unknown platform {value!r}. Choose macOS, Windows, or Linux.")
    return canonical[value]


def _config_path(client: str, platform: str) -> PurePath | None:
    path = PureWindowsPath if platform == "win32" else PurePosixPath
    home = path(os.environ.get("USERPROFILE") or Path.home()) if platform == "win32" else path(Path.home())
    xdg = path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    appdata = path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
    if platform == "darwin":
        app_config = home / "Library" / "Application Support"
    elif platform == "win32":
        app_config = appdata
    else:
        app_config = xdg
    paths = {
        "codex": path(os.environ.get("CODEX_HOME") or home / ".codex") / "config.toml",
        "claude-code": path(os.environ.get("CLAUDE_CONFIG_DIR") or home) / ".claude.json",
        "claude-desktop": app_config / "Claude" / "claude_desktop_config.json",
        "gemini-cli": path(os.environ.get("GEMINI_CLI_HOME") or home) / ".gemini" / "settings.json",
        "antigravity": home / ".gemini" / "config" / "mcp_config.json",
        "hermes": path(os.environ.get("HERMES_HOME") or home / ".hermes") / "config.yaml",
        "cursor": home / ".cursor" / "mcp.json",
        "cline": path(os.environ.get("CLINE_MCP_SETTINGS_PATH") or
                      path(os.environ.get("CLINE_DIR") or home / ".cline") / "data/settings/cline_mcp_settings.json"),
        "continue": path(os.environ.get("CONTINUE_GLOBAL_DIR") or home / ".continue") / "mcpServers/mnemosyne.json",
        "openclaw": path(os.environ.get("OPENCLAW_CONFIG_PATH") or
                         path(os.environ.get("OPENCLAW_STATE_DIR") or home / ".openclaw") / "openclaw.json"),
        "kiro": home / ".kiro" / "settings" / "mcp.json",
        "devin": (appdata if platform == "win32" else xdg) / "devin" / "mcp_config.json",
        "windsurf": home / ".codeium" / "windsurf" / "mcp_config.json",
        "copilot-cli": path(os.environ.get("COPILOT_HOME") or home / ".copilot") / "mcp-config.json",
        "vscode-local": app_config / "Code" / "User" / "mcp.json",
        "opencode": xdg / "opencode" / "opencode.json",
        "zed": (appdata / "Zed" if platform == "win32" else xdg / "zed") / "settings.json",
    }
    if client == "zed" and platform == "darwin":
        return home / ".config" / "zed" / "settings.json"
    if CLIENTS[client].agent_id == "opencode" and sys.platform == platform:
        if custom := os.environ.get("OPENCODE_CONFIG"):
            return path(custom)
        jsonc = paths["opencode"].with_suffix(".jsonc")
        if Path(jsonc).exists():
            return jsonc
    return paths.get(CLIENTS[client].agent_id)


def _nested(keys: tuple[str, ...], value: dict) -> dict:
    for key in reversed(keys):
        value = {key: value}
    return value


def _validate_client(catalog: dict, client: str, name: str) -> None:
    if client not in catalog:
        raise ValueError(f"Unknown client {client!r}. Choose one of {', '.join(catalog)}.")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", name):
        raise ValueError("Use letters, digits, underscores, or hyphens in the MCP server name.")


def client_recipe(client: str, command: str, args: list[str], *, name: str = "mnemosyne",
                  platform: str | None = None) -> dict:
    """Return the vendor's configuration fragment and the active user's configuration path."""
    _validate_client(CLIENTS, client, name)
    platform = _platform(platform)
    path_type = PureWindowsPath if platform == "win32" else PurePosixPath
    if not isinstance(command, str) or not path_type(command).is_absolute():
        raise ValueError("The MCP server executable must have an absolute path on the target platform.")
    if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
        raise ValueError("Supply the MCP server arguments as a list of strings.")
    if any("\0" in arg for arg in [command, *args]):
        raise ValueError("MCP launch arguments may not contain a NUL byte.")

    descriptor = CLIENTS[client]
    entry = {"command": command, "args": list(args)}
    if descriptor.agent_id == "copilot-cli":
        entry.update(type="local", tools=["*"])
    elif client in {"claude-code", "vscode-local", "cline", "continue"}:
        entry["type"] = "stdio"
    elif descriptor.agent_id == "opencode":
        entry = {"type": "local", "command": [command, *args]}
    elif client == "openclaw":
        entry["transport"] = "stdio"
    recipe = _recipe(client, entry, name, platform)
    if client == "cline":
        recipe["instructions"] = ("The default path is for Cline CLI. For an IDE, open Cline → MCP Servers → "
                                  "Configure → Configure MCP Servers, then pass that file to --config.")
    elif client == "openclaw":
        recipe["instructions"] = ("Use a personal gateway whose agents may access this owner's memory, "
                                  "its settings file, and an executable reachable on its host. "
                                  "Run openclaw mcp doctor " + name + " --probe to check it.")
    elif client in HOOK_CLIENTS:
        recipe["instructions"] += (" Add --hooks for automatic memory: recall before each prompt and capture after "
                                   "each reply (UserPromptSubmit and Stop hooks in " + str(hook_settings_path(client))
                                   + "); 'mneme profile disconnect " + client + "' removes them.")
    return recipe


HOOK_CLIENTS = ("claude-code", "codex")


def hook_settings_path(client: str) -> Path:
    """Where the client reads user-level lifecycle hooks."""
    if client == "codex":
        return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "hooks.json"
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"


def _hook_profile(hook, client: str) -> Path | None:
    """--profile of a `mnemosyne.profile_cli hook <client>` command entry, else None."""
    try:
        argv = shlex.split(hook.get("command", "")) if isinstance(hook, dict) else []
    except (ValueError, AttributeError):
        return None
    if not any(argv[i:i + 3] == ["mnemosyne.profile_cli", "hook", client] for i in range(len(argv))):
        return None
    profile = dict(zip(argv, argv[1:])).get("--profile")
    return Path(profile).resolve() if profile else None


def update_hooks(client: str, profile: Path, command: str | None, *, path: Path | None = None) -> dict:
    """Install (command) or remove (None) this profile's memory hooks. Other hooks stay; the file is backed up
    before it changes. A hook for another profile is refused: two would inject two memories into each prompt."""
    from mnemosyne.hosts.profile_hooks import EVENTS
    from mnemosyne.storage import _atomic_write_bytes

    destination = Path(path or hook_settings_path(client)).expanduser().resolve()
    profile = profile.resolve()
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with exclusive_file_lock(destination.with_name(destination.name + ".mnemosyne.lock"), timeout=10):
        original = destination.read_text(encoding="utf-8-sig") if destination.is_file() else ""
        data = json.loads(original) if original.strip() else {}
        hooks = data.get("hooks", {}) if isinstance(data, dict) else None
        if not isinstance(hooks, dict) or not all(isinstance(groups, list) for groups in hooks.values()):
            raise ValueError(f"{destination} must hold a JSON object whose hooks map events to lists.")
        current = json.loads(json.dumps(hooks))
        for event, timeout in EVENTS.items():
            desired = {"type": "command", "command": command, "timeout": timeout} if command is not None else None
            groups, found = [], False
            for group in hooks.get(event, []):
                inner = group.get("hooks") if isinstance(group, dict) else None
                if not isinstance(inner, list):
                    groups.append(group)
                    continue
                kept = []
                for hook in inner:
                    other = _hook_profile(hook, client)
                    if desired and other is not None and other != profile:
                        raise ValueError(f"{destination} already has Mnemosyne hooks for {other}. Run "
                                         f"'mneme profile disconnect {client} --profile {other}' first.")
                    if other != profile or (hook == desired and not found):
                        found = found or other == profile
                        kept.append(hook)
                if kept or not inner:
                    groups.append({**group, "hooks": kept})
            if desired and not found:
                groups.append({"hooks": [desired]})
            if groups:
                hooks[event] = groups
            else:
                hooks.pop(event, None)
        status = "already-configured" if command is not None else "not-configured"
        if hooks != current:
            data["hooks"] = hooks
            if destination.is_file():
                shutil.copy2(destination, destination.with_name(destination.name + ".mnemosyne-backup"))
            _atomic_write_bytes(destination, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
            status = "configured" if command is not None else "removed"
    result = {"client": client, "hooks_path": str(destination), "hooks_status": status}
    if client == "codex" and command is not None:
        result["features"] = _enable_codex_hooks(destination.with_name("config.toml"))
        result["hooks_instructions"] = "Restart Codex and trust the Mnemosyne hooks when it asks."
    return result


def _enable_codex_hooks(config: Path) -> str:
    """Turn on Codex's hooks feature ([features] hooks = true); an explicit false is the user's choice."""
    with exclusive_file_lock(config.with_name(config.name + ".mnemosyne.lock"), timeout=10):
        source = config.read_text(encoding="utf-8") if config.is_file() else ""
        features = tomllib.loads(source).get("features", {})
        if isinstance(features, dict) and features.get("hooks") is True:
            return "already-enabled"
        if isinstance(features, dict) and "hooks" in features:
            raise ValueError(f"Codex hooks are turned off in {config}. Set hooks = true under [features].")
        header = re.search(r"^\[features\][ \t]*(?:#.*)?$", source, re.M)
        if header:
            updated = source[:header.end()] + "\nhooks = true" + source[header.end():]
        elif "features" not in tomllib.loads(source):
            updated = source + ("\n" if source and not source.endswith("\n") else "") + "\n[features]\nhooks = true\n"
        else:
            updated = None
        if updated is None or tomllib.loads(updated).get("features", {}).get("hooks") is not True:
            raise ValueError(f"Add hooks = true under [features] in {config} to let Codex run hooks.")
        if config.is_file():
            shutil.copy2(config, config.with_name(config.name + ".mnemosyne-backup"))
        from mnemosyne.storage import _atomic_write_bytes

        _atomic_write_bytes(config, updated.encode("utf-8"))
    return "enabled"


def _recipe(client: str, entry: dict, name: str, platform: str) -> dict:
    descriptor = CLIENTS[client]
    config = _nested((*descriptor.keys, name), entry)
    values = {key: json.dumps(value, ensure_ascii=False) for key, value in entry.items()}
    if descriptor.format == "toml":
        snippet = f"[mcp_servers.{name}]\n" + "".join(f"{k} = {v}\n" for k, v in values.items())
    elif descriptor.format == "yaml":
        # JSON flow-style values are also valid YAML; quote names such as "yes".
        snippet = f"mcp_servers:\n  {json.dumps(name)}:\n" + "".join(f"    {k}: {v}\n" for k, v in values.items())
    else:
        snippet = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
    dest = _config_path(client, platform)
    return {
        "client": client, "source_url": descriptor.source_url, "method": descriptor.format,
        "path": str(dest) if dest else None, "config": config, "snippet": snippet,
        "instructions": ("Merge this entry into the client's configuration and reopen the client."
                         if dest else "Set the MCP stdio executable and argument list in your client's MCP settings."),
    }


def remote_client_recipe(client: str, url: str, *, name: str = "mnemosyne", platform: str | None = None) -> dict:
    """Onboard a remote OAuth client without creating a local profile or recording tokens."""
    _validate_client(REMOTE_CLIENTS, client, name)
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.password is not None
            or any(c in url for c in "?#\\") or any(c.isspace() or not c.isprintable() for c in url)):
        raise ValueError("Supply the HTTPS MCP endpoint without credentials, query parameters, or a fragment.")
    _ = parts.port  # urlsplit validates the port on access
    if client in _HOSTED:
        return {"client": client, "name": name, "method": "interactive", "path": None, "url": url,
                "source_url": REMOTE_CLIENTS[client].source_url, "oauth_registration_guide": _OAUTH_GUIDE,
                "instructions": _HOSTED[client][2]}
    field = {"gemini-cli": "httpUrl", "antigravity": "serverUrl"}.get(client, "url")
    entry = {field: url}
    agent = CLIENTS[client].agent_id
    if agent == "copilot-cli":
        entry.update(type="http", tools=["*"])
    elif client in {"claude-code", "vscode-local", "continue", "generic"}:
        entry["type"] = "http"
    elif client == "cline":
        entry["type"] = "streamableHttp"
    elif client == "hermes":
        entry["auth"] = "oauth"
    elif agent == "opencode":
        entry["type"] = "remote"
    elif client == "devin":
        entry["transport"] = "http"
    elif client == "openclaw":
        entry.update(transport="streamable-http", auth="oauth")
    recipe = _recipe(client, entry, name, _platform(platform))
    sign_in = {
        "codex": f"Run codex mcp login {name} --scopes memory:read,memory:write.",
        "claude-code": "Run /mcp in Claude Code, select the server, and authenticate.",
        "copilot-cli": f"Run /mcp auth {name} in Copilot CLI.",
        "devin": f"Run devin mcp login {name}.",
        "hermes": f"Run hermes mcp login {name}.",
        "opencode": f"Run opencode mcp auth {name}.",
        "opencode-v1": f"Run opencode mcp auth {name}.",
        "openclaw": (f"On your personal gateway run openclaw mcp login {name}. On a multi-user gateway "
                     "set oauth.identity to per-requester for authenticated senders before sign-in."),
        "cline": "Open MCP Servers in Cline and select Authorize OAuth. For the IDE, use its Configure MCP Servers file.",
    }
    recipe.update(url=url, oauth_registration_guide=_OAUTH_GUIDE,
                  instructions=sign_in.get(client, "Select the server in your client's MCP settings and sign in.")
                  + " Use the OAuth identity mapped to this memory owner.")
    return recipe


_STRING = r'"(?:[^"\\]|\\.)*"'
_JSONC_TOKENS = re.compile(_STRING + r"|//[^\r\n]*|/\*[\s\S]*?\*/")
_TRAILING_COMMAS = re.compile(_STRING + r"|,(?=\s*[}\]])")
_SPACE = re.compile(r"\s*")


def _clean_jsonc(source: str) -> str:
    # Preserve character offsets and strings (including URLs and comment-like text).
    masked = _JSONC_TOKENS.sub(lambda m: m[0] if m[0][0] == '"' else " " * len(m[0]), source)
    return _TRAILING_COMMAS.sub(lambda m: m[0] if m[0][0] == '"' else " ", masked)


def _distinct_keys(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Configuration contains duplicate keys. Resolve them before installing.")
        result[key] = value
    return result


def _launcher_target(entry) -> tuple[str | None, str | None] | None:
    """(--profile, --agent) of a `mnemosyne.profile_cli serve` launcher entry, else None."""
    if not isinstance(entry, dict):
        return None
    argv = entry["command"][1:] if isinstance(entry.get("command"), list) else entry.get("args")
    if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
        return None
    if not any(argv[i:i + 2] == ["mnemosyne.profile_cli", "serve"] for i in range(len(argv))):
        return None
    values = dict(zip(argv, argv[1:]))
    return values.get("--profile"), values.get("--agent")


def _same_launcher(actual, desired) -> bool:
    """Both are profile launchers for the same profile file and writer label."""
    old, new = _launcher_target(actual), _launcher_target(desired)
    return bool(old and new and old[0] and new[0] and old[1] == new[1]
                and Path(old[0]).resolve() == Path(new[0]).resolve())


def _transport(actual: dict, desired: dict) -> dict:
    """The existing entry with only its launch fields updated; host policy keys stay."""
    return {**actual, **{key: value for key, value in desired.items() if key in ("command", "args")}}


def _check_entry(entries: dict, name: str, desired: dict) -> bool | str:
    """Return True when already present, "replace" for our own launcher of the same profile and agent
    (a moved installation). Additional host policies stay in force."""
    if not isinstance(entries, dict):
        raise ValueError("The existing MCP server configuration must be an object.")
    if name not in entries:
        return False
    actual = entries[name]
    transport_fields = {"command", "url", "httpUrl", "serverUrl"}
    if (isinstance(actual, dict) and transport_fields.intersection(actual) == transport_fields.intersection(desired)
            and all(actual.get(k) == v for k, v in desired.items() if k != "tools")):
        return True
    if _same_launcher(actual, desired):
        return "replace"
    raise ValueError(f"An MCP server named {name!r} already has a different configuration. "
                     "Keep it and choose another server name, or update it in the client.")


def _json_insert(source: str, client: str, name: str, desired: dict) -> str:
    """Insert one member without reserializing existing settings, comments, or credentials."""
    descriptor = CLIENTS[client]
    keys = descriptor.keys
    jsonc = client in {"vscode-local", "opencode", "opencode-v1", "openclaw", "continue",
                       "zed", "gemini-cli", "cursor"}
    clean = _clean_jsonc(source) if jsonc else source
    if not clean.strip():
        return source + "\n" + json.dumps(_nested((*keys, name), desired), indent=2, ensure_ascii=False) + "\n"
    decoder = json.JSONDecoder(object_pairs_hook=_distinct_keys)
    current = decoder.decode(clean)
    if descriptor.agent_id == "opencode" and isinstance(current, dict) and isinstance(current.get("mcp"), dict):
        section = current["mcp"]
        legacy = any(isinstance(item, dict) and item.get("type") in ("local", "remote") for item in section.values())
        if client == "opencode" and legacy:
            raise ValueError("This file defines OpenCode v1 servers. Connect with the opencode-v1 client.")
        if client == "opencode-v1" and "servers" in section and not legacy:
            raise ValueError("This file defines OpenCode v2 servers. Connect with the opencode client.")
    offset = _SPACE.match(clean).end()
    depth = 0
    for key in keys:
        if not isinstance(current, dict):
            raise ValueError("The existing MCP server configuration must be an object.")
        if key not in current:
            break
        # Find this member in the already validated object, skipping entire native JSON values.
        start = offset + 1
        while True:
            start = _SPACE.match(clean, start).end()
            member, end = decoder.raw_decode(clean, start)
            offset = _SPACE.match(clean, clean.index(":", end) + 1).end()
            if member == key:
                break
            _, end = decoder.raw_decode(clean, offset)
            start = clean.index(",", end) + 1
        current = current[key]
        depth += 1
    present = depth == len(keys) and _check_entry(current, name, desired)
    if present is True:
        return source
    newline = "\r\n" if "\r\n" in source else "\n"
    if present == "replace":
        # Find the named member's value span and splice in the updated entry.
        start = offset + 1
        while True:
            start = _SPACE.match(clean, start).end()
            member, end = decoder.raw_decode(clean, start)
            value = _SPACE.match(clean, clean.index(":", end) + 1).end()
            _, stop = decoder.raw_decode(clean, value)
            if member == name:
                break
            start = clean.index(",", stop) + 1
        text = json.dumps(_transport(current[name], desired), indent=2, ensure_ascii=False)
        result = source[:value] + text.replace("\n", newline + "  " * (depth + 1)) + source[stop:]
        decoder.decode(_clean_jsonc(result) if jsonc else result)
        return result
    addition = _nested((*keys[depth:], name), desired)
    indent = "  " * depth
    lines = json.dumps(addition, indent=2, ensure_ascii=False).splitlines()[1:-1]
    fragment = newline + newline.join(indent + line for line in lines)
    if current:
        fragment += ","
    tail = source[offset + 1:]
    if not tail.startswith(("\r", "\n")):
        fragment += newline + indent
    result = source[:offset + 1] + fragment + tail
    decoder.decode(_clean_jsonc(result) if jsonc else result)
    return result


def _yaml_insert(source: str, name: str, desired: dict, snippet: str) -> str:
    try:
        from ruamel.yaml import YAML, YAMLError
    except ImportError as exc:
        raise ValueError("Install the Mnemosyne mcp extra to merge Hermes YAML, or add the setup snippet manually.") from exc
    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    try:
        data = yaml.load(source)
        if data is None and all(not line.strip() or line.lstrip().startswith("#") for line in source.splitlines()):
            return source + ("\n" if source and not source.endswith("\n") else "") + snippet
        if not isinstance(data, dict):
            raise ValueError("The Hermes configuration must contain a YAML mapping.")
        servers = data.setdefault("mcp_servers", {})
        present = _check_entry(servers, name, desired)
        if present is True:
            return source
        inherited = "mcp_servers" not in dict(data.non_merged_items())
        if inherited or getattr(getattr(servers, "anchor", None), "value", None):
            raise ValueError("The Hermes mcp_servers mapping uses a YAML alias. Add the setup snippet manually.")
        if present == "replace":
            servers[name].update(_transport(servers[name], desired))
        else:
            servers[name] = desired
        output = io.StringIO()
        yaml.dump(data, output)
        return output.getvalue()
    except YAMLError as exc:
        raise ValueError("Unable to parse the Hermes YAML configuration. Check its syntax before installing.") from exc


def _toml_replace(source: str, name: str, merged: dict) -> str:
    """Rewrite single-line command/args keys of a standard [mcp_servers.<name>] table; refuse other layouts."""
    header = re.compile(rf'^\[mcp_servers\.(?:{re.escape(name)}|"{re.escape(name)}")\][ \t]*(?:#.*)?$', re.M)
    if match := header.search(source):
        following = re.compile(r"^[ \t]*\[", re.M).search(source, match.end())
        stop = following.start() if following else len(source)
        body = source[match.end():stop]
        for key in ("command", "args"):
            line = f"{key} = {json.dumps(merged[key], ensure_ascii=False)}"
            body = re.sub(rf"^{key}[ \t]*=.*$", lambda _, line=line: line, body, count=1, flags=re.M)
        updated = source[:match.end()] + body + source[stop:]
        try:
            if tomllib.loads(updated)["mcp_servers"][name] == merged:
                return updated
        except (tomllib.TOMLDecodeError, KeyError):
            pass
    raise ValueError(f"The MCP server named {name!r} uses a layout this installer cannot update. "
                     "Update its command and args in the client.")


def _entries(client: str, source: str) -> dict:
    """The client's MCP server entries parsed from its settings text."""
    descriptor = CLIENTS[client]
    if descriptor.format == "toml":
        data = tomllib.loads(source)
    elif descriptor.format == "yaml":
        from ruamel.yaml import YAML

        data = YAML(typ="safe").load(source)
    else:
        data = json.loads(_clean_jsonc(source)) if source.strip() else {}
    for key in descriptor.keys:
        data = data.get(key) if isinstance(data, dict) else None
    return data if isinstance(data, dict) else {}


def registered_agent(client: str, profile: Path, *, name: str = "mnemosyne", path: Path | None = None) -> str | None:
    """--agent of this client's own launcher for the same profile, so reconnecting keeps the writer label."""
    destination = path or _config_path(client, _platform(None))
    try:
        target = _launcher_target(_entries(client, Path(destination).expanduser().read_text(encoding="utf-8-sig")).get(name))
    except Exception:  # missing or unreadable settings: the installer reports them
        return None
    if target and target[0] and Path(target[0]).resolve() == profile.resolve():
        return target[1]
    return None


def registrations(platform: str | None = None) -> list[dict]:
    """Profile launchers in each client's default settings file. Custom --config files are not discovered."""
    platform = _platform(platform)
    found, seen = [], set()
    for client, descriptor in CLIENTS.items():
        destination = _config_path(client, platform)
        if destination is None or (destination, descriptor.keys) in seen or not Path(destination).is_file():
            continue
        seen.add((destination, descriptor.keys))
        try:
            entries = _entries(client, Path(destination).read_text(encoding="utf-8-sig"))
        except Exception:  # a diagnostic must report, not crash on, a broken or YAML-without-ruamel file
            found.append({"client": client, "path": str(destination), "status": "unreadable"})
            continue
        for name, entry in entries.items():
            if target := _launcher_target(entry):
                command = entry["command"][0] if isinstance(entry.get("command"), list) else entry.get("command")
                found.append({"client": client, "path": str(destination), "name": name, "command": command,
                              "profile": target[0], "agent": target[1]})
    return found


def install_client(client: str, command: str, args: list[str], *, name: str = "mnemosyne",
                   path: Path | None = None) -> dict:
    """Merge one server into a native configuration. A different existing binding is never replaced;
    our own launcher for the same profile and agent gets the new command and args."""
    recipe = client_recipe(client, command, args, name=name)
    return _install_recipe(recipe, name, path)


def install_remote_client(client: str, url: str, *, name: str = "mnemosyne", path: Path | None = None) -> dict:
    recipe = remote_client_recipe(client, url, name=name)
    if recipe["method"] == "interactive":
        raise ValueError(recipe["instructions"])
    return {**_install_recipe(recipe, name, path), "url": url, "instructions": recipe["instructions"],
            "oauth_registration_guide": recipe["oauth_registration_guide"]}


def _install_recipe(recipe: dict, name: str, path: Path | None) -> dict:
    client = recipe["client"]
    if path is None and recipe["path"] is None:
        raise ValueError("Specify the client's mcpServers JSON configuration path or use the generic setup recipe.")
    destination = Path(path or recipe["path"]).expanduser().resolve()
    descriptor = CLIENTS[client]
    desired = recipe["config"]
    for key in (*descriptor.keys, name):
        desired = desired[key]
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = destination.with_name(destination.name + ".mnemosyne.lock")
    with exclusive_file_lock(lock_path, timeout=10):
        try:
            original = destination.read_bytes()
            mode = stat.S_IMODE(destination.stat().st_mode)
        except FileNotFoundError:
            original, mode = None, 0o600
        source = (original or b"").decode("utf-8-sig")
        if descriptor.format == "yaml":
            updated = _yaml_insert(source, name, desired, recipe["snippet"])
        elif descriptor.format == "toml":
            data = tomllib.loads(source)
            updated = source
            present = _check_entry(data.get("mcp_servers", {}), name, desired)
            if present == "replace":
                updated = _toml_replace(source, name, _transport(data["mcp_servers"][name], desired))
            elif not present:
                updated = source + ("\n\n" if source else "") + recipe["snippet"]
                # Fail safely when inline TOML tables disallow adding a subtable.
                if tomllib.loads(updated)["mcp_servers"][name] != desired:
                    raise ValueError("Codex configuration did not accept the new server.")
        elif original is None or not source.strip():
            updated = recipe["snippet"]
        else:
            try:
                updated = _json_insert(source, client, name, desired)
            except json.JSONDecodeError as exc:
                if client == "openclaw":
                    raise ValueError("OpenClaw accepts full JSON5. Use Settings → MCP → Add server in the gateway "
                                     "with the transport fields from --preview, or use 'openclaw mcp add'.") from exc
                raise ValueError(f"Invalid {descriptor.format.upper()} configuration in {destination} "
                                 f"at line {exc.lineno}, column {exc.colno}.") from exc
        status = "already-configured"
        if updated != source:
            replaced = name in _entries(client, source)
            data = updated.encode("utf-8")
            if original and original.startswith(b"\xef\xbb\xbf"):
                data = b"\xef\xbb\xbf" + data
            fd, tmp = tempfile.mkstemp(dir=destination.parent)
            temp_path = Path(tmp)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                temp_path.chmod(mode)
                # Editors and host applications do not participate in our installer lock.
                if (destination.read_bytes() if destination.exists() else None) != original:
                    raise ValueError(f"{destination} changed during installation. Retry with the client closed.")
                if original is not None and sys.platform == "win32":
                    # ReplaceFileW carries the destination's ACL to the new file.
                    import ctypes
                    from ctypes import wintypes

                    replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
                    replace.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                        wintypes.LPVOID, wintypes.LPVOID)
                    replace.restype = wintypes.BOOL
                    if not replace(str(destination), str(temp_path), None, 0, None, None):
                        raise ctypes.WinError(ctypes.get_last_error())
                else:
                    os.replace(temp_path, destination)
            finally:
                temp_path.unlink(missing_ok=True)
            status = "updated" if replaced else "configured"
    return {"client": client, "path": str(destination), "status": status, "name": name}
