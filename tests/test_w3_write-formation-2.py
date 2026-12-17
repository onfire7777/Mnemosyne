"""Regression tests for the wave-3 write-formation-2 batch."""

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.memory_formation import direct_user_clauses, project_direct_user_memory
from mnemosyne.models import Evidence
from mnemosyne.sqlite_engine import SqliteEngine


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    store = LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "memory")
    yield store
    store.close()


def source(engine, content, **kwargs):
    return engine.append_evidence(Evidence(
        tenant_id="t", user_id="alice", actor=kwargs.pop("actor", "user"),
        source_type=kwargs.pop("source_type", "chat"), content=content,
        trust_tier=kwargs.pop("trust_tier", 1),
        access_policy={"tenant": "t", "allow_principals": ["alice"]}, **kwargs,
    ))


def active(engine, predicate):
    return {row["object"] for row in engine.export_tenant("t")["assertions"]
            if row["predicate"] == predicate and row["status"] == "active"}


PASTED = [
    "Here is the candidate cover letter, summarize it:\n\nDear hiring manager,\n"
    "I work at Globex as a data engineer. I live in Austin.\nBest, Lee",
    "Can you draft a reply to this email from Sam:\nHi there, I live in Denver and I work at Initech.",
    "Fix the grammar in this sentence - I has a dog named Max and I lives in Rome",
    "Write a bio for my friend Tom in first person: I am a chef and I live in Lyon.",
    "Translate this to French:\nI live in Berlin.",
    "Dear Ana,\nI live in Oslo now.\n\nThanks, Bo\n\nCan you proofread this?",
    "I need you to translate this: I live in Berlin.",
    "Proofread my essay below.\n\nI grew up in Kyiv. I live in Lisbon now.",
]


@pytest.mark.parametrize("separator", ["\n", "\r\n", "\r", "\x85", "\u2028", "\u2029"])
def test_multiline_quotation_never_becomes_the_owners_memory(engine, separator):
    text = separator.join(["I work at Acme.", '“In my diary:', "I live in Madrid.", "I use Vim.”", "I live in Paris."])
    assert direct_user_clauses(text) == ["I work at Acme.", "I live in Paris."]
    project_direct_user_memory(engine, "t", source(engine, text))
    assert active(engine, "work_at") == {"Acme"}
    assert active(engine, "residence") == {"Paris"}
    assert all(row["object"] != "Madrid" for row in engine.export_tenant("t")["assertions"])


@pytest.mark.parametrize("text", PASTED)
def test_pasted_first_person_text_never_replaces_owner_facts(engine, text):
    assert direct_user_clauses(text) == []
    project_direct_user_memory(engine, "t", source(engine, "I live in Paris and I work at Acme."))
    project_direct_user_memory(engine, "t", source(engine, text))
    assert active(engine, "residence") == {"Paris"}
    assert active(engine, "work_at") == {"Acme"}


@pytest.mark.parametrize("text", [
    "Quick update:\nI moved to Berlin.", "My setup:\nI use Neovim.", "I write Python daily: mostly data work.",
    "I work at Acme - I live in Paris.",
])
def test_own_statements_with_headers_still_form(text):
    assert direct_user_clauses(text)


def test_third_person_owner_note_supersedes_and_keeps_original_quote(engine):
    project_direct_user_memory(engine, "t", source(engine, "I live in Paris."))
    project_direct_user_memory(engine, "t", source(engine, "User moved to Berlin."))
    assert active(engine, "residence") == {"Berlin"}
    row = next(row for row in engine.export_tenant("t")["assertions"]
               if row["predicate"] == "residence" and row["status"] == "active")
    assert row["calibration"]["source_quote"] == "User moved to Berlin."
    assert row["calibration"]["normalized_from"] == "third_person_owner_note"


