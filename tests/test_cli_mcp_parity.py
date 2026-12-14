"""Exercise each advertised MCP route through the CLI parser and its actual command handler."""

from __future__ import annotations

import argparse
import gc
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import mnemosyne.cli as cli
from mnemosyne.mcp_tools import TOOL_SPEC, MemoryTools
from mnemosyne.security import SessionIdentity, SessionTokenVerifier

TOOL_NAMES = sorted(tool["name"] for tool in TOOL_SPEC)
TENANT = "tenant-parity"
USER = "user-parity"

# Independent spelling and decoding expectations at the boundary of MemoryTools.
_FLAGS = {
    "tenant_id": "tenant", "user_id": "user", "agent_id": "agent", "session_id": "session",
    "source_evidence_cids": "evidence_cid", "evidence_ids": "evidence_cid", "object_value": "object",
    "capability_tags": "capability_tag", "protected_regressions": "protected_regression", "seeds": "seed",
    "command": "memory_command", "correction_text": "correction", "dependencies": "dependency",
    "item_ids": "item_id", "kinds": "kind",
}
_NEGATED = {
    "dry_run": "confirm_token", "enabled": "disable", "gate_promoted": "gate_failed",
    "include_frontmatter": "no_frontmatter", "include_citations_ledger": "no_citations_ledger",
}
_OBJECTS = {
    "action", "metadata", "access_policy", "signed_provenance", "scope", "trigger_context", "operating_point",
    "recurrence_policy", "trigger_expression", "delivery_envelope", "new", "context", "exceptions", "disposition",
}
_ARRAYS = {"proof_quotes", "candidates", "reschedule_history", "steps", "cases"}


@pytest.fixture(scope="module")
def routes():
    parser = cli.build_parser()
    return next(a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction))


def _flags(route, file, variant):
    for index, action in enumerate(route._actions):
        key = action.dest
        if key in {"help", "signed_provenance_file", "run_consolidation_once", "wait"}:
            continue
        if action.nargs == 0:
            if isinstance(action, argparse.BooleanOptionalAction):
                yield action.option_strings[variant]
            elif variant or key == "no_enqueue_consolidation":
                yield action.option_strings[0]
            continue
        if action.option_strings:
            yield action.option_strings[0]
        marker = f"{key}-{variant}"
        if action.choices:
            yield list(action.choices)[variant % len(action.choices)]
        elif action.type in (int, float):
            for i in range(action.nargs or 1):
                yield str(index + variant + i)
        elif key == "file":
            yield str(file)
        elif key == "query_timezone":
            yield ("UTC", "Asia/Tokyo")[variant]
        elif key in _OBJECTS or key == "regression_case":
            yield json.dumps({"field": marker})
        elif key in _ARRAYS or action.type == json.loads:
            yield json.dumps([marker])
        else:
            yield marker


def _expected(key, args, file):
    if key == "data":
        return file.read_bytes()
    if key == "success":
        return args.success == "true"
    if key in _NEGATED:
        return not getattr(args, _NEGATED[key])
    if key == "cases" and hasattr(args, "regression_case"):
        return [json.loads(x) for x in args.regression_case]
    dest = _FLAGS.get(key, key)
    value = getattr(args, dest if hasattr(args, dest) and (key == "command" or not hasattr(args, key)) else key)
    if key in _OBJECTS | _ARRAYS and isinstance(value, str):
        value = json.loads(value)
    if key == "metadata" and hasattr(args, "turn_index"):
        value["episode"] = {field: getattr(args, field) for field in ("session_id", "source_identity", "turn_index")}
    return value


