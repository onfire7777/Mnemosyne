"""Atomically update an already configured local Codex host; keep credentials external."""
from __future__ import annotations

import argparse
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import runpy
import shlex
import shutil
import sys
import tempfile
import tomllib
import zipfile

FILES = {
    "runtime_template.py": "runtime.py",
    "cli.py": "cli.py",
    "hook.py": "hook.py",
    "worker.py": "worker.py",
    "automatic_learning.py": "automatic_learning.py",
    "parametric.py": "parametric.py",
    "backfill.py": "backfill.py",
    "recall_server.py": "recall_server.py",
    "embedding_service.py": "embedding_service.py",
    "media_embedding.py": "media_embedding.py",
}

_STALE_EMBEDDING_ENV_KEYS = (
    "MNEMOSYNE_EMBEDDING_URL",
    "MNEMOSYNE_EMBEDDING_API_KEY",
    "MNEMOSYNE_EMBEDDING_CACHE_PATH",
    "MNEMOSYNE_EMBEDDING_CACHE_SCOPE",
    "MNEMOSYNE_EMBEDDING_EXTRA_BODY_JSON",
    "MNEMOSYNE_EMBEDDING_MODEL_REVISION",
)
_MANAGED_EMBEDDING_ENV_KEYS = _STALE_EMBEDDING_ENV_KEYS + (
    "MNEMOSYNE_EMBEDDING_PROVIDER",
    "MNEMOSYNE_EMBEDDING_SOCKET",
    "MNEMOSYNE_EMBEDDING_MODEL",
    "MNEMOSYNE_EMBEDDING_DIMS",
)


def _atomic_write_bytes(destination: Path, path: Path, content: bytes, *, mode: int | None = None) -> str:
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=destination)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return hashlib.sha256(content).hexdigest()


def _load_sibling_module(filename: str, module_name: str):
    import importlib.util

    source = Path(__file__).with_name(filename)
    spec = importlib.util.spec_from_file_location(module_name, source)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load sibling module {filename}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def install_release(destination, wheel):
    """Unpack a built package before atomically activating its content hash."""
    wheel = Path(wheel)
    fingerprint = hashlib.sha256(wheel.read_bytes()).hexdigest()
    releases = destination.parent / "releases"
    releases.mkdir(parents=True, exist_ok=True, mode=0o700)
    release = releases / fingerprint
    if not release.exists():
        with tempfile.TemporaryDirectory(prefix=".install-", dir=releases) as temporary:
            stage = Path(temporary) / "package"
            stage.mkdir()
            with zipfile.ZipFile(wheel) as archive:
                for member in archive.infolist():
                    target = (stage / member.filename).resolve()
                    if not target.is_relative_to(stage.resolve()):
                        raise ValueError("wheel contains an invalid member path")
                    if member.filename.startswith("mnemosyne/") or ".dist-info/" in member.filename:
                        archive.extract(member, stage)
            if not (stage / "mnemosyne/__init__.py").is_file():
                raise ValueError("wheel does not contain the memory package")
            stage.rename(release)
    manifest = {"path": str(release.resolve()), "wheel_sha256": fingerprint}
    descriptor, temporary = tempfile.mkstemp(prefix="active-release.", dir=destination)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(manifest, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, destination / "active-release.json")
    return manifest