@pytest.mark.parametrize("text,predicate", [
    ("The user prefers concise answers.", "prefer"),
    ("User's favorite color is blue.", "favorite_color"),
    ("Fact: the user works at Google.", "work_at"),
])
def test_third_person_owner_note_forms_facts(engine, text, predicate):
    project_direct_user_memory(engine, "t", source(engine, text))
    assert active(engine, predicate)


@pytest.mark.parametrize("note,form", [
    ("User uses Neovim.", "I use Neovim."), ("User chooses tabs.", "I choose tabs."),
    ("User misses Paris.", "I miss Paris."), ("User watches anime.", "I watch anime."),
    ("User goes running.", "I go running."), ("User studies law.", "I study law."),
])
def test_owner_note_verb_takes_its_first_person_form(note, form):
    from mnemosyne.memory_formation import _owner_first_person

    assert _owner_first_person(note) == form


@pytest.mark.parametrize("text,kwargs", [
    ("Sam lives in Denver.", {}),
    ("Users are admins.", {}),
    ("The user is an admin and the toggle is broken.", {}),
    ("User lives in Berlin.", {"source_type": "learning_turn"}),
    ("User lives in Berlin.", {"actor": "assistant"}),
])
def test_third_person_notes_outside_the_gate_form_nothing(engine, text, kwargs):
    result = project_direct_user_memory(engine, "t", source(engine, text, **kwargs))
    assert result["assertion_ids"] == []


@pytest.mark.parametrize("text,scope", [
    ("stop asking me before running read-only commands", "durable"),
    ("Stop adding emojis to commit messages.", "durable"),
    ("I'd rather you commit only when I ask.", "durable"),
    ("I would rather use tabs.", "durable"),
    ("From now on use uv for python", "durable"),
    ("Never use tabs.", "durable"),
    ("Keep your replies short.", "session"),
    ("keep your answers short and skip the emojis", "session"),
    ("Stop the dev server and restart it.", None),
    ("Keep the button blue.", None),
    ("Stop using the cached build, it is stale.", None),
    ("I'd rather not talk about it.", None),
    ("If I would rather use tabs, tell me.", None),
    ("Keep the migrations folder untouched for this task.", None),
])
def test_natural_preference_phrasings_reach_the_profile(text, scope):
    from mnemosyne.mcp_tools import MemoryTools

    tools = MemoryTools(engine=LocalMemoryEngine())
    tools.observe_turn("t", "alice", "s1", text, "OK.")
    entries = tools.profile_context("t", "alice", {"session_id": "s1"})["authoritative"]
    assert [entry["statement"] for entry in entries] == ([text] if scope else [])
    if scope:
        assert ("session_id" in entries[0]["scope"]) == (scope == "session")


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_third_session_copy_of_a_long_template_is_host_generated(kind, tmp_path):
    from mnemosyne.mcp_tools import MemoryTools

    store = LocalMemoryEngine() if kind == "local" else SqliteEngine(tmp_path / "memory")
    tools = MemoryTools(engine=store)
    template = "Suggest the next message the user is likely to send in this conversation. " * 4
    for index in range(3):
        tools.observe_turn("t", "alice", f"s{index}", f"{template}\nI work at Corp{index}.", "OK.")
    turns = sorted((ev for ev in store.export_tenant("t")["evidence"] if ev["actor"] == "user"),
                   key=lambda ev: ev["session_id"])
    assert [ev["metadata"].get("memory_role") for ev in turns] == [None, None, "host_generated"]
    assert turns[2]["metadata"]["reality_class"] == "externally_suggested"
    assert {row["object"] for row in store.export_tenant("t")["assertions"] if row["predicate"] == "work_at"} \
        == {"Corp0", "Corp1"}
    store.close()


def _tool_source(text):
    from mnemosyne.models import Evidence

    event = {"name": "exec_command", "source": "tool", "command": "cat README.md", "cwd": "/work/Atlas",
             "exit_code": 0, "status": "completed", "output": text}
    return Evidence("t", "alice", "tool", "learning_tool_result", text, trust_tier=3,
                    metadata={"tool_observation": event}, access_policy={"allow_principals": ["alice"]})


