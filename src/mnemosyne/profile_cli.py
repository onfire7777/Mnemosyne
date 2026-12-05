"""Connect a shared personal memory profile to local and hosted agents."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import shlex
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from mnemosyne.client_catalog import (CLIENTS, HOOK_CLIENTS, client_recipe, hook_settings_path, install_client,
                                      registered_agent, registrations, update_hooks)
from mnemosyne._file_lock import exclusive_file_lock
from mnemosyne.shared_profile import SharedProfile, bind_sqlite_owner, default_profile_path, initialize_profile
from mnemosyne.storage import _atomic_write_bytes


DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"


def _retrieval(profile: SharedProfile) -> str:
    from mnemosyne.retrieval import EMBEDDING_SPACE_FILE

    try:
        space = json.loads((profile.store / EMBEDDING_SPACE_FILE).read_text(encoding="utf-8"))["space_id"]
    except (OSError, ValueError, KeyError, TypeError):
        return "keyword + hashing only; run 'mneme profile embeddings enable' for semantic recall"
    return f"keyword + semantic ({space})"


def _aware_datetime(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("use an ISO date or date-time, e.g. 2025-01-31") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.set_defaults(func=run)
    sub = parser.add_subparsers(dest="profile_command", required=True)
    init = sub.add_parser("init", help="Create or reuse a personal SQLite profile")
    init.add_argument("--tenant", help="Memory tenant ID (default: personal)")
    init.add_argument("--user", help="Memory owner ID (default: owner)")
    init.add_argument("--store", type=Path, dest="profile_store", help="Absolute or relative SQLite directory")
    init.add_argument("--timezone", help="Owner's IANA timezone for dated reminders (default: this machine's zone)")
    show = sub.add_parser("show", help="Show the owner and absolute store location")
    clients = sub.add_parser("clients", help="List available client integrations")
    connect = sub.add_parser("connect", help="Register the local MCP server in a client's settings")
    connect.add_argument("client", help="Client ID from 'mneme profile clients'")
    connect.add_argument("--url", help="Public HTTPS MCP URL to connect to a hosted profile")
    connect.add_argument("--preview", action="store_true", help="Print the configuration without writing it")
    connect.add_argument("--config", type=Path, help="Target settings file for a particular account")
    connect.add_argument("--name", default="mnemosyne", help="Registration name in this client")
    connect.add_argument("--agent", help="Provenance label for this specific client/account")
    connect.add_argument("--hooks", action="store_true",
                         help="Also install automatic recall and capture hooks (claude-code, codex)")
    disconnect = sub.add_parser("disconnect", help="Remove this profile's automatic memory hooks from a client")
    disconnect.add_argument("client", choices=HOOK_CLIENTS)
    hook = sub.add_parser("hook", help="Run one client lifecycle hook (payload on stdin); installed by connect --hooks")
    hook.add_argument("client", choices=HOOK_CLIENTS)
    hook.add_argument("--agent", required=True)
    hook.add_argument("--report-use", dest="report", action="store_const", const="MemoryUse")
    hook.add_argument("--report-capabilities", dest="report", action="store_const", const="HostCapabilities")
    serve = sub.add_parser("serve", help="Run the local owner-scoped MCP server on stdio")
    serve.add_argument("--agent", required=True)
    call = sub.add_parser("call", help="Call a profile tool with a JSON argument object on stdin")
    call.add_argument("tool")
    call.add_argument("--agent", default="cli", help="Provenance label of the calling agent")
    doctor = sub.add_parser("doctor", help="Start a fresh client connection and verify memory search")
    maintain = sub.add_parser("maintain", help="Run one bounded maintenance tick (knowledge pages, expiry)")
    host = sub.add_parser("host", help="Serve this profile to OAuth-authenticated remote MCP apps")
    host.add_argument("--oauth-config", type=Path, required=True)
    host.add_argument("--port", type=int, default=8765, help="Listen on this loopback port behind HTTPS")
    config = sub.add_parser("host-config", help="Build an OAuth server configuration using this profile's owner")
    config.add_argument("--resource", required=True, help="Public HTTPS MCP endpoint")
    config.add_argument("--issuer", required=True, help="Issuer from your identity provider")
    config.add_argument("--jwks-url", required=True, help="Provider's HTTPS signing-key endpoint")
    config.add_argument("--subject", required=True, action="append", help="Authorized OAuth subject, repeatable")
    config.add_argument("--client", required=True, action="append", help="Registered CLIENT_ID=AGENT, repeatable")
    config.add_argument("--out", type=Path, help="Write a new configuration file (default: print JSON)")
    embeddings = sub.add_parser("embeddings", help="Turn local semantic (embedding) recall on or off")
    embeddings.add_argument("action", choices=["enable", "disable"])
    embeddings.add_argument("--model", default=DEFAULT_EMBEDDING_MODEL, help="fastembed text embedding model")
    embeddings.add_argument("--yes", action="store_true",
                            help="Consent to the one model download and a re-embed of every memory")
    backup = sub.add_parser("backup", help="Copy the whole memory store, consistently, while clients keep running")
    backup.add_argument("--to", type=Path, help="New backup directory (default: <data>/backups/<UTC stamp>)")
    restore = sub.add_parser("restore", help="Replace the memory store with a backup, keeping later erasures")
    restore.add_argument("backup", type=Path, help="Backup directory from 'mneme profile backup'")
    restore.add_argument("--skip-erasure-replay", action="store_true",
                         help="Restore even when the current store is unreadable, so later erasures cannot be re-applied")
    memory = sub.add_parser("memory", help="Export your facts as editable Markdown, or sync committed edits back")
    memory.add_argument("action", choices=["export", "sync"])
    memory.add_argument("--root", type=Path, required=True, help="Directory (in a git repository) for the files")
    memory.add_argument("--max-sensitivity", type=int, help="export: leave out facts more sensitive than this")
    memory.add_argument("--apply", action="store_true", help="sync: write the changes (default: dry run)")
    memory.add_argument("--allow-dirty", action="store_true", help="sync: ignore uncommitted edits instead of refusing")
    chat_import = sub.add_parser("import", help="Import a ChatGPT or Claude.ai data export (default: dry run)")
    chat_import.add_argument("path", type=Path, help="conversations.json, its export directory, or the export zip")
    chat_import.add_argument("--apply", action="store_true", help="Capture the new messages (default: dry run)")
    chat_import.add_argument("--since", type=_aware_datetime,
                             help="Only messages at or after this ISO date/time (UTC when no offset is given)")
    for child in (init, show, clients, connect, disconnect, hook, serve, call, doctor, maintain, host, config,
                  embeddings, backup, restore, memory, chat_import):
        child.add_argument("--profile", type=Path, help="Path to the shared profile file")


def _profile_tick(profile: SharedProfile) -> dict:
    """One tick on a private engine, so it never shares the request engine's connection."""
    from mnemosyne.hosts.maintenance import run_profile_tick
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = SqliteEngine(profile.store)
    try:
        return run_profile_tick(engine, profile.tenant_id, profile.user_id, profile.store / "maintenance")
    finally:
        engine.close()