@pytest.mark.parametrize("tool", TOOL_NAMES)
def test_each_tool_routes_real_flags_to_its_own_signature(tool, routes, tmp_path, monkeypatch):
    command = tool.replace("_", "-")
    route = routes[command]
    signature = inspect.signature(getattr(MemoryTools, tool))
    keys = signature.parameters.keys() - {"self", "session_identity"}
    if tool == "ingest":
        keys.remove("path")  # stdio-only, the CLI reads --file into data
    file = tmp_path / "input.txt"
    if tool == "ingest":
        file.write_bytes(b"ingested bytes")
    calls = []

    def receive(*values, **kw):
        bound = signature.bind(None, *values, **kw).arguments
        bound.pop("self")
        calls.append(bound)
        return {"status": "ready"}

    target = SimpleNamespace(**{tool: receive})
    monkeypatch.setattr(cli, "load_tools", lambda *a, **kw: target)
    monkeypatch.setattr(cli, "load_runtime_state", lambda args: None)
    monkeypatch.setattr(cli, "emit", lambda value: None)
    for variant in (0, 1):
        args = route.parse_args(list(_flags(route, file, variant)))
        expected = {key: _expected(key, args, file) for key in keys}
        args.command = command
        args.c2pa_tool = None
        args.max_ingest_bytes = 1024
        if "session_identity" in signature.parameters:
            identity = SessionIdentity(
                expected.get("tenant_id", TENANT), expected.get("user_id", USER),
                expected.get("role", "agent"), expected.get("source_trust_tier", 1),
                agent_id=expected.get("agent_id", "agent"), session_id=expected.get("session_id", "session"),
            )
            if "cancelled_by" in expected:
                identity = SessionIdentity(identity.tenant_id, expected["cancelled_by"], "agent", 1)
            args.session_identity = expected["session_identity"] = identity
            if "trust_tier" in expected:
                expected["trust_tier"] = identity.source_trust_tier
            if tool in {"capture", "ingest"}:
                expected["metadata"]["agent_id"] = identity.agent_id
        args.func(args)
        assert calls == [expected]
        calls.clear()


def test_renamed_commands_keep_working_and_share_one_handler(routes):
    for command, alias in cli.MCP_TOOL_COMMAND_ALIASES.items():
        assert alias.replace("-", "_") in TOOL_NAMES
        assert routes[command].get_default("func") is routes[alias].get_default("func")


def _signed_cli(tmp_path, *, role="agent"):
    identity = SessionIdentity(TENANT, USER, role, 1, agent_id="agent-a", session_id="active")
    token = SessionTokenVerifier("cli-fixture").sign(identity)
    return ["--store", str(tmp_path / "store.json"), "--session-secret", "cli-fixture", "--session-token", token]


def test_signed_learning_command_checks_session_before_finishing_an_episode(tmp_path):
    prefix = _signed_cli(tmp_path) + ["end-session", "--tenant-id", TENANT, "--user-id", USER, "--session-id"]
    with pytest.raises(PermissionError, match="session.*mismatch"):
        cli.main([*prefix, "unrelated"])
    assert cli.main([*prefix, "active"]) == 0


def test_signed_skill_export_checks_authority_before_opening_the_library(tmp_path, monkeypatch):
    def unexpected(_):
        pytest.fail("reader reached the library before the operator check")

    monkeypatch.setattr(MemoryTools, "_skills", unexpected)
    with pytest.raises(PermissionError, match="skill_export"):
        cli.main([*_signed_cli(tmp_path, role="reader"), "skill-export", "--skill-id", "draft",
                  "--path", str(tmp_path / "output")])
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("name", ["capture", "ingest"])
def test_signed_cli_preserves_the_authenticated_writer(name, tmp_path, capsys):
    from mnemosyne.engine import LocalMemoryEngine

    argv = [*_signed_cli(tmp_path), name, "--tenant", TENANT, "--user", USER, "--source-type", "cli",
            "--content", "Garden plans", "--trust-tier", "0", "--metadata"]
    with pytest.raises(PermissionError, match="agent.*mismatch"):
        cli.main([*argv, '{"agent_id":"agent-b"}'])
    assert cli.main([*argv, '{"project":"garden"}']) == 0
    result = json.loads(capsys.readouterr().out)
    with LocalMemoryEngine(store_path=tmp_path / "store.json") as engine:
        [item] = engine.export_tenant(TENANT)["evidence"]
    assert item["cid"] == result["cid"]
    assert item["trust_tier"] == 1
    assert item["metadata"]["agent_id"] == "agent-a"
    assert item["metadata"]["project"] == "garden"


