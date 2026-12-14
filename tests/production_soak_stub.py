"""Stand in for a deployment during capture. Run real scans and full-bundle audits."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from base64 import urlsafe_b64encode
from hashlib import sha256
from pathlib import Path


# Deliberately invalid signature. Both the input and generated-bundle scans
# must recognize this JWT shape without a real credential in the repository.
DUMMY_JWT = ".".join(
    urlsafe_b64encode(part).rstrip(b"=").decode("ascii")
    for part in (b'{"alg":"HS256","typ":"JWT"}', b'{"sub":"operator","iat":1700000000}', b"0123456789abcdef")
)


def install_soak_stub(path: Path, scenario: str, *, target: Path | None = None) -> None:
    # capture-production-evidence.sh runs the CLI from the repository root.
    # Pass stdin scripts (preflight, snapshots, redaction) straight to Python.
    python = shlex.quote(sys.executable)
    arguments = shlex.join([scenario, str(target or "")])
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-m" ] && [ "$2" = "mnemosyne.cli" ]; then\n'
        f'    exec {python} -m tests.production_soak_stub {arguments} "$@"\n'
        "fi\n"
        f'exec {python} "$@"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


def _release_bundle(evidence: Path, manifest: Path) -> None:
    from tests.test_cli_runtime_tools import PRODUCTION_RELEASE_REQUIRED_COMMANDS, write_release_report

    _, original = write_release_report(evidence.parent / "release-fixture")
    shutil.copytree(original.parent, evidence, dirs_exist_ok=True)
    report_path = evidence / "deployment-soak-report.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["manifest"] = {
        **report.get("manifest", {}),
        "path": str(manifest),
        "check_count": len(PRODUCTION_RELEASE_REQUIRED_COMMANDS),
    }
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    index = evidence / "manifest.json"
    payload = json.loads(index.read_text(encoding="utf-8"))
    payload["source_manifest"] = str(manifest)
    payload["files"]["report_sha256"] = "sha256:" + sha256(report_path.read_bytes()).hexdigest()
    index.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(report))


def _soak(scenario: str, target: str, evidence: Path, manifest: Path) -> None:
    if scenario == "release":
        _release_bundle(evidence, manifest)
        return

    evidence.mkdir(parents=True, exist_ok=True)
    if scenario not in {"mutate", "nested-token"}:
        (evidence / "soak-manifest-path.txt").write_text(f"{manifest}\n", encoding="utf-8")
    if scenario == "mutate":
        args = json.loads(manifest.read_text(encoding="utf-8"))["checks"][0]["args"]
        Path(os.environ["SOURCE_ARTIFACT"]).write_text('{"value": "mutated"}\n', encoding="utf-8")
        shutil.copyfile(args[args.index("--cases") + 1], evidence / "used-input.json")
    elif scenario in {"token", "nested-token"}:
        name = "leaked-token.json" if scenario == "token" else "redaction-scan.json"
        (evidence / name).write_text(json.dumps({"token": DUMMY_JWT}) + "\n", encoding="utf-8")
    elif scenario == "symlink":
        (evidence / "escaped-generated-artifact.txt").symlink_to(target)
    elif scenario == "binary":
        (evidence / "unscanned.bin").write_bytes(b"\xff\xfe\xfd")
    elif scenario != "clean":
        raise ValueError(f"Unknown capture scenario {scenario!r}")

    (evidence / "manifest.json").write_text(
        '{"ok": true, "validation_scope": {"production_validated": true, '
        '"target_environment": "production", "operator_asserted": true}, "checks": []}\n',
        encoding="utf-8",
    )
    print('{"ok": true}')


def main() -> None:
    scenario, target, *argv = sys.argv[1:]
    args = argv[2:]  # Drop -m mnemosyne.cli.
    if args[:1] == ["--store"]:
        args = args[2:]
    if args[0] == "deployment-soak":
        _soak(
            scenario,
            target,
            Path(args[args.index("--evidence-dir") + 1]),
            Path(args[args.index("--soak-manifest") + 1]),
        )
    elif args[0] == "release-audit" and scenario != "release":
        print('{"ok": true, "fingerprint": "fake-fingerprint", "findings": []}')
    else:
        os.execv(sys.executable, [sys.executable, *argv])


if __name__ == "__main__":
    main()
