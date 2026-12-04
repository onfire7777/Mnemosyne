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