@pytest.mark.parametrize("command, row", [
    ("capture-batch", {"tenant": "other", "user": USER, "content": "Plans", "source_type": "cli"}),
    ("eval-query-batch", {"tenant": TENANT, "user": "other", "question_id": "q", "query": "Plans"}),
    ("eval-answer-batch", {"question_id": "q", "question": "Plans", "context": {"tenant_id": "other"}}),
    ("answer", {"tenant_id": TENANT, "user_id": "other"}),
])
def test_signed_inline_and_batch_scopes_are_checked_before_opening_a_store(command, row, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "load_tools", lambda *_: pytest.fail("opened a store for a mismatched identity"))
    flags = _signed_cli(tmp_path)
    if command != "capture-batch":
        flags.append("--evaluation-read-only")
    if command == "answer":
        flags.extend([command, "--question", "Plans", "--context-json", json.dumps(row)])
    else:
        source = tmp_path / "rows.jsonl"
        source.write_text(json.dumps(row) + "\n", encoding="utf-8")
        flags.extend([command, "--input-jsonl", str(source)])
    with pytest.raises(PermissionError, match="session (tenant|user) mismatch"):
        cli.main(flags)
    assert not (tmp_path / "store.json").exists()


def test_signed_batch_uses_verified_trust_and_agent_and_rejects_reader_writes(tmp_path):
    from mnemosyne.engine import LocalMemoryEngine

    source = tmp_path / "rows.jsonl"
    row = {"tenant": TENANT, "user": USER, "content": "Plans", "source_type": "cli", "trust_tier": 0}
    source.write_text(json.dumps(row) + "\n", encoding="utf-8")
    batch = ["capture-batch", "--input-jsonl", str(source)]
    store = tmp_path / "store.json"
    with pytest.raises(PermissionError, match="reader"):
        cli.main([*_signed_cli(tmp_path, role="reader"), *batch])
    assert not store.exists()
    assert cli.main([*_signed_cli(tmp_path), *batch]) == 0
    with LocalMemoryEngine(store_path=store) as engine:
        [item] = engine.export_tenant(TENANT)["evidence"]
    assert (item["trust_tier"], item["metadata"]["agent_id"]) == (1, "agent-a")


def _run(capsys: pytest.CaptureFixture[str], store: Path, *args: str) -> dict[str, Any]:
    capsys.readouterr()
    # Each real CLI command is its own process; collect the previous command's engine so its store claim ends.
    gc.collect()
    assert cli.main(["--store", str(store), *args]) == 0
    return json.loads(capsys.readouterr().out)


def _add_profile_entry(capsys: pytest.CaptureFixture[str], store: Path, statement: str) -> str:
    added = _run(
        capsys, store, "profile-add", "--tenant", TENANT, "--user", USER, "--kind", "explicit_preference",
        "--statement", statement, "--scope", json.dumps({"project": "parity"}),
    )
    return added["id"]


def _profile_statements(capsys: pytest.CaptureFixture[str], store: Path) -> list[tuple[str, dict[str, Any]]]:
    context = _run(
        capsys, store, "profile-context", "--tenant", TENANT, "--user", USER, "--scope", json.dumps({"project": "parity"})
    )
    return [(entry["statement"], entry["scope"]) for entry in context["authoritative"]]


