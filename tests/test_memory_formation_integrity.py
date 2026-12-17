"""Memory forms only from what the person said, and repairs remove what did not."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience.runtime import LearningRuntime, project_observations_enabled
from mnemosyne.gate import Candidate, PromotionGate, canary_branch_name, sweep_stale_canaries
from mnemosyne.host_envelopes import is_host_envelope_only, strip_host_envelopes
from mnemosyne.memory_repair import apply_memory_repair, plan_memory_repair
from mnemosyne.models import Evidence
from mnemosyne.privacy import DOB_RE
from mnemosyne.project_observations import is_agent_instruction_path
from mnemosyne.sqlite_engine import SqliteEngine

TASK_NOTICE = (
    "<task-notification>\n<task-id>w49u6h08n</task-id>\n<status>completed</status>\n"
    "<summary>Fixture run: My manager is Priya. My dentist is Dr Okafor.</summary>\n</task-notification>"
)
CONFIG_EVENT = {
    "name": "exec_command", "source": "tool", "call_id": "read", "check_id": "read-config",
    "command": "cat settings.json", "cwd": "/work/Atlas", "exit_code": 0, "status": "completed",
    "output": '{"database":"postgres","framework":"starlette"}',
}


def _rows(engine, tenant, collection):
    return [row for row in engine.export_tenant(tenant).get(collection, []) if row.get("branch", "main") == "main"]


def _projection_kinds(engine, tenant):
    return {row.get("calibration", {}).get("projection_kind") for row in _rows(engine, tenant, "assertions")}


# --- host envelopes ---------------------------------------------------------------


def test_strip_host_envelopes_keeps_only_human_text():
    assert strip_host_envelopes(TASK_NOTICE) == ""
    assert is_host_envelope_only(TASK_NOTICE)
    mixed = "<system-reminder>Today is Monday.</system-reminder>\nMy favourite editor is Helix."
    assert strip_host_envelopes(mixed) == "My favourite editor is Helix."
    assert not is_host_envelope_only("I live in Portland.")
    assert strip_host_envelopes("Compare a < b and b > c.") == "Compare a < b and b > c."
    assert strip_host_envelopes("<task-notification><summary>cut off") == ""


@pytest.mark.parametrize(
    "text, expected",
    [
        ('<relay from="coordinator" session="s">\n <note>Deploy the site.</note>\n</relay>', ""),
        ("This is an app-generated request for a suggested next user message. The user did not write this.", ""),
        ("Consolidate the supplied rollout summaries into `memory_summary.md` so another agent", ""),
        ("## Memory Writing Agent: Phase 2 (Consolidation)\n\nYou are a Memory Writing Agent.", ""),
        ('<in-app-browser-context source="ambient-ui-state">\nURL: file\n</in-app-browser-context>\n'
         "Add a dark mode.", "Add a dark mode."),
        ("<realtime_delegation><source>t</source><transcript_delta>user: Check my assignments.\n"
         "assistant: On it.</transcript_delta></realtime_delegation>", "Check my assignments."),
    ],
)
def test_host_generated_turns(text, expected):
    assert strip_host_envelopes(text) == expected


def test_extra_host_prompt_prefixes_are_configurable(monkeypatch):
    monkeypatch.setenv("MNEMOSYNE_HOST_PROMPT_PREFIXES", "Generate a title for this chat")
    assert strip_host_envelopes("Generate a title for this chat: hello") == ""


def test_host_notice_turn_never_becomes_user_memory(engine):
    tenant = str(uuid4())
    LearningRuntime(engine).observe_turn(tenant, "jake", "s1", TASK_NOTICE, "Noted.")
    user_rows = [row for row in _rows(engine, tenant, "evidence") if row.get("actor") == "user"]
    assert user_rows == []
    texts = " ".join(row.get("content", "") for row in _rows(engine, tenant, "observations"))
    assert "Priya" not in texts and "Okafor" not in texts


def test_human_text_around_a_notice_is_kept(engine):
    tenant = str(uuid4())
    text = "<system-reminder>Context.</system-reminder>\nMy name is Avery Lindqvist."
    LearningRuntime(engine).observe_turn(tenant, "jake", "s1", text, "Hello Avery.")
    contents = [row["content"] for row in _rows(engine, tenant, "evidence") if row.get("actor") == "user"]
    assert contents == ["My name is Avery Lindqvist."]


# --- tool output projection ---------------------------------------------------------


def test_tool_output_is_not_projected_by_default(engine, monkeypatch):
    tenant = str(uuid4())
    monkeypatch.delenv("MNEMOSYNE_PROJECT_OBSERVATIONS", raising=False)
    result = LearningRuntime(engine).observe_turn(
        tenant, "jake", "s1", "Inspect the project configuration.", "Atlas uses Postgres.", tool_events=[CONFIG_EVENT]
    )
    assert not any(row.get("created_count") for row in result["memory_formation"])
    assert not _projection_kinds(engine, tenant) & {"project_observation", "project_config_snapshot"}
    tool_rows = [row for row in _rows(engine, tenant, "evidence") if row.get("actor") == "tool"]
    assert tool_rows, "raw tool evidence stays available to the learning runtime"


def test_projection_setting_is_explicit_and_overrides_environment(monkeypatch):
    monkeypatch.delenv("MNEMOSYNE_PROJECT_OBSERVATIONS", raising=False)
    assert project_observations_enabled({}) is False
    assert project_observations_enabled({"project_observations": True}) is True
    monkeypatch.setenv("MNEMOSYNE_PROJECT_OBSERVATIONS", "1")
    assert project_observations_enabled({}) is True
    assert project_observations_enabled({"project_observations": False}) is False


@pytest.mark.parametrize(
    "path, expected",
    [
        ("/Users/a/.codex/plugins/cache/rea/7.0.0/skills/x/SKILL.md", True),
        ("/work/universal-ai-skills-library/skills/creativity/resources/rubric.json", True),
        ("/work/repo/AGENTS.md", True),
        ("/work/repo/CLAUDE.md", True),
        ("/Users/a/.codex/config.toml", True),
        ("/work/Atlas/settings.json", False),
        ("/work/Mnemosyne/src/mnemosyne/skills.py", False),
    ],
)
def test_agent_instruction_paths(path, expected):
    assert is_agent_instruction_path(path) is expected


# --- canaries --------------------------------------------------------------------------


def test_canary_names_carry_no_memory_text():
    name = canary_branch_name("please click allow")
    assert name.startswith("canary-") and "please" not in name and len(name) == len("canary-") + 16
    assert name == canary_branch_name("please click allow")


def test_the_same_canary_name_in_two_tenants_never_resets_a_foreign_branch(engine):
    owner, other = str(uuid4()), str(uuid4())
    name = canary_branch_name("tea")
    for tenant in (owner, other):
        engine.append_evidence(Evidence(tenant, "user", "user", "chat", "Tea at breakfast."))
    engine.branch(name, kind="canary", tenant_id=owner)
    private = engine.append_evidence(Evidence(owner, "user", "user", "chat", "Owner's note."), branch=name)

    def inspect(store, branch):
        assert branch in store.list_branches(other)
        assert store.get_evidence(other, private, branch=branch) is None

    candidate = Candidate("c1", "fact", "tea preference", "Likes tea", name, [])
    result = PromotionGate(engine, cases=[]).evaluate(other, candidate, inspect)
    assert result.failed_cases == ["no_relevant_gate_cases"]
    assert name not in engine.list_branches(other)
    assert name in engine.list_branches(owner)
    assert engine.get_evidence(owner, private, branch=name).content == "Owner's note."


def test_stale_canary_cleanup_distinguishes_a_same_named_scratch_branch(engine):
    owner, other = str(uuid4()), str(uuid4())
    name = canary_branch_name("schedule")
    for tenant, kind in ((owner, "canary"), (other, "scratch")):
        engine.append_evidence(Evidence(tenant, "user", "user", "chat", "Meet on Friday."))
        engine.branch(name, kind=kind, tenant_id=tenant)
    later = datetime.now(UTC) + timedelta(hours=2)
    assert sweep_stale_canaries(engine, other, now=later) == []
    assert sweep_stale_canaries(engine, owner, now=later) == [name]
    assert name in engine.list_branches(other) and name not in engine.list_branches(owner)


def test_a_candidate_cannot_replace_a_users_existing_scratch_branch(engine):
    owner = str(uuid4())
    name = canary_branch_name("Friday")
    engine.append_evidence(Evidence(owner, "user", "user", "chat", "Meeting."))
    engine.branch(name, kind="scratch", tenant_id=owner)
    cid = engine.append_evidence(Evidence(owner, "user", "user", "chat", "Draft agenda."), branch=name)
    candidate = Candidate("c1", "fact", "meeting date", "Meet on Friday", name, [])
    with pytest.raises(ValueError, match="canary"):
        PromotionGate(engine, cases=[]).evaluate(owner, candidate, lambda *_: pytest.fail("overwrote scratch"))
    assert engine.get_evidence(owner, cid, branch=name).content == "Draft agenda."


@pytest.mark.parametrize("method", ["branch", "merge", "discard"])
def test_canary_errors_do_not_retry_an_operation_without_its_tenant(method, monkeypatch):
    engine = LocalMemoryEngine()
    gate = PromotionGate(engine, cases=[])
    calls = []

    def broken(*args, tenant_id=None, **kwargs):
        calls.append(tenant_id)
        raise TypeError("invalid stored data")

    monkeypatch.setattr(engine, method, broken)
    with pytest.raises(TypeError, match="invalid stored data"):
        getattr(gate, "_" + method)("check", "tenant")
    assert calls == ["tenant"]


def test_failed_gate_evaluation_discards_its_canary(tmp_path):
    engine = SqliteEngine(tmp_path / "store")
    engine.append_evidence(Evidence(tenant_id="t", user_id="jake", actor="user", source_type="chat",
                                    content="I prefer tea."))
    gate = PromotionGate(engine, cases=[])
    candidate = Candidate("c1", "fact", "tea preference", "jake prefers tea", canary_branch_name("tea"), [])

    def explode(_engine, _branch):
        raise RuntimeError("provider timeout")

    with pytest.raises(RuntimeError):
        gate.evaluate("t", candidate, explode)
    assert candidate.branch not in engine.list_branches("t")


def test_sweep_removes_only_stale_canaries(tmp_path):
    engine = SqliteEngine(tmp_path / "store")
    engine.append_evidence(Evidence(tenant_id="t", user_id="jake", actor="user", source_type="chat",
                                    content="I prefer tea."))
    engine.branch("canary-old", kind="canary", tenant_id="t")
    engine.branch("scratch-keep", kind="scratch", tenant_id="t")
    later = datetime.now(UTC) + timedelta(hours=2)
    assert sweep_stale_canaries(engine, "t", now=later) == ["canary-old"]
    assert set(engine.list_branches("t")) == {"main", "scratch-keep"}
    engine.branch("canary-live", kind="canary", tenant_id="t")
    assert sweep_stale_canaries(engine, "t") == []


# --- privacy -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("The user's date of birth is July 4, 1990.", True),
        ("DOB: 1990-07-04", True),
        ("I was born on 4th July 1990", True),
        ("Birthday: Jul. 4th, 1990", True),
        ("The meeting is July 4, 1990", False),
        ("born in 1990", False),
    ],
)
def test_date_of_birth_phrasings(text, expected):
    assert bool(DOB_RE.search(text)) is expected


# --- repair ---------------------------------------------------------------------------


def test_memory_repair_removes_non_personal_memory_and_keeps_the_person(tmp_path, monkeypatch):
    engine = SqliteEngine(tmp_path / "store")
    runtime = LearningRuntime(engine)
    monkeypatch.setenv("MNEMOSYNE_PROJECT_OBSERVATIONS", "1")  # reproduce the earlier releases
    runtime.observe_turn("t", "jake", "s1", "Inspect the project configuration.", "Done.", tool_events=[CONFIG_EVENT])
    monkeypatch.delenv("MNEMOSYNE_PROJECT_OBSERVATIONS")
    runtime.observe_turn("t", "jake", "s2", "My name is Avery Lindqvist and I live in Portland.", "Nice to meet you.")
    # A notice stored as a user turn by an older release.
    notice_cid = engine.append_evidence(Evidence(tenant_id="t", user_id="jake", actor="user",
                                                 source_type="learning_turn", content=TASK_NOTICE))
    engine.branch("canary-please click allow", kind="canary", tenant_id="t")

    plan = plan_memory_repair(engine, "t")
    assert plan["tool_derived_assertions"] > 0
    assert plan["host_envelope_user_turns"] == 1
    assert plan["canary_branches"] == ["canary-please click allow"]
    personal_before = [row for row in _rows(engine, "t", "assertions")
                       if row.get("calibration", {}).get("projection_kind") == "direct_user"]

    report = apply_memory_repair(engine, "t")
    assert report["ok"], report["errors"]
    assert report["deleted_assertions"] == plan["tool_derived_assertions"]
    assert not _projection_kinds(engine, "t") & {"project_observation", "project_config_snapshot", "consolidated_fact"}
    assert [row for row in _rows(engine, "t", "assertions")
            if row.get("calibration", {}).get("projection_kind") == "direct_user"] == personal_before
    assert engine.get_evidence("t", notice_cid) is None
    assert "canary-please click allow" not in engine.list_branches("t")
    assert [row for row in _rows(engine, "t", "evidence") if row.get("actor") == "tool"]
    hits = engine.retrieve("Where does Avery live?", tenant_id="t", filt={"tenant": "t", "user_id": "jake"})
    assert any("Portland" in hit.text for hit in hits.hits)
    again = plan_memory_repair(engine, "t")
    assert again["tool_derived_assertions"] == 0 and again["host_envelope_user_turns"] == 0


def test_memory_repair_removes_pages_built_only_from_tool_output(tmp_path, monkeypatch):
    import json as _json

    engine = SqliteEngine(tmp_path / "store")
    runtime = LearningRuntime(engine)
    runtime.observe_turn("t", "jake", "s1", "Inspect the project configuration.", "Done.", tool_events=[CONFIG_EVENT])
    runtime.observe_turn("t", "jake", "s2", "My name is Avery Lindqvist.", "Hi Avery.")
    tool_cid = next(row["cid"] for row in _rows(engine, "t", "evidence") if row.get("actor") == "tool")
    user_cid = next(row["cid"] for row in _rows(engine, "t", "evidence") if row.get("actor") == "user")
    now = datetime.now(UTC).isoformat()
    with engine._lock:
        conn = engine._connect("t")
        with conn:
            for page_id, cids in (("tool-page", [tool_cid]), ("mixed-page", [tool_cid, user_cid]), ("user-page", [user_cid])):
                conn.execute(
                    "INSERT INTO knowledge_pages (tenant_id, branch, page_id, path, title, content_markdown, "
                    "source_evidence_cids, created_at, updated_at) VALUES (?, 'main', ?, ?, ?, '# x', ?, ?, ?)",
                    ("t", page_id, "topics/" + page_id, page_id, _json.dumps(cids), now, now),
                )
    plan = plan_memory_repair(engine, "t")
    assert plan["knowledge_pages_to_delete"] == 1 and plan["knowledge_pages_to_refresh"] == 1
    report = apply_memory_repair(engine, "t")
    assert report["ok"], report["errors"]
    with engine._lock:
        pages = dict(engine._connect("t").execute("SELECT page_id, status FROM knowledge_pages").fetchall())
    assert pages == {"mixed-page": "stale", "user-page": "active"}


def test_memory_repair_keeps_consolidated_facts_the_person_stated(tmp_path, monkeypatch):
    engine = SqliteEngine(tmp_path / "store")
    runtime = LearningRuntime(engine)
    monkeypatch.setenv("MNEMOSYNE_PROJECT_OBSERVATIONS", "1")  # reproduce the earlier releases
    runtime.observe_turn("t", "jake", "s1", "Inspect the project configuration.", "Done.", tool_events=[CONFIG_EVENT])
    monkeypatch.delenv("MNEMOSYNE_PROJECT_OBSERVATIONS")
    runtime.observe_turn("t", "jake", "s2", "My name is Avery Lindqvist and I live in Portland.", "Nice to meet you.")
    with engine._lock:
        conn = engine._connect("t")
        with conn:  # consolidation stamps this kind on user-backed and tool-backed facts alike
            conn.execute("UPDATE assertions SET calibration = json_set(calibration, '$.projection_kind', 'consolidated_fact')")
        stated = {row[0] for row in conn.execute(
            "SELECT a.id FROM assertions a WHERE EXISTS (SELECT 1 FROM json_each(a.source_evidence_cids) s "
            "JOIN evidence e ON e.cid = s.value WHERE e.actor = 'user')"
        )}
    assert stated
    report = apply_memory_repair(engine, "t")
    assert report["ok"], report["errors"]
    assert report["deleted_assertions"] > 0
    assert {row["id"] for row in _rows(engine, "t", "assertions")} == stated


# --- change-log housekeeping ----------------------------------------------------------


def _seed_change_log(engine, tenant, rows):
    with engine._lock:
        conn = engine._connect(tenant)
        with conn:
            conn.executemany(
                "INSERT INTO memory_source_changes(tenant_id, revision, collection, branch, item_id) VALUES (?, ?, 'evidence', 'main', ?)",
                [(tenant, revision, f"cid-{revision}") for revision in range(1, rows + 1)],
            )
            conn.execute(
                "INSERT INTO memory_source_revisions(tenant_id, revision) VALUES (?, ?) "
                "ON CONFLICT(tenant_id) DO UPDATE SET revision = excluded.revision",
                (tenant, rows),
            )


def test_model_history_checks_the_window_before_reading_changes(tmp_path):
    with SqliteEngine(tmp_path / "store") as engine:
        _seed_change_log(engine, "t", 4097)
        conn = engine._connect("t")
        queries = []
        conn.set_trace_callback(queries.append)
        try:
            assert engine.mental_model_source_changes("t", "main", 0) == [("*", "*", "*")]
            assert not any("from memory_source_changes" in q.lower() for q in queries)
            changes = engine.mental_model_source_changes("t", "main", 1)
            assert any("from memory_source_changes" in q.lower() for q in queries)
        finally:
            conn.set_trace_callback(None)
        assert len(changes) == 4096 and changes[0][2] == "cid-2" and changes[-1][2] == "cid-4097"


def test_change_log_trims_in_bounded_batches(tmp_path):
    engine = SqliteEngine(tmp_path / "store")
    engine.append_evidence(Evidence(tenant_id="t", user_id="jake", actor="user", source_type="chat", content="hi"))
    with engine._lock:
        engine._connect("t").execute("DELETE FROM memory_source_changes")
        engine._connect("t").commit()
    _seed_change_log(engine, "t", 20000)
    assert engine.trim_source_changes("t", max_rows=1000) == 1000
    removed = engine.trim_source_changes("t", batch=3000)
    with engine._lock:
        remaining, low = engine._connect("t").execute(
            "SELECT count(*), min(revision) FROM memory_source_changes WHERE tenant_id = 't'"
        ).fetchone()
    assert removed == 20000 - 4096 - 1000
    assert remaining == 4096 and low == 20000 - 4096 + 1


def test_change_log_maintenance_does_not_queue_a_reader_behind_a_writer(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    store = SqliteEngine(tmp_path)
    _seed_change_log(store, "t", store.SOURCE_CHANGE_WINDOW + 1)
    conn = store._connect("t")
    conn.execute("PRAGMA busy_timeout=8000")
    peer = SqliteEngine(tmp_path)
    writer = peer._connect("t")
    store._TRIM_EVERY = 1
    try:
        with ThreadPoolExecutor(1) as executor, writer:
            writer.execute("BEGIN IMMEDIATE")
            result = executor.submit(store.get_evidence, "t", "missing")
            assert result.result(timeout=2) is None
            assert conn.execute("SELECT min(revision) FROM memory_source_changes").fetchone()[0] == 1
        assert store.get_evidence("t", "missing") is None
        assert conn.execute("SELECT min(revision) FROM memory_source_changes").fetchone()[0] == 2
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 8000
    finally:
        store.close()
        peer.close()


@pytest.mark.parametrize("writer", ["access", "learning"])
def test_background_writes_preserve_the_callers_busy_timeout(tmp_path, writer):
    from collections import Counter
    import sqlite3
    from mnemosyne.experience.store import LearningStore

    engine = SqliteEngine(tmp_path)
    peer = SqliteEngine(tmp_path)
    conn = engine._connect("t")
    conn.execute("PRAGMA busy_timeout=178")
    def write():
        if writer == "learning":
            with LearningStore(engine).transaction("t", nowait=True):
                pass
        else:
            engine._write_access_batches([{("t", "main"): (Counter(), {"missing"})}])

    try:
        with peer._connect("t") as other:
            other.execute("BEGIN IMMEDIATE")
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                write()
            assert not conn.in_transaction
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 178
        write()
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 178
    finally:
        peer.close()
        engine.close()


def test_relation_update_trigger_no_longer_bulk_deletes(tmp_path):
    engine = SqliteEngine(tmp_path / "store")
    engine.append_evidence(Evidence(tenant_id="t", user_id="jake", actor="user", source_type="chat", content="hi"))
    with engine._lock:
        sql = engine._connect("t").execute(
            "SELECT sql FROM sqlite_master WHERE name = 'memory_source_relations_update'"
        ).fetchone()[0]
    assert "revision - 4096" not in sql


def test_memory_repair_clears_change_backlog_first(tmp_path):
    engine = SqliteEngine(tmp_path / "store")
    engine.append_evidence(Evidence(tenant_id="t", user_id="jake", actor="user", source_type="chat", content="hi"))
    with engine._lock:
        engine._connect("t").execute("DELETE FROM memory_source_changes")
        engine._connect("t").commit()
    _seed_change_log(engine, "t", 9000)
    assert plan_memory_repair(engine, "t")["source_change_backlog_upper_bound"] > 0
    report = apply_memory_repair(engine, "t")
    assert report["ok"] and report["trimmed_source_changes"] == 9000 - 4096


def test_replaying_user_formation_does_not_reload_unrequested_tool_bodies(tmp_path, monkeypatch):
    monkeypatch.delenv("MNEMOSYNE_PROJECT_OBSERVATIONS", raising=False)
    with SqliteEngine(tmp_path) as store:
        runtime = LearningRuntime(store)
        events = [{**CONFIG_EVENT, "output": f"output {i}", "call_id": str(i)} for i in range(13)]
        observed = runtime.observe_turn("t", "u", "s", "My name is Elena.", "Understood.", tool_events=events)
        episode = runtime.episode("t", observed["episode_id"])
        tools = {e["source_cid"] for e in episode["tool_events"]}
        assert len(tools) == 13
        reads = []
        conn = store._connect("t")
        conn.set_trace_callback(reads.append)
        try:
            projections = runtime._project_episode_memory("t", episode)
        finally:
            conn.set_trace_callback(None)
        assert projections and all(p["source_cid"] not in tools for p in projections)
        fetched = [q for q in reads if "FROM EVIDENCE " in q.upper() and
                   ("CONTENT" in q.upper() or "*" in q) and any(cid in q for cid in tools)]
        assert not fetched, f"Re-read tool bodies {len(fetched)} times"
