"""Regression checks for what reaches an agent prompt (injection-context batch)."""

from mnemosyne.context_composer import _content_free, compose_context, is_conversational_request
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.security import SessionIdentity


def _identity(session="session"):
    return SessionIdentity("t", "u", "agent", 1, agent_id="codex", session_id=session)


def test_questions_keep_abbreviations_together_without_swallowing_facts():
    assert is_conversational_request("Dr. Chen, can you help? What did Prof. Ali say?")
    assert not is_conversational_request("Can you check? Dr. Chen owns Atlas.")
    assert not is_conversational_request("My doctor is Dr.\nWhat time is it?")
    assert not is_conversational_request("Atlas is offline. " + "Can you check? " * 200)
    assert _content_free("OK! " * 6)
    assert not _content_free("OK! " * 7)
    assert not _content_free("OK! " * 5 + "東京")


def test_content_free_prompts_inject_nothing_and_echoes_are_dropped():
    assert is_conversational_request("ok sounds good")
    assert not _content_free("PR?") and not _content_free("Biscuit") and not _content_free("merci")
    hit = {"id": "h", "kind": "evidence", "text": "hi", "provenance": ["c"], "metadata": {"dense_score": 0.99}}
    assert compose_context("hi", {"hits": [hit]}, 2048)["text"] == ""
    fact = {"id": "f", "kind": "evidence", "text": "Billing deploys on Tuesday.", "provenance": ["c"]}
    assert compose_context("billing deploys Tuesday?", {"hits": [fact]}, 2048)["packet"]["hits"]
    assert compose_context("Billing deploys on Tuesday!", {"hits": [fact]}, 2048)["text"] == ""
    required = {**fact, "required": True}
    assert compose_context("thanks", {"hits": [required]}, 2048)["packet"]["hits"]
    noisy = {"id": "n", "kind": "evidence", "text": "Thanks for sorting the billing deploy", "provenance": ["c"]}
    assert compose_context("thanks", {"hits": [noisy]}, 2048)["text"] == ""
    # A tool-gated artifact keeps the receipt envelope so the agent can refresh tools.
    assert compose_context("thanks", {"receipt_id": "r", "capability_gated": True}, 2048)["text"]


def test_host_skips_injection_for_acknowledgements_and_its_own_recent_turns(tmp_path):
    from tests.test_codex_lifecycle import LocalHost

    host = LocalHost(tmp_path)
    tools = MemoryTools(host.engine)
    host.adapter.invoke = lambda facade, name, args, session: getattr(tools, name)(
        "t", "u", **args, session_identity=_identity(session))
    for index, (user, reply) in enumerate([
        ("thanks", "You're welcome."),
        ("My dog is called Biscuit.", "Noted."),
        ("Now add a currency field to the invoice parser dataclasses.", "Added."),
    ]):
        tools.observe_turn("t", "u", "session", user, reply, observation_id=f"turn:{index}",
                           session_identity=_identity())
    out = host.event("UserPromptSubmit", turn_id="ack", prompt="thanks")
    assert "hookSpecificOutput" not in out and out["_mnemosyne_delivery"]["receipt_id"]
    out = host.event("UserPromptSubmit", turn_id="next",
                     prompt="Also make the invoice parser dataclasses frozen.")
    assert "currency field" not in str(out)
    # Raw MCP callers keep the working-memory session continuity.
    raw = tools.prepare_context("t", "u", "session", "Also make the invoice parser dataclasses frozen.",
                                session_identity=_identity())
    assert "currency field" in raw["_context_text"]
    # A history question still reaches the session's own turns.
    history = tools.prepare_context("t", "u", "session", "what did I ask earlier about the invoice parser?",
                                    session_identity=_identity(), exclude_recent_session_turns=8)
    assert "currency field" in history["_context_text"]
    host.engine.close()


def test_engine_without_memory_returns_empty_text():
    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    result = tools.prepare_context("t", "u", "s", "continue", session_identity=_identity("s"))
    assert result["_context_text"] == "" and result["receipt_id"]
    engine.close()