@pytest.mark.parametrize("text,subject", [
    ("if the cache is cold the request is slow.", None), ("Do not run it for read-only work.", None),
    ("these values are defaults.", None), ("There are three modes.", None),
    ("When the flag is set the worker uses SQLite.", None), ("This skill uses the browser.", None),
    ("If Redis is down the API is slow.", None),
    ("Redis is the cache.", "Redis"), ("Mnemosyne uses SQLite.", "Mnemosyne"), ("Atlas runs Debian.", "Atlas"),
    ("The API uses JWT.", "The API"), ("iOS requires a signing key.", "iOS"), ("gRPC uses HTTP/2.", "gRPC"),
    ("macOS/Linux runs Python.", "macOS/Linux"),
])
def test_tool_prose_claims_need_a_named_subject(text, subject):
    from mnemosyne.project_observations import extract_observed_claims

    assert [claim.subject for claim in extract_observed_claims(_tool_source(text))] == ([subject] if subject else [])


def test_user_sourced_lowercase_fact_still_grounds_consolidation(engine):
    from mnemosyne.project_observations import consolidated_fact_metadata

    cid = source(engine, "the server runs Debian.")
    metadata = consolidated_fact_metadata(engine, "t", [cid], "main", "the server", "runs", "Debian")
    assert metadata["calibration"]["grounding"] == "source_proposition"


def test_residue_cleanup_withdraws_unnamed_prose_claims(engine):
    from uuid import NAMESPACE_URL, uuid5

    from mnemosyne.models import Assertion, Relation
    from mnemosyne.residue import residue_cleanup

    cid = source(engine, "if the cache is cold the request is slow. Redis is the cache.")
    for subject, predicate, obj in [("if the cache", "is", "cold the request is slow"), ("Redis", "is", "the cache")]:
        assertion = Assertion("t", subject, predicate, obj, user_id="alice", source_evidence_cids=[cid],
                              access_policy={"tenant": "t", "allow_principals": ["alice"]},
                              calibration={"projection_kind": "project_observation", "observation_kind": "reported_fact"})
        engine.upsert_assertion(assertion)
        engine.add_relation(Relation("t", subject, predicate, obj, source_evidence_cids=[cid],
                                     access_policy=assertion.access_policy,
                                     id=str(uuid5(NAMESPACE_URL, "project-observation-relation:" + assertion.id))))
    assert residue_cleanup(engine)["counts"]["unnamed_prose_claims"] == 1
    report = residue_cleanup(engine, apply=True)
    assert report["ok"] and report["after"]["unnamed_prose_claims"] == 0
    rows = {row["subject"]: row for row in engine.export_tenant("t")["assertions"]}
    assert rows["if the cache"]["status"] == "superseded" and rows["if the cache"]["valid_to"]
    assert rows["Redis"]["status"] == "active"
    relations = {row["source"]: row for row in engine.export_tenant("t")["relations"]}
    assert relations["if the cache"]["valid_to"] and relations["Redis"]["valid_to"] is None


def _counting_batch(engine, monkeypatch):
    rows = []
    original = engine.knowledge_source_batch

    def counted(*args, **kwargs):
        result = original(*args, **kwargs)
        rows.append(len(result))
        return result
    monkeypatch.setattr(engine, "knowledge_source_batch", counted)
    return rows