def _maintenance_trigger(profile: SharedProfile, interval_seconds: float = 600.0):
    """After a capture, start one background tick when the last one is older than the interval."""
    marker = profile.store / "maintenance" / "last-tick"

    def trigger() -> None:
        try:
            if time.time() - marker.stat().st_mtime < interval_seconds:
                return
        except FileNotFoundError:
            pass
        marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        marker.touch()
        threading.Thread(target=_profile_tick, args=(profile,), daemon=True).start()

    return trigger


def launcher(path: Path, agent: str) -> tuple[str, list[str]]:
    # Resolving a venv's Python symlink would lose its installed packages.
    # -P: clients start servers in the session's project, whose files must not shadow imports.
    return os.path.abspath(sys.executable), ["-P", "-m", "mnemosyne.profile_cli", "serve",
                                             "--profile", str(path.resolve()), "--agent", agent]


def _hook_command(path: Path, client: str, agent: str) -> str:
    executable, argv = launcher(path, agent)
    return shlex.join([executable, *argv[:3], "hook", client, *argv[4:]])


async def _doctor(path: Path) -> dict:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    executable, args = launcher(path, "profile-doctor")
    async with asyncio.timeout(45):
        async with stdio_client(StdioServerParameters(command=executable, args=args)) as streams:
            async with ClientSession(*streams) as client:
                hello = await client.initialize()
                tools = await client.list_tools()
                result = await client.call_tool("search", {"query": "Mnemosyne connection check", "lean": True})
                if result.is_error:
                    raise ValueError("The MCP server started but its memory search failed")
                return {"status": "connected", "server": hello.server_info.name,
                        "transport": "stdio", "tools": [tool.name for tool in tools.tools]}


def _registrations(path: Path) -> list[dict]:
    """Client registrations of profile launchers, each with a status for this profile."""
    checked = []
    for entry in registrations():
        if "command" in entry:
            command, profile = entry["command"], entry["profile"]
            if not (isinstance(command, str) and os.path.isfile(command) and os.access(command, os.X_OK)):
                entry["status"] = "dead-command"
            elif not profile or not Path(profile).is_file():
                entry["status"] = "missing-profile"
            else:
                # Separately named registrations for other profiles are a documented setup, not an error.
                entry["status"] = "ok" if Path(profile).resolve() == path else "other-profile"
        checked.append(entry)
    return checked