def test_standing_directives_reach_unrelated_prompts_within_a_cap():
    rows = [{"id": "uv", "kind": "explicit_preference", "statement": "From now on always use uv instead of pip."},
            {"id": "food", "kind": "explicit_preference", "statement": "I love sushi."}]
    model = {"authoritative": rows, "inferred": [
        {"id": "inf", "kind": "inferred_preference", "statement": "Always use tabs."}]}
    result = compose_context("install requests and write a download script", {"user_model": model}, 16384)
    assert [row["id"] for row in result["packet"]["user_model"]] == ["uv"]
    assert compose_context("thanks", {"user_model": model}, 16384)["text"] == ""
    many = {"authoritative": [{"id": str(i), "kind": "explicit_preference",
                               "statement": f"Never commit file{i} directly to main."} for i in range(20)]}
    capped = compose_context("explain the scheduler retries", {"user_model": many}, 16384)
    assert 0 < len(capped["packet"]["user_model"]) <= 6
    assert len(capped["text"].encode()) <= 16384


def test_session_scoped_directive_is_delivered_only_in_its_session(tmp_path):
    from mnemosyne.hosts.codex import CodexAdapter

    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    tools.observe_turn("t", "u", "s1", "Please keep your replies short.", "Will do.",
                       observation_id="pref", session_identity=_identity("s1"))
    own = tools.prepare_context("t", "u", "s1", "explain how the scheduler retries failed jobs",
                                session_identity=_identity("s1"))
    other = tools.prepare_context("t", "u", "s2", "explain how the scheduler retries failed jobs",
                                  session_identity=_identity("s2"))
    assert "keep your replies short" in CodexAdapter._context_text(own)
    assert "keep your replies short" not in CodexAdapter._context_text(other)
    engine.close()


def test_fit_snippet_keeps_query_sentences_whole_and_brackets_balanced():
    from mnemosyne.compiler_context import _fit_snippet
    from mnemosyne.context_composer import _words

    assert _fit_snippet("Short text.", set(), 480) == "Short text."
    filler = " ".join(f"Filler sentence {i} about weather [ref:abcd{i}:0-4] today." for i in range(40))
    answer = "The Valkey cache must not run in Berlin until the Friday audit."
    text = f"User asked about caching. {filler} {answer} {filler}"
    out = _fit_snippet(text, _words("where can the Valkey cache run"), 480)
    assert answer in out and len(out) <= 480 and out.count("[") == out.count("]")
    head_tail = _fit_snippet(text, _words("unrelated zebra"), 480)
    assert head_tail.startswith("User asked") and len(head_tail) <= 480
    assert len(_fit_snippet("x" * 2000, set(), 480)) <= 480
    assert _fit_snippet(" " * 40, set(), 20) == ""


def test_injected_digest_keeps_the_answer_sentence_of_long_turns(tmp_path):
    from mnemosyne.hosts.codex import CodexAdapter

    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    answer = "Decision: the invoice export must not run on Sundays until the ledger audit closes."
    for index, (size, where) in enumerate([(700, 0), (2000, 1), (8000, 2)]):
        filler = " ".join(f"Note {n} covers routine weather chatter." for n in range(size // 40))
        parts = [filler[: len(filler) // 2], filler[len(filler) // 2:]]
        parts.insert(where, answer)
        tools.observe_turn("t", "u", f"old{index}", " ".join(parts), "Recorded.",
                           observation_id=f"long:{index}", session_identity=_identity(f"old{index}"))
    prepared = tools.prepare_context("t", "u", "now", "when can the invoice export run?",
                                     session_identity=_identity("now"))
    text = CodexAdapter._context_text(prepared)
    budget = prepared["context_delivery"]["delivery_byte_budget"]
    assert "### Compiled Memory Context" in text
    assert text.count(answer) == 3 and len(text.encode()) <= budget and text.count("[") == text.count("]")
    engine.close()


def test_function_words_alone_do_not_admit_memories():
    rows = [{"id": str(i), "kind": "evidence", "text": text, "provenance": ["c"]} for i, text in enumerate(
        ["I did not enjoy the opera.", "Call mum after dinner.", "Its colour is teal.", "But the train was late.",
         "The release checklist lives in docs."])]
    result = compose_context("Did the release go out after the fix, or is its checklist not done but pending?",
                             {"hits": rows}, 4096)
    assert [row["id"] for row in result["packet"]["hits"]] == ["4"]


def test_low_grounded_recall_is_annotated_not_dropped():
    from mnemosyne.hosts.codex import CodexAdapter
    from mnemosyne.models import Evidence

    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="assistant", source_type="chat",
        content="The Atlas cache flush runs nightly at 02:00.", trust_tier=3,
        metadata={"reality_class": "self_generated"}, access_policy={"tenant": "t", "allow_principals": ["u"]}))
    prepared = tools.prepare_context("t", "u", "s", "Atlas cache flush schedule", session_identity=_identity("s"))
    assert "02:00" in prepared["_context_text"] and "self_generated" in prepared["_context_text"]
    assert prepared["uncertainty_note"] in prepared["_context_text"]
    assert prepared["uncertainty_note"] in CodexAdapter._context_text(prepared)
    engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat",
        content="The billing deploy script lives in ops/deploy.sh.", trust_tier=1,
        access_policy={"tenant": "t", "allow_principals": ["u"]}))
    task = tools.prepare_context("t", "u", "s2", "Fix the billing deploy script, then rerun the release checks",
                                 session_identity=_identity("s2"))
    assert "ops/deploy.sh" in task["_context_text"] and "uncertainty_note" not in task
    engine.close()


