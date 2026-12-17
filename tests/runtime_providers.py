"""Tiny subprocess providers for CLI and MCP integration tests."""

import base64
import hashlib
import json
import sys
from pathlib import Path


def _command(provider: str, file: Path) -> str:
    from mnemosyne.command_line import join_command

    return join_command((sys.executable, str(Path(__file__).resolve()), provider, str(file)))


def fake_session_secret_command(tmp_path: Path, response: dict, *, name: str = "fake-session-secret") -> str:
    file = tmp_path / f"{name}.json"
    file.write_text(json.dumps(response, sort_keys=True), encoding="utf-8")
    return _command("session", file)


def fake_kms_command(tmp_path: Path) -> tuple[str, Path]:
    state = tmp_path / "kms-state.json"
    return _command("kms", state), state


def fake_parametric_command(tmp_path: Path, kind: str = "lora-command-adapter") -> tuple[str, Path]:
    state = tmp_path / "parametric-state.json"
    return _command(kind, state), state


def _run(kind, file, action):
    request = json.load(sys.stdin)
    path = Path(file)
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def save():
        path.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")

    if kind == "session":
        if action == request.get("action") == "get_session_secret":
            return data
    elif kind == "kms":
        keys, key = data.setdefault("keys", {}), request["key_id"]
        if action == "get_or_create_key":
            keys.setdefault(key, base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()).decode("ascii"))
            save()
            return {"key": keys[key]}
        if action == "get_key":
            if key not in keys:
                print("missing key", file=sys.stderr)
                raise SystemExit(4)
            return {"key": keys[key]}
        if action == "has_key":
            return {"exists": key in keys}
        if action == "shred_key":
            shredded = keys.pop(key, None) is not None
            save()
            return {"shredded": shredded}
    else:
        data.setdefault("calls", []).append({
            "action": action, "tenant_id": request.get("tenant_id"), "source_ids": request.get("source_ids"),
            "protected_suite": request.get("protected_suite"),
            "protected_cases": [case.get("id") for case in request.get("protected_cases", [])],
        })
        save()
        if action == "propose":
            return {
                "adapter_kind": kind, "artifact_ref": f"provider://{request['tenant_id']}/adapter",
                "metrics": {"source_count": len(request["source_ids"]), "rail_count": len(request["immutable_rails"])},
                "metadata": {"lesson_count": len(request["lessons"]), "procedure_count": len(request["procedures"])},
            }
        if action == "rollback":
            return {"rollback_ref": "provider-rollback-" + request["artifact"]["id"], "metrics": {"provider_rolled_back": 1}}
    print("bad action", file=sys.stderr)
    raise SystemExit(2)


if __name__ == "__main__":
    print(json.dumps(_run(*sys.argv[1:])))