def test_long_capture_reads_grow_linearly_and_commitments_scan_once(engine, monkeypatch):

    def read_rows(count, user):
        cid = engine.append_evidence(Evidence(
            tenant_id="t", user_id=user, actor="user", source_type="chat", trust_tier=1,
            content=" ".join(f"My sister Ana{i} lives in Rome." for i in range(count)),
            access_policy={"tenant": "t", "allow_principals": [user]}))
        rows = _counting_batch(engine, monkeypatch)
        created = project_direct_user_memory(engine, "t", cid)
        assert len(created["relation_ids"]) >= count
        monkeypatch.undo()
        return sum(rows)

    small, large = read_rows(20, "u1"), read_rows(80, "u2")
    assert large <= 4.5 * small + 200
    from datetime import UTC, datetime

    # The previous captures leave hundreds of unrelated assertions. Replaying a
    # single user's plans must neither transfer those rows nor reschedule the plans.
    cid = source(engine, "I plan to meet Alex tomorrow. I plan to call Bo in three days. I plan to visit Cy in ten days.",
                 created_at=datetime(2026, 6, 1, tzinfo=UTC), metadata={"timezone": "UTC"})
    reads = _counting_batch(engine, monkeypatch)
    result = project_direct_user_memory(engine, "t", cid)
    assert len(set(result["intention_ids"])) == 3
    replay = project_direct_user_memory(engine, "t", cid)
    assert replay["intention_ids"] == result["intention_ids"] and replay["created_count"] == 0
    assert sum(reads) <= 3 * (len(result["assertion_ids"]) + len(result["intention_ids"]))


def test_reschedule_within_one_message_still_supersedes_and_cancels(engine):
    from datetime import UTC, datetime

    cid = engine.append_evidence(Evidence(
        tenant_id="t", user_id="alice", actor="user", source_type="chat", trust_tier=1,
        content="I plan to meet Alex on 2026-11-17. I rescheduled my meeting with Alex to 2026-11-20.",
        created_at=datetime(2026, 11, 11, 1, tzinfo=UTC), metadata={"timezone": "America/Los_Angeles"},
        access_policy={"tenant": "t", "allow_principals": ["alice"]}))
    project_direct_user_memory(engine, "t", cid)
    states = {row["object"]: row for row in engine.export_tenant("t")["assertions"] if row["predicate"] == "commitment_state"}
    first, second = states["pending: meet Alex (2026-11-17)"], states["pending: my meeting with Alex (2026-11-20)"]
    assert second["calibration"]["previous_assertion_id"] == first["id"]
    assert sorted(item.status for item in engine.list_intentions("t")) == ["cancelled", "scheduled"]
    assert project_direct_user_memory(engine, "t", cid)["created_count"] == 0


@pytest.mark.parametrize("text,name,predicates", [
    ("My sister Ilromisa is getting married in June 2027.", "Ilromisa", {"has_family", "has_sister"}),
    ("My brother Orvan got married in 2018.", "Orvan", {"has_family", "has_brother"}),
    ("My dog Pepper turns five in March 2027.", "Pepper", {"has_pet", "has_dog", "is_a"}),
])
def test_kinship_and_pet_facts_ignore_unrelated_sentence_dates(text, name, predicates):
    from datetime import UTC, datetime

    from mnemosyne.episodic_facts import extract_episodic_facts

    now = datetime(2026, 12, 4, tzinfo=UTC)
    facts = extract_episodic_facts(text, evidence_ids=["cid"], created_at=now)
    relations = [r for r in facts.relations if name in (r.source, r.target)]
    assert predicates <= {r.predicate for r in relations}
    assert all(r.valid_from == now for r in relations)
    assert all(a.valid_from == now for a in facts.assertions if a.object == name)


def test_future_dated_kin_stays_in_the_current_graph(engine):
    cid = source(engine, "My sister Ilromisa is getting married in June 2099.")
    project_direct_user_memory(engine, "t", cid)

    def graph(who):
        return engine.graph_ppr(["ilromisa"], 8, tenant_id="t", filt={"tenant_id": "t", "principal": who})

    hits = graph("alice")
    assert {hit.metadata.get("predicate") for hit in hits if hit.kind == "relation"
            and hit.provenance == [cid] and "Ilromisa" in hit.text} >= {"has_sister", "has_family"}
    assert not graph("bob")
