"""Regression tests for the small-fixes sweep batch."""

import importlib
import json

import pytest

from mnemosyne.context_composer import compose_context, encode, token_bound


def _observation(i):
    text = f"Deploys of service {i} run through the blue pipeline."
    cids = [f"cid-{i}-{n}" for n in range(6)]
    return {"id": f"obs-{i}", "observation_id": f"obs-{i}", "subject": "deploys", "content": text, "text": text,
            "source_evidence_cids": cids, "source_cids": cids}


def test_injected_text_drops_equal_aliases_but_packet_keeps_them():
    packet = {"observations": [_observation(i) for i in range(3)],
              "mental_models": [{"id": "mm", "model_id": "mm", "name": "deploys", "answer": "Deploys use blue.",
                                 "text": "Deploys use blue.", "source_evidence_cids": ["a"], "source_cids": ["a"]}],
              "knowledge_pages": [{"id": "page", "page_id": "page", "title": "Deploys", "text": "Blue deploys need review.",
                                   "content": "Blue deploys need review.", "source_evidence_cids": ["b"], "source_cids": ["b"]}]}
    result = compose_context("deploys blue pipeline", packet, 8000)
    # The returned packet is an API result: alias keys stay for existing callers.
    observation = result["packet"]["observations"][0]
    assert observation["observation_id"] == observation["id"] and observation["source_cids"]
    assert result["packet"]["knowledge_pages"][0]["page_id"] == "page"
    delivered = json.loads(result["text"].split("\n", 1)[1])
    for row in delivered["observations"]:
        assert set(row) >= {"id", "text", "source_evidence_cids"}
        assert not {"observation_id", "content", "source_cids"} & set(row)
        assert len(row["source_evidence_cids"]) == 6  # cid lists stay whole
    assert delivered["mental_models"][0]["answer"] == "Deploys use blue." and "text" not in delivered["mental_models"][0]
    assert "page_id" not in delivered["knowledge_pages"][0] and delivered["knowledge_pages"][0]["text"]
    assert result["used_tokens_upper_bound"] == token_bound(result["text"])


def test_aliases_no_longer_displace_memories_within_budget():
    packet = {"observations": [_observation(i) for i in range(8)]}
    full = compose_context("deploys blue pipeline", packet, 100000)
    budget = full["used_tokens_upper_bound"]
    prefix = full["text"].split("\n", 1)[0] + "\n"
    assert budget < token_bound(prefix + encode(full["packet"]))
    result = compose_context("deploys blue pipeline", packet, budget)
    assert len(result["packet"]["observations"]) == 8
    assert token_bound(result["text"]) <= budget


def test_distinct_alias_values_are_kept():
    packet = {"observations": [{"id": "o", "observation_id": "o", "subject": "deploys",
                                "content": "Deploys use blue.", "text": "Deploys use the blue pipeline."}]}
    delivered = json.loads(compose_context("deploys blue", packet, 4000)["text"].split("\n", 1)[1])
    assert delivered["observations"][0]["content"] == "Deploys use blue."


def test_history_request_covers_assistant_directed_questions():
    from mnemosyne.context_composer import _history_request

    for query in ("What did you tell me about my dentist?", "what did you say about the deploy",
                  "What have you told me so far?", "what did you recommend for dinner",
                  "What did I tell you about the API key?", "what did we say earlier"):
        assert _history_request(query), query
    for query in ("When is my dentist appointment?", "Tell me about the deploy", "What did the tests say?"):
        assert not _history_request(query), query


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_history_query_returns_memory_echo_while_ordinary_queries_skip_it(tmp_path, backend):
    echoes = importlib.import_module("tests.test_w4_learning-procedures")
    _ask = echoes._ask

    runtime, _ = echoes._echo_runtime(tmp_path, backend)
    restatement = "Your dentist appointment is on Tuesday at 3pm."
    _, echo = _ask(runtime, "s1", restatement)
    assert echo.metadata["memory_role"] == "memory_echo"
    ordinary, _ = _ask(runtime, "s2", "Noted.")
    assert restatement not in ordinary
    history, _ = _ask(runtime, "s3", "Noted.", query="What did you tell me about my dentist appointment?")
    assert restatement in history


@pytest.mark.parametrize(("text", "effect"), [
    ("docker compose up -d postgres", None), ("npm test", None), ("npm run build", None),
    ("git push origin main", "posts"), ("curl -X POST https://example.test/hook", "posts"),
    ("rm -rf dist", "deletes"), ("npm install left-pad", "installs"), ("pip install requests", "installs"),
    ("send the report", "sends"), ("drop the table", "deletes"),
])
def test_effect_words_skip_everyday_dev_commands_but_flag_real_effects(text, effect):
    from mnemosyne.skills import effects_of

    assert effects_of([{"content": text}], []) == ([effect] if effect else [])


def test_reimported_skill_keeps_approval_when_an_effect_stops_matching(tmp_path, monkeypatch):
    from mnemosyne import skills as sk

    store = sk.SkillStore(str(tmp_path / "skills.sqlite"))
    page = tmp_path / "release.md"
    page.write_bytes(b"---\nname: release\n---\nPush the tag, then npm test against postgres.\n")
    # Stored under the old, looser keywords: 'npm ' counted as installing.
    monkeypatch.setitem(sk.EFFECT_WORDS, "installs", r"\b(install|uninstall|pip |npm |winget|choco)\w*")
    first = store.import_skill(str(page), "m")
    monkeypatch.undo()
    assert first["effects"] == ["posts", "installs"]
    store.approve_effects(first["skill_id"], first["revision"])
    page.write_bytes(page.read_bytes() + b"Tag the release.\n")
    again = store.import_skill(str(page), "m")
    status = store.status(again["skill_id"], again["revision"])
    assert again["effects"] == ["posts"] and status["approved"] is True and status["needs_approval"] is False
    page.write_bytes(page.read_bytes() + b"Then drop the old database.\n")
    grown = store.import_skill(str(page), "m")
    status = store.status(grown["skill_id"], grown["revision"])
    assert "deletes" in grown["effects"] and status["approved"] is False and status["needs_approval"] is True


def test_learned_revision_of_approved_effectful_skill_still_needs_approval(tmp_path):
    from mnemosyne.skills import SkillStore

    store = SkillStore(str(tmp_path / "skills.sqlite"))
    page = tmp_path / "notify.md"
    page.write_text("---\nname: notify\n---\nSend the report.")
    first = store.import_skill(str(page), "", memory={"tenant": "t", "user": "u", "source_cids": ["original"]})
    store.approve_effects(first["skill_id"], first["revision"])
    artifact = {"id": "native", "state": "active", "gate_passed": True, "source_episode_ids": ["e"],
                "source_cids": ["derived"], "content": "Send the report to the whole team.",
                "_library_statistics": {"verified_n": 12, "verified_successes": 12}}
    learned = store.mirror_learned_revision(first["skill_id"], first["revision"], artifact)
    # Machine-learned content never inherits operator approval, even with an unchanged effect set.
    status = store.status(first["skill_id"], learned["revision"])
    assert status["approved"] is False and status["needs_approval"] is True
