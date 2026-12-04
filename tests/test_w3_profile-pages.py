"""Wave-3 profile and knowledge-page regressions."""

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.sqlite_engine import SqliteEngine


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    store = (LocalMemoryEngine() if request.param == "local"
             else SqliteEngine(tmp_path / "memory"))
    yield store
    store.close()


@pytest.mark.parametrize(("text", "expected"), [
    ("Never use emojis.", "global"),
    ("I prefer tabs.", "global"),
    ("Always run the linter before pushing.", "global"),
    ("From now on, answer in British English.", "global"),
    ("Use uv instead of pip from now on.", "global"),
    ("My preference is pnpm over npm.", "global"),
    ("I'd rather you ran the tests before committing.", "global"),
    ("Always include:\n- the failing test name\n- the exact command", "global"),
    ("I love this, thanks!", None),
    ("I hate that this keeps breaking.", None),
    ("I like how you structured the report.", None),
    ("Always include:", None),
    ("Please keep answers short.", "session"),
])
def test_learned_profile_preferences_need_a_standing_statement(engine, text, expected):
    tools = MemoryTools(engine)
    tools.observe_turn("t", "u", "s1", text, "ok", source_trust_tier=0)
    tools._refresh_user_model()
    entries = [e for e in tools.user_model.entries.values() if e.status == "active"]
    if expected is None:
        assert entries == []
        return
    assert len(entries) == 1
    assert ("session" if entries[0].scope.get("session_id") else "global") == expected
    if text.startswith("Always include:"):
        assert entries[0].statement == "Always include: the failing test name; the exact command"


def test_ordinary_turns_do_not_decay_stated_preferences():
    tools = MemoryTools(LocalMemoryEngine())

    def confidences():
        tools._refresh_user_model()
        return {e.statement: e.confidence for e in tools.user_model.entries.values()
                if e.status == "active"}

    for index, text in enumerate([
        "I prefer short answers.", "I prefer dark mode in the editor.",
        "Can you write longer answers for the design doc section?",
        "The light mode screenshot looks broken.",
        "From now on, answer in American English.",
    ]):
        tools.observe_turn("t", "u", f"s{index}", text, "ok", source_trust_tier=0)
    values = confidences()
    assert values["I prefer short answers."] == values["I prefer dark mode in the editor."] == 0.9

    tools.observe_turn("t", "u", "s9", "I prefer detailed answers.", "ok", source_trust_tier=0)
    assert confidences()["I prefer short answers."] < 0.9


def _preference_rows(engine, statement):
    return [row for row in engine.export_tenant("t")["preferences"] if row["statement"] == statement]


def _search_kinds(tools, query):
    return {hit.get("kind") for hit in tools.search("t", query, user_id="u")["hits"]}


def test_preference_reaches_profile_and_profile_closes_its_twin(engine):
    tools = MemoryTools(engine)
    result = tools.preference("t", "u", "format", "Prefers tables for comparisons.", explicit=True)
    assert result["id"] and result["profile_id"]
    replay = tools.preference("t", "u", "format", "Prefers tables for comparisons.", explicit=True)
    assert (replay["id"], replay["profile_id"]) == (result["id"], result["profile_id"])
    relevant = tools.profile_get_relevant("t", "u")
    assert "Prefers tables for comparisons." in str(relevant)

    tools.observe_turn("t", "u", "s1", "Never use emojis in commit messages.", "ok", source_trust_tier=0)
    tools._refresh_user_model()
    entry = next(e for e in tools.user_model.entries.values()
                 if e.statement == "Never use emojis in commit messages.")
    retired = tools.profile_retire("t", "u", entry.id)
    assert retired["preference_ids"]
    [row] = _preference_rows(engine, "Never use emojis in commit messages.")
    assert row["status"] == "retracted" and row["valid_to"]
    assert "preference" not in _search_kinds(tools, "emojis commit messages")

    corrected = tools.profile_correct("t", "u", result["profile_id"], "Prefers bullet lists for comparisons.")
    assert corrected["preference_ids"] == [result["id"]]
    assert [r["status"] for r in _preference_rows(engine, "Prefers tables for comparisons.")] == ["superseded"]
    [new_row] = _preference_rows(engine, "Prefers bullet lists for comparisons.")
    assert new_row["status"] == "active"
    active = [r for r in engine.export_tenant("t")["preferences"]
              if r["status"] == "active" and "comparisons" in r["statement"]]
    assert active == [new_row]


def test_restated_learned_preference_keeps_one_twin_without_statement_lookup(engine, monkeypatch):
    tools = MemoryTools(engine)
    monkeypatch.setattr(tools, "_active_preference_ids", lambda *args: [])  # as on Postgres
    for session in ("s1", "s2"):
        tools.observe_turn("t", "u", session, "Never use emojis.", "ok", source_trust_tier=0)
    assert len([r for r in _preference_rows(engine, "Never use emojis.") if r["status"] == "active"]) == 1
    tools._refresh_user_model()
    entry = next(e for e in tools.user_model.entries.values() if e.statement == "Never use emojis.")
    tools.profile_retire("t", "u", entry.id)
    assert {r["status"] for r in _preference_rows(engine, "Never use emojis.")} == {"retracted"}