def test_low_dense_score_vetoes_a_single_incidental_shared_word():
    from mnemosyne.context_composer import _relevance, _words

    query = _words("write a python script to rename photos")
    text = "My python Monty escaped his terrarium."
    assert _relevance(query, text, {"dense_score": 0.05, "rerank_is_neural": False}) == 0.0
    assert _relevance(query, text, {"dense_score": 0.6, "rerank_is_neural": False}) >= 0.6
    assert _relevance(query, text, {}) == _relevance(query, text, {"rerank_is_neural": False}) > 0
    assert _relevance(query, "Python script renames files.", {"dense_score": 0.05}) > 0
    assert _relevance(_words("which car do I drive"), "I drive a Subaru.", {"dense_score": 0.9}) >= 0.9


def test_digest_calendar_follows_the_callers_zone_and_keeps_utc_by_default():
    from datetime import UTC, datetime, timedelta
    from zoneinfo import ZoneInfo

    import pytest

    from mnemosyne.compiler_context import annotate_hit_temporal_epistemic, compile_retrieved_context

    evaluated = datetime(2026, 12, 4, 2, 27, tzinfo=UTC)
    hits = [{"id": "a", "kind": "evidence", "text": "I saw the dentist yesterday.",
             "metadata": {"created_at": evaluated.isoformat()}},
            {"id": "b", "kind": "evidence", "text": "Lunch was good.",
             "metadata": {"created_at": "2026-12-03T17:00:00+00:00"}}]
    la = ZoneInfo("America/Los_Angeles")
    local = compile_retrieved_context("dentist", hits=hits, evaluated_at=evaluated, tz=la)
    assert "Reference Date: 2026-12-03 (Thu)" in local["text"] and '"yesterday"=2026-12-02' in local["text"]
    assert [item["calendar_delta_days"] for item in local["items"]] == [0, 0]
    assert local["reference_timezone"] == "America/Los_Angeles"
    default = compile_retrieved_context("dentist", hits=hits, evaluated_at=evaluated)
    assert "Reference Date: 2026-12-04 (Fri)" in default["text"] and '"yesterday"=2026-12-03' in default["text"]
    assert [item["calendar_delta_days"] for item in default["items"]] == [0, 1]
    civil = annotate_hit_temporal_epistemic({"id": "c", "text": "x", "created_at": "2026-05-10"},
                                            evaluated_at=evaluated, tz=la)
    assert civil["created_date"].startswith("2026-05-10")
    for zone in ("Pacific/Honolulu", "America/Los_Angeles", "UTC", "Asia/Kolkata", "Asia/Tokyo"):
        tz = ZoneInfo(zone)
        for hour in range(0, 48, 5):
            created = datetime(2026, 3, 7, 1, 30, tzinfo=UTC) + timedelta(hours=hour)  # straddles US DST
            ann = annotate_hit_temporal_epistemic({"id": "d", "text": "x", "created_at": created.isoformat()},
                                                  evaluated_at=evaluated, tz=tz)
            assert ann["calendar_delta_days"] == (evaluated.astimezone(tz).date() - created.astimezone(tz).date()).days
    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    with pytest.raises(ValueError):
        tools.prepare_context("t", "u", "s", "dentist", session_identity=_identity("s"), query_timezone="Not/AZone")
    tools.observe_turn("t", "u", "s", "I saw the dentist yesterday.", "Noted.", observation_id="d",
                       session_identity=_identity("s"))
    prepared = tools.prepare_context("t", "u", "s2", "when did I see the dentist?",
                                     session_identity=_identity("s2"), query_timezone="Asia/Tokyo")
    assert prepared["compiled_context"]["reference_timezone"] == "Asia/Tokyo"
    engine.close()