def _selects_mnemosyne(config: Path) -> bool:
    try:
        text = config.read_text(encoding="utf-8")
    except OSError:
        return False
    try:
        from ruamel.yaml import YAML

        memory = (YAML(typ="safe").load(text) or {}).get("memory")
        return isinstance(memory, dict) and memory.get("provider") == "mnemosyne"
    except Exception:  # ruamel is optional (mcp extra); unparseable YAML gets the same line check
        return any(line.strip() == "provider: mnemosyne" for line in text.splitlines())


def _hermes_health(profile_path: Path) -> list[dict]:
    """Report each Hermes home that selects Mnemosyne: which store it uses and whether the provider loads."""
    import shutil
    import subprocess

    base = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()
    hermes = shutil.which("hermes")
    report = []
    for home in [base, *sorted(base.glob("profiles/*"))]:
        if not _selects_mnemosyne(home / "config.yaml"):
            continue
        link = home / "mnemosyne-profile.json"
        if not link.exists():
            store = ("profile-local (not shared with your other clients; run `hermes memory setup` "
                     "and enter the path from `mneme profile show`)")
        else:
            try:
                linked = Path(json.loads(link.read_text(encoding="utf-8"))["profile"]).expanduser().resolve()
                store = "shared" if linked == profile_path else "other-profile"
            except (OSError, ValueError, KeyError, TypeError):
                store = "invalid-link"
        entry = {"home": str(home), "store": store, "status": "unverified"}
        if hermes:
            try:
                done = subprocess.run([hermes, "memory", "status"], capture_output=True, text=True, timeout=20,
                                      env={**os.environ, "HERMES_HOME": str(home)})
                output = (done.stdout or "") + (done.stderr or "")
                entry.update(exit_code=done.returncode, output=output.strip().splitlines()[-5:])
                lowered = output.lower()
                if "failed to load" in lowered or "no provider instance" in lowered:
                    entry.update(status="broken", fix="install this checkout or wheel into Hermes's Python "
                                 "(the hermes_agent.memory_providers entry point), then restart Hermes")
                elif done.returncode == 0:
                    entry["status"] = "active"
            except (OSError, subprocess.TimeoutExpired) as exc:
                entry["output"] = [type(exc).__name__]
        report.append(entry)
    return report