def render_embedding_plist(
    destination: Path,
    *,
    state_dir: Path,
    providers_python: Path,
    model: str,
    dims: int,
    socket_path: Path | None = None,
    label: str = "jake",
) -> bytes:
    """Render LaunchAgent plist for the offline local MPS/CoreML embedding daemon."""
    payload = {
        "Label": f"com.{label}.mnemosyne-embedding",
        "ProgramArguments": [
            str(providers_python),
            str(destination / "embedding_service.py"),
            "serve",
            "--socket",
            str(socket_path or state_dir / "embedding.sock"),
            "--model",
            model,
            "--dims",
            str(int(dims)),
        ],
        "EnvironmentVariables": {
            "HF_HUB_OFFLINE": "1",
            "TOKENIZERS_PARALLELISM": "false",
        },
        "KeepAlive": True,
        "RunAtLoad": True,
        "ThrottleInterval": 30,
        "WorkingDirectory": str(destination.parent),
        "StandardOutPath": str(state_dir / "embedding.log"),
        "StandardErrorPath": str(state_dir / "embedding-error.log"),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def render_maintenance_plist(destination: Path, *, state_dir: Path, python: Path | str, label: str = "jake",
                             environment: dict | None = None) -> bytes:
    """Render the LaunchAgent that runs the bounded maintenance worker every minute."""
    payload = {
        "Label": f"com.{label}.mnemosyne-maintenance",
        "ProgramArguments": [str(python), str(destination / "worker.py")],
        # The worker's runtime resolves its store and state from these, as the hooks do.
        "EnvironmentVariables": {**(environment or {}), "MNEMOSYNE_HOST_ROOT": str(destination.parent),
                                 "MNEMOSYNE_HOST_STATE": str(state_dir)},
        "StartInterval": 60,
        "RunAtLoad": True,
        "WorkingDirectory": str(destination.parent),
        "StandardOutPath": str(state_dir / "maintenance.log"),
        "StandardErrorPath": str(state_dir / "maintenance-error.log"),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def install_launchagents(
    destination: Path,
    backup: Path,
    *,
    launchd_dir: Path | None = None,
    state_dir: Path | None = None,
    providers_python: Path | None = None,
    model: str = "BAAI/bge-small-en-v1.5",
    dims: int = 384,
    socket_path: Path | None = None,
    label: str = "jake",
) -> dict[str, str]:
    """Install/update Mnemosyne LaunchAgent plists for local Unix-socket embeddings and maintenance."""
    target_launchd = Path(launchd_dir or Path.home() / "Library/LaunchAgents")
    target_state = Path(state_dir or os.environ.get("MNEMOSYNE_HOST_STATE", Path.home() / ".local/state/mnemosyne"))
    target_python = Path(providers_python or (destination.parent / "providers/venv/bin/python"))
    target_launchd.mkdir(parents=True, exist_ok=True)
    backup_launchd = backup / "launchd"
    backup_launchd.mkdir(parents=True, exist_ok=True, mode=0o700)

    results: dict[str, str] = {}
    emb_plist = target_launchd / f"com.{label}.mnemosyne-embedding.plist"
    if emb_plist.exists():
        shutil.copy2(emb_plist, backup_launchd / emb_plist.name)
    emb_bytes = render_embedding_plist(
        destination,
        state_dir=target_state,
        socket_path=socket_path,
        providers_python=target_python,
        model=model,
        dims=dims,
        label=label,
    )
    results[emb_plist.name] = _atomic_write_bytes(
        target_launchd, emb_plist, emb_bytes, mode=0o600
    )

    maintenance_plist = target_launchd / f"com.{label}.mnemosyne-maintenance.plist"
    existing = {}
    if maintenance_plist.is_file():
        shutil.copy2(maintenance_plist, backup_launchd / maintenance_plist.name)
        existing = plistlib.loads(maintenance_plist.read_bytes())
    # An operator-made agent keeps its Python interpreter and environment; a shell wrapper is not reused.
    python = (existing.get("ProgramArguments") or [None])[0]
    if not (isinstance(python, str) and Path(python).name.startswith("python")):
        python = sys.executable
    maintenance_bytes = render_maintenance_plist(
        destination, state_dir=target_state, label=label,
        python=python,
        environment=existing.get("EnvironmentVariables"),
    )
    results[maintenance_plist.name] = _atomic_write_bytes(
        target_launchd, maintenance_plist, maintenance_bytes, mode=0o600
    )

    recall_plist = target_launchd / f"com.{label}.mnemosyne-recall.plist"
    if recall_plist.is_file():
        shutil.copy2(recall_plist, backup_launchd / recall_plist.name)
        data = plistlib.loads(recall_plist.read_bytes())
        env = dict(data.get("EnvironmentVariables") or {})
        for key in _STALE_EMBEDDING_ENV_KEYS:
            env.pop(key, None)
        env["MNEMOSYNE_EMBEDDING_PROVIDER"] = "local"
        env["MNEMOSYNE_EMBEDDING_SOCKET"] = str(socket_path or target_state / "embedding.sock")
        env["MNEMOSYNE_EMBEDDING_MODEL"] = model
        env["MNEMOSYNE_EMBEDDING_DIMS"] = str(int(dims))
        env["MNEMOSYNE_RECALL_EMBED_TIMEOUT"] = "1.5"
        env.pop("MNEMOSYNE_RECALL_EMBED_HEDGE_AFTER", None)
        data["EnvironmentVariables"] = env
        recall_bytes = plistlib.dumps(data, fmt=plistlib.FMT_XML, sort_keys=False)
        results[recall_plist.name] = _atomic_write_bytes(
            target_launchd, recall_plist, recall_bytes
        )
    return results


def _update_json_mcp_env(
    config_path: Path,
    server_key: str,
    *,
    socket_path: Path,
    model: str,
    dims: int,
    backup_dir: Path,
    backup_name: str,
) -> str | None:
    if not config_path.is_file():
        return None
    original_text = config_path.read_text(encoding="utf-8")
    data = json.loads(original_text)
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or server_key not in servers:
        return None
    server_cfg = servers[server_key]
    if not isinstance(server_cfg, dict):
        return None
    env = dict(server_cfg.get("env") or {})
    for key in _STALE_EMBEDDING_ENV_KEYS:
        env.pop(key, None)
    env["MNEMOSYNE_EMBEDDING_PROVIDER"] = "local"
    env["MNEMOSYNE_EMBEDDING_SOCKET"] = str(socket_path)
    env["MNEMOSYNE_EMBEDDING_MODEL"] = model
    env["MNEMOSYNE_EMBEDDING_DIMS"] = str(int(dims))
    server_cfg["env"] = env
    rendered = json.dumps(data, indent=2) + "\n"
    json.loads(rendered)
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    shutil.copy2(config_path, backup_dir / backup_name)
    return _atomic_write_bytes(config_path.parent, config_path, rendered.encode("utf-8"))


def _update_codex_toml_env(
    config_path: Path,
    *,
    socket_path: Path,
    model: str,
    dims: int,
    backup_dir: Path,
) -> str | None:
    if not config_path.is_file():
        return None
    original_text = config_path.read_text(encoding="utf-8")
    before = tomllib.loads(original_text)
    lines = original_text.splitlines(keepends=True)
    header_re = re.compile(r"^\s*\[mcp_servers\.mnemosyne\.env\]\s*(?:#.*)?$")
    section_re = re.compile(r"^\s*\[")
    key_re = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s*=")

    start_idx = next((idx for idx, line in enumerate(lines) if header_re.match(line)), None)
    if start_idx is None:
        return None
    end_idx = next(
        (idx for idx in range(start_idx + 1, len(lines)) if section_re.match(lines[idx])),
        len(lines),
    )

    kept_body: list[str] = []
    insert_at: int | None = None
    managed = set(_MANAGED_EMBEDDING_ENV_KEYS)
    for line in lines[start_idx + 1 : end_idx]:
        match = key_re.match(line)
        if match and match.group(1) in managed:
            if insert_at is None:
                insert_at = len(kept_body)
            continue
        kept_body.append(line)

    if insert_at is None:
        insert_at = len(kept_body)
        while insert_at > 0 and not kept_body[insert_at - 1].strip():
            insert_at -= 1

    new_lines = [
        f"MNEMOSYNE_EMBEDDING_PROVIDER = {json.dumps('local')}\n",
        f"MNEMOSYNE_EMBEDDING_SOCKET = {json.dumps(str(socket_path))}\n",
        f"MNEMOSYNE_EMBEDDING_MODEL = {json.dumps(model)}\n",
        f"MNEMOSYNE_EMBEDDING_DIMS = {json.dumps(str(int(dims)))}\n",
    ]
    updated_body = kept_body[:insert_at] + new_lines + kept_body[insert_at:]
    rendered = "".join(lines[: start_idx + 1] + updated_body + lines[end_idx:])
    after = tomllib.loads(rendered)

    # Verify zero unintended mutations outside [mcp_servers.mnemosyne.env].
    before_rest = json.loads(json.dumps(before))
    after_rest = json.loads(json.dumps(after))
    before_rest.get("mcp_servers", {}).get("mnemosyne", {}).pop("env", None)
    after_rest.get("mcp_servers", {}).get("mnemosyne", {}).pop("env", None)
    if before_rest != after_rest:
        raise RuntimeError("Codex config TOML update touched sections outside [mcp_servers.mnemosyne.env]")

    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    shutil.copy2(config_path, backup_dir / "codex_config.toml")
    return _atomic_write_bytes(config_path.parent, config_path, rendered.encode("utf-8"))


def update_host_configs(
    backup: Path,
    *,
    state_dir: Path | None = None,
    model: str = "BAAI/bge-small-en-v1.5",
    dims: int = 384,
    socket_path: Path | None = None,
    codex_config: Path | None = None,
    claude_config: Path | None = None,
    antigravity_config: Path | None = None,
) -> dict[str, str]:
    """Surgically update Codex, Claude Code, and Antigravity MCP env blocks for local embeddings."""
    target_state = Path(state_dir or os.environ.get("MNEMOSYNE_HOST_STATE", Path.home() / ".local/state/mnemosyne"))
    socket_path = socket_path or target_state / "embedding.sock"
    backup_dir = backup / "host-configs"
    codex_path = Path(codex_config or Path.home() / ".codex/config.toml")
    claude_path = Path(claude_config or Path.home() / ".claude.json")
    antigravity_path = Path(
        antigravity_config or Path.home() / ".gemini/config/plugins/mnemosyne/mcp_config.json"
    )

    updated: dict[str, str] = {}
    codex_hash = _update_codex_toml_env(
        codex_path, socket_path=socket_path, model=model, dims=dims, backup_dir=backup_dir
    )
    if codex_hash is not None:
        updated[str(codex_path)] = codex_hash
    claude_hash = _update_json_mcp_env(
        claude_path,
        "mnemosyne",
        socket_path=socket_path,
        model=model,
        dims=dims,
        backup_dir=backup_dir,
        backup_name="claude.json",
    )
    if claude_hash is not None:
        updated[str(claude_path)] = claude_hash
    ag_hash = _update_json_mcp_env(
        antigravity_path,
        "memory",
        socket_path=socket_path,
        model=model,
        dims=dims,
        backup_dir=backup_dir,
        backup_name="antigravity_mcp_config.json",
    )
    if ag_hash is not None:
        updated[str(antigravity_path)] = ag_hash
    return updated


def claude_hook_entries(hook_path: Path) -> dict:
    """Claude Code settings.json hook entries for the installed memory hook."""
    command = shlex.join([sys.executable, str(hook_path)])
    return {event: [{"hooks": [{"type": "command", "command": command, "timeout": timeout}]}]
            for event, timeout in (("UserPromptSubmit", 30), ("Stop", 60), ("PostToolUseFailure", 5), ("SubagentStart", 5),
                                    ("SessionStart", 5), ("PreCompact", 5))}


def update_claude_hooks(settings_path: Path, hook_path: Path, backup_dir: Path) -> str | None:
    """Add the memory hook entries to Claude Code settings; existing hooks are kept. None when already present."""
    original = settings_path.read_text(encoding="utf-8") if settings_path.is_file() else "{}"
    data = json.loads(original)
    hooks = data.setdefault("hooks", {})
    changed = False
    for event, entries in claude_hook_entries(hook_path).items():
        present = hooks.setdefault(event, [])
        command = entries[0]["hooks"][0]["command"]
        if not any(hook.get("command") == command for entry in present for hook in entry.get("hooks", [])):
            present.extend(entries)
            changed = True
    if not changed:
        return None
    if settings_path.is_file():
        backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copy2(settings_path, backup_dir / "claude_settings.json")
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    return _atomic_write_bytes(settings_path.parent, settings_path, (json.dumps(data, indent=2) + "\n").encode("utf-8"))


def _store_owners(store: Path, tenant: str) -> set[str]:
    """Owner IDs already in the host's SQLite tenant (its claimed profile owner, else its evidence users)."""
    import sqlite3
    from contextlib import closing

    from mnemosyne.journal import safe_tenant_filename

    path = store / safe_tenant_filename(tenant, ".db")
    if not path.is_file():
        return set()
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = 'shared_profile_owner'").fetchone()
        if row:
            return {row[0]}
        # An unclaimed store files provider proposals under the 'system' user (bound_proposal_owner): no owner.
        return {value for (value,) in conn.execute(
            "SELECT DISTINCT user_id FROM evidence WHERE user_id NOT IN ('', 'system')")}


def resolve_owner(destination: Path, store: Path, tenant: str, user: str | None = None) -> str:
    """The host's memory owner: --user, the installed owner.json, the store's one owner, then MNEMOSYNE_USER."""
    owners = _store_owners(store, tenant)
    if user is None and (destination / "owner.json").is_file():
        user = json.loads((destination / "owner.json").read_text())["user"]
    if user is None and len(owners) == 1:
        user = next(iter(owners))
    if user is None and not owners:
        user = os.environ.get("MNEMOSYNE_USER")
    if not user:
        raise ValueError(f"{store} holds memories of {len(owners)} owners; pass --user <id>" if owners
                         else "no memory owner configured; pass --user <id>")
    if owners and user not in owners:
        raise ValueError(f"{store} tenant {tenant!r} belongs to {', '.join(sorted(owners))}, not {user!r}")
    return user


def _retained_embedding_config(config_path, *, model, dims, socket_path):
    """Resolve the exact configured provider before modifying any installed files."""
    config = runpy.run_path(str(config_path))
    expected_model = config.get("MODEL")
    expected_dims = config.get("DIMENSIONS")
    if not isinstance(expected_model, str) or not expected_model.strip() or type(expected_dims) is not int or expected_dims <= 0:
        raise ValueError("keep mode requires MODEL and DIMENSIONS in retrieval_config.py")
    if (model is not None and model != expected_model) or (dims is not None and dims != expected_dims):
        raise ValueError("keep-mode embedding overrides must match the retained vector space")
    if socket_path is not None and (not config.get("SOCKET") or Path(socket_path) != Path(config["SOCKET"])):
        raise ValueError("keep-mode embedding socket must match the retained provider")
    return config


def _retained_embedding_provider(config, provider):
    if provider is None:
        factory = config.get("embedding_provider")
        if not callable(factory):
            raise ValueError("keep-mode re-embedding requires the configured embedding_provider")
        provider = factory()
    if getattr(provider, "model", None) != config["MODEL"] or getattr(provider, "dims", None) != config["DIMENSIONS"]:
        raise ValueError("re-embedding provider does not match the retained vector space")
    return provider


def install(
    destination,
    backup,
    *,
    wheel=None,
    render_reranker=False,
    embedding_mode=None,
    embedding_model=None,
    embedding_dims=None,
    confirm_vector_space_switch=False,
    install_launchagents_flag=False,
    launchd_dir=None,
    launchd_label="jake",
    state_dir=None,
    providers_python=None,
    update_host_configs_flag=False,
    codex_config=None,
    claude_config=None,
    antigravity_config=None,
    claude_hooks_flag=False,
    claude_settings=None,
    reembed=False,
    store_path=None,
    tenant_id="personal",
    branch="ALL",
    embedding_socket=None,
    reembed_provider=None,
    user=None,
):
    destination, backup = Path(destination), Path(backup)
    if not (destination / "reader.json").is_file():
        raise ValueError("configure reader.json and retrieval_config.py before installing the host")
    has_retrieval_config = (destination / "retrieval_config.py").is_file()
    effective_mode = embedding_mode if embedding_mode is not None else ("keep" if has_retrieval_config else "local")
    if effective_mode == "keep" and not has_retrieval_config:
        raise ValueError("configure reader.json and retrieval_config.py before installing the host")
    if effective_mode not in {"keep", "openrouter-4096", "openrouter-1024", "local"}:
        raise ValueError(f"unsupported embedding_mode: {effective_mode!r}")
    if has_retrieval_config and effective_mode != "keep" and not confirm_vector_space_switch:
        raise ValueError(
            "switching retrieval_config.py requires confirm_vector_space_switch=True "
            "(and matching offline re-embed so vector spaces are never mixed)"
        )
    if reembed and not confirm_vector_space_switch:
        raise ValueError("running --reembed requires confirm_vector_space_switch=True")

    local_host_update = install_launchagents_flag or update_host_configs_flag
    retained = None
    if effective_mode == "keep" and (reembed or local_host_update):
        retained = _retained_embedding_config(
            destination / "retrieval_config.py", model=embedding_model, dims=embedding_dims,
            socket_path=embedding_socket,
        )
        if reembed:
            reembed_provider = _retained_embedding_provider(retained, reembed_provider)
    if local_host_update and not (effective_mode == "local" or (retained and retained.get("SOCKET"))):
        raise ValueError("Updating local embedding services and host configurations requires a local vector space")

    emb_mod = _load_sibling_module("embedding_service.py", "_mnemosyne_install_embedding_service")
    target_state = Path(state_dir or os.environ.get("MNEMOSYNE_HOST_STATE", Path.home() / ".local/state/mnemosyne"))
    local_preset = {}
    service_socket = target_state / "embedding.sock"
    if effective_mode == "local":
        local_preset = emb_mod.resolve_local_model(embedding_model, embedding_dims)
    elif local_host_update:
        local_preset = {"model": retained["MODEL"], "dims": retained["DIMENSIONS"]}
        service_socket = Path(retained["SOCKET"])

    owner = resolve_owner(destination, Path(store_path or (destination.parent / "codex-memory")), tenant_id, user)
    backup.mkdir(parents=True, mode=0o700, exist_ok=False)
    if (destination / "active-release.json").exists():
        shutil.copy2(destination / "active-release.json", backup / "active-release.json")
    manifest = {"installed_at": datetime.now(UTC).isoformat(), "files": {}}
    if (destination / "owner.json").exists():
        shutil.copy2(destination / "owner.json", backup / "owner.json")
    manifest["owner"] = _atomic_write_bytes(destination, destination / "owner.json", json.dumps(
        {"tenant": tenant_id, "user": owner}).encode("utf-8"), mode=0o600)
    for source, name in FILES.items():
        path = destination / name
        if path.exists():
            shutil.copy2(path, backup / name)
        content = Path(__file__).with_name(source).read_bytes()
        manifest["files"][name] = _atomic_write_bytes(destination, path, content)
    claude_dir = destination.parent / "claude"
    claude_dir.mkdir(exist_ok=True, mode=0o700)
    claude_hook = claude_dir / "hook.py"
    if claude_hook.exists():
        shutil.copy2(claude_hook, backup / "claude_hook.py")
    manifest["claude_hook"] = _atomic_write_bytes(
        claude_dir, claude_hook, (Path(__file__).parents[1] / "claude_code/hook.py").read_bytes())
    if claude_hooks_flag:
        settings = Path(claude_settings or Path.home() / ".claude/settings.json")
        if (settings_hash := update_claude_hooks(settings, claude_hook, backup / "host-configs")) is not None:
            manifest["claude_hooks"] = {str(settings): settings_hash}
    else:
        manifest["claude_hooks_snippet"] = {"hooks": claude_hook_entries(claude_hook)}
    if render_reranker:
        rt_mod = _load_sibling_module("runtime_template.py", "_mnemosyne_install_runtime_template")
        reranker_path = destination / "reranker_service.py"
        if reranker_path.exists():
            shutil.copy2(reranker_path, backup / "reranker_service.py")
        reranker_bytes = rt_mod.render_reranker_service(rt_mod.configured_reranker_model()).encode("utf-8")
        manifest["files"]["reranker_service.py"] = _atomic_write_bytes(destination, reranker_path, reranker_bytes)

    if reembed:
        from mnemosyne.hosts.query_embedding import (
            UnixSocketEmbeddingProvider,
            build_openrouter_mrl_provider,
        )
        from mnemosyne.sqlite_engine import SqliteEngine

        if retained is not None:
            re_model, re_dims = retained["MODEL"], retained["DIMENSIONS"]
        elif effective_mode in {"openrouter-4096", "openrouter-1024"}:
            re_model = embedding_model or "qwen/qwen3-embedding-8b"
            re_dims = (1024 if effective_mode == "openrouter-1024" else 4096) if embedding_dims is None else int(embedding_dims)
        else:
            re_model = local_preset["model"]
            re_dims = local_preset["dims"]
        engine = SqliteEngine(Path(store_path or (destination.parent / "codex-memory")))
        try:
            provider = reembed_provider
            if provider is None:
                if effective_mode in {"openrouter-4096", "openrouter-1024"}:
                    key_path = destination / "openrouter-api-key"
                    api_key = os.environ.get("OPENROUTER_API_KEY") or (
                        key_path.read_text().strip() if key_path.exists() else ""
                    )
                    if not api_key:
                        raise ValueError("OPENROUTER_API_KEY or openrouter-api-key file required for openrouter reembed")
                    provider, _space = build_openrouter_mrl_provider(
                        api_key=api_key,
                        dims=re_dims,
                        model=re_model,
                        tenant_id=tenant_id,
                    )
                else:
                    sock_candidate = Path(embedding_socket) if embedding_socket else (target_state / "embedding.sock")
                    if embedding_socket is not None or sock_candidate.exists():
                        provider = UnixSocketEmbeddingProvider(
                            socket_path=str(sock_candidate),
                            model=re_model,
                            dims=re_dims,
                            query_prefix=local_preset["query_prefix"],
                        )
                        provider.health()
                    else:
                        provider = emb_mod.build_backend(model=re_model, dims=re_dims)
            manifest["reembed"] = emb_mod.reembed_store(
                engine,
                tenant_id,
                provider,
                model=re_model,
                dims=re_dims,
                branch=branch,
                confirm_reembed=True,
                backup_path=backup / f"{tenant_id}.db.bak",
            )
        finally:
            engine.close()

    if effective_mode != "keep":
        config_path = destination / "retrieval_config.py"
        if config_path.exists():
            shutil.copy2(config_path, backup / "retrieval_config.py")
        if effective_mode == "local":
            rendered = emb_mod.render_retrieval_config(
                mode="local",
                model=local_preset["model"],
                dims=local_preset["dims"],
                root=destination.parent,
                state=target_state,
                tenant_id=tenant_id,
            )
        else:
            dims = 1024 if effective_mode == "openrouter-1024" else 4096
            rendered = emb_mod.render_retrieval_config(
                mode="openrouter",
                model=embedding_model,
                dims=dims if embedding_dims is None else embedding_dims,
                root=destination.parent,
                state=target_state,
                tenant_id=tenant_id,
            )
        manifest["files"]["retrieval_config.py"] = _atomic_write_bytes(
            destination, config_path, rendered.encode("utf-8")
        )
        manifest["embedding_mode"] = effective_mode

    if install_launchagents_flag:
        manifest["launchagents"] = install_launchagents(
            destination,
            backup,
            launchd_dir=launchd_dir,
            state_dir=target_state,
            socket_path=service_socket,
            providers_python=providers_python,
            model=local_preset["model"],
            dims=local_preset["dims"],
            label=launchd_label,
        )

    if update_host_configs_flag:
        manifest["host_configs"] = update_host_configs(
            backup,
            state_dir=target_state,
            socket_path=service_socket,
            model=local_preset["model"],
            dims=local_preset["dims"],
            codex_config=codex_config,
            claude_config=claude_config,
            antigravity_config=antigravity_config,
        )

    if wheel is not None:
        manifest["release"] = install_release(destination, wheel)
    (backup / "installation.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, default=Path.home() / ".local/share/mnemosyne/codex")
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--wheel", type=Path, help="activate an isolated built package snapshot")
    parser.add_argument(
        "--render-reranker-service",
        action="store_true",
        help="atomically update reranker_service.py from runtime_template.py",
    )
    parser.add_argument(
        "--embedding-mode",
        choices=["keep", "openrouter-4096", "openrouter-1024", "local"],
        default=None,
        help="retrieval_config.py vector-space mode (defaults to keep for existing installs, local for fresh)",
    )
    parser.add_argument("--embedding-model", type=str, default=None)
    parser.add_argument("--embedding-dims", type=int, default=None)
    parser.add_argument(
        "--confirm-vector-space-switch",
        action="store_true",
        help="required when changing --embedding-mode away from keep or running --reembed",
    )
    parser.add_argument("--install-launchagents", action="store_true", help="write/update Mnemosyne LaunchAgent plists")
    parser.add_argument("--launchd-dir", type=Path, default=Path.home() / "Library/LaunchAgents")
    parser.add_argument("--launchd-label", default="jake",
                        help="LaunchAgent label infix (com.<label>.mnemosyne-*); existing agents are keyed on it")
    parser.add_argument("--state-dir", type=Path, default=None)
    parser.add_argument("--providers-python", type=Path, default=None)
    parser.add_argument("--update-host-configs", action="store_true", help="update Codex/Claude/Antigravity MCP configs")
    parser.add_argument("--codex-config", type=Path, default=None)
    parser.add_argument("--claude-config", type=Path, default=None)
    parser.add_argument("--antigravity-config", type=Path, default=None)
    parser.add_argument("--claude-hooks", action="store_true",
                        help="add the Claude Code memory hooks to ~/.claude/settings.json (existing hooks are kept)")
    parser.add_argument("--claude-settings", type=Path, default=None)
    parser.add_argument("--reembed", action="store_true", help="re-embed SQLite store before switching retrieval_config")
    parser.add_argument("--store", type=Path, default=None)
    parser.add_argument("--tenant", type=str, default="personal")
    parser.add_argument("--branch", type=str, default="ALL")
    parser.add_argument("--embedding-socket", type=Path, default=None)
    parser.add_argument("--user", help="memory owner ID (default: the installed or the store's single owner)")
    args = parser.parse_args()
    print(
        json.dumps(
            install(
                args.destination,
                args.backup,
                wheel=args.wheel,
                render_reranker=args.render_reranker_service,
                embedding_mode=args.embedding_mode,
                embedding_model=args.embedding_model,
                embedding_dims=args.embedding_dims,
                confirm_vector_space_switch=args.confirm_vector_space_switch,
                install_launchagents_flag=args.install_launchagents,
                launchd_dir=args.launchd_dir,
                launchd_label=args.launchd_label,
                state_dir=args.state_dir,
                providers_python=args.providers_python,
                update_host_configs_flag=args.update_host_configs,
                codex_config=args.codex_config,
                claude_config=args.claude_config,
                antigravity_config=args.antigravity_config,
                claude_hooks_flag=args.claude_hooks,
                claude_settings=args.claude_settings,
                reembed=args.reembed,
                store_path=args.store,
                tenant_id=args.tenant,
                branch=args.branch,
                embedding_socket=args.embedding_socket,
                user=args.user,
            ),
            indent=2,
        )
    )
