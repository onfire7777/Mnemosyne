"""Regression tests for the eval-tracks batch (state tracking, write path, surface slices, latency)."""
from __future__ import annotations

import pytest

from eval import state_tracking


def test_state_tracking_generator_is_deterministic_and_split_disjoint():
    a = state_tracking.generate_cases(seed=3)
    b = state_tracking.generate_cases(seed=3)
    assert [(c.case_id, [s.text for s in c.statements]) for c in a] == [
        (c.case_id, [s.text for s in c.statements]) for c in b
    ]
    dev = {c.case_id for c in a if c.split == "dev"}
    held = {c.case_id for c in a if c.split == "heldout"}
    assert dev and held and not dev & held
    assert {c.kind for c in a} >= {"state", "revert", "restate", "history", "coexist", "two_hop"}


def test_state_tracking_scores_closed_outcomes_from_ids():
    case = state_tracking.Case("x", "state", "q", [])
    cids = {"current": {"c1"}, "stale": {"s1"}}
    stale_first = [{"id": "s1", "score": 2.0}, {"id": "a1", "provenance": ["c1"], "score": 1.0}]
    assert state_tracking.score_case(case, stale_first, cids)["outcome"] == "stale_above_current"
    labelled = [{"id": "c1"}, {"id": "s1", "metadata": {"earlier_statement_of": ["c1"]}}]
    got = state_tracking.score_case(case, labelled, cids)
    assert got == {"outcome": "current_above_stale", "stale_labelled": True, "tagged": True}
    two_hop = state_tracking.Case("y", "two_hop", "q", [])
    tie = [{"id": "c1", "score": 1.0}, {"id": "s1", "score": 1.0}, {"id": "c2", "score": 3.0}]
    hop_cids = {**cids, "current2": {"c2"}, "stale2": {"s2"}}
    assert state_tracking.score_case(two_hop, tie, hop_cids)["outcome"] == "loss"



def test_write_path_frames_split_by_frame_and_score_engine_state():
    from eval.write_path import cases, run_write_path

    splits = {cases.frame_split(f) for frames in cases.FACT_FRAMES.values() for f in frames}
    assert splits == {"dev", "heldout"}
    report = run_write_path.run_suite("local", "all")
    s = report["summary"]
    # Transient and third-party statements must never become facts about the user.
    assert s["false_memory_by_class"]["transient"] == 0.0
    assert s["false_memory_by_class"]["third_party"] == 0.0
    assert s["attribution_accuracy"] == 1.0
    assert 0.0 < s["extraction_recall"] <= 1.0
    assert s["update_applied"] + s["update_omitted"] + s["update_wrong"] == pytest.approx(1.0, abs=1e-3)


def test_surface_slices_floor_and_broken_variants():
    from eval import surface_slices

    a = surface_slices.generate(11)
    assert [(c.slice, [w.text for w in c.writes]) for c in a] == [
        (c.slice, [w.text for w in c.writes]) for c in surface_slices.generate(11)
    ]
    assert surface_slices.run_suite("local", 11)["floor_failures"] == []
    answerable = {"code", "cross_client", "multilingual", "updates", "write_path"}
    for variant in ("no_captures", "budget_1"):
        assert set(surface_slices.run_suite("local", 11, variant)["floor_failures"]) >= answerable
    dropped = set(surface_slices.run_suite("local", 11, "drop_user_id")["floor_failures"])
    assert {"cross_client", "write_path"} <= dropped


