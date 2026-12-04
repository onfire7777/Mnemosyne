"""Write-path follow-ups: directive chains, transition verbs, sentiment antonyms, role tails."""

from datetime import UTC, datetime, timedelta

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.memory_formation import direct_user_clauses, project_direct_user_memory, reproject_direct_user_memory
from mnemosyne.models import Evidence
from mnemosyne.sqlite_engine import SqliteEngine


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    store = LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "memory")
    yield store
    store.close()


def say(engine, *statements):
    cids = []
    for minute, text in enumerate(statements):
        cid = engine.append_evidence(Evidence(
            "tenant", "alice", "user", "chat", text, session_id="s", trust_tier=1,
            created_at=datetime(2026, 11, 10, 18, tzinfo=UTC) + timedelta(minutes=minute),
        ))
        project_direct_user_memory(engine, "tenant", cid)
        cids.append(cid)
    return cids


def active(engine, kind="assertions"):
    rows = engine.export_tenant("tenant")[kind]
    if kind == "relations":
        return {(row["predicate"], row["target"]) for row in rows if row.get("valid_to") is None}
    return {(row["predicate"], row["object"]) for row in rows if row["status"] == "active"}


@pytest.mark.parametrize("text,expected", [
    ("Never commit directly to main; always open a branch first.",
     ["Never commit directly to main", "always open a branch first."]),
    ("Never commit to main. Always open a branch first.", ["Never commit to main.", "Always open a branch first."]),
    ("Always use uv; never pip.", ["Always use uv", "never pip."]),
    ("Never mind.", []),
    ("Never commit to main. Never mind.", ["Never commit to main."]),
])
def test_rule_following_an_owned_directive_is_kept(text, expected):
    assert direct_user_clauses(text, include_directives=True) == expected
    assert direct_user_clauses(text) == []


def _row(predicate, obj):
    return {"predicate": predicate, "object": obj, "valid_from": None, "valid_to": None}


@pytest.mark.parametrize("old,new,conflict", [
    (("love", "sushi"), ("hate", "sushi"), True),
    (("like", "sushi"), ("hates", "sushi"), True),
    (("dislike", "sushi"), ("loves", "sushi"), True),
    (("love", "sushi"), ("do_not_like", "sushi"), True),
    (("like", "coffee with milk"), ("do_not_like", "coffee"), True),
    (("hate", "sushi"), ("do_not_hate", "sushi"), True),
    (("like", "sushi"), ("love", "sushi"), False),
    (("like", "sushi"), ("do_not_love", "sushi"), False),
    (("dislike", "sushi"), ("do_not_hate", "sushi"), False),
    (("hate", "sushi"), ("do_not_like", "sushi"), False),
    (("love", "coffee"), ("hate", "coffee with milk"), False),
    (("like", "coffee"), ("do_not_like", "coffee with milk"), False),
    (("love", "sushi"), ("hate", "ramen"), False),
])
def test_sentiments_revise_on_one_slot_keeping_degree(old, new, conflict):
    from mnemosyne.assertion_semantics import assertion_predicate_key, assertions_conflict, assertions_same_value

    assert assertion_predicate_key(old[0])[0] == assertion_predicate_key(new[0])[0] == "like"
    assert assertions_conflict(_row(*old), _row(*new)) is conflict
    assert assertions_conflict(_row(*new), _row(*old)) is conflict
    assert not assertions_same_value(_row(*old), _row(*new))


@pytest.mark.parametrize("statements,expected", [
    (["I love sushi.", "I hate sushi now."], {("hate", "sushi")}),
    (["I like sushi.", "I hate sushi."], {("hate", "sushi")}),
    (["I like sushi.", "I love sushi."], {("like", "sushi"), ("love", "sushi")}),
])
def test_sentiment_flip_supersedes_on_every_engine(engine, statements, expected):
    say(engine, *statements)
    assert active(engine) == expected


