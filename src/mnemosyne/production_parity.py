"""Tier-B production parity row metadata shared by evidence tooling."""

from __future__ import annotations

from typing import Any


PARITY_ROUTES: dict[str, dict[str, object]] = {
    f"B{row}": {
        "lane": f"B{row}",
        "row": row,
        "title": title,
        "runbook": f".planning/runbooks/row-{row:02d}-{slug}.md",
    }
    for row, (title, slug) in enumerate((
        ("Production Postgres retrieval", "production-postgres-retrieval"),
        ("Tenant isolation and auth", "tenant-isolation-and-auth"),
        ("CLI/MCP runtime coverage", "cli-mcp-runtime-coverage"),
        ("Consolidation role pipeline", "consolidation-role-pipeline"),
        ("Signed provenance", "signed-provenance"),
        ("Multimodal retrieval", "multimodal-retrieval"),
        ("Privacy and erasure", "privacy-and-erasure"),
        ("Observability dashboards", "observability-dashboards"),
        ("Parametric tier", "parametric-tier"),
        ("Live parity suite", "live-parity-suite"),
    ), start=1)
}


PARITY_LANES_BY_COMMAND: dict[str, list[str]] = {
    "auth-ops-check": ["B2"],
    "belief-revision-check": ["B10"],
    "calibration-tune": ["B9"],
    "consolidation-ops-check": ["B4"],
    "forgetting-policy-check": ["B7"],
    "gate-suite-check": ["B4"],
    "hosted-llm-check": ["B9"],
    "idp-authz-policy-rollout-check": ["B2"],
    "idp-jwks-live-check": ["B2"],
    "mcp-http-soak": ["B3"],
    "mcp-ops-check": ["B3"],
    "mcp-streamable-http-soak": ["B3"],
    "multimodal-ops-check": ["B6"],
    "ops-dashboard-check": ["B8"],
    "ops-report": ["B8"],
    "parametric-trainer-check": ["B9"],
    "policy-ops-check": ["B2"],
    "privacy-ops-check": ["B7"],
    "projection-recompute-once": ["B4"],
    "provider-check": ["B1", "B2", "B4", "B6", "B7", "B9", "B10"],
    "provenance-ops-check": ["B5"],
    "provenance-trust-check": ["B5"],
    "retrieval-ops-check": ["B1"],
    "tls-cert-check": ["B2"],
    "tls-lifecycle-ops-check": ["B2"],
    "tls-rotation-plan-check": ["B2"],
    "worker-ops-check": ["B4"],
    "worker-run": ["B4"],
}


def parity_lanes_for_command(command: str) -> list[str]:
    return list(PARITY_LANES_BY_COMMAND.get(command, []))


def parity_lane_sort_key(lane: str) -> tuple[int, str]:
    if lane.startswith("B") and lane[1:].isdigit():
        return int(lane[1:]), lane
    return 10_000, lane


def parity_routes_for_lanes(lanes: list[str]) -> list[dict[str, object]]:
    return [
        PARITY_ROUTES[lane].copy()
        for lane in sorted(set(lanes), key=parity_lane_sort_key)
        if lane in PARITY_ROUTES
    ]


def annotate_artifact_routes(artifact: dict[str, object]) -> None:
    lanes: list[str] = []
    checks = artifact.get("checks", [])
    if isinstance(checks, list):
        for check in checks:
            if isinstance(check, dict):
                check_lanes = check.get("parity_lanes", [])
                if isinstance(check_lanes, list):
                    lanes.extend(str(lane) for lane in check_lanes)
    artifact["parity_routes"] = parity_routes_for_lanes(lanes)


def build_parity_row_readiness(
    artifacts: list[dict[str, object]],
    *,
    row_errors: dict[str, list[str]] | None = None,
) -> list[dict[str, object]]:
    rows: dict[str, dict[str, Any]] = {}

    def row_for(lane: str) -> dict[str, Any]:
        if lane not in rows:
            route = PARITY_ROUTES[lane]
            rows[lane] = {
                "lane": lane,
                "row": route["row"],
                "strict_audit_row": route["row"],
                "title": route["title"],
                "runbook": route["runbook"],
                "required_input_artifacts": set(),
                "checks": set(),
            }
        return rows[lane]

    includes_exists = any("exists" in artifact for artifact in artifacts)
    row_errors = row_errors or {}

    for artifact in artifacts:
        relative_path = artifact.get("relative_path")
        if not isinstance(relative_path, str) or not relative_path:
            continue
        routes = artifact.get("parity_routes", [])
        if not isinstance(routes, list):
            continue
        checks = artifact.get("checks", [])
        if not isinstance(checks, list):
            checks = []
        exists = artifact.get("exists")
        for route in routes:
            if not isinstance(route, dict):
                continue
            lane = route.get("lane")
            if not isinstance(lane, str) or lane not in PARITY_ROUTES:
                continue
            row = row_for(lane)
            row["required_input_artifacts"].add(relative_path)
            if includes_exists and exists is False:
                row.setdefault("missing_input_artifacts", []).append(relative_path)
            for check in checks:
                if not isinstance(check, dict):
                    continue
                check_lanes = check.get("parity_lanes", [])
                if not isinstance(check_lanes, list) or lane not in check_lanes:
                    continue
                name = check.get("name")
                command = check.get("command")
                option = check.get("option")
                if not all(isinstance(value, str) for value in (name, command, option)):
                    continue
                row["checks"].add((command, name, option))

    for lane, errors in row_errors.items():
        if lane in PARITY_ROUTES:
            row_for(lane).setdefault("input_artifact_errors", []).extend(errors)

    for row in rows.values():
        row["required_input_artifact_count"] = len(row["required_input_artifacts"])
        row["required_input_artifacts"] = sorted(row["required_input_artifacts"])
        row["checks"] = [
            {"name": name, "command": command, "option": option}
            for command, name, option in sorted(row["checks"])
        ]
        if includes_exists:
            missing = sorted(set(_string_list(row.get("missing_input_artifacts", []))))
            errors = sorted(set(_string_list(row.get("input_artifact_errors", []))))
            row["missing_input_artifacts"] = missing
            row["input_artifact_errors"] = errors
            row["input_artifacts_complete"] = not missing and not errors

    return sorted(rows.values(), key=lambda row: int(row["row"]))


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]