def _restatement_store(engine_factory, statements):
    from datetime import datetime, timedelta, timezone

    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.memory_formation import project_direct_user_memory
    from mnemosyne.models import Evidence

    tools = MemoryTools(engine_factory())
    base = datetime(2026, 2, 1, tzinfo=timezone.utc)
    cids = []
    for day, text in statements:
        cid = tools.engine.append_evidence(Evidence(
            tenant_id="t", user_id="u", actor="user", source_type="chat", content=text,
            created_at=base + timedelta(days=day), access_policy={"tenant": "t"},
        ))
        project_direct_user_memory(tools.engine, "t", cid)
        cids.append(cid)
    return tools, cids, (base + timedelta(days=60)).isoformat()


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_plain_language_restatement_is_served_above_and_labels_the_earlier(backend, tmp_path):
    from mnemosyne.compiler_context import annotate_hit_temporal_epistemic
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.sqlite_engine import SqliteEngine

    factory = LocalMemoryEngine if backend == "local" else (lambda: SqliteEngine(tmp_path))
    tools, (old, new), at = _restatement_store(factory, [
        (0, "My manager at work is Dana Whitfield."),
        (40, "I got moved to a new team, so my manager is now Priya Raman."),
    ])
    hits = tools.search("t", "Who is my manager?", user_id="u", lean=True, evaluated_at=at)["hits"]
    ids = [h["id"] for h in hits]
    assert ids.index(new) < ids.index(old)
    stale = hits[ids.index(old)]
    # The fact formed from the restatement can rank too (snake_case predicates index their parts).
    assert new in stale["metadata"]["earlier_statement_of"]
    assert old in hits[ids.index(new)]["metadata"]["later_statement_of"]
    assert "earlier_statement_of=" in annotate_hit_temporal_epistemic(stale)["supersession_note"]
    # A history question keeps the stored order and adds no tags.
    past = tools.search("t", "Who was my manager before?", user_id="u", lean=True, evaluated_at=at)["hits"]
    assert not any("earlier_statement_of" in h["metadata"] for h in past)


def test_less_trusted_restatement_does_not_demote_a_trusted_statement():
    from datetime import datetime, timedelta, timezone

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.models import Evidence

    tools = MemoryTools(LocalMemoryEngine())
    base = datetime(2026, 2, 1, tzinfo=timezone.utc)
    for day, tier, text in [(0, 0, "My manager at work is Dana Whitfield."),
                            (40, 2, "I got moved to a new team, so my manager is now Priya Raman.")]:
        tools.engine.append_evidence(Evidence(
            tenant_id="t", user_id="u", actor="user", source_type="chat", content=text, trust_tier=tier,
            created_at=base + timedelta(days=day), access_policy={"tenant": "t"},
        ))
    hits = tools.search("t", "Who is my manager?", user_id="u", lean=True,
                        evaluated_at=(base + timedelta(days=60)).isoformat())["hits"]
    assert hits and not any("earlier_statement_of" in h["metadata"] for h in hits)


def test_additive_statement_is_not_tagged_as_a_replacement():
    from mnemosyne.engine import LocalMemoryEngine

    tools, _, at = _restatement_store(LocalMemoryEngine, [
        (0, "I have a Corvane laptop for work."),
        (30, "I now also have a second laptop, a Tessar Book."),
    ])
    hits = tools.search("t", "What laptops do I have?", user_id="u", lean=True, evaluated_at=at)["hits"]
    assert not any("earlier_statement_of" in h["metadata"] for h in hits)


def test_perf_bench_prompt_cells_report_ratio_and_profile():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "eval" / "latency" / "perf_e2e_bench.py"
    spec = importlib.util.spec_from_file_location("perf_e2e_bench_under_test", path)
    bench = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bench)
    out = bench.run([40], calls=1, warmup=0, queries_n=2, prompt_chars=[60, 250])
    assert set(out["scaling_ratio"]) == {f"{e}/40/{s}" for e in ("local", "sqlite") for s in ("search", "prepare_context")}
    cell = out["cells"]["sqlite/40/search/250"]
    assert cell["p50_ms"] > 0 and cell["profile_top"] and "ncalls" in cell["profile_top"][0]