@pytest.mark.parametrize("statements,expected", [
    (["I use Vim.", "I switched from Vim to Zed."], {("not_use", "Vim"), ("use", "Zed")}),
    (["I use Vim as my editor.", "I switched from Vim to Zed last month."], {("not_use", "Vim"), ("use", "Zed")}),
    (["I use Vim.", "I replaced Vim with Zed."], {("not_use", "Vim"), ("use", "Zed")}),
    (["I work at Initech.", "I left Initech and joined Globex."], {("not_work_at", "Initech"), ("work_at", "Globex")}),
    (["I work at Initech.", "I quit my job at Initech."], {("not_work_at", "Initech")}),
    (["I work at Initech.", "I left my job at Initech and joined Globex."],
     {("not_work_at", "Initech"), ("work_at", "Globex")}),
    (["I use Vim.", "I stopped using Vim."], {("not_use", "Vim")}),
    (["I use Vim.", "I've quit using Vim."], {("not_use", "Vim")}),
    (["I use Python.", "I started using Rust."], {("use", "Python"), ("use", "Rust")}),
    (["I work at Initech.", "I'm now working at Globex."], {("work_at", "Globex")}),
    (["I work at Initech.", "I've been working at Globex since 2022."], {("work_at", "Globex")}),
    (["I work at Initech.", "I'm not working at Initech anymore."], {("do_not_work_at", "Initech")}),
    # Nothing stored to revise: only what the words say about the new value.
    (["I switched from day shift to night shift."], {("switched_to", "night shift")}),
    (["I replaced the battery with a new one."], set()),
    (["I stopped by the store."], set()),
    (["I left the party and joined my friends outside."], set()),  # no employer named
    # Activities and pronouns are not held values.
    (["I've been using Netflix for my TV series."], set()),
    (["I've started using them recently."], set()),
])
def test_stated_change_retires_the_old_value_and_keeps_the_new_edge(engine, statements, expected):
    say(engine, *statements)
    assert active(engine) == expected
    assert active(engine, "relations") == expected


def test_scoped_value_is_not_restated_into_a_contradiction(engine):
    # The unscoped "not_has_pet Rex" could never retire the species-scoped row, leaving both active.
    say(engine, "I have a dog named Rex.", "I replaced Rex with a cat.")
    assert active(engine) == {("has_pet", "Rex")}


def test_change_of_state_replays_to_the_same_projection(engine):
    _, switch = say(engine, "I use Vim.", "I switched from Vim to Zed.")
    repair = reproject_direct_user_memory(engine, "tenant", switch)
    assert repair["preview"]["obsolete_assertion_ids"] == repair["retired_assertion_ids"] == []
    assert active(engine) == {("not_use", "Vim"), ("use", "Zed")}


def test_base_verb_of_gerunds():
    from mnemosyne.memory_formation import _base_verb

    forms = {"using": "use", "running": "run", "drinking": "drink", "eating": "eat", "selling": "sell", "living": "live",
             "studying": "study", "playing": "play", "visiting": "visit", "fixing": "fix", "smoking": "smoke", "going": "go"}
    assert {gerund: _base_verb(gerund) for gerund in forms} == forms


@pytest.mark.parametrize("statements,expected", [
    (["I work at Acme as a data engineer."], {("work_at", "Acme"), ("occupation", "data engineer")}),
    (["I work as a data engineer."], {("occupation", "data engineer")}),
    (["I work at Initech.", "I'm working at Acme as an intern now."], {("work_at", "Acme"), ("occupation", "intern")}),
    (["I work at Acme as a data engineer.", "I work at Acme as a product manager."],
     {("work_at", "Acme"), ("occupation", "product manager")}),
    (["I started working at Acme as an intern."], {("work_at", "Acme"), ("occupation", "intern")}),
    (["I work for Acme as needed."], {("work_for", "Acme as needed")}),  # no article: not a role
    (["I work as a team with Bob."], set()),  # a qualified tail is not a job title
])
def test_role_tail_is_the_occupation_not_part_of_the_employer(engine, statements, expected):
    say(engine, *statements)
    assert active(engine) == expected


@pytest.mark.parametrize("old,new,conflict", [
    ("tea to coffee", "coffee to tea", True),
    ("tabs over spaces", "spaces over tabs", True),
    ("tea to coffee", "tea to juice", False),
    ("talking to people in person", "people to talking in person", False),
])
def test_comparative_preference_swap_is_one_choice(old, new, conflict):
    from mnemosyne.assertion_semantics import assertions_conflict

    assert assertions_conflict(_row("prefer", old), _row("prefers", new)) is conflict


class _RecordingProposer:
    def __init__(self):
        self.quotes = []

    def propose_memory(self, payload):
        self.quotes += [clause["quote"] for clause in payload["clauses"]]
        return {"claims": [], "coverage_complete": True}


@pytest.mark.parametrize("statement,sent", [
    ("Currently I am fond of the Lisbon riverside.", True),
    ("Honestly, I am really into bouldering.", True),
    ("My desk is messy.", True),
    ("My cat sleeps a lot.", True),
    ("Yesterday I ran the build.", False),
    ("Tell Bob hello.", False),
])
def test_provider_sees_first_person_clause_behind_a_lead(statement, sent):
    store = LocalMemoryEngine()
    cid = store.append_evidence(Evidence("tenant", "alice", "user", "chat", statement, session_id="s", trust_tier=1))
    proposer = _RecordingProposer()
    project_direct_user_memory(store, "tenant", cid, semantic_proposer=proposer)
    assert (statement in proposer.quotes) is sent