def test_changed_knowledge_topic_is_rebuilt_on_the_next_tick(tmp_path):
    from mnemosyne.answering import AnswerReadContext
    from mnemosyne.knowledge_maintenance import KnowledgeMaintenanceWorker, read_knowledge_context
    from tests.test_automatic_knowledge import fact

    store = SqliteEngine(tmp_path / "kp")
    context = AnswerReadContext("tenant", user_id="alice", role="agent", source_trust_tier=1)
    for index in range(40):
        fact(store, f"Server{index:02d} runs Debian.", "runs", "Debian", entity=f"Server{index:02d}")
        fact(store, f"Server{index:02d} hosts billing.", "hosts", "billing", entity=f"Server{index:02d}")
    worker = KnowledgeMaintenanceWorker(store, context, max_batch=1)
    for _ in range(200):
        report = worker.run_once()
        if report["discovery_complete"] and not report["created"] and not report["updated"]:
            break
    # Unchanged pages do not use up the per-tick page budget.
    assert worker.run_once()["unchanged"] > 1

    fact(store, "Server07 runs Fedora.", "runs", "Fedora", entity="Server07")
    worker.run_once()
    pages = read_knowledge_context(store, context, "What OS does Server07 run?")
    assert pages and "Fedora" in pages[0]["text"]
    store.close()


def test_knowledge_page_list_filters_tags_and_prefix_before_limit(engine):
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.models import Evidence

    cid = engine.append_evidence(Evidence("t", "u", "user", "chat", "Atlas runs Debian.", trust_tier=1))
    for index in range(12):
        tagged = index >= 8  # the tagged pages sort last
        engine.knowledge_page_create(KnowledgePage(
            tenant_id="t", user_id="u", page_id=f"kp-{index:02d}",
            path=f"{'b' if tagged else 'a'}/page-{index:02d}", title=f"Page {index}",
            content_markdown="Atlas runs Debian.", source_evidence_cids=[cid],
            tags=["wanted"] if tagged else []))
    pages = engine.knowledge_page_list("t", tags=["wanted"], status="all", limit=3)
    assert [p.page_id for p in pages] == ["kp-08", "kp-09", "kp-10"]
    assert [p.page_id for p in engine.knowledge_page_list("t", path_prefix="b", status="all", limit=2)] == [
        "kp-08", "kp-09"]


def test_repeated_inference_never_becomes_a_stated_preference():
    from mnemosyne.security import SessionIdentity
    from mnemosyne.user_model import UserMemoryKind, UserModel, UserModelEntry, effective_authority

    model = UserModel()
    model.add_entry(UserModelEntry("t", "u", UserMemoryKind.EXPLICIT_PREFERENCE, "Prefers detailed answers."))
    for cid in ("c1", "c2", "c3"):
        entry_id = model.add_entry(UserModelEntry("t", "u", UserMemoryKind.INFERRED_PREFERENCE,
                                                  "Prefers terse answers.", confidence=0.55,
                                                  source_evidence_cids=[cid]))
    inferred = model.entries[entry_id]
    assert inferred.kind is UserMemoryKind.INFERRED_PREFERENCE
    assert effective_authority(inferred) < 3.0  # three ids from one session are not independent
    packet = model.context_packet("t", "u", {})
    assert [e["statement"] for e in packet["authoritative"]] == ["Prefers detailed answers."]

    for session in ("s2", "s3"):
        inferred.scope.setdefault("independent_sessions", ["s1"])
        model.corroborate_entry(inferred, "", session)
    assert inferred.kind is UserMemoryKind.INFERRED_PREFERENCE and inferred.confidence >= 0.85
    assert 3.0 <= effective_authority(inferred) < 4.0

    # Corroboration counters are not caller-supplied.
    tools = MemoryTools(LocalMemoryEngine())
    forged = tools.profile_propose_inference(
        "t", "u", "Prefers dark mode.", context={"corroboration_count": 50, "independent_sessions": ["a", "b", "c"]})
    assert set(tools.user_model.entries[forged["id"]].scope) == set()
    assert effective_authority(tools.user_model.entries[forged["id"]]) < 1.0
    signed = SessionIdentity("t", "u", "agent", 0, session_id="sess-1")
    tools.profile_propose_inference("t", "u", "Prefers dark mode.", session_identity=signed)
    assert tools.user_model.entries[forged["id"]].scope["independent_sessions"] == ["sess-1"]


@pytest.mark.parametrize(("text", "expected"), [
    ("Lint with ruff, not flake8.", False),
    ("Run npm ci instead of npm install in CI.", False),
    ("Check the Grafana board before every deploy.", False),
    ("Test UI changes in Safari too, not just Chrome.", False),
    ("Run the tests for this project with pytest -x -q from the repo root.", False),
    ("List dependencies in pyproject.toml, not requirements.txt.", False),
    ("Check the changelog whenever you bump a version.", False),
    ("Run pytest with -n auto in this repo.", False),
    ("Run the tests again.", True),
    ("Run pytest -k test_login.", True),
    ("Check the repo for unused imports.", True),
    ("Run the tests first.", True),
    ("Run npm ci instead of npm install?", True),
])
def test_standing_imperatives_are_not_one_off_requests(text, expected):
    from mnemosyne.context_composer import is_conversational_request

    assert is_conversational_request(text) is expected
    # Rows tagged before this rule existed are re-read from their text.
    assert is_conversational_request(text, {"memory_role": "conversational_request"}) is expected


def test_standing_imperative_evidence_is_delivered():
    from mnemosyne.context_composer import compose_context

    rule = "Run npm ci instead of npm install in CI."
    result = compose_context("Should the CI job use npm install?", {"hits": [
        {"id": "rule", "kind": "evidence", "text": rule, "provenance": ["source"]},
    ]}, 2048)
    assert rule in result["text"]