def test_warm_recall_server_previews_a_codex_subagent_prompt_with_record_false(tmp_path, monkeypatch):
    import importlib.util
    import sys
    import types
    from pathlib import Path

    stub = types.ModuleType("runtime")
    stub.AGENT, stub.ROOT, stub.STATE = "codex", Path("/nonexistent"), Path("/nonexistent")
    stub.configure_retrieval = stub.invoke = stub.open_facade = None
    monkeypatch.setitem(sys.modules, "runtime", stub)
    path = Path(__file__).resolve().parents[1] / "integrations/codex/recall_server.py"
    spec = importlib.util.spec_from_file_location("recall_server_subagent_under_test", path)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    calls = []

    def fake_execute(srv, tool, arguments, session_id, agent, deadline, connection=None, expires_at=None):
        calls.append((tool, dict(arguments), session_id))
        return {"compiled_context": {"text": "- favourite editor: Helix"}}, "provider"

    monkeypatch.setattr(server, "_execute_recall", fake_execute)
    srv = types.SimpleNamespace(state_dir=tmp_path, tenant_id="personal", user_id="owner", facade=None)
    payload = {"hook_event_name": "UserPromptSubmit", "session_id": "child", "turn_id": "t1", "cwd": str(tmp_path),
               "source": {"subagent": {"thread_spawn": {"parent_thread_id": "parent"}}},
               "prompt": "Which editor do I like?"}
    output, mode = server._handle_codex_user_prompt(srv, payload, 1.0)
    # The warm path hands the runtime the read-only preview unchanged, under the parent thread, and keeps no state.
    assert [(tool, arguments["record"], session) for tool, arguments, session in calls] == [
        ("prepare_context", False, "parent")]
    assert "Helix" in output["hookSpecificOutput"]["additionalContext"] and mode == "provider"
    assert not any(tmp_path.iterdir())


def test_recall_server_logs_one_line_per_request_without_query_text(tmp_path, monkeypatch):
    import importlib.util
    import json
    import socket
    import sys
    import tempfile
    import threading
    import types
    from pathlib import Path

    stub = types.ModuleType("runtime")
    stub.AGENT, stub.ROOT, stub.STATE = "codex", Path("/nonexistent"), Path("/nonexistent")
    stub.configure_retrieval = stub.invoke = stub.open_facade = None
    monkeypatch.setitem(sys.modules, "runtime", stub)
    path = Path(__file__).resolve().parents[1] / "integrations/codex/recall_server.py"
    spec = importlib.util.spec_from_file_location("recall_server_log_under_test", path)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)

    def fake_execute(srv, tool, arguments, session_id, agent, deadline, connection=None, expires_at=None):
        if arguments.get("query") == "abandon":
            raise server._ClientAbandoned()
        if arguments.get("query") == "boom":
            raise ValueError("private text")
        return {"ok": True}, ("local" if tool == "search" else "provider")

    monkeypatch.setattr(server, "_execute_recall", fake_execute)
    # The handler logs after its reply is sent, so wait for each request's log call, not on timing.
    logged = threading.Semaphore(0)
    real_log = server._log_request

    def log_request(*args):
        try:
            real_log(*args)
        finally:
            logged.release()

    monkeypatch.setattr(server, "_log_request", log_request)
    secret = "sentinel private query about my dentist"
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="mn-rl-") as sock_dir:
        sock_path = Path(sock_dir) / "recall.sock"
        srv = server.Server(str(sock_path), server.Handler)
        srv.state_dir = tmp_path
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def rpc(payload):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(30.0)
                    client.connect(str(sock_path))
                    client.sendall((json.dumps(payload) + "\n").encode())
                    reply = json.loads(client.makefile("rb").readline() or b"null")
                assert logged.acquire(timeout=30.0), "the request was never logged"
                return reply

            assert rpc({"tool": "prepare_context", "arguments": {"query": secret}, "session_id": "s1"})["mode"] == "provider"
            assert rpc({"tool": "search", "arguments": {"query": "abc"}})["mode"] == "local"
            assert rpc({"tool": "search", "arguments": {"query": "boom"}}) == {"error": "ValueError"}
            rpc({"tool": "search", "arguments": {"query": "abandon"}})
            # A read-only state dir still serves the recall.
            srv.state_dir = tmp_path / "missing"
            assert rpc({"tool": "search", "arguments": {"query": "abc"}})["mode"] == "local"
        finally:
            srv.shutdown()
            srv.server_close()
    log = tmp_path / "recall-requests.jsonl"
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert [r["mode"] for r in rows] == ["provider", "local", "error", "abandoned"]
    assert rows[0]["query_chars"] == len(secret) and rows[2]["error"] == "ValueError"
    assert all(r["seconds"] >= 0 and r["agent"] == "codex" for r in rows)
    assert secret not in log.read_text() and "s1" not in log.read_text()
    assert oct(log.stat().st_mode & 0o777) == "0o600"


