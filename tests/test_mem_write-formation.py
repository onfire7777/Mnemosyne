"""Write-path formation: natural updates, retractions and third-party facts."""
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.memory_formation import project_direct_user_memory
from mnemosyne.models import Evidence
from mnemosyne.sqlite_engine import SqliteEngine

START = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    store = LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "memory")
    yield store
    store.close()


def capture(engine, text, day=0, user="alice"):
    cid = engine.append_evidence(Evidence(
        tenant_id="t", user_id=user, actor="user", source_type="chat", content=text,
        created_at=START + timedelta(days=day), trust_tier=1,
        document_segment_id=sha256(f"{user}-{day}-{text}".encode()).hexdigest(),
        access_policy={"tenant": "t", "allow_principals": [user]},
    ))
    return cid, project_direct_user_memory(engine, "t", cid)


def run(engine, *texts):
    for day, text in enumerate(texts):
        capture(engine, text, day)
    export = engine.export_tenant("t")
    active = {(r["subject"], r["predicate"], r["object"]) for r in export["assertions"] if r["status"] == "active"}
    targets = {r["target"] for r in export["relations"] if not r.get("valid_to")}
    return active, targets


@pytest.mark.parametrize("texts,expected", [
    (("I use VS Code.", "I don't use VS Code anymore."), {("user", "do_not_use", "VS Code")}),
    (("I'm a vegetarian.", "I'm not a vegetarian anymore."), {("user", "not_is_a", "vegetarian")}),
    (("I'm allergic to peanuts.", "I'm no longer allergic to peanuts."), {("user", "not_allergic_to", "peanuts")}),
    (("I'm a vegetarian.", "I'm no longer a vegetarian."), {("user", "not_is_a", "vegetarian")}),
    (("I used to live in Paris, but now I live in Berlin.",), {("user", "residence", "Berlin")}),
    (("I used to live in Paris but now I live in Berlin.",), {("user", "residence", "Berlin")}),
    (("I work at Acme.", "I left Acme and now I work at Globex."), {("user", "work_at", "Globex")}),
    (("My timezone is CET.", "Suppose I moved to New York, so my timezone is EST."), {("user", "timezone", "CET")}),
    (("I use VS Code.", "I use Neovim too."), {("user", "use", "VS Code"), ("user", "use", "Neovim")}),
    (("I live in Paris now.", "I live in Paris now."), {("user", "residence", "Paris")}),
    (("I love Apocalypse Now.",), {("user", "love", "Apocalypse Now")}),
    (("I like coffee.", "I don't like coffee anymore.", "I like coffee again."), {("user", "like", "coffee")}),
])
def test_natural_updates_retract_old_value(engine, texts, expected):
    active, targets = run(engine, *texts)
    assert active == expected
    # Compound updates keep a graph edge for the new value.
    assert {obj for _, _, obj in expected} <= targets


def test_reprojection_repairs_adverb_polluted_value(engine, monkeypatch):
    import re
    from mnemosyne import episodic_facts
    from mnemosyne.memory_formation import reproject_direct_user_memory

    monkeypatch.setattr(episodic_facts, "_STATE_ADVERB_TAIL", re.compile(r"(?!x)x"))
    cid, _ = capture(engine, "I work at Globex now.")
    assert run(engine)[0] == {("user", "work_at", "Globex now")}
    monkeypatch.undo()
    reproject_direct_user_memory(engine, "t", cid)
    assert run(engine)[0] == {("user", "work_at", "Globex")}