def test_weak_tail_hits_are_pruned_and_punctuation_variants_collapse():
    query = "how much is the rent for my flat each month"
    rows = [{"id": "top", "kind": "evidence", "text": "The flat rent is 1200 euros.", "score": 12.0},
            {"id": "tail", "kind": "evidence", "text": "Gym membership renews every month.", "score": 0.6},
            {"id": "work", "kind": "working", "text": "Budget review this month.", "score": 0.6}]
    result = compose_context(query, {"hits": rows}, 4096)
    assert [row["id"] for row in result["packet"]["hits"]] == ["top", "work"]
    assert result["pruned_low_support"] == 1
    unscored = [{key: value for key, value in row.items() if key != "score"} for row in rows]
    assert len(compose_context(query, {"hits": unscored}, 4096)["packet"]["hits"]) == 3
    required = [rows[0], {**rows[1], "required": True}]
    assert len(compose_context(query, {"hits": required}, 4096)["packet"]["hits"]) == 2
    facts = [{"id": str(i), "kind": "evidence", "text": text} for i, text in enumerate(
        ["Atlas has backups.", "Atlas has backups", "Atlas has no backups.", "Atlas had backups in 2023."])]
    kept = [row["text"] for row in compose_context("Atlas backups", {"hits": facts}, 4096)["packet"]["hits"]]
    assert kept == ["Atlas has backups.", "Atlas has no backups.", "Atlas had backups in 2023."]


def _trip_store():
    from datetime import UTC, datetime, timedelta

    from mnemosyne.models import Evidence

    engine = LocalMemoryEngine()
    places = ["Lisbon", "Oslo", "Kyoto", "Denver", "Cairo", "Lima", "Quebec", "Hanoi", "Perth",
              "Austin", "Bergen", "Cusco", "Dakar", "Graz", "Izmir", "Jaipur", "Krakow", "Leeds"]
    phrasing = ["I took a trip to {}.", "My trip to {} was great.", "Back from a weekend trip to {}."]
    policy = {"tenant": "t", "allow_principals": ["u"]}
    start = datetime(2026, 1, 5, 12, tzinfo=UTC)

    def add(text, day):
        return engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat",
            content=text, trust_tier=1, access_policy=policy, created_at=start + timedelta(days=day)))
    gold = [add(phrasing[i % 3].format(place), i * 9) for i, place in enumerate(places)]
    add(phrasing[0].format(places[0]), 0)
    for i in range(40):
        add(f"Unrelated note {i}: the kettle descaler needs refilling in room {i}.", i * 4 + 1)
    return engine, gold


def test_enumeration_questions_get_cited_rows_beyond_top_k_without_changing_hits():
    from mnemosyne.pipeline import lean_retrieval_payload

    engine, gold = _trip_store()
    result = engine.retrieve("How many trips did I take?", tenant_id="t", filt={"user_id": "u"})
    enumeration = result.explain["enumeration"]
    covered = {hit.id for hit in result.hits} | {cid for row in enumeration["rows"] for cid in row["source_cids"]}
    assert len(covered & set(gold)) >= 17
    assert all(engine.get_evidence("t", cid) for row in enumeration["rows"] for cid in row["source_cids"])
    assert all("kettle" not in row["snippet"] for row in enumeration["rows"])
    lean = lean_retrieval_payload(result.to_dict() if hasattr(result, "to_dict") else vars(result))
    assert "explain" not in lean and lean["enumeration"]["rows"]
    negative = engine.retrieve("Can you count on me being there?", tenant_id="t", filt={"user_id": "u"})
    assert "enumeration" not in negative.explain
    tools = MemoryTools(engine)
    erased = next(cid for cid in gold if cid in {c for row in enumeration["rows"] for c in row["source_cids"]})
    engine.forget("t", erased)
    prepared = tools.prepare_context("t", "u", "s", "List every trip I took.", session_identity=_identity("s"))
    text = prepared["compiled_context"]["text"]
    assert "Further matching records" in text and text.count("[") == text.count("]")
    assert erased not in {c for row in prepared["enumeration"]["rows"] for c in row["source_cids"]}
    assert len(text.encode()) <= prepared["context_delivery"]["delivery_byte_budget"]
    # Erasure finds the receipt through every cid the digest delivered, enumeration rows included.
    receipt = tools._learning_runtime().writer.read("t")["receipts"][prepared["receipt_id"]]
    assert {c for row in prepared["enumeration"]["rows"] for c in row["source_cids"]} <= set(receipt["source_cids"])
    engine.close()