def test_recall_report_summarises_hook_and_server_telemetry(tmp_path, capsys):
    import json
    from datetime import UTC, datetime

    from mnemosyne.cli import main
    from mnemosyne.hosts.deadlines import summarize_recall_telemetry

    at = datetime.now(UTC).replace(microsecond=0).isoformat()

    def write(name, rows):
        (tmp_path / name).write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")

    execution = lambda s: {"attempts": [{"mode": "provider", "seconds": s}]}  # noqa: E731
    write("deliveries.jsonl",
          [{"returned_at": at, "degraded": False, "retrieval_execution": execution(float(i + 1))} for i in range(5)]
          + [{"returned_at": at, "degraded": True, "retrieval_execution": execution(6.0)} for _ in range(3)])
    write("host-attempts.jsonl",
          [{"event": "UserPromptSubmit", "at": at, "attempts": [{"seconds": 9.0}]} for _ in range(2)]
          + [{"event": "UserPromptSubmit", "attempts": [{"seconds": 9.0}]},  # legacy row without at
             {"event": "SessionEnd", "at": at, "attempts": [{"seconds": 1.0}]},
             {"event": "Stop", "at": at}])
    write("recall-requests.jsonl", [{"at": at, "mode": "provider", "seconds": 0.5},
                                    {"at": at, "mode": "abandoned", "seconds": 4.0}])
    report = summarize_recall_telemetry(tmp_path, days=1)
    hook = report["hook"]["total"]
    assert (hook["n"], hook["full"], hook["degraded"], hook["empty"]) == (10, 0.5, 0.3, 0.2)
    assert (hook["wait_p50_seconds"], hook["wait_p95_seconds"]) == (6.0, 9.0)
    assert len(report["hook"]["per_day"]) == 1
    assert report["recall_server"]["total"]["empty"] == 0.5
    main(["recall-report", "--state-dir", str(tmp_path), "--days", "1"])
    assert json.loads(capsys.readouterr().out)["hook"]["total"]["n"] == 10


@pytest.mark.parametrize("sentence,predicate,obj", [
    ("My manager is Orla Vantrees.", "manager", "Orla Vantrees"),
    ("My phone is a Zenta Q4.", "phone", "a Zenta Q4"),
    ("My email is orla.v@quorvex.example.", "email", "orla.v@quorvex.example"),
    ("My manager is now Tobin Quarle.", "manager", "Tobin Quarle"),
    ("I moved to Lindmere last month.", "residence", "Lindmere"),
])
def test_possessive_identifier_and_moved_city_form_clean_facts(sentence, predicate, obj):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.mcp_tools import MemoryTools

    tools = MemoryTools(LocalMemoryEngine())
    assert tools.capture("t", "u", "user", "chat", sentence)["memory_formation"]["created_count"] >= 1
    rows = tools.engine.export_tenant("t")["assertions"]
    assert ("user", predicate, obj) in {(a["subject"], a["predicate"], a["object"]) for a in rows}
    assert tools.capture("t", "u", "user", "chat", sentence)["memory_formation"]["created_count"] == 0


@pytest.mark.parametrize("sentence", [
    "My coffee is cold.", "My day was terrible.", "My flight is delayed.", "My answer is no.",
    "My answer is No.", "My problem is the build keeps failing.", "My plan is to call Orla tomorrow.",
    "My flight is at 5 PM.", "My car is in the shop until Friday.",
    "My password is Hunter2.", "My PIN is 4821.", "My SSN is 123-45-6789.",
])
def test_transient_possessive_statements_form_no_fact(sentence):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.mcp_tools import MemoryTools

    tools = MemoryTools(LocalMemoryEngine())
    assert tools.capture("t", "u", "user", "chat", sentence)["memory_formation"]["created_count"] == 0


def test_possessive_identifier_update_supersedes_the_old_value():
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.mcp_tools import MemoryTools

    tools = MemoryTools(LocalMemoryEngine())
    tools.capture("t", "u", "user", "chat", "My manager is Orla Vantrees.")
    tools.capture("t", "u", "user", "chat", "My manager is now Tobin Quarle.")
    status = {a["object"]: a["status"] for a in tools.engine.export_tenant("t")["assertions"] if a["predicate"] == "manager"}
    assert status == {"Orla Vantrees": "superseded", "Tobin Quarle": "active"}