def _run(args: argparse.Namespace) -> dict | None:
    path = (args.profile or default_profile_path()).expanduser().resolve()
    command = args.profile_command
    if command == "hook":
        from mnemosyne.hosts.profile_hooks import run as run_hook

        return run_hook(args.client, path, args.agent, args.report)  # fails open: a hook never blocks the client
    if command == "clients":
        from mnemosyne.client_catalog import REMOTE_CLIENTS

        return {"local": {key: item.name for key, item in CLIENTS.items()},
                "remote": {key: item.name for key, item in REMOTE_CLIENTS.items()}}
    if command == "connect" and args.url:
        from mnemosyne.client_catalog import install_remote_client, remote_client_recipe

        if args.profile or args.agent or args.hooks:
            raise ValueError("The HTTPS endpoint and OAuth sign-in select the remote owner and client.")
        recipe = remote_client_recipe(args.client, args.url, name=args.name)
        if recipe["method"] == "interactive":
            if args.config:
                raise ValueError("This client connects through its account settings. Omit --config.")
            return recipe
        if args.preview:
            if args.config:
                recipe["path"] = str(args.config.expanduser().resolve())
            return recipe
        return install_remote_client(args.client, args.url, name=args.name, path=args.config)
    if command == "init":
        profile = initialize_profile(path, tenant=args.tenant, user=args.user, store=args.profile_store,
                                     timezone=args.timezone)
        return {"profile": str(path), **profile.as_dict(), "retrieval": _retrieval(profile)}
    if command == "connect" and args.client not in CLIENTS:
        raise ValueError("Choose a local client from 'mneme profile clients' or use --url for a remote client")
    if command == "connect" and args.hooks and (args.client not in HOOK_CLIENTS or args.config):
        raise ValueError("--hooks supports claude-code and codex at their default settings; for another account "
                         "set CLAUDE_CONFIG_DIR or CODEX_HOME instead of --config")
    if command == "disconnect":
        return {**update_hooks(args.client, path, None), "profile": str(path)}
    profile = SharedProfile.load(path)
    if command == "show":
        from mnemosyne.commitment_memory import default_source_timezone

        source = "profile" if profile.timezone else "system" if default_source_timezone() else "unset"
        return {"profile": str(path), **profile.as_dict(), "retrieval": _retrieval(profile), "timezone_source": source}
    if command == "embeddings":
        from mnemosyne.shared_profile import disable_semantic_embeddings, enable_semantic_embeddings

        if args.action == "disable":
            return {"profile": str(path), **disable_semantic_embeddings(profile)}
        if not args.yes:
            return {"status": "confirmation_required", "model": args.model,
                    "message": f"This downloads the {args.model} model once and re-embeds every memory in "
                               f"{profile.store}. Rerun with --yes to proceed."}
        try:
            from mnemosyne.quantized_vectors import load_fastembed_provider

            provider = load_fastembed_provider(args.model, allow_download=True)
        except ImportError as exc:
            raise ValueError("Semantic recall needs fastembed in this environment: "
                             "uv sync --locked --extra mcp --extra semantic") from exc
        return {"profile": str(path), **enable_semantic_embeddings(profile, args.model, provider)}
    if command == "connect":
        # Reconnecting after a move keeps the existing writer label rather than relabelling future captures.
        agent = args.agent if args.agent is not None else (
            registered_agent(args.client, path, name=args.name, path=args.config) or CLIENTS[args.client].agent_id)
        profile.session(agent)  # reject unusable provenance before changing settings
        executable, argv = launcher(path, agent)
        recipe = client_recipe(args.client, executable, argv, name=args.name)
        if args.config:
            config = args.config.expanduser().resolve()
            if config == path:
                raise ValueError("--config must be the client settings file, separate from --profile")
            recipe["path"] = str(config)
        if args.hooks:
            from mnemosyne.hosts import profile_hooks

            if args.client == "claude-code":
                profile_hooks._claude_hook()  # fail before writing anything when the hook is not shipped
            hook_command = _hook_command(path, args.client, agent)
            recipe["hooks"] = {"path": str(hook_settings_path(args.client)), "command": hook_command,
                               "events": profile_hooks.EVENTS}
        if args.preview:
            return recipe
        if importlib.util.find_spec("mcp") is None:
            raise ValueError("Install the MCP transport before connecting a local client: "
                             "uv sync --locked --extra mcp (add --extra native when cargo is installed)")
        installed = install_client(args.client, executable, argv, name=args.name, path=args.config)
        if args.hooks:
            installed.update(update_hooks(args.client, path, hook_command))
        return {**installed, "profile": str(path), "agent": agent}
    if command == "doctor":
        from mnemosyne import capability
        from mnemosyne.buildinfo import build_version

        facts = capability.probe()  # same venv as the server the doctor just launched
        native = facts["native"] and not facts["pure_forced"]
        report = {**asyncio.run(_doctor(path)), "profile": str(path),
                  "kernels": "native" if native else "pure-python",
                  "tier": capability.resolve_tier(facts)[0], "retrieval": _retrieval(profile),
                  "registrations": _registrations(path),
                  "hosts": {"mnemosyne_version": build_version(), "hermes": _hermes_health(path)}}
        from datetime import UTC, datetime, timedelta

        from mnemosyne.backup import list_backups

        newest = list_backups("sqlite", profile.store)[-1:]
        created = (datetime.fromisoformat(json.loads((newest[0] / "manifest.json").read_bytes())["created_at"])
                   if newest else None)
        report["newest_backup"] = created.isoformat() if created else None
        if not created or datetime.now(UTC) - created > timedelta(days=7):
            report["backup_hint"] = "No backup in the last 7 days: run 'mneme profile backup'"
        if not native:
            report["hint"] = ("Native kernels are missing, so recall runs the slower pure-Python path. "
                              "With a Rust toolchain, run 'uv sync --locked --extra mcp --extra native'.")
        return report
    if command in ("backup", "restore"):
        from mnemosyne.backup import backup_store, restore_store

        owner = {"tenant_id": profile.tenant_id, "user_id": profile.user_id}
        if command == "backup":
            return {"profile": str(path), **backup_store("sqlite", profile.store, args.to, owner=owner)}
        return {"profile": str(path), **restore_store("sqlite", profile.store, args.backup, owner=owner,
                                                      replay_erasures=not args.skip_erasure_replay)}
    if command == "maintain":
        bind_sqlite_owner(profile.store, profile.tenant_id, profile.user_id)
        return {**_profile_tick(profile), "profile": str(path)}
    if command == "import":
        from mnemosyne.chat_export_import import import_export

        return {**import_export(profile, args.path, apply=args.apply, since=args.since), "profile": str(path)}
    if command == "memory":
        from mnemosyne.mcp_tools import MemoryTools
        from mnemosyne.sqlite_engine import SqliteEngine

        bind_sqlite_owner(profile.store, profile.tenant_id, profile.user_id)
        engine = SqliteEngine(profile.store)
        try:
            tools = MemoryTools(engine)
            if args.action == "export":
                report = tools.source_export(profile.tenant_id, profile.user_id, str(args.root),
                                             max_sensitivity=args.max_sensitivity)
            else:
                # The owner at their own terminal: the same operator authority as `mneme source-sync`.
                report = tools.source_sync(profile.tenant_id, profile.user_id, str(args.root), apply=args.apply,
                                           role="operator", source_trust_tier=0, allow_dirty=args.allow_dirty)
        finally:
            engine.close()
        return {**report, "profile": str(path)}
    if command == "host-config":
        from mnemosyne.hosted_oauth import hosted_configuration

        config = hosted_configuration(profile, resource=args.resource, issuer=args.issuer, jwks_url=args.jwks_url,
                                      subjects=args.subject, clients=args.client)
        if args.out is None:
            return config
        destination = args.out.expanduser().resolve()
        destination.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with exclusive_file_lock(destination.with_name(destination.name + ".lock"), timeout=10):
            if destination.exists():
                if json.loads(destination.read_text(encoding="utf-8")) != config:
                    raise ValueError("An existing file differs from this OAuth configuration. Choose another --out path.")
            else:
                _atomic_write_bytes(destination, (json.dumps(config, indent=2) + "\n").encode("utf-8"))
        return {"oauth_config": str(destination), "profile": str(path), "resource": config["resource"]}
    if command == "host":
        from mnemosyne.hosted_oauth import HostedOAuth
        from mnemosyne.mcp_server import serve_sdk_streamable_http

        auth = HostedOAuth(args.oauth_config.expanduser())
        owner = {"tenant_id": profile.tenant_id, "user_id": profile.user_id}
        if any(binding != owner for binding in auth.owners.values()):
            raise ValueError("Every authorized subject must map to this profile's tenant_id and user_id")
        if profile.timezone is None:
            print("Dated reminders stay unscheduled until you set the owner's zone: "
                  "mneme profile init --timezone <IANA name>", file=sys.stderr)
        serve_sdk_streamable_http(hosted_oauth=auth, backend="sqlite", store_path=profile.store,
                                  streamable_http_path=auth.resource_url.path, port=args.port,
                                  after_capture=_maintenance_trigger(profile),
                                  # A cloud host's own zone is usually UTC, never the owner's: no fallback here.
                                  source_timezone=profile.timezone)
        return None
    from mnemosyne.commitment_memory import default_source_timezone
    from mnemosyne.mcp_server import _serve_sdk_stdio
    from mnemosyne.owner_mcp import build_owner_sdk_server

    identity = profile.session(args.agent)
    bind_sqlite_owner(profile.store, profile.tenant_id, profile.user_id)
    server = build_owner_sdk_server(lambda _ctx, _name: identity, backend="sqlite", store_path=profile.store,
                                    after_capture=_maintenance_trigger(profile) if command == "serve" else None,
                                    # Local stdio runs on the owner's machine, so its zone is the owner's.
                                    source_timezone=profile.timezone or default_source_timezone())
    try:
        if command == "serve":
            asyncio.run(_serve_sdk_stdio(server))
            return None
        from mcp_types import CallToolRequestParams

        arguments = json.load(sys.stdin.buffer)
        if not isinstance(arguments, dict):
            raise ValueError("Tool input must be a JSON object")
        params = CallToolRequestParams(name=args.tool, arguments=arguments)
        result = asyncio.run(server.mnemosyne_call_tool(None, params))
        if result.is_error:
            raise ValueError(result.content[0].text)
        return result.structured_content
    finally:
        server.mnemosyne_mcp_facade.close()


def run(args: argparse.Namespace) -> None:
    try:
        result = _run(args)
    except ImportError as exc:
        raise SystemExit("The shared profile requires the repository's MCP extra. "
                         "Run 'uv sync --locked --extra mcp --extra native' in the checkout "
                         "(drop --extra native without a Rust toolchain).") from exc
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        raise SystemExit(str(exc)) from exc
    if result is not None:
        print(json.dumps(result, indent=2, ensure_ascii=True))
        if any(entry.get("status") in ("dead-command", "missing-profile") for entry in result.get("registrations", [])):
            raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="mneme profile")
    add_arguments(parser)
    run(parser.parse_args())