def test_profile_retire_takes_an_entry_back(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = tmp_path / "store.json"
    entry_id = _add_profile_entry(capsys, store, "Prefers tea.")

    retired = _run(capsys, store, "profile-retire", "--tenant", TENANT, "--user", USER, "--id", entry_id)

    assert retired["retired"] is True
    assert retired["status"] == "retracted"
    assert _profile_statements(capsys, store) == []


def test_profile_retire_honours_role_and_scope(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = tmp_path / "store.json"
    entry_id = _add_profile_entry(capsys, store, "Prefers tea.")

    with pytest.raises(PermissionError, match="profile_retire denied"):
        cli.main(["--store", str(store), "profile-retire", "--tenant", TENANT, "--user", USER, "--id", entry_id, "--role", "agent"])
    with pytest.raises(ValueError, match="not found in this tenant/user scope"):
        cli.main(["--store", str(store), "profile-retire", "--tenant", TENANT, "--user", "someone-else", "--id", entry_id])
    assert _profile_statements(capsys, store) == [("Prefers tea.", {"project": "parity"})]


def test_profile_correct_keeps_the_scope_unless_context_is_given(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = tmp_path / "store.json"
    entry_id = _add_profile_entry(capsys, store, "Prefers tea.")

    corrected = _run(
        capsys, store, "profile-correct", "--tenant", TENANT, "--user", USER, "--id", entry_id,
        "--statement", "Prefers green tea.",
    )
    assert _profile_statements(capsys, store) == [("Prefers green tea.", {"project": "parity"})]

    _run(
        capsys, store, "profile-correct", "--tenant", TENANT, "--user", USER, "--id", corrected["id"],
        "--statement", "Prefers oolong.", "--context", json.dumps({"project": "other"}),
    )
    assert _profile_statements(capsys, store) == []


def test_profile_correct_role_reaches_the_policy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = tmp_path / "store.json"
    entry_id = _add_profile_entry(capsys, store, "Prefers tea.")

    with pytest.raises(PermissionError):
        cli.main([
            "--store", str(store), "profile-correct", "--tenant", TENANT, "--user", USER, "--id", entry_id,
            "--statement", "Prefers coffee.", "--role", "reader",
        ])
    assert _profile_statements(capsys, store) == [("Prefers tea.", {"project": "parity"})]


def test_capture_metadata_is_stored_and_must_be_an_object(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = tmp_path / "store.json"
    capture = ("capture", "--tenant", TENANT, "--user", USER, "--source-type", "cli")

    captured = _run(capsys, store, *capture, "--content", "Parity likes tea.", "--metadata", json.dumps({"origin": "parity"}))
    record = _run(capsys, store, "get", "--tenant", TENANT, "--user", USER, "--id", captured["cid"])["record"]

    assert record["metadata"]["origin"] == "parity"
    with pytest.raises(ValueError, match="--metadata must be a JSON object"):
        cli.main(["--store", str(store), *capture, "--content", "Never stored.", "--metadata", "[1]"])


def test_search_and_deep_search_take_the_lean_and_budget_arguments(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = tmp_path / "store.json"
    _run(capsys, store, "capture", "--tenant", TENANT, "--user", USER, "--source-type", "cli", "--content", "Parity likes tea.")
    query = ("--tenant", TENANT, "--user", USER, "--query", "tea")

    full = _run(capsys, store, "search", *query)
    lean = _run(capsys, store, "search", *query, "--lean", "--token-budget", "400")
    deep = _run(capsys, store, "deep-search", *query, "--lean", "--token-budget", "400")

    assert "explain" in full
    assert "explain" not in lean and "explain" not in deep
    assert lean["token_budget"] == 400 and deep["token_budget"] == 400
    assert lean["hits"]


def test_search_session_read_still_needs_a_session_token(tmp_path: Path) -> None:
    """``--session-id`` is the working-memory read: no flag may stand in for the token."""

    with pytest.raises(PermissionError):
        cli.main(["--store", str(tmp_path / "store.json"), "search", "--tenant", TENANT, "--query", "tea", "--session-id", "s1"])


def test_search_rejects_an_unparseable_evaluated_at(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        cli.main([
            "--store", str(tmp_path / "store.json"), "search", "--tenant", TENANT, "--query", "tea",
            "--evaluated-at", "not-a-date",
        ])


def test_new_flags_parse_to_the_tool_defaults() -> None:
    parser = cli.build_parser()

    forget = ["forget", "--tenant", TENANT, "--cid", "c"]
    assert parser.parse_args(forget).all_branches is True
    assert parser.parse_args([*forget, "--no-all-branches"]).all_branches is False

    working = [
        "working-query", "--tenant", TENANT, "--session-id", "s", "--user", USER, "--agent-id", "a",
        "--task-id", "t", "--branch", "main", "--as-of", "2030-01-01T00:00:00+00:00",
    ]
    assert (parser.parse_args(working).limit, parser.parse_args(working).kind) == (None, [])
    narrowed = parser.parse_args([*working, "--limit", "3", "--kind", "goal", "--kind", "note"])
    assert (narrowed.limit, narrowed.kind) == (3, ["goal", "note"])

    prefetch = parser.parse_args(["prefetch", "--tenant", TENANT, "--candidates", "[]"])
    assert (prefetch.role, prefetch.user, prefetch.capability_tag, prefetch.purpose) == ("agent", None, [], None)


def test_prefetch_and_preference_accept_the_added_arguments(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = tmp_path / "store.json"
    _run(capsys, store, "capture", "--tenant", TENANT, "--user", USER, "--source-type", "cli", "--content", "Parity likes tea.")

    preference = _run(
        capsys, store, "preference", "--tenant", TENANT, "--user", USER, "--category", "tone", "--statement", "Be brief.",
        "--explicit", "--access-policy", json.dumps({"tenant": TENANT}),
    )
    prefetched = _run(
        capsys, store, "prefetch", "--tenant", TENANT,
        "--candidates", json.dumps([{"query": "tea", "probability": 0.9, "reason": "parity"}]),
        "--role", "reader", "--user", USER, "--capability-tag", "parity", "--purpose", "testing",
    )

    assert preference["id"]
    assert prefetched["results"][0]["executed"] is True
    with pytest.raises(ValueError, match="--access-policy must be a JSON object"):
        cli.main([
            "--store", str(store), "preference", "--tenant", TENANT, "--user", USER, "--category", "tone",
            "--statement", "Be brief.", "--access-policy", "[]",
        ])


def test_forget_resolves_a_preference_hit_id_only_for_its_owner(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = tmp_path / "store.json"
    cid = _run(capsys, store, "capture", "--tenant", TENANT, "--user", USER, "--source-type", "cli",
               "--content", "Parity likes tea.")["cid"]
    pref = _run(capsys, store, "preference", "--tenant", TENANT, "--user", USER, "--category", "tone",
                "--statement", "Be brief.", "--explicit", "--evidence-cid", cid)["id"]

    # Preferences are visible only to their owner, so without --user the hit id stays unresolved.
    assert not _run(capsys, store, "forget", "--tenant", TENANT, "--cid", pref)["erased"]
    erased = _run(capsys, store, "forget", "--tenant", TENANT, "--cid", pref, "--user", USER)
    assert erased["erased"] and erased["erased_cids"] == [cid]
    assert erased["resolved_from"] == {"kind": "preference", "id": pref}


def test_assert_fact_alias_writes_a_fact(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = tmp_path / "store.json"
    captured = _run(capsys, store, "capture", "--tenant", TENANT, "--user", USER, "--source-type", "cli", "--content", "Parity likes tea.")

    asserted = _run(
        capsys, store, "assert-fact", "--tenant", TENANT, "--user", USER, "--subject", "parity", "--predicate", "likes",
        "--object", "tea", "--evidence-cid", captured["cid"], "--trust-tier", "0", "--source-trust-tier", "0",
    )

    assert asserted["security"]["operation"] == "assert_fact"


@pytest.mark.parametrize(
    ("alias", "command", "arguments"),
    [
        (
            "schedule-intention",
            "intention-schedule",
            ["--user", USER, "--agent", "a", "--trigger-expression", "{}", "--action", "{}",
             "--due-at", "2030-01-01T00:00:00+00:00", "--evidence-cid", "c", "--reschedule-history", "[]"],
        ),
        ("cancel-intention", "intention-cancel", ["--intention-id", "i"]),
        ("update-intention", "intention-update", ["--intention-id", "i", "--user", USER, "--agent", "a"]),
        (
            "evaluate-intentions",
            "intention-evaluate",
            ["--evaluated-at", "2030-01-01T00:00:00+00:00", "--trigger-context", "{}", "--operating-point", "{}"],
        ),
        ("list-intentions", "intention-list", []),
    ],
)
def test_an_mcp_name_alias_is_held_to_the_session_gate_of_its_command(
    tmp_path: Path, alias: str, command: str, arguments: list[str]
) -> None:
    """The gate is keyed on the command name, so an alias must not walk round it."""

    with pytest.raises(SystemExit, match=f"{command} requires --session-token"):
        cli.main(["--store", str(tmp_path / "store.json"), alias, "--tenant", TENANT, *arguments])


def test_propose_and_record_commands_run_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = tmp_path / "store.json"

    trajectory = _run(
        capsys, store, "trajectory-record", "--tenant", TENANT, "--user", USER, "--session", "s", "--task", "parity task",
        "--steps", json.dumps([{"action": "x", "error": "boom"}]), "--outcome", "failure", "--reward", "0",
        "--memory-version", "v1",
    )
    lesson = _run(capsys, store, "lesson-propose", "--trajectory-id", trajectory["id"])
    procedure = _run(capsys, store, "procedure-propose", "--lesson-id", lesson["id"])

    assert trajectory["id"] and lesson["id"] and procedure["id"]


def test_observation_commands_run_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = tmp_path / "store.json"

    # Flat alias
    upserted = _run(
        capsys, store, "observation-upsert",
        "--tenant", TENANT, "--user", USER,
        "--subject", "python", "--topic", "typing",
        "--content", "Python 3.12 supports PEP 695 type parameter syntax.",
    )
    assert upserted["observation_id"]
    obs_id = upserted["observation_id"]

    got = _run(
        capsys, store, "observation-get",
        "--tenant", TENANT, "--user", USER,
        "--observation-id", obs_id,
    )
    assert got["observation_id"] == obs_id
    assert got["subject"] == "python"

    listed = _run(
        capsys, store, "observation-list",
        "--tenant", TENANT, "--user", USER,
    )
    assert len(listed) >= 1
    assert any(o["observation_id"] == obs_id for o in listed)

    reconciled = _run(
        capsys, store, "observation-reconcile",
        "--tenant", TENANT, "--user", USER,
        "--subject", "python", "--topic", "typing",
        "--content", "Python 3.12 supports PEP 695 and PEP 698.",
    )
    assert "observation" in reconciled
    assert "is_contradiction" in reconciled

    # Grouped command
    grouped_listed = _run(
        capsys, store, "observation", "list",
        "--tenant", TENANT, "--user", USER,
    )
    assert len(grouped_listed) >= 1


def test_knowledge_page_commands_run_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = tmp_path / "store.json"

    # Flat alias
    created = _run(
        capsys, store, "knowledge-page-create",
        "--tenant", TENANT, "--user", USER,
        "--path", "languages/python",
        "--title", "Python Language Guide",
        "--content-markdown", "# Python\n\nPython is a versatile programming language.",
    )
    assert created["page_id"]
    page_id = created["page_id"]

    got = _run(
        capsys, store, "knowledge-page-get",
        "--tenant", TENANT, "--user", USER,
        "--page-id", page_id,
    )
    assert got["page_id"] == page_id
    assert got["title"] == "Python Language Guide"

    listed = _run(
        capsys, store, "knowledge-page-list",
        "--tenant", TENANT, "--user", USER,
    )
    assert len(listed) >= 1
    assert any(p["page_id"] == page_id for p in listed)

    updated = _run(
        capsys, store, "knowledge-page-update",
        "--tenant", TENANT, "--user", USER,
        "--page-id", page_id,
        "--title", "Python 3 Guide",
    )
    assert updated["title"] == "Python 3 Guide"

    refreshed = _run(
        capsys, store, "knowledge-page-refresh",
        "--tenant", TENANT, "--user", USER,
        "--page-id", page_id,
    )
    assert refreshed["page_id"] == page_id

    rendered = _run(
        capsys, store, "knowledge-page-render-markdown",
        "--tenant", TENANT, "--user", USER,
        "--page-id", page_id,
    )
    assert "markdown" in rendered
    assert "Python 3 Guide" in rendered["markdown"]

    # Grouped command
    grouped_listed = _run(
        capsys, store, "knowledge-page", "list",
        "--tenant", TENANT, "--user", USER,
    )
    assert len(grouped_listed) >= 1

