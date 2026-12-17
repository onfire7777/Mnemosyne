"""Search history, prompt selection and owner attribution through the public tools."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from mnemosyne.compiler_context import annotate_hit_temporal_epistemic
from mnemosyne.context_composer import compose_context
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.hosts.codex import CodexAdapter
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.memory_formation import preview_direct_user_memory, project_direct_user_memory
from mnemosyne.models import Evidence
from mnemosyne.security import SessionIdentity


def _store(statements, *, engine=None, tenant="t"):
    tools = MemoryTools(engine if engine is not None else LocalMemoryEngine())
    base = datetime(2026, 2, 1, tzinfo=UTC)
    cids = []
    for day, text in statements:
        cid = tools.engine.append_evidence(Evidence(
            tenant_id=tenant, user_id="u", actor="user", source_type="chat", content=text,
            created_at=base + timedelta(days=day), access_policy={"tenant": tenant},
        ))
        project_direct_user_memory(tools.engine, tenant, cid)
        cids.append(cid)
    return tools, cids, (base + timedelta(days=60)).isoformat()


def test_plain_language_restatement_is_served_above_and_labels_the_earlier(engine):
    tenant = uuid4().hex
    tools, (old, new), at = _store([
        (0, "My manager at work is Dana Whitfield."),
        (40, "I got moved to a new team, so my manager is now Priya Raman."),
    ], engine=engine, tenant=tenant)
    hits = tools.search(tenant, "Who is my manager?", user_id="u", lean=True, evaluated_at=at)["hits"]
    ids = [h["id"] for h in hits]
    assert ids.index(new) < ids.index(old)
    stale = hits[ids.index(old)]
    # The fact formed from the restatement can rank too (snake_case predicates index their parts).
    assert new in stale["metadata"]["earlier_statement_of"]
    assert old in hits[ids.index(new)]["metadata"]["later_statement_of"]
    assert "earlier_statement_of=" in annotate_hit_temporal_epistemic(stale)["supersession_note"]
    # A history question keeps the stored order and adds no tags.
    past = tools.search(tenant, "Who was my manager before?", user_id="u", lean=True, evaluated_at=at)["hits"]
    assert not any("earlier_statement_of" in h["metadata"] for h in past)


def test_less_trusted_restatement_does_not_demote_a_trusted_statement():
    tools = MemoryTools(LocalMemoryEngine())
    base = datetime(2026, 2, 1, tzinfo=UTC)
    for day, tier, text in [(0, 0, "My manager at work is Dana Whitfield."),
                            (40, 2, "I got moved to a new team, so my manager is now Priya Raman.")]:
        tools.engine.append_evidence(Evidence(
            tenant_id="t", user_id="u", actor="user", source_type="chat", content=text, trust_tier=tier,
            created_at=base + timedelta(days=day), access_policy={"tenant": "t"},
        ))
    hits = tools.search("t", "Who is my manager?", user_id="u", lean=True,
                        evaluated_at=(base + timedelta(days=60)).isoformat())["hits"]
    assert hits and not any("earlier_statement_of" in h["metadata"] for h in hits)


@pytest.mark.parametrize("query, first, later", [
    ("What laptops do I have?", "I have a Corvane laptop for work.", "I now also have a second laptop, a Tessar Book."),
    ("What do I eat?", "I eat fruit and bread.", "My sister can't eat bread now."),
    ("What do I eat?", "I eat bread.", "assistant: I now eat bread and fruit."),
    ("What do I eat?", "I eat bread.", "  Agent: I now eat apples."),
    ("What do I eat?", "I eat bread.", "tool: I now eat rice."),
    ("What do I eat?", "I eat bread.", "user: assistant: I now eat fruit."),
    ("What do I eat?", "I eat bread.", "user: My sister now eats bread.\nassistant: Good."),
    ("What do I eat?", "I eat bread.", "user: I eat bread.\nassistant: I now eat fruit."),
    ("What do I eat?", "I eat bread.", "user: I eat bread.\nassistant: OK.\nuser: I moved to Rome."),
    ("What do I eat?", "I eat bread.", "user: Should I eat fruit now?\nassistant: Eat fruit."),
    ("Where do I live?", "I live in Rome.", "user: If I moved to Lima,\nI would live near the coast."),
    ("What is my favorite color?", "My favorite color is black.", "My mom's favorite color is now pink."),
    ("What does my sister eat?", "My sister Ana eats oats.", "My sister Bella now eats bananas."),
    ("Who likes pizza?", "I like pizza.", "She likes pizza now."),
    ("What is my favorite color?", "My favorite color is red.", "Theo’s favorite color is now green."),
    ("When is choir practice?", "Choir practice starts at 19:45.", "Maybe choir practice is now at 18:30."),
    ("When is rehearsal?", "Rehearsal starts at 18:30.", "Rehearsal now starts at 19:30 if the stage is free."),
    ("What is the trail budget?", "We set the trail budget at $200.", "We raised the park budget to $300."),
    ("What is the budget?", "The trail budget is $200.", "The park budget went up to $300."),
    ("What is the budget?", "We set the trail budget at $200.", "We raised the park budget to $300."),
    ("What is the trail budget?", "We set the trail budget at $200.", "The trail budget might go up to $300."),
    ("What is the trail budget?", "The trail budget is $200.", "The trail distance went up to 300 miles."),
    ("Where do I eat?", "I eat at Parks.", "Do I eat at Mews now?"),
])
def test_distinct_subjects_additions_and_uncertainty_do_not_rewrite_history(query, first, later):
    tools, ids, at = _store([(0, first), (30, later)])
    hits = tools.search("t", query, user_id="u", lean=True, evaluated_at=at)["hits"]
    assert set(ids) <= {h["id"] for h in hits}
    assert all(not {"earlier_statement_of", "later_statement_of"}.intersection(h["metadata"]) for h in hits)


@pytest.mark.parametrize("query, previous, current", [
    ("Where is my sister staying?", "My sister Zoë is staying in Rome.", "Now, my sister Zoë is staying in Bern."),
    ("What printer do I use?", "My printer is a Skylark.", "I replaced my Skylark printer with a Hopper."),
    ("What is the trail budget?", "We set the trail budget at $200.", "The trail budget went up to $300."),
    ("What is our daily limit?", "Our daily limit is 100 files.", "Our daily limit has gone down to 80 files."),
    ("What do I eat?", "user: I eat bread.\nassistant: Got it.", "User: I now eat fruit.\nAssistant: OK."),
    ("What do I eat?", "I eat bread.", "Human: I now eat rice.\nBot: Would you like a recipe?"),
    ("What do I eat?", "I eat bread.", "user: I moved.\nassistant: OK.\nuser: I now eat rice."),
])
def test_a_change_about_the_same_person_still_connects_the_two_events(query, previous, current):
    tools, (old, new), at = _store([(0, previous), (30, current)])
    hits = tools.search("t", query, user_id="u", lean=True, evaluated_at=at)["hits"]
    assert hits[0]["id"] == new
    assert old in hits[0]["metadata"]["later_statement_of"]
    assert new in next(h for h in hits if h["id"] == old)["metadata"]["earlier_statement_of"]


def test_follow_up_crosses_a_page_of_neutral_turns_and_replays_under_the_same_owner(engine):
    from tests.records import seed_evidence

    tenant = uuid4().hex
    def say(text, offset, user="alice", session="chat"):
        return seed_evidence(
            engine, tenant, user, text, session_id=session, metadata={"workspace": "studio"},
            created_at=datetime(2026, 2, 1, tzinfo=UTC) + timedelta(microseconds=offset),
            document_segment_id=str(offset),
        )

    intro = say("My coworker is Avery.", 0)
    project_direct_user_memory(engine, tenant, intro)
    for i in range(1, 21):
        say("please continue", i)
    say("Something unrelated.", 21, user="bob")
    say("A separate conversation.", 22, session="other")
    say("Something unrelated.", 24)
    current = say("She lives in Vienna.", 23)
    preview = preview_direct_user_memory(engine, tenant, current)
    project_direct_user_memory(engine, tenant, current)
    for assertions in (preview["assertions"], engine.export_tenant(tenant)["assertions"]):
        [fact] = [a for a in assertions if current in a["source_evidence_cids"]]
        assert (fact["subject"], fact["object"]) == ("Avery", "Vienna")
        assert set(fact["source_evidence_cids"]) == {intro, current}


def _prompt(tools, query, tenant="t"):
    result = tools.prepare_context(tenant, "u", "s", query, record=False, session_identity=SessionIdentity(
        tenant_id=tenant, user_id="u", role="agent", source_trust_tier=1, agent_id="codex", session_id="s"))
    return CodexAdapter._context_text(result)


def test_prompt_keeps_latest_schedule_without_discarding_search_history():
    tools, cids, at = _store([
        (0, "Our rehearsal is at 17:30."),
        (10, "Rehearsal moved to 18:15."),
        (20, "Rehearsal is now at 19:45."),
    ])
    q = "When is rehearsal?"
    assert set(cids) <= {h["id"] for h in tools.search("t", q, user_id="u", evaluated_at=at)["hits"]}
    text = _prompt(tools, q)
    assert "19:45" in text and "17:30" not in text and "18:15" not in text
    assert "17:30" in _prompt(tools, "When was rehearsal originally?")


@pytest.mark.parametrize("prior, later", [
    ("Rehearsal is at 17:30 on Wednesday.", "Rehearsal is now at 21:00 on Friday."),
    ("Rehearsal is at 17:30.", "Choir rehearsal is now at 21:00."),
    ("Rehearsal is at 17:30.", "Rehearsal is now at 21:00 if the hall is free."),
    ("Rehearsal is at 17:30. Bring a keyboard.", "Rehearsal is now at 21:00."),
])
def test_distinct_scopes_and_compound_notes_survive_a_time_change(prior, later):
    tools, ids, _ = _store([(0, prior), (7, later)])
    hits = tools.search("t", "When is rehearsal?", user_id="u")["hits"]
    assert {h["id"] for h in hits} >= set(ids)
    assert not any(h["metadata"].get("earlier_statement_of") for h in hits)
    text = _prompt(tools, "When is rehearsal?")
    assert "17:30" in text and "21:00" in text


def test_a_weekday_exception_preserves_the_revised_default_without_reviving_the_old_time():
    tools, (old, standard, special), _ = _store([
        (0, "Our rehearsal starts at 18:00."),
        (5, "Rehearsal moved to 19:30."),
        (9, "Rehearsal is now at 20:15 on Mondays and Wednesdays."),
    ])
    question = "When is rehearsal?"
    tags = {h["id"]: h["metadata"] for h in tools.search("t", question, user_id="u")["hits"]}
    assert next(iter(tags)) == special
    assert tags[old]["earlier_statement_of"] == [standard]
    assert tags[standard]["later_statement_of"] == [old]
    assert not tags[standard].get("earlier_statement_of") and not tags[special].get("later_statement_of")
    text = _prompt(tools, question)
    assert "19:30" in text and "20:15 on Mondays and Wednesdays" in text and "18:00" not in text


@pytest.mark.parametrize("question, notes", [
    ("Where do I work?", ["I'm employed by Pacific Glass."]),
    ("Who do I report to?", ["My supervisor is Daniela."]),
    ("Which city do I live in?", ["I reside in Florence."]),
    ("Where did I live before?", ["I used to reside in Florence."]),
    ("Where did I live before?", ["My home is Florence.", "I moved to Oakland last month."]),
    ("Who was my previous boss?", ["I report to Daniela.", "My manager is Hector."]),
    ("Which gym am I a member of?", ["I have a membership at Westside Fitness."]),
])
def test_direct_owner_statement_can_support_an_equivalent_question(question, notes, engine):
    tenant = uuid4().hex
    tools, ids, at = _store(enumerate(notes), engine=engine, tenant=tenant)
    for width in (1, 8):
        tools.engine.policy = replace(tools.engine.policy, top_k=width)
        result = tools.search(tenant, question, user_id="u", evaluated_at=at)
        assert not result["abstained"], result["uncertainty_note"]
        lead = result["hits"][0]
        assert (lead["id"], lead["text"]) == (ids[0], notes[0])
        assert lead["score"] > 0 and ids[0] in lead["provenance"]
    assert notes[0] in _prompt(tools, question, tenant)


@pytest.mark.parametrize("question, note", [
    ("Which city do I live in?", "I moved to Slack."),
    ("Where did I live before?", "I moved from Slack to Teams."),
    ("Which city do I live in?", "My home is Safe."),
    ("Where do I work?", "I'm employed by Nobody."),
    ("Where do I work?", "I'm employed by Them."),
    ("Where do I work?", "I am employed at Christmas."),
    ("Who is my supervisor?", "I report to Legal."),
    ("Who is my boss?", "My manager is Here."),
    ("Which gym am I a member of?", "My gym membership is at Risk."),
    ("Which gym am I a member of?", "I train at Westside Fitness."),
    ("Where do I work?", "I'm no longer employed at Pacific Glass."),
    ("Where do I work?", "I was employed by Pacific Glass."),
    ("Where do I work?", "I'm employed by Pacific Glass, but that was a joke."),
    ("Where do I live?", "I moved to Linux."),
    ("Which city do I live in?", "I moved to the operations team."),
    ("Who do I report to?", "My supervisor is going on vacation."),
    ("Who was my previous boss?", "My supervisor is Daniela."),
])
def test_personal_synonym_never_turns_an_incomplete_claim_into_support(question, note):
    tools, _, at = _store([(0, note)])
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert result["abstained"]


@pytest.mark.parametrize("question, note", [
    ("Which city do I live in?", "I moved to Florence last month."),
    ("Where did I live before?", "I moved from Florence to Oakland."),
])
def test_an_untyped_move_stays_visible_without_claiming_it_proves_residence(question, note):
    tools, (cid,), at = _store([(0, note)])
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert result["abstained"] and result["hits"][0]["id"] == cid
    assert "direct_statement" not in result["explain"]["confidence"]["query_support"]


@pytest.mark.parametrize("question, notes", [
    ("Where did I live before?", ["I moved to Paper.", "I moved to Signal."]),
    ("Who was my previous boss?", ["I report to Legal.", "I report to Marketing."]),
])
def test_two_ambiguous_updates_do_not_identify_the_relationship(question, notes):
    tools, _, at = _store(enumerate(notes))
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert result["abstained"]
    assert "direct_statement" not in result["explain"]["confidence"]["query_support"]


def test_personal_synonym_does_not_override_a_custom_reranker():
    from mnemosyne.retrieval import RetrievalAdapters

    class LowRelevance:
        name = "low-relevance"

        def rerank(self, query, hits, k):
            return [replace(h, score=0.02) for h in hits[:k]]

    engine = LocalMemoryEngine(adapters=RetrievalAdapters(reranker=LowRelevance()))
    tools, _, at = _store([(0, "I'm employed by Pacific Glass.")], engine=engine)
    result = tools.search("t", "Where do I work?", user_id="u", evaluated_at=at)
    assert result["abstained"] and result["hits"]
    assert "direct_statement" not in result["explain"]["confidence"]["query_support"]


@pytest.mark.parametrize("question, note", [
    ("Who is my manager?", "My manager is visiting HQ."),
    ("Where do I live?", "I last lived in Chicago."),
    ("Where do I live?", "I've lived here since childhood, but I moved away."),
    ("Which city do I live in?", "I lived in Geneva for years but have since moved out."),
    ("Which city do I live in?", "I have been living at Lake Hotel since 2020."),
    ("Where do I work?", "I once worked at Cedar."),
    ("Which city do I live in?", "I live close to Portland."),
    ("Which city do I live in?", "I live at 42 Beach Street."),
    ("Which city do I live in?", "I'm living at Lake Hotel."),
    ("Which city do I live in?", "I live in Chicago?"),
    ("Which city do I live in?", "I live near Boston."),
    ("Which city do I live in?", "I used to live in Chicago."),
    ("Which city do I live in?", "I'm going to live in Chicago."),
    ("Where do I work?", "I plan to work for Stone and Glass."),
    ("Where do I live?", "I might live in Rome."),
    ("Where do I live?", "I won't live in Boston."),
    ("Where do I live?", "Do I live in Tokyo?"),
    ("Where do I work?", "I worked for London Labs."),
    ("Where do I work?", "I plan to work for Manchester Tools."),
    ("Where do I work?", "I work for free."),
    ("Where do I work?", "I work at night."),
    ("Where do I work?", "I work for fun."),
    ("Who do I work for?", "My aunt and I work for free."),
    ("Where do I work?", "My brother and I both work at night."),
    ("Who do I work for?", "My cousin and my aunt work for North."),
    ("Who do I work for?", "My brother and I might work for North."),
    ("Who is my manager?", "My manager is away."),
    ("Who is my manager?", "My manager asked about a project."),
    ("Who is my manager?", "My manager used to be Lee."),
    ("Who is my supervisor?", "My supervisor is a new employee."),
    ("Who is my boss?", "I think my boss is Christina."),
    ("Which phone do I use?", "My phone was a Pixel."),
])
def test_current_answer_needs_more_than_the_right_words(question, note):
    tools, (cid,), at = _store([(0, note)])
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert result["abstained"], [h["text"] for h in result["hits"]]
    assert cid in {src for h in result["hits"] for src in h["provenance"]}
    assert note not in _prompt(tools, question)


@pytest.mark.parametrize("question, note", [
    ("Where do I live?", "I live at 42 Beach Street."),
    ("Which city do I live in?", "I live at 25 Market Street in Austin."),
    ("Which city do I live in?", "I live in Bristol near the harbor."),
    ("Where do I live?", "I live in Geneva, but my son moved away."),
    ("Where do I live?", "I used to live in Nice, but I moved away to Lyon."),
    ("Which city do I live in?", "My home is in Miami."),
    ("Where do I live?", "I live near Boston."),
    ("Which city do I live in?", "I live in Paris, Texas."),
    ("Where do I live?", "I have lived in Boston since 2023."),
    ("Where do I live?", "I've lived in Lyon for two years."),
    ("Where do I live?", "I don't live in Athens, I live in Rome."),
    ("Where do I work?", "I work from home."),
    ("Where do I work?", "I work at Midnight Software."),
    ("Where do I work?", "I worked at Maple, but now I work at Solace."),
    ("Where do I work?", "I don't work at Maple anymore, I changed jobs to Solace."),
    ("Where do I work?", "I work at Solace, but I used to work at Maple."),
    ("Who is my supervisor?", "My supervisor is a colleague named Morgan."),
    ("Who is my manager?", "My manager is Lee."),
])
def test_current_answer_preserves_context_and_names(question, note):
    tools, (cid,), at = _store([(0, note)])
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert not result["abstained"] and cid in result["hits"][0]["provenance"]


def test_future_plan_and_its_projection_cannot_displace_the_present_or_its_history(engine):
    tenant = uuid4().hex
    tools, ids, at = _store(enumerate([
        "I used to live in Paris.", "I live in Athens.", "I plan to live in Rome.",
    ]), engine=engine, tenant=tenant)
    for i, q in enumerate(["Where did I live before?", "Where do I live?"]):
        result = tools.search(tenant, q, user_id="u", evaluated_at=at)
        assert not result["abstained"] and result["hits"][0]["id"] == ids[i]
        prompt = _prompt(tools, q, tenant)
        assert ("Paris", "Athens")[i] in prompt and "Rome" not in prompt


@pytest.mark.parametrize("question, old, ongoing", [
    ("Where do I live?", "I live in Boston.", "I have lived in Rome since 2024."),
    ("Where do I live?", "I live in Vigo.", "I've lived in Lugo for about two years."),
    ("Where do I live?", "I live in Oslo.", "I’ve resided in Tromsø for two years."),
    ("Where do I work?", "I work for Maple.", "I've worked at Linden since May 2025."),
    ("Who do I report to?", "My manager is Lee.", "I have reported to Max for three months."),
])
def test_ongoing_state_supersedes_an_older_answer(engine, question, old, ongoing):
    tenant = uuid4().hex
    tools, (_, current), at = _store([(-1200, old), (1, ongoing)], engine=engine, tenant=tenant)
    for width in (1, 8):
        tools.engine.policy = replace(tools.engine.policy, top_k=width)
        result = tools.search(tenant, question, user_id="u", evaluated_at=at)
        assert not result["abstained"] and current in result["hits"][0]["provenance"]
        prompt = _prompt(tools, question, tenant)
        assert ongoing in prompt and old not in prompt


@pytest.mark.parametrize("question, old, denial", [
    ("Where do I work?", "I work for Maple.", "I quit Maple."),
    ("Who do I work for?", "I work at Ash.", "My sister and I don't work at Ash."),
    ("Where do I live?", "I live in Venice.", "My brother and I both no longer live in Venice."),
    ("Where do I work?", "I work at Maple.", "I resigned from Maple."),
    ("Where do I work?", "I work at Oak House.", "I just quit my job at Oak House."),
    ("Where do I work?", "I have worked at Linden for three years.", "I don't work at Linden."),
    ("Where do I live?", "I have resided in Milan since 2019.", "I don't live in Milan."),
    ("Where do I live?", "I live in Dublin.", "I have not lived in Dublin since 2019."),
    ("Where do I live?", "I live in Boston.", "I don't live in Boston."),
    ("Where do I work?", "I work at Maple.", "I no longer work at Maple."),
    ("Where do I work?", "I work at Stone and Glass.", "I don't work at Stone and Glass."),
    ("Who is my manager?", "I report to Lee.", "I no longer report to Lee."),
    ("Which gym do I go to?", "I work out at Cedar Fitness.", "I canceled my Cedar Fitness membership."),
])
def test_a_withdrawal_is_useful_context_but_does_not_give_a_replacement(engine, question, old, denial):
    tenant = uuid4().hex
    tools, (prior, current), at = _store([(0, old), (2, denial)], engine=engine, tenant=tenant)
    for width in (1, 8):
        tools.engine.policy = replace(tools.engine.policy, top_k=width)
        result = tools.search(tenant, question, user_id="u", evaluated_at=at)
        assert result["abstained"] and current in result["hits"][0]["provenance"]
        prompt = _prompt(tools, question, tenant)
        assert denial in prompt and old not in prompt
        if width > 1:
            assert prior in {h["id"] for h in result["hits"]}


@pytest.mark.parametrize("question, older, current, withdrawal", [
    ("Which gym am I a member of?", "I have a membership at River Gym.", "I joined Palm Fitness.",
     "I canceled my Palm Fitness membership."),
    ("Where do I work?", "I work at Ash.", "I now work for Cliff.", "I no longer work for Cliff."),
    ("Who do I report to?", "I report to Lee.", "I now report to Sam.", "I don't report to Sam anymore."),
    ("Who is my boss?", "My boss is Jim.", "My manager is Ann.", "Ann is no longer my boss."),
    ("Who is my dentist?", "My dentist is Dean.", "My new dentist is Ann.", "Ann is no longer my dentist."),
    ("Which phone do I use?", "My phone is a Largo.", "I replaced my phone with a Pearl.",
     "I no longer use the Pearl as my phone."),
    ("What car do I drive?", "I drive a Sparrow.", "My new car is a Pirate.", "I no longer drive a Pirate."),
])
def test_ending_the_current_relationship_does_not_reinstate_an_older_one(engine, question, older, current, withdrawal):
    tenant = uuid4().hex
    tools, ids, at = _store(enumerate([older, current, withdrawal]), engine=engine, tenant=tenant)
    for width in (1, 8):
        tools.engine.policy = replace(tools.engine.policy, top_k=width)
        result = tools.search(tenant, question, user_id="u", evaluated_at=at)
        assert result["abstained"] and ids[-1] in result["hits"][0]["provenance"]
        prompt = _prompt(tools, question, tenant)
        assert withdrawal in prompt and current not in prompt and older not in prompt
        if width == 8:
            assert ids[1] in {h["id"] for h in result["hits"]}


@pytest.mark.parametrize("question, unrelated", [
    ("Where do I live?", "My cousin lives in Dublin."),
    ("Where do I work?", "My brother works at Valley."),
    ("Which phone do I use?", "My best friend's phone is a Reef."),
    ("Who is my manager?", "My neighbor’s manager is Taylor."),
    ("Who is my dentist?", "My daughter's dentist is Joan."),
    ("Who do I report to?", "Our new intern reports to Lucille."),
    ("Which car do I drive?", "My stepfather drives a Porsche."),
    ("Who is my manager?", "My manager met with Ryan."),
    ("Who is my boss?", "Alba might become my boss."),
    ("Who is my manager?", "Dr. Taylor could become my manager."),
    ("Where do I work?", "I hope to work at Arlington."),
    ("Who is my manager?", "My manager was interviewing Sam."),
    ("What car do I drive?", "My car is a Write Off."),
    ("What car do I drive?", "I drive a passenger to her car."),
    ("What phone do I use?", "I use a Brook as my camera."),
    ("Who is my dentist?", "I saw Mary at my dentist's office."),
    ("Who is my dentist?", "My dentist's assistant is Eve."),
    ("Who is my dentist?", "My dentist has three children."),
    ("Which city do I live in?", "My friend still lives in Nice."),
])
def test_other_people_and_hypothetical_jobs_are_not_personal_answers(question, unrelated):
    tools, _, at = _store([(0, unrelated)])
    for width in (1, 8):
        tools.engine.policy = replace(tools.engine.policy, top_k=width)
        assert tools.search("t", question, user_id="u", evaluated_at=at)["abstained"]
        assert unrelated not in _prompt(tools, question)


@pytest.mark.parametrize("question, answer, distraction", [
    ("Where do I live?", "My sister and I both live in Quito.", "My cousin lives in Merida."),
    ("Who do I work for?", "My aunt and I work for Barrow.", "My cousin works for Marsden."),
    ("Where do I work?", "My brother and I both work at Barrow.", "My uncle works at Ash."),
    ("Which city do I live in?", "My roommate and I share a home in Toronto.", "Our neighbor lives in Chicago."),
    ("Which phone do I use?", "My father's old phone is now my phone, a Largo.", "My brother uses a Pico phone."),
    ("Who is my manager?", "My manager’s name is Niko.", "Al is no longer my manager."),
    ("Who is my dentist?", "My dentist's name is Helen.", "My sister's dentist is Kay."),
    ("What car do I drive?", "My new car is a Saturn.", "I no longer drive a Saturn Ion."),
    ("What car do I drive?", "My new car is a Honda Civic.", "I no longer drive a Honda."),
    ("Which phone do I use?", "My phone is a Vega.", "I no longer use the Vega Max as my phone."),
    ("Where do I work?", "I work at Maple.", "I don't work at North."),
    ("Where do I work?", "I work at Maple.", "I work at night."),
    ("Who is my manager?", "My manager is Lin.", "My manager is here."),
    ("Where do I live?", "I live in Madrid.", "I plan to live in Porto."),
])
def test_a_nonanswer_cannot_displace_a_direct_fact_at_one_result(question, answer, distraction):
    tools, (cid, _), at = _store([(0, answer), (2, distraction)])
    tools.engine.policy = replace(tools.engine.policy, top_k=1)
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert not result["abstained"] and cid in result["hits"][0]["provenance"]
    assert answer in _prompt(tools, question)


@pytest.mark.parametrize("text", [
    "I work for free.", "I work for fun.", "I work at night.",
    "My uncle and I work for free.", "My cousin and I both work at night.",
    "My manager is Here.", "My boss is Away.", "My supervisor is Unavailable.", "My manager is visiting HQ.",
])
def test_status_and_time_are_not_learned_as_names(text):
    tools, (cid,), _ = _store([(0, text)])
    assert not preview_direct_user_memory(tools.engine, "t", cid)["assertions"]
    assert not tools.engine.assertions_citing("t", [cid])


def test_old_manager_activity_projection_cannot_answer_even_when_its_source_is_outside_top_k(engine):
    from tests.records import seed_assertion

    tenant = uuid4().hex
    tools, (cid,), at = _store([(0, "My manager is visiting HQ.")], engine=engine, tenant=tenant)
    fact = seed_assertion(engine, tenant, "user", "manager", "visiting HQ", user_id="u",
                          status="active", source_evidence_cids=[cid])
    engine.policy = replace(engine.policy, top_k=1)
    result = tools.search(tenant, "Who is my manager?", user_id="u", evaluated_at=at)
    assert result["abstained"]
    assert result["hits"][0]["id"] == fact
    assert fact in result["explain"]["confidence"]["query_support"]["nonanswer_ids"]


@pytest.mark.parametrize("text, answer", [
    ("My manager's name is Hope.", "Hope"), ("My manager is Anne.", "Anne"),
    ("I work at Midnight Software.", "Midnight Software"), ("I work for Free Labs.", "Free Labs"),
])
def test_unambiguous_identity_is_still_learned(text, answer):
    tools, (cid,), _ = _store([(0, text)])
    assert answer in [a.object for a in tools.engine.assertions_citing("t", [cid])]


@pytest.mark.parametrize("observe", [False, True], ids=["capture", "learn"])
@pytest.mark.parametrize("q, past, first, middle", [
    ("Where do I work?", "Where did I work before?", "I work for Willow.", "I work at Redwood."),
    ("Who is my manager?", "Who was my manager?", "My manager is Molly.", "I report to Javier."),
    ("Where do I live?", "Where did I live before?", "My home is Oakland.", "I live in Atlanta."),
    ("Which phone do I use?", "Which phone did I use before?", "My phone is a Pixel.", "I use a Lumia as my phone."),
])
def test_returning_to_the_same_words_is_an_event_but_retrying_is_not(engine, observe, q, past, first, middle):
    tenant = uuid4().hex
    tools = MemoryTools(engine)

    def say(text, i):
        if observe:
            runtime = tools._learning_runtime()
            result = runtime.observe_turn(tenant, "u", "s", text, "", observation_id=f"obs:{i}")
            return runtime.writer.read(tenant)["episodes"][result["episode_id"]]["source_cids"][0]
        return tools.capture(tenant, "u", "user", "chat", text, trust_tier=1, session_id="s",
                             fresh_user_statement=True)["cid"]

    a = say(first, 0)
    assert say(first, 1) == a
    b = say(middle, 2)
    again = say(first, 3)
    assert again != a and say(first, 4) == again
    if observe:
        assert say(middle, 2) == b  # replay the old host event
    tools.engine.policy = replace(tools.engine.policy, top_k=1)
    def check(now, then):
        assert tools.search(tenant, q, user_id="u")["hits"][0]["id"] == now
        result = tools.search(tenant, past, user_id="u")
        assert not result["abstained"] and result["hits"][0]["id"] == then
        assert result["explain"]["confidence"]["query_support"]["history_sources"] == [then, now]

    check(again, b)
    second = say(middle, 5)
    assert second != b and say(middle, 6) == second
    check(second, again)


def test_same_observation_is_independent_of_scope_visibility_and_unrelated_mentions(engine):
    tenant = uuid4().hex
    tools = MemoryTools(engine)
    def repeat():
        return tools.capture(tenant, "u", "user", "chat", "I work for Willow.", session_id="s",
                             trust_tier=1, fresh_user_statement=True)["cid"]

    initial = repeat()
    for i, (text, options) in enumerate([
        ("I work at Willow.", {}),
        ("I used to work at Redwood.", {}),
        ("I work at Redwood on weekends.", {}),
        ("I might work at Redwood.", {}),
        ("I don't work at Redwood.", {}),
        ("I also work for Redwood.", {}),
        ("I work at Redwood.", {"metadata": {"historical": True}}),
        ("I work at Redwood.", {"metadata": {"workspace": "other"}}),
        ("I work at Redwood.", {"user_id": "other"}),
        ("I work at Redwood.", {"actor": "assistant"}),
        ("I work at Redwood.", {"trust_tier": 3}),
        ("I work at Redwood.", {"access_policy": {"tenant": tenant, "allow_principals": ["other"]}}),
    ]):
        engine.append_evidence(Evidence(
            tenant, source_type="chat", content=text, document_segment_id=f"note-{i}",
            **({"user_id": "u", "actor": "user", "trust_tier": 1, "access_policy": {"tenant": tenant}} | options),
        ))
    assert repeat() == initial
    other = tools.capture(tenant, "u", "user", "chat", "I work at Redwood.", session_id="other", trust_tier=1)
    assert repeat() != initial
    assert engine.get_evidence(tenant, other["cid"]).session_id == "other"


@pytest.mark.parametrize("withdrawal", [
    "I no longer report to Willow.", "Willow is no longer my boss.", "Willow is NO LONGER my boss.",
])
def test_a_retracted_reporting_line_can_be_reinstated_without_an_intervening_name(engine, withdrawal):
    tools = MemoryTools(engine)
    tenant = uuid4().hex
    def say(text):
        return tools.capture(tenant, "u", "user", "chat", text, trust_tier=1, session_id="s",
                             fresh_user_statement=True)["cid"]

    note = "I report to Willow."
    first = say(note)
    say(withdrawal)
    assert tools.search(tenant, "Who is my manager?", user_id="u")["abstained"]
    current = say(note)
    assert current != first and say(note) == current
    hits = tools.search(tenant, "Who is my manager?", user_id="u")["hits"]
    assert hits[0]["id"] == current


def test_duplicate_retry_does_not_move_a_backdated_event_to_the_present(engine):
    tenant = uuid4().hex
    tools = MemoryTools(engine)
    def say(text, date):
        return tools.capture(tenant, "u", "user", "chat", text, trust_tier=1, session_id="s",
                             mentioned_at=f"2024-03-{date:02}T12:00:00+00:00")["cid"]

    first = say("I work at Willow.", 2)
    current = say("I work for Redwood.", 3)
    assert say("I work at Willow.", 2) == first
    assert tools.search(tenant, "Where do I work?", user_id="u")["hits"][0]["id"] == current
    assert say("I work at Willow.", 4) != first


def test_personal_synonym_still_respects_the_confidence_cutoff():
    tools, _, at = _store([(0, "My supervisor is Daniela.")])
    tools.engine.policy = replace(tools.engine.policy, abstention_threshold=0.99)
    result = tools.search("t", "Who do I report to?", user_id="u", evaluated_at=at)
    assert result["abstained"] and result["confidence"] < 0.99


@pytest.mark.parametrize("question, unrelated", [
    ("What color is my bicycle?", "My bicycle is $50."),
    ("What is the weight of my suitcase?", "My suitcase is navy blue."),
    ("What is my watch's brand?", "My watch is red."),
    ("Which model of scanner do I use?", "I plan to use the Cove model of scanner."),
    ("What brand is my watch?", "I think I might own the Teal brand of watch."),
    ("What is the price of my bicycle?", "I plan to buy a $400 bicycle."),
    ("What color is my hat?", "My jacket color is green. I might buy another hat."),
    ("What brand of detergent do I use?", "My soap brand is Lotus. I plan to use a different detergent."),
    ("What price is my scarf?", "My scarf is wool."),
    ("What size is my jacket?", "My jacket is green and white."),
    ("What color is my bicycle?", "My bicycle is made of steel."),
    ("What color is my coat?", "I wear a wool coat."),
    ("Which colour of phone do I use?", "I use a leather phone and a green tablet."),
    ("What colour socks do I wear?", "I wear cotton socks. My shoes are black."),
    ("What color is my mug?", "My mug is a ceramic mug."),
    ("What material are my shoes?", "My shoes are black shoes."),
    ("What color are my socks?", "I wear wool socks and black shoes."),
    ("What color is my phone?", "I use a green phone case."),
    ("Which material of camera do I use?", "I use a leather camera strap."),
    ("What color are my shoes?", "I own blue shoe boxes."),
    ("What colour socks do I wear?", "I might wear red socks."),
    ("What material is my helmet?", "My brother owns a plastic helmet."),
    ("What color phone do I use?", "My sister uses a yellow phone."),
    ("What color is my phone?", "I never use a green phone."),
    ("What color phone do I use?", "I do not use a green phone."),
    ("What colour is my phone?", "My brother's phone is green."),
    ("What color is my jacket?", "I wear a leather jacket at work."),
    ("What color is my phone?", "I use a dark green phone case at school."),
    ("What color is my watch?", "I feel like buying an orange watch."),
    ("What color is my watch?", "My friend owns a red watch. I own a steel watch."),
    ("What material is my jacket?", "I wear a blue jacket. My brother wears a wool jacket."),
    ("What color is my watch?", "I use a steel watch with a red belt."),
    ("What color is my coat?", "I wear a green scarf and a wool coat."),
    ("What color is my watch?", "I used to have a red watch but gave it away."),
    ("What color is my hat?", "That red hat is not mine."),
    ("What color is my hat?", "My wool hat goes with my red coat."),
    ("What color is my jacket?", "I wear a satin jacket and a black hat."),
    ("What material is my coat?", "I borrowed Kai's wool coat."),
    ("What material is my bicycle?", "I'm not sure my bicycle is made of steel."),
    ("What price is my bicycle?", "I don't know if my bicycle is $50."),
    ("What color is my bicycle?", "My bicycle is blue. That was incorrect."),
    ("What color is my bicycle?", "Someone suggested my bicycle is red."),
    ("What color are my shoes?", "My shoes are £48.50."),
    ("What is my insurance policy number?", "I entered a number in my calculator."),
    ("What is my coach's email address?", "My coach is Luis."),
    ("What is my daughter's job?", "My daughter Mia lives in Oslo."),
    ("What does my aunt do for a living?", "My aunt moved to Bristol."),
    ("What is my vet's phone number?", "My vet, Sky, is on the west side."),
    ("What is my credit card type?", "I type slowly on my keyboard."),
    ("What does my brother do for work?", "My tablet is from work."),
    ("What does my cousin do for work?", "My computer is a laptop that work supplied."),
])
def test_abstaining_on_a_missing_attribute_does_not_inject_an_unrelated_match(question, unrelated):
    tools, _, at = _store([(0, unrelated)])
    assert tools.search("t", question, user_id="u", evaluated_at=at)["abstained"]
    assert not _prompt(tools, question)


@pytest.mark.parametrize("question, fact", [
    ("What color is my bicycle?", "I plan to sell my red bicycle."),
    ("What material is my ring?", "I might sell my gold ring."),
    ("Which brand of coffee do I plan to buy?", "I plan to buy the Coda brand of coffee."),
])
def test_a_future_action_preserves_a_stated_property_or_an_explicit_question_about_the_plan(question, fact):
    tools, _, at = _store([(0, fact)])
    assert not tools.search("t", question, user_id="u", evaluated_at=at)["abstained"]
    assert fact in _prompt(tools, question)


@pytest.mark.parametrize("note", [
    "I don't wear red socks.",
    "I never wear red socks.",
    "I used to wear red socks.",
    "I wear red socks?",
    "Lee says 'I wear red socks.'",
    "I doubt I wear red socks.",
    "I wear red socks. That was wrong.",
    "I wear red socks. I don't wear them anymore.",
])
def test_disclaimed_usage_does_not_supply_a_present_property(note):
    tools, (cid,), at = _store([(0, note)])
    question = "Which colour of socks do I wear?"
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert result["abstained"]
    assert cid in {source for hit in result["hits"] for source in hit["provenance"]}
    assert note not in _prompt(tools, question)


@pytest.mark.parametrize("question, note", [
    ("What colour of socks do I wear?", "I wear red socks. I don't wash them anymore."),
    ("Which color of socks do I wear?", "I don't wear red socks. I wear blue socks."),
    ("What colour socks do I wear?", "I never wear red socks but I wear blue socks."),
    ("Which color of rain jacket do I wear?", "I wear a green rain jacket."),
    ("What color of nail polish do I currently wear?", "I wear navy blue nail polish."),
    ("What color is my coat?", "I wear a red wool coat."),
    ("What material is my coat?", "I wear a red wool coat."),
    ("What color is my watch?", "I wear a silver watch."),
    ("What colour are my socks?", "I wear wool socks. My socks are green."),
    ("What colour is my coat?", "I wear a wool coat, and it's green."),
    ("What color is my phone case?", "I use a blue phone case."),
    ("What color is my phone?", "My brother uses my green phone."),
    ("What color is my phone?", "I never use my red phone."),
    ("What colour is my phone?", "I use a blue phone with a green case."),
    ("What colour is my phone?", "I use a green phone case on my red phone."),
    ("What color was my watch?", "I used to have a red watch."),
    ("What color is my brother's phone?", "My brother owns a red phone."),
    ("What color is my phone?", "My brother's phone is green. Mine is blue."),
    ("What color is my phone?", "I use a green phone daily."),
    ("What color is my phone?", "I use a red phone that I keep in a black case."),
    ("What color is my watch?", "I wear a leather watch in red."),
    ("What color is my coat?", "I wear a wool coat with red trim."),
    ("What color is my coat?", "I wear a wool coat with a red lining."),
    ("What color is my coat?", "I wear a wool coat with a red stripe."),
    ("What color is my hat?", "My friend owns a wool hat. I own a red hat."),
    ("What color is my coat?", "I wear a wool scarf and a green coat."),
    ("What color is my coat?", "I wear a wool coat and a red one."),
    ("What color was my watch?", "I used to have a red watch but gave it away."),
    ("What color is my watch?", "I used to have a red watch but now I own a blue watch."),
    ("What material is my watch?", "I wear a red gold watch."),
    ("What color is my phone?", "I use a leather phone. My phone color is blue."),
    ("What color is my watch?", "My brother's watch is green and I wear a blue watch."),
    ("What color is my bicycle?", "I use a red bicycle on weekdays and a blue one on weekends."),
    ("Which material of silverware do I buy?", "I buy steel silverware."),
    ("Which model of scanner do I use?", "I use the Aero Q42 model of scanner."),
])
def test_present_product_descriptions_retain_the_actual_source(question, note):
    tools, (cid,), at = _store([(0, note)])
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert not result["abstained"] and cid in result["hits"][0]["provenance"]
    prompt = _prompt(tools, question)
    assert note in prompt and "RELATED ONLY" not in prompt


@pytest.mark.parametrize("when, label, detail, update", [
    (0, "My telescope was a refractor.", "The refractor brand is Clove.", None),
    (0, "My telescope is a refractor.", "Our refractor brand is Clove.", None),
    (0, "My telescope is a refractor.", "The refractor brand is unknown.", None),
    (0, "My telescope is a refractor.", "The refractor brand is Clove.", "I sold my telescope."),
    (0, "My telescope is a refractor.", "My refractor brand is Clove.", "I have two refractors."),
    (0, "My telescope is a refractor.", "My refractor brand is Clove.", "My telescope is now a reflector."),
    (2, "My telescope is a refractor.", "The refractor brand is Clove.", None),
])
def test_a_kind_needs_a_current_unambiguous_link_to_a_property(when, label, detail, update):
    facts = [(when, label), (1, detail)]
    if update:
        facts.append((3, update))
    tools, _, at = _store(facts)
    question = "What brand is my telescope?"
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert result["abstained"] and not result["explain"]["confidence"]["query_support"].get("property_sources")
    assert detail not in _prompt(tools, question)


@pytest.mark.parametrize("field, value", [("color", "teal"), ("brand", "Luna"), ("price", "$55")])
def test_negated_ownership_stays_negative_after_projection(field, value):
    tools, (cid,), at = _store([(0, f"I no longer own a {value} lamp.")])
    question = f"What {field} is my lamp?"
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert any(h["kind"] == "assertion" and cid in h["provenance"] for h in result["hits"])
    assert result["abstained"] and value not in _prompt(tools, question)


def test_wrong_field_and_different_subject_cannot_jointly_supply_an_answer():
    question = "What brand is my bicycle?"
    tools, ids, at = _store([(0, "My bicycle is red."), (1, "My watch brand is Astra.")])
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert result["abstained"] and set(ids) <= {h["id"] for h in result["hits"]}
    assert not _prompt(tools, question)


@pytest.mark.parametrize("additional, question", [
    ("My tablet is called Merle.", "What brand is my watch?"),
    ("My watch is now called Dune.", "What brand is my watch?"),
    ("My watch brand is Indigo.", "What brand is my watch?"),
    ("The Merle brand is Grove.", "What brand is my watch?"),
    ("I sold my watch.", "What brand is my watch?"),
    ("I checked the time.", "Which brand of watch does she use?"),
])
def test_ambiguous_names_and_other_subjects_cannot_authorize_a_property_link(additional, question):
    tools, _, at = _store([(0, "My watch is called Merle."), (1, "The Merle brand is Aruna."), (2, additional)])
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert not result["explain"]["confidence"]["query_support"].get("property_sources")
    if "she" not in question:
        prompt = _prompt(tools, question)
        assert "Aruna" not in prompt
        assert result["abstained"] == ("Indigo" not in additional)
        if "Indigo" in additional:
            assert "Indigo" in prompt


@pytest.mark.parametrize("owner, flags", [
    ("other", {}), ("u", {"shared_turn": True}), ("u", {"contested": True}), ("u", {"superseded_by": "changed"}),
])
def test_property_link_checks_the_original_sources_even_when_search_omits_flags(owner, flags):
    question = "What brand is my watch?"
    tools, _, at = _store([(0, "My watch is called Merle.")])
    tools.engine.append_evidence(Evidence("t", owner, "user", "chat", "The Merle brand is Aruna.",
        created_at=datetime(2026, 2, 2, tzinfo=UTC), access_policy={"tenant": "t"}, metadata=flags))
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert result["abstained"] and not result["explain"]["confidence"]["query_support"].get("property_sources")
    assert "Aruna" not in _prompt(tools, question)


@pytest.mark.parametrize("question, label, detail", [
    ("What brand is my watch?", "My watch is called Merle.", "The Merle brand is Aruna."),
    ("Which model of camera do I use?", "My camera is named Hudson.", "The model of Hudson is Atlas."),
    ("What model of headset do I use?", "My headset is called Marvin.", "The model of Marvin is Arctic 2."),
    ("What color is my helmet?", "My helmet is called Plum.", "The color of Plum is red."),
    ("What make is my van?", "My van is called Jess.", "The Jess make is Lotus."),
    ("What brand is my telescope?", "My telescope is a refractor.", "The refractor brand is Clove."),
    ("What is the model of my headset?", "My headset is a wireless receiver.", "My wireless receiver model is Vista II."),
    ("What color is our van?", "Our van is a minibus.", "The color of our minibus is red."),
])
def test_an_item_and_its_property_keep_both_citations_before_truncation(engine, question, label, detail):
    tenant = uuid4().hex
    tools, (item, fact), at = _store([(0, label), (1, detail)], engine=engine, tenant=tenant)
    for width in (1, 8):
        tools.engine.policy = replace(tools.engine.policy, top_k=width)
        result = tools.search(tenant, question, user_id="u", evaluated_at=at)
        assert not result["abstained"] and result["hits"][0]["id"] == fact
        assert len(result["hits"]) <= width
        assert result["explain"]["confidence"]["query_support"]["property_sources"] == [fact, item]
        prompt = _prompt(tools, question, tenant)
        assert detail in prompt and label in prompt
        assert "RELATED ONLY" not in prompt


@pytest.mark.parametrize("question, label, detail", [
    ("What color of helmet do I wear?", "My helmet is called Plum.", "The color of Plum is red."),
    ("What make of van do I drive?", "My van is called Jess.", "The Jess make is Lotus."),
])
def test_naming_a_product_does_not_prove_i_use_it(question, label, detail):
    tools, _, at = _store([(0, label), (1, detail)])
    tools.engine.policy = replace(tools.engine.policy, top_k=1)
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert result["abstained"] and len(result["hits"]) == 1
    prompt = _prompt(tools, question)
    assert label in prompt and detail in prompt and "RELATED ONLY" in prompt


@pytest.mark.parametrize("question, note", [
    ("What brand of tea do I drink?", "I drink the Acorn brand of coffee."),
    ("What brand of car do I use?", "I use the Ranger brand of vehicle."),
    ("Which model of scanner do I use?", "I use the Cove model of printer."),
    ("Which model of camera do I use?", "I use Sony camera equipment."),
    ("Which model of film do I use?", "I use Aero film."),
    ("Which model of film do I use?", "I sell Aero Q42 film."),
    ("Which model of mask do I wear?", "I wear N95 mask."),
    ("Which model of paper do I use?", "I use Standard A4 paper."),
    ("Which color of nail polish do I wear?", "I wear acrylic nail polish."),
])
def test_an_unconfirmed_product_match_is_labeled_without_losing_the_source(question, note):
    tools, _, at = _store([(0, note)])
    assert tools.search("t", question, user_id="u", evaluated_at=at)["abstained"]
    prompt = _prompt(tools, question)
    assert note in prompt and "RELATED ONLY" in prompt


def test_another_persons_action_is_searchable_without_injecting_it_as_mine():
    tools, ids, at = _store([(0, "Avery built the bridge.")])
    question = "Did I build the bridge?"
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert result["abstained"] and ids[0] in {h["id"] for h in result["hits"]}
    assert not _prompt(tools, question)
    assert "Avery built the bridge" in _prompt(tools, "Who built the bridge?")


def test_typed_attribute_keeps_the_answer_and_excludes_distracting_properties():
    tools, _, at = _store([(0, "My bicycle is red."), (1, "My bicycle is Trek.")])
    question = "What brand is my bicycle?"
    assert not tools.search("t", question, user_id="u", evaluated_at=at)["abstained"]
    prompt = _prompt(tools, question)
    assert "Trek" in prompt and "My bicycle is red." not in prompt


@pytest.mark.parametrize("question, fact, expected", [
    ("What brand is my bicycle?", "My bike brand is Trek.", "Trek"),
    ("What brand of tea do I drink?", "I drink the Acorn brand of tea.", "Acorn"),
    ("What color is my hat?", "My jacket color is green. My hat is red.", "red"),
    ("Which model of scanner do I use?", "My photo scanner model is Blue 65.", "Blue 65"),
    ("What color is my bicycle?", "My bicycle is dark blue.", "dark blue"),
    ("What color is my bicycle?", "My bicycle is blue. I ride it to work.", "blue"),
    ("What color is my bicycle?", "I don't know my watch brand. My bicycle is blue.", "blue"),
    ("What price is my bicycle?", "My bicycle is $50.", "$50"),
    ("What material is my bicycle?", "My bicycle is made of steel.", "steel"),
    ("What is my watch's brand?", "My watch is Casio.", "Casio"),
    ("What brand is my mobile carrier?", "My mobile carrier is Orange.", "Orange"),
    ("What color is my ring?", "My ring is silver.", "silver"),
    ("What color is my watch?", "My watch is bronze.", "bronze"),
    ("What material is my pendant?", "My pendant is ivory.", "ivory"),
    ("What material is my ring?", "My ring is silver.", "silver"),
    ("What is my daughter's job?", "My daughter Mia works as a chef in Oslo.", "chef"),
    ("What is my daughter's job?", "My daughter Mia is a pediatric nurse.", "nurse"),
    ("What's my vet's phone number?", "Reach my vet at 555-0100.", "555-0100"),
    ("What's my bank account number?", "My account number is 000-111.", "000-111"),
    ("What is my teacher's email?", "Reach my teacher at k@example.org.", "k@example.org"),
    ("What is my aunt's occupation?", "My aunt teaches history in Delft.", "teaches history"),
    ("What is my teacher's telephone number?", "My teacher has no landline.", "no landline"),
    ("What is my brother's work?", "My brother works at the market.", "market"),
    ("What does my aunt do for work?", "My company is where my aunt teaches design.", "teaches design"),
])
def test_prompt_retains_a_value_even_when_its_field_name_was_implicit(question, fact, expected):
    tools, _, _ = _store([(0, fact)])
    assert expected in _prompt(tools, question)


@pytest.mark.parametrize("question, fact, expected", [
    ("Who do I report to?", "My supervisor is Inga.", "Inga"),
    ("Who is my boss?", "I report to Gideon.", "Gideon"),
    ("Where do I live?", "I moved to Portland last winter.", "Portland"),
    ("Where's my home?", "I reside in Geneva.", "Geneva"),
    ("Who employs me?", "I work at Silver Orchard.", "Silver Orchard"),
    ("Where did I work before?", "I was employed by Walnut Ridge.", "Walnut Ridge"),
    ("How do I get to work?", "I commute by bike.", "bike"),
    ("How do I commute?", "I ride the ferry to the office.", "ferry"),
    ("What is my occupation?", "I work as a cartographer.", "cartographer"),
    ("What languages do I speak?", "I am fluent in Dutch.", "Dutch"),
    ("Where do I exercise?", "My gym is Forge Studio.", "Forge Studio"),
    ("Which gym am I a member of?", "I have a membership at Birch Athletic Club.", "Birch Athletic Club"),
    ("Where do I work out?", "I'm a member of Harbor Fitness.", "Harbor Fitness"),
    ("Which gym do I go to?", "I joined a gym called Lighthouse.", "Lighthouse"),
    ("Where do I work out?", "I joined Fitness North.", "Fitness North"),
    ("When is our anniversary?", "We got married on June 3rd.", "June 3rd"),
    ("What should I avoid eating?", "I am allergic to cashews.", "cashews"),
    ("What diet do I follow?", "I'm vegan.", "vegan"),
    ("What am I allergic to?", "I have an allergy to almonds.", "almonds"),
    ("Who is my optometrist?", "I switched my eye care to Dr. West.", "Dr. West"),
    ("Which provider do I use for internet?", "My broadband provider is NorthNet.", "NorthNet"),
    ("What vehicle do I drive?", "My car is a green hatchback.", "green hatchback"),
    ("Which pharmacy do I use?", "I fill my prescriptions at Westway.", "Westway"),
])
def test_owner_lookup_matches_a_paraphrase_without_rewriting_the_evidence(question, fact, expected):
    tools, (cid,), at = _store([(0, fact)])
    hits = tools.search("t", question, user_id="u", evaluated_at=at)["hits"]
    assert any(hit["id"] == cid and hit["text"] == fact for hit in hits)
    assert expected in _prompt(tools, question)


@pytest.mark.parametrize("question, unrelated", [
    ("Who do I report to?", "Our lab manager runs the servers."),
    ("Who is my boss?", "I send a report to Pierre daily."),
    ("Where do I live?", "I moved the presentation to slide 6."),
    ("Where is my home?", "My best friend lives in Nice."),
    ("Where do I work?", "I was employed as a tutor's example in the story."),
    ("Where do I exercise?", "I caught a train yesterday."),
    ("Which gym am I a member of?", "I have a membership at Elm Library."),
    ("Which gym am I a member of?", "I have a membership at Oceans Photography Studio."),
    ("Where do I work out?", "My gym bag is in the car."),
    ("Which gym do I go to?", "I switched to a fitness app on my watch."),
    ("What is my occupation?", "I work from my kitchen."),
    ("What's my manager's phone number?", "I now report to Finn."),
    ("Who is my doctor?", "My sister is a physician."),
    ("What car do I drive?", "I schedule a test drive tomorrow."),
    ("Who is my manager?", "I report to the office at 10am."),
    ("Where do I live?", "I moved to the next slide."),
    ("What languages do I speak?", "I speak at events."),
])
def test_paraphrase_does_not_manufacture_an_answer_from_a_related_word(question, unrelated):
    tools, _, _ = _store([(0, unrelated)])
    assert not _prompt(tools, question)


@pytest.mark.parametrize("question, old, current, expected", [
    ("Who is my manager?", "My manager is Anna.", "After a promotion I now report to Tessa.", "Tessa"),
    ("Where do I live?", "I live in Bruges.", "I moved to Nice this summer.", "Nice"),
    ("Who do I work for?", "I work for Oak Street.", "I am now employed by Teal Street.", "Teal Street"),
    ("Who is my supervisor?", "My supervisor is Sal.", "Following a transfer, I report to Vadim.", "Vadim"),
    ("Who is my veterinarian?", "My veterinarian is Dr. Dale.", "I switched my vet to Dr. Lee.", "Dr. Lee"),
    ("Where do I exercise?", "My gym is Cedar.", "I switched gyms to Spruce Fitness.", "Spruce Fitness"),
    ("Which gym do I go to?", "My gym membership is at Pine.",
     "I switched to the indoor pool at Ridge Park for my workouts.", "Ridge Park"),
    ("Where do I work out?", "My gym is Cedar.",
     "I switched to the climbing wall at Green Peak for my workouts.", "Green Peak"),
    ("Which gym am I a member of?", "I have a membership at Cedar Fitness.",
     "No more Cedar Fitness for me, I switched to Spruce Studio.", "Spruce Studio"),
    ("Where do I work out?", "I am a member of Iron Gym.",
     "I cancelled my Iron Gym membership and joined Summit Fitness instead.", "Summit Fitness"),
    ("Where do I exercise?", "I work out at Cedar Fitness.",
     "I switched from Cedar Fitness to Birch Gym.", "Birch Gym"),
    ("Which phone do I use?", "My phone is a Cedar.", "I switched phones, it's a Quartz Max now.", "Quartz Max"),
    ("What camera do I use?", "My camera is a North.", "I traded in my old camera and now use a Zenith.", "Zenith"),
    ("Which code editor do I use?", "My code editor is Atlas.", "I replaced Atlas with Rune as my code editor.", "Rune"),
    ("What keyboard do I use?", "I use Tonic as my keyboard.", "These days my keyboard is Echo.", "Echo"),
    ("Which tablet do I use?", "My tablet is a Surface.", "I switched tablets, it's an iPad Pro now.", "iPad Pro"),
    ("What vehicle do I drive?", "I drive a grey hatchback.",
     "Traded in my car last week. These days I drive a green pickup.", "green pickup"),
    ("Which car do I drive?", "My car is a compact.",
     "Sold the old car yesterday; I get around in a red coupe now.", "red coupe"),
    ("What do I drive?", "I drive a utility van.", "I sold my car, I drive a passenger van.", "passenger van"),
])
def test_a_reworded_update_outranks_and_labels_the_earlier_exact_match(engine, question, old, current, expected):
    tenant = uuid4().hex
    tools, (first, last), at = _store([(0, old), (10, current)], engine=engine, tenant=tenant)
    hits = tools.search(tenant, question, user_id="u", evaluated_at=at)["hits"]
    ids = [h["id"] for h in hits]
    assert ids.index(last) < ids.index(first)
    tags = hits[ids.index(first)]["metadata"]
    assert last in (tags.get("superseded_by") or tags.get("earlier_statement_of", ()))
    body = _prompt(tools, question, tenant)
    assert expected in body and old not in body


@pytest.mark.parametrize("query, previous, correction", [
    ("Who is my boss?", "I report to Lea.", "Office update: my boss is Pavel now."),
    ("Where do I work?", "I'm employed by Seacoast.", "I no longer work for Seacoast. I work for Desert Data now."),
    ("Where do I work?", "I'm employed at North Beach.", "I don't work at North Beach anymore, I moved on to Nautilus."),
    ("Who is my manager?", "I report to Jill.", "My manager is Kai now."),
    ("Who is my employer?", "I work at Cirrus.", "I left Cirrus and now work at Delta."),
    ("Which gym do I go to?", "I work out at Cedar Fitness.", "I canceled my Cedar Fitness membership."),
])
def test_expanding_the_question_cannot_revive_a_retired_value(query, previous, correction):
    tools, (old, new), at = _store([(0, previous), (8, correction)])
    result = tools.search("t", query, user_id="u", evaluated_at=at)
    hits = {hit["id"]: hit for hit in result["hits"]}
    assert new in hits
    if old in hits:
        tags = hits[old]["metadata"]
        assert new in (tags.get("superseded_by") or tags.get("earlier_statement_of", ()))
    text = _prompt(tools, query)
    assert correction in text and previous not in text


@pytest.mark.parametrize("query, before, after", [
    ("Who do I report to?", "I report to Jules.", "I also report to Quinn now."),
    ("Where do I work?", "I work at Fulton.", "I now work at Crane on weekends."),
    ("Where do I live?", "I live in Marseille.", "I now live in Nice during the winter."),
])
def test_qualified_or_additional_change_keeps_the_unqualified_fact(query, before, after):
    tools, _, _ = _store([(0, before), (12, after)])
    text = _prompt(tools, query)
    assert before in text and after in text


@pytest.mark.parametrize("provenance", [
    {"actor": "assistant"}, {"trust_tier": 2}, {"metadata": {"imported": True}},
    {"metadata": {"provenance": {"origin": "external"}}}, {"metadata": {"historical": True}},
])
def test_paraphrase_does_not_override_the_source_boundary(provenance):
    tools = MemoryTools(LocalMemoryEngine())
    tools.engine.append_evidence(Evidence(**{
        "tenant_id": "t", "user_id": "u", "actor": "user", "source_type": "chat",
        "content": "I report to Mira.", "access_policy": {"tenant": "t"}, **provenance,
    }))
    assert "Mira" not in _prompt(tools, "Who is my supervisor?")


@pytest.mark.parametrize("statement", [
    'Example: "I report to Ishaan."',
    "I might report to Ishaan.",
    "I report to Ishaan if Petra leaves.",
    "Imagine I report to Ishaan.",
])
def test_nonfactual_statements_are_not_a_personal_paraphrase(statement):
    tools, _, _ = _store([(0, statement)])
    assert "Ishaan" not in _prompt(tools, "Who is my supervisor?")


@pytest.mark.parametrize("change", [
    "My new advisor is Leona Hall.",
    "I have a new advisor now, it's Leona Hall.",
    "My advisor is now Leona Hall.",
])
def test_role_change_routes_a_followup_to_the_new_person(engine, change):
    tenant = uuid4().hex
    tools, (first, prev, city, current), at = _store([
        (0, "My advisor is Luis Marlow."),
        (2, "Luis Marlow lives in Zurich."),
        (4, "Leona Hall lives in Paris."),
        (14, change),
    ], engine=engine, tenant=tenant)
    q = "Where does my advisor live?"
    hits = tools.search(tenant, q, user_id="u", evaluated_at=at)["hits"]
    scores = {h["id"]: h["score"] for h in hits}
    assert scores[current] > scores[first] and scores[city] > scores[prev]
    assert current in next(h for h in hits if h["id"] == first)["metadata"]["earlier_statement_of"]
    body = _prompt(tools, q, tenant)
    assert "Leona Hall" in body and "Paris" in body and "Zurich" not in body
    assert "Zurich" in _prompt(tools, "Where did my former advisor live?", tenant)


@pytest.mark.parametrize("current", [
    "I also have a new advisor now, it's Leona Hall.",
    "My advisor is now Leona Hall if the contract goes through.",
    "My advisor is now Leona Hall and my tutor is Luis Marlow.",
])
def test_uncertain_or_additional_role_does_not_hide_the_earlier_person(current):
    tools, _, _ = _store([
        (0, "My advisor is Luis Marlow."),
        (1, "Luis Marlow lives in Zurich."),
        (2, "Leona Hall lives in Paris."),
        (14, current),
    ])
    assert "Zurich" in _prompt(tools, "Where does my advisor live?")


def test_repeated_keywords_cannot_displace_an_owners_answer_or_replay_it_after_erasure(engine):
    tenant = uuid4().hex
    tools, (_, current), _ = _store([
        (0, "My manager is Kate."), (5, "After my promotion I now report to Eduardo."),
    ], engine=engine, tenant=tenant)
    for i in range(80):
        tools.engine.append_evidence(Evidence(
            tenant_id=tenant, user_id="u", actor="user", source_type="note",
            content=f"The boss wants a manager report. Task {i}.", access_policy={"tenant": tenant},
        ))
    question = "Who is my boss?"
    text = _prompt(tools, question, tenant)
    assert "Eduardo" in text and "Kate" not in text and "Task" not in text
    assert tools.engine.forget(tenant, current, owner_id="u")["erased"]
    assert "Eduardo" not in _prompt(tools, question, tenant)


def test_indirect_location_question_retrieves_both_names_among_distractors():
    tools, _, _ = _store([
        (0, "My coach is Dan Quinn."),
        (1, "Dan Quinn lives in Miami."),
        (2, "Erin Hart lives in Reno."),
        (3, "I live in Atlanta."),
        (4, "I moved to Chicago last week."),
        (14, "My new coach is Erin Hart."),
    ])
    for i in range(60):
        tools.engine.append_evidence(Evidence(
            tenant_id="t", user_id="u", actor="user", source_type="note",
            content=f"The live broadcast on channel {i} was interrupted.", access_policy={"tenant": "t"},
        ))
    text = _prompt(tools, "Where does my coach live?")
    assert "Reno" in text and "Erin Hart" in text
    assert not any(word in text for word in ("Miami", "Dan Quinn", "Atlanta", "Chicago", "broadcast"))


@pytest.mark.parametrize("noun", ["supervisor", "boss"])
def test_backfilled_older_reports_cannot_displace_a_newer_change(noun):
    tools, (latest, *_), at = _store([
        (45, "After the merger I now report to Shay."),
        *((day, f"My {noun} is teammate {day}.") for day in range(25)),
    ])
    q = "Who is my boss?"
    hits = tools.search("t", q, user_id="u", evaluated_at=at)["hits"]
    assert hits[0]["id"] == latest
    text = _prompt(tools, q)
    assert "Shay" in text and "teammate" not in text


@pytest.mark.parametrize("query, first, second", [
    ("What allergies do I have?", "I am allergic to mangoes.", "I am now allergic to eucalyptus."),
    ("What languages do I speak?", "I speak Thai.", "I am now fluent in Spanish."),
    ("Who is my boss?", "I report to Al.", "I now report to Nel on Saturdays."),
])
def test_a_second_fact_does_not_retract_a_compatible_one(query, first, second):
    tools, _, _ = _store([(1, first), (3, second)])
    hits = tools.search("t", query, user_id="u")["hits"]
    assert not any(h["metadata"].get("earlier_statement_of") for h in hits)
    text = _prompt(tools, query)
    assert first in text and second in text


@pytest.mark.parametrize("other", [
    "My neighbor sold the car yesterday; now he drives a convertible.",
    "I sold my brother's car and now I drive him to work.",
    "If I sold the car, I would get around in a convertible.",
    "Sold the old car last year; these days I drive a pickup on weekends.",
    "I sold the car; now I drive a truck for work.",
    "I sold our car; now I drive a friend to the station.",
    "I also drive a truck now.",
])
def test_a_sale_must_identify_a_replacement_in_the_same_scope(other):
    tools, (primary, _), _ = _store([(0, "I drive a black sedan."), (8, other)])
    query = "What car do I drive?"
    first = next(h for h in tools.search("t", query, user_id="u")["hits"] if h["id"] == primary)
    assert not first["metadata"].get("earlier_statement_of")
    assert "black sedan" in _prompt(tools, query)


@pytest.mark.parametrize("query, fact, noise", [
    ("How do I commute?", "I take the train into work.", "I wrote a magazine piece about the commute."),
    ("What languages do I speak?", "I'm fluent in Korean.", "I teach a class about how languages evolve."),
    ("What is my diet?", "I am vegetarian.", "I edited an article about a low-carb diet."),
    ("When did I get married?", "Our wedding anniversary is June 4.", "My friend married in winter."),
])
def test_an_owned_answer_outranks_a_literal_match_without_rewriting_the_others(engine, query, fact, noise):
    tenant = uuid4().hex
    tools, (answer, distractor), at = _store([(0, fact), (5, noise)], tenant=tenant, engine=engine)
    hits = tools.search(tenant, query, user_id="u", evaluated_at=at)["hits"]
    assert hits[0]["id"] == answer
    assert not any(h["metadata"].get("earlier_statement_of") for h in hits)
    assert distractor in {h["id"] for h in hits}


@pytest.mark.parametrize("question, introduction", [
    ("What's my dog called?", "Juniper, my corgi, likes long walks."),
    ("What is our cat's name?", "Our tabby, Willow, likes the balcony."),
    ("What's my bird named?", "I adopted a parakeet named Percy."),
    ("What is my rabbit called?", "My bunny is called Nori."),
])
def test_a_name_and_species_in_the_same_owner_statement_can_answer_a_name_question(engine, question, introduction):
    tenant = uuid4().hex
    tools, (animal, _, _), at = _store([
        (0, introduction), (1, "My best friend is called Arden."), (2, "My sister's dog is named Blue."),
    ], tenant=tenant, engine=engine)
    result = tools.search(tenant, question, user_id="u", evaluated_at=at)
    assert result["hits"][0]["id"] == animal
    assert result["explain"]["owner_statements"] == [animal]
    text = _prompt(tools, question, tenant)
    assert introduction in text and "Arden" not in text and "Blue" not in text


@pytest.mark.parametrize("text", [
    "My sister's dog is called Pepper.", "Our cousin’s dog is named Scraps.",
    "My dog was called Sami.", "I wish my dog was called Bruno.", "My dog is called Fig?",
    "My dog is called a genius.", "My dog trainer is called Ed.", "My dog food comes from Oregon.",
])
def test_wrong_owner_tense_or_missing_name_cannot_answer_or_enter_the_prompt(text):
    question = "What's my dog called?"
    tools, _, at = _store([(0, text)])
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert result["abstained"]
    assert not result["explain"].get("owner_statements")
    assert not _prompt(tools, question)


@pytest.mark.parametrize("source", [
    "My dog was born in March, his name is River.", "My dog trainer knows our dog is named River.",
    "My dog was adopted as a puppy and is named River.", "My dog is called River.",
])
def test_a_second_clause_can_introduce_the_pet(source):
    tools, (cid,), at = _store([(0, source)])
    question = "What's my dog called?"
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert not result["abstained"] and cid in result["hits"][0]["provenance"]
    assert "River" in _prompt(tools, question)


def test_the_historical_name_is_available_when_explicitly_requested():
    source = "My dog was called Tilly."
    tools, (cid,), at = _store([(0, source)])
    question = "What was my dog called?"
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert result["hits"][0]["id"] == cid and not result["abstained"]
    assert source in _prompt(tools, question)


@pytest.mark.parametrize("text", [
    "Yesterday, my dog, who is shy, ran outside.", "I met a puppy named Pepper.", "My old dog was called Sam.",
    "Rosie, my poodle, might come home next week.", "Misty, my tabby, loves snow.",
    "My friend is named Ash and my dog barks.", "My dog called out for food.",
])
def test_a_name_or_pet_word_alone_does_not_establish_the_requested_name(text):
    tools, _, at = _store([(0, text)])
    result = tools.search("t", "What's my dog called?", user_id="u", evaluated_at=at)
    assert not result["explain"].get("owner_statements")


@pytest.mark.parametrize("question, fact", [
    ("Who is my supervisor?", "I report to work on Saturday."),
    ("When do I work?", "I am employed by Timber."),
    ("Who is my employer?", "I work for fun."),
])
def test_related_but_different_lookup_intent(question, fact):
    tools, _, _ = _store([(1, fact)])
    assert not _prompt(tools, question)


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_small_result_set_starts_with_the_current_contact_and_location(limit):
    tools, (_, _, place, person), at = _store([
        (1, "My coach is Javier Torres."),
        (2, "Javier Torres lives in Newport."),
        (3, "Fiona Nash lives in Dover."),
        (4, "My new coach is Fiona Nash."),
    ])
    tools.engine.policy = replace(tools.engine.policy, top_k=limit)
    question = "Where does my coach live?"
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    ids = [h["id"] for h in result["hits"]]
    assert len(ids) <= limit
    assert ids[:2] == ([place] if limit == 1 else [person, place])
    body = _prompt(tools, question)
    assert "Dover" in body and "Javier" not in body


@pytest.mark.parametrize("question, position", [
    ("Where did I work before?", 1),
    ("Who was my previous employer?", 1),
    ("Who is my former employer?", 1),
    ("Where did I work originally?", 0),
    ("Where do I work?", 2),
])
def test_first_answer_depends_on_the_time_requested(question, position):
    tools, ids, at = _store([(0, "I work at Sierra."), (10, "I now work at Azure."), (20, "I now work at Clover.")])
    for limit in (1, 2, 8):
        tools.engine.policy = replace(tools.engine.policy, top_k=limit)
        hits = tools.search("t", question, user_id="u", evaluated_at=at)["hits"]
        assert hits and hits[0]["id"] == ids[position]
        if position != 2:
            assert not any("earlier_statement_of" in h["metadata"] for h in hits)
    assert ("Sierra", "Azure", "Clover")[position] in _prompt(tools, question)


@pytest.mark.parametrize("question, notes", [
    ("Where did I live before?", ["I live in Houston."]),
    ("Which city did I live in previously?", ["I moved to Boston last month.", "My home is Boston."]),
    ("Who was my previous boss?", ["My manager is Dani.", "I report to Dani now."]),
    ("Which code editor did I use before?", ["For coding I use Python.", "My code editor is Atom."]),
    ("Where did I work before?", ["My sister worked at Azure.", "I work for Pine."]),
])
def test_previous_value_requires_evidence_of_the_previous_state(question, notes):
    tools, _, at = _store(enumerate(notes))
    for width in (1, 8):
        tools.engine.policy = replace(tools.engine.policy, top_k=width)
        result = tools.search("t", question, user_id="u", evaluated_at=at)
        assert result["abstained"]
        assert result["explain"]["confidence"]["query_support"]["history_sources"] == []
        assert not _prompt(tools, question)


def test_previous_value_survives_restatements_but_not_loss_of_its_source(engine):
    tenant = uuid4().hex
    question = "Where did I live before?"
    notes = ["I live in Rome.", "I live in Leeds.", "I moved to Rome last month.", "My home is Rome."]
    tools, ids, at = _store(enumerate(notes), engine=engine, tenant=tenant)
    tools.engine.policy = replace(tools.engine.policy, top_k=1)

    def search():
        return tools.search(tenant, question, user_id="u", evaluated_at=at)

    result = search()
    assert not result["abstained"] and result["hits"][0]["id"] == ids[1]
    assert result["explain"]["confidence"]["query_support"]["history_sources"] == [ids[1], ids[3]]
    assert notes[1] in _prompt(tools, question, tenant)
    engine.update_evidence_metadata(tenant, ids[1], {"quarantine_reason": "withheld"})
    assert search()["abstained"] and not _prompt(tools, question, tenant)


@pytest.mark.parametrize("question, earlier, change", [
    ("Where did I work before?", "I work for Summit.", "I no longer work at Summit."),
    ("Where did I work before?", "I'm employed at Forge.", "I don't work at Forge anymore, I changed jobs."),
    ("Which gym did I use to go to?", "I train at River Gym most mornings.",
     "I cancelled my River Gym membership and joined Amber Fitness."),
])
def test_a_later_departure_confirms_the_earlier_statement(question, earlier, change):
    tools, ids, at = _store(enumerate([earlier, change]))
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert not result["abstained"] and result["hits"][0]["id"] == ids[0]
    assert result["explain"]["confidence"]["query_support"]["history_sources"] == ids


def test_history_before_named_value_uses_the_preceding_distinct_statement(engine):
    tenant = uuid4().hex
    tools, ids, at = _store([
        (0, "I live in Santa Fe."), (3, "I moved to Austin."), (12, "I now live in Cambridge."),
        (13, "My home is Cambridge."), (14, "I work at Austin."),
    ], engine=engine, tenant=tenant)
    for width in (1, 8):
        tools.engine.policy = replace(tools.engine.policy, top_k=width)
        for place, answer, text in (("Cambridge", 1, "I moved to Austin."), ("Austin", 0, "I live in Santa Fe.")):
            question = f"Where did I live before {place}?"
            result = tools.search(tenant, question, user_id="u", evaluated_at=at)
            assert not result["abstained"] and result["hits"][0]["id"] == ids[answer]
            support = result["explain"]["confidence"]["query_support"]
            assert support["history_sources"] == ids[answer:answer + 2]
            assert text in _prompt(tools, question, tenant)
        for name in ("Santa Fe", "Toledo"):
            question = f"Where did I live before {name}?"
            result = tools.search(tenant, question, user_id="u", evaluated_at=at)
            assert result["abstained"]
            assert "Cambridge" not in _prompt(tools, question, tenant)
        assert tools.search(tenant, "Where do I live?", user_id="u", evaluated_at=at)["hits"][0]["id"] == ids[3]


@pytest.mark.parametrize("facts, question, expected", [
    (["I live in Berlin.", "I lived in Paris in 2020."], "Where did I live before Berlin?", 1),
    (["I lived in Paris before Berlin."], "Where did I live before Berlin?", 0),
    (["Before Berlin, I lived in Paris."], "Where did I live before Berlin?", 0),
    (["I live in Berlin but I used to live in Paris."], "Where did I live before Berlin?", 0),
    (["I lived in Paris, but now I live in Berlin."], "Where did I live before Berlin?", 0),
    (["I live in Madrid.", "I moved from Rome to Berlin."], "Where did I live before Berlin?", 1),
    (["I live in Madrid.", "I live in Berlin.", "Before Berlin, I lived in Rome."],
     "Where did I live before Berlin?", 2),
    (["I live in Portland.", "I live in Berlin.", "I live in Brussels on weekends."],
     "Where did I live before Berlin?", 0),
    (["I live in Lisbon.", "I do not live in Rome.", "I live in Berlin."],
     "Where did I live before Berlin?", 0),
    (["I live in Berlin.", "I lived in London in 2020.", "I lived in Paris in 2015."],
     "Where did I live before London?", 2),
    (["I live in Rome.", "I moved to Berlin.", "I moved to Madrid.", "I now live in Berlin."],
     "Where did I live before Berlin?", 2),
    (["I report to Asha.", "My supervisor is Ann Stone.", "My manager is now Yolanda."],
     "Who was my manager before Ann Stone?", 0),
    (["I work at Salish Labs.", "I work at Nuvola.", "I now work for Azalea Cafe."],
     "Where did I work before Azalea Cafe?", 1),
])
def test_previous_value_can_be_described_differently_from_the_anchor(facts, question, expected):
    tools, ids, at = _store(enumerate(facts))
    tools.engine.policy = replace(tools.engine.policy, top_k=1)
    result = tools.search("t", question, user_id="u", evaluated_at=at)
    assert not result["abstained"] and result["hits"][0]["id"] == ids[expected]
    assert facts[expected] in _prompt(tools, question)


@pytest.mark.parametrize("facts", [
    ["I live in Berlin.", "I lived in Berlin in 2020."],
    ["I live in Berlin.", "I lived in Paris.", "I lived in Chicago."],
    ["I live in Auckland.", "I now live in East Berlin."],
    ["I live in Rome.", "I no longer live in Berlin."],
    ["I live in London.", "I lived in Berlin before Berlin."],
    ["I live in Rome. I visited Madrid before Berlin."],
    ["I lived in Berlin previously.", "I now live in Berlin."],
    ["I lived in Berlin from 2019 to 2021.", "I live in Berlin."],
])
def test_no_predecessor_from_a_repeat_ambiguous_history_or_unrelated_claim(facts):
    tools, _, at = _store(enumerate(facts))
    question = "Where did I live before Berlin?"
    assert tools.search("t", question, user_id="u", evaluated_at=at)["abstained"]
    body = _prompt(tools, question)
    assert not any(fact in body for fact in facts)


def test_named_period_requires_two_readable_statements_by_the_same_speaker(engine):
    tenant = uuid4().hex
    tools, (current,), at = _store([(10, "I live in Zurich.")], engine=engine, tenant=tenant)
    for day, (who, policy, city) in enumerate([
        ("v", {}, "Lyon"), ("u", {"allow_principals": ["v"]}, "Brussels"), ("u", {}, "Rome"),
    ]):
        cid = engine.append_evidence(Evidence(
            tenant_id=tenant, user_id=who, actor="user", source_type="chat", content=f"I live in {city}.",
            created_at=datetime(2026, 2, 1 + day, tzinfo=UTC), access_policy={"tenant": tenant, **policy},
        ))
        result = engine.retrieve("Where did I live before Zurich?", tenant, record_access=False,
                                 filt={"user_id": "u", "principal": "u", "evaluated_at": at})
        sources = result.explain["confidence"]["query_support"]["history_sources"]
        if city == "Rome":
            assert not result.abstained and result.hits[0].id == cid and sources == [cid, current]
        else:
            assert result.abstained and not sources


def test_original_report_can_precede_the_shortlist_and_be_backfilled():
    tools, (*_, original), at = _store([
        *((day, f"My manager is now Colleague {day}.") for day in range(10, 35)),
        (1, "I report to Nia."),
    ])
    tools.engine.policy = replace(tools.engine.policy, top_k=1)
    hits = tools.search("t", "Who did I report to originally?", user_id="u", evaluated_at=at)["hits"]
    assert [h["id"] for h in hits] == [original]


def test_recent_repetitions_and_other_speakers_cannot_exhaust_the_personal_shortlist(engine):
    tenant = uuid4().hex
    statements = ["I report to Nia.", "I report to Mac now."]
    statements.extend(f"My {role} is {name}." for role in ("boss", "manager", "supervisor")
                      for name in ("Mac", "now Mac", "Mac currently"))
    tools, ids, at = _store(enumerate(statements), engine=engine, tenant=tenant)
    tools.engine.policy = replace(tools.engine.policy, top_k=1)
    for i in range(12):
        tools.engine.append_evidence(Evidence(
            tenant_id=tenant, user_id="another", actor="user", source_type="chat",
            content=f"My boss is now Andre {i}.", created_at=datetime(2026, 3, i + 1, tzinfo=UTC),
            access_policy={"tenant": tenant},
        ))
    for q, answers in [("Who was my previous boss?", ids[:1]), ("Who is my boss?", ids[1:])]:
        hits = tools.search(tenant, q, user_id="u", evaluated_at=at)["hits"]
        assert len(hits) == 1 and hits[0]["id"] in answers


@pytest.mark.parametrize("question, facts, prior", [
    ("Who was my first boss?", ["I report to Asha.", "I report to Sal.", "I now report to Asha."], 0),
    ("Where did I work originally?", ["I work for Pine.", "I now work at Pine.", "I used to work at Oak."], 2),
    ("Who was my supervisor?", ["I used to report to Eduardo.", "I reported to Helen."], 1),
])
def test_returning_to_an_old_value_and_repeating_it_are_distinct(question, facts, prior):
    tools, ids, at = _store(enumerate(facts))
    tools.engine.policy = replace(tools.engine.policy, top_k=1)
    hits = tools.search("t", question, user_id="u", evaluated_at=at)["hits"]
    assert [h["id"] for h in hits] == [ids[prior]]


@pytest.mark.parametrize("question, earlier, later", [
    ("Who is my manager?", "My manager is Lee.", "I have reported to Max for three months."),
    ("Who is my manager?", "I report to Sal.", "After I was promoted, I report to Dean."),
    ("Where do I live?", "I live in Marburg.", "I used to live in Marburg, but now I live in Dresden."),
    ("Where do I work?", "I work at Pine.", "I used to work at Pine but now work at Wheat."),
    ("Who is my boss?", "I report to Kim.", "I no longer report to Kim. I now report to Uma."),
    ("Who is my supervisor?", "I report to Kai.", "I no longer report to Kai."),
])
def test_a_correction_can_include_both_the_previous_and_current_value(question, earlier, later):
    tools, (_, current), at = _store([(0, earlier), (1, later)])
    for width in (1, 8):
        tools.engine.policy = replace(tools.engine.policy, top_k=width)
        hits = tools.search("t", question, user_id="u", evaluated_at=at)["hits"]
        assert hits[0]["id"] == current
        body = _prompt(tools, question)
        assert later in body and earlier not in body


@pytest.mark.parametrize("prior, current, past, present", [
    ("I used to work for Ash Harbor.", "I work at Bay Forge now.", "Where did I work before?", "Where do I work?"),
    ("I previously worked at Zenith.", "I work at Aveon.", "Who was my previous employer?", "Who employs me?"),
    ("I used to live in Phoenix.", "I live in Augusta now.", "Where did I live originally?", "Where do I live?"),
    ("I used to report to Inga.", "My manager is Jan.", "Who did I report to previously?", "Who is my manager?"),
    ("My manager used to be Grace.", "I report to Sal.", "Who used to be my boss?", "Who is my boss?"),
    ("My supervisor was Layla.", "I now report to Yasmin.", "Who was my supervisor?", "Who is my supervisor?"),
    ("I used to drive a blue van.", "I drive a red car now.", "What car did I use to drive?", "What do I drive?"),
])
@pytest.mark.parametrize("reversed_order", [True, False])
def test_explicit_history_is_distinct_from_the_time_of_the_mention(prior, current, past, present, reversed_order):
    tools, ids, at = _store([(int(reversed_order), prior), (int(not reversed_order), current)])
    # Reuse the warm index while switching tense and result width.
    for width in (1, 8):
        tools.engine.policy = replace(tools.engine.policy, top_k=width)
        for question, cid, text in ((past, ids[0], prior), (present, ids[1], current)):
            hits = tools.search("t", question, user_id="u", evaluated_at=at)["hits"]
            assert hits and hits[0]["id"] == cid
            assert text in _prompt(tools, question)


@pytest.mark.parametrize("question, statements", [
    ("Who was my previous boss?", ["I report to Ren.", "I now report to Gabi.", "My supervisor is Gabi."]),
    ("Who was my previous manager?", ["I report to Abby.", "My manager is Chandra now.", "I report to Chandra."]),
    ("Where did I live before?", ["I live in Phoenix.", "I moved to Augusta.", "I now live in Augusta."]),
    ("Which gym did I use to go to?", ["I have a membership at Birch Athletic.",
                                        "No more Birch Athletic for me, I switched to Coal Fitness."]),
    ("Which phone did I use before?", ["My phone is a Cedar.", "I switched phones, it's a Quartz now.",
                                       "I use a Quartz as my phone."]),
    ("Where do I work?", ["I work at Crane.", "I now work for Finch on weekends."]),
    ("Who is my boss?", ["My manager is Helen.", "My supervisor is now Alex on Fridays."]),
])
def test_a_repeat_or_a_qualified_update_does_not_crowd_out_the_answer(question, statements):
    tools, ids, at = _store(enumerate(statements))
    for limit in (1, 8):
        tools.engine.policy = replace(tools.engine.policy, top_k=limit)
        result = tools.search("t", question, user_id="u", evaluated_at=at)
        assert result["hits"][0]["id"] == ids[0]
        assert statements[0] in _prompt(tools, question)


@pytest.mark.parametrize("question, previous, note", [
    ("Where do I live?", "I live in Oslo.", "I have lived in Rome before."),
    ("Where do I work?", "I work for Maple.", "I quit Maple Syrup."),
    ("Where do I work?", "I work for Maple.", "I no longer work at Maple Labs."),
    ("Where do I work?", "I work for Maple.", "I don't work at Maple Media."),
    ("Where do I work?", "I work for Maple.", "I quit Maple in 2010."),
    ("Where do I work?", "I work for Maple.", "I left Maple at 5pm."),
    ("Where do I work?", "I work for Maple.", "I have worked at River for fun."),
    ("Who is my supervisor?", "I report to Ana.", "I no longer report to Kris."),
    ("Who is my manager?", "My manager is Sam.", "My manager is no longer Robin."),
    ("Where do I work?", "I work for Cobalt.", "I no longer work for Slate."),
    ("Which gym do I go to?", "I work out at Cedar Fitness.", "I canceled my Quartz Fitness membership."),
    ("Where do I live?", "I live in Elko.", "I no longer live in London."),
    ("Where do I live?", "I live in Elko.", "I used to live in London but now I work in Berlin."),
    ("Where do I work?", "I work at Cole.", "I used to work at Lake but now my sister works at Cole."),
])
def test_an_unrelated_denial_or_topic_change_does_not_replace_the_source(question, previous, note):
    tools, (current, _), at = _store([(0, previous), (1, note)])
    for width in (1, 8):
        tools.engine.policy = replace(tools.engine.policy, top_k=width)
        hits = tools.search("t", question, user_id="u", evaluated_at=at)["hits"]
        assert hits[0]["id"] == current and not hits[0]["metadata"].get("earlier_statement_of")
        assert previous in _prompt(tools, question)


@pytest.mark.parametrize("move, expected", [
    ("I moved to Sales in January.", "Lisbon"),
    ("I moved to Slack.", "Lisbon"),
    ("I moved from Zoom to Teams.", "Lisbon"),
    ("I moved to Discord last month.", "Lisbon"),
    ("I moved to Zoom for work.", "Lisbon"),
    ("I moved to GitHub.", "Lisbon"),
    ("I moved to WhatsApp.", "Lisbon"),
    ("I live in Slack.", "Slack"),
    ("I moved to Slack Hollow.", "Slack Hollow"),
    ("I moved to San Diego last month.", "San Diego"),
    ("I moved to Java.", "Java"),
    ("I moved to the new operations team.", "Lisbon"),
    ("I moved to Grove Labs for work.", "Lisbon"),
    ("I moved to Linux last week.", "Lisbon"),
    ("I moved to Azure for my web apps.", "Lisbon"),
    ("I moved to Montreal for work.", "Montreal"),
    ("I moved to Mountain View for a new job.", "Mountain View"),
    ("I moved to New York last winter.", "New York"),
    ("I moved to San José.", "San José"),
    ("I moved from Lisbon to New Haven in 2025.", "New Haven"),
])
def test_a_move_changes_the_stored_residence_only_for_a_place(move, expected):
    tools, ids, at = _store([(-500, "I live in Lisbon."), (1, move)])
    active = [a for a in tools.engine.assertions.values() if a.status == "active" and a.predicate == "residence"]
    assert [(a.object, a.source_evidence_cids) for a in active] == [(expected, [ids[int(expected != "Lisbon")]])]
    for width in (1, 8):
        tools.engine.policy = replace(tools.engine.policy, top_k=width)
        result = tools.search("t", "Where do I live?", user_id="u", evaluated_at=at)
        prompt = _prompt(tools, "Where do I live?")
        assert expected in result["hits"][0]["text"] and expected in prompt
        if expected == "Lisbon":
            assert not result["abstained"] and ids[0] in result["hits"][0]["provenance"]
            assert move not in prompt
            assert not [a for a in tools.engine.assertions_citing("t", [ids[1]]) if a.predicate == "residence"]


@pytest.mark.parametrize("question, answer, aside", [
    ("Who is my supervisor?", "My manager is Reza.", "My supervisor is now on leave."),
    ("Who is my boss?", "I report to Bernice.", "My boss is helping with interviews now."),
    ("Who is my manager?", "My manager is Celia.", "My manager now works in Dublin."),
    ("Where do I live?", "I live in Lima.", "My cousins now live in Turin."),
    ("Where do I exercise?", "My gym is Steep.", "My gym membership now renews in May."),
    ("Where do I exercise?", "My gym is Steep.", "I switched from paper to a fitness tracker."),
    ("Which gym do I go to?", "My gym is Steep.", "I switched to a fitness tracker for my workouts."),
    ("Where do I work out?", "My gym is Steep.", "I switched to the app at Iron Gym for my workouts."),
    ("Where do I exercise?", "My gym is Steep.", "I switched to the pool at Ridge Park for my son's workouts."),
    ("Where do I exercise?", "My gym is Steep.", "No more Cedar Studio for me, I switched to Pine Club."),
    *[("Which phone do I use?", "My phone is a Cedar.", aside) for aside in (
        "I replaced my phone battery with a spare.", "My phone is now broken.", "My phone is on the desk now.",
        "My second phone is now a Quartz.", "My daughter's phone is a Quartz now.", "My phone is a Quartz for work.",
        "I might switch phones, it's a Quartz.", "I replaced my phone with a Quartz for weekends.",
    )],
])
def test_an_update_about_a_different_property_or_person_cannot_replace_the_answer(question, answer, aside):
    tools, (cid, _), at = _store([(0, answer), (1, aside)])
    for limit in (8, 1):
        tools.engine.policy = replace(tools.engine.policy, top_k=limit)
        result = tools.search("t", question, user_id="u", evaluated_at=at)
        assert result["hits"][0]["id"] == cid
        assert not any("earlier_statement_of" in hit["metadata"] for hit in result["hits"])
        assert answer in _prompt(tools, question)


@pytest.mark.parametrize("query, name", [
    ("What was my boss named before?", "Lina"),
    ("Who is my supervisor?", "Levi"),
    ("What is my supervisor called?", "Levi"),
])
def test_personal_name_questions_outweigh_incidental_role_mentions(query, name):
    tools, _, at = _store([(1, "I report to Lina."), (2, "I now report to Levi.")])
    for index in range(30):
        tools.engine.append_evidence(Evidence("t", "u", "user", "note",
            f"My boss sent my supervisor a report. File {index}."))
    for limit in (1, 8):
        tools.engine.policy = replace(tools.engine.policy, top_k=limit)
        assert name in tools.search("t", query, user_id="u", evaluated_at=at)["hits"][0]["text"]
        text = _prompt(tools, query)
        assert name in text and "File" not in text


@pytest.mark.parametrize("engine", ["local", "sqlite"], indirect=True)
def test_personal_lookup_skips_unchanged_notes_but_sees_a_new_answer(engine, monkeypatch):
    from mnemosyne._personal_lookup import Lookup, personal_lookup

    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
    lookup = personal_lookup("Who is my manager?")
    tenant = uuid4().hex

    def save(note, owner="u"):
        return engine.append_evidence(Evidence(tenant, owner, "user", "chat", note))

    def answers(user="u"):
        scope = {"tenant_id": tenant, "branch": "main", "user_id": user}
        return [h.id for h in engine._owner_candidates(lookup, 8, scope)]

    first = save("My manager is Jeannie.")
    foreign = save("My supervisor is James.", "other")
    for i in range(20):
        save(f"I filed report number {i}.")
    assert answers() == [first]
    checked, match = [], Lookup.match

    def track(self, text):
        checked.append(text)
        return match(self, text)

    monkeypatch.setattr(Lookup, "match", track)
    save("I had lunch with the team.")
    assert answers() == [first]
    assert not checked
    save("My boss is Morgan, if the transfer happens.")
    # Long s is equivalent to s under re.I but not under str.lower().
    second = save("My \u017fupervisor is Carolina.")
    current = save("I now report to Isabel.")
    assert answers() == [current, second, first]
    assert not any(t.startswith("I filed") for t in checked)
    assert answers("other") == [foreign]


def test_statement_checks_read_one_page_without_bypassing_the_reader(engine, monkeypatch):
    from mnemosyne._personal_lookup import personal_lookup
    from tests.records import sql_reads, trace_sql

    tenant = uuid4().hex
    filt = {"tenant_id": tenant, "branch": "main", "user_id": "u"}
    first, hidden, foreign = (
        engine.append_evidence(Evidence(tenant, owner, "user", "chat", f"I report to {name}."))
        for owner, name in [("u", "Clara"), ("u", "David"), ("another", "Evelyn")]
    )
    hits = engine.lexical_search("report", 5, filt)
    assert {h.id for h in hits} == {first, hidden, foreign}
    lookup = personal_lookup("Who is my manager?")
    with trace_sql(engine, tenant) as sql:
        assert set(lookup.verified(hits, engine, filt)) == {first, hidden}
    if not isinstance(engine, LocalMemoryEngine):
        [page] = sql_reads(sql, "evidence")
        assert "embedding" not in page and "*" not in page
    read = engine.get_evidence
    monkeypatch.setattr(engine, "get_evidence", lambda t, cid, b: None if cid == hidden else read(t, cid, b))
    assert set(lookup.verified(hits, engine, filt)) == {first}
    monkeypatch.setattr(engine, "get_evidence", lambda t, cid, b: replace(read(t, cid, b), branch="other"))
    assert not lookup.verified(hits, engine, filt)


@pytest.mark.parametrize("question, expected", [
    ("Who's my mentor?", "Diego"),
    ("What is my mentor called?", "Diego"),
    ("Where did my former mentor work?", "Sligo"),
    ("Where does my mentor work?", "Cork"),
])
def test_role_and_location_follow_the_same_person_at_one_result(question, expected):
    tools, _, at = _store([
        (1, "My mentor is Greta Weiss."),
        (2, "Greta Weiss works in Sligo."),
        (3, "Diego Ramos works in Cork."),
        (4, "My new mentor is Diego Ramos."),
    ])
    tools.engine.policy = replace(tools.engine.policy, top_k=1)
    hits = tools.search("t", question, user_id="u", evaluated_at=at)["hits"]
    assert len(hits) == 1 and expected in hits[0]["text"]
    assert expected in _prompt(tools, question)
    tools.engine.policy = replace(tools.engine.policy, top_k=8)
    if expected == "Diego":
        body = _prompt(tools, question)
        assert "Diego" in body and "Greta" not in body


def test_malformed_or_unverified_links_cannot_hide_the_only_source():
    def note(cid, text, **metadata):
        return dict(kind="evidence", trust_tier=1, id=cid, text=text, metadata={"actor": "user", **metadata})

    first = note("original", "My mentor is Jordy.")
    latest = note("update", "My new mentor is Alice.", role_detail="other", later_statement_of=["original"])
    other = note("other", "My mentor lives in Ghent.", role_subject="update", other_subject_detail="original")
    result = compose_context("Who is my mentor?", {"hits": [first, latest, other]}, 4000)
    assert "Jordy" in result["text"]
    bad = note("bad", "Rehearsal moved to 21:45.", later_statement_of=True)
    prior = note("earlier", "Rehearsal is at 14:30.", earlier_statement_of=57)
    result = compose_context("When is rehearsal?", {"hits": [prior, bad]}, 4000)
    assert "14:30" in result["text"] and "21:45" in result["text"]



@pytest.mark.parametrize("scope", ["for work", "on weekends"])
def test_replacing_a_second_device_changes_only_that_use(engine, scope):
    tenant = uuid4().hex
    texts = ["My phone is a Cedar.", f"My phone is a Quartz {scope}.", f"My phone is a Jade {scope}."]
    tools, (home, first, second), at = _store(enumerate(texts), engine=engine, tenant=tenant)
    replay = project_direct_user_memory(tools.engine, tenant, second)
    assert replay["created_count"] == 0
    hits = tools.search(tenant, f"Which phone do I use {scope}?", user_id="u", evaluated_at=at)["hits"]
    actual = {h["id"]: h["metadata"] for h in hits}
    assert second in actual and home in actual and not actual[home].get("superseded_by")
    assert second in actual[first]["superseded_by"]
    assert texts[2] in _prompt(tools, f"Which phone do I use {scope}?", tenant)
    tools.engine.policy = replace(tools.engine.policy, top_k=1)
    assert tools.search(tenant, "Which phone do I use?", user_id="u", evaluated_at=at)["hits"][0]["id"] == home


def test_derived_copy_of_a_replaced_model_also_points_at_the_correction():
    tools, (old, new), at = _store([
        (0, "My phone is a Cedar P2 Ultra."), (42, "I traded in my old phone and now use a Quartz."),
    ])
    hits = tools.search("t", "What phone do I use?", user_id="u", evaluated_at=at)["hits"]
    copies = [h for h in hits if h["kind"] == "assertion" and h["provenance"] == [old]]
    assert copies and all(new in h["metadata"].get("earlier_statement_of", ()) for h in copies)


@pytest.mark.parametrize("same_session,same_workspace", [(True, True), (False, True), (True, False)])
def test_a_past_conversation_supports_its_own_reply_without_exposing_session_keys(engine, same_session, same_workspace):
    tenant = uuid4().hex
    for actor, text, session in [
        ("user", "The north greenhouse needs ventilation.", "greenhouse-discussion"),
        ("assistant", "I recommended six panels.", "greenhouse-discussion" if same_session else "garden-plans"),
    ]:
        engine.append_evidence(Evidence(
            tenant, "u", actor, "chat", text, session_id=session, trust_tier=1 if actor == "user" else 2,
            metadata={"workspace": "/north" if same_workspace or actor == "user" else "/south"},
        ))
    result = MemoryTools(engine).search(
        tenant, "In our previous chat about the north greenhouse, how many panels did you recommend?", user_id="u",
    )
    assert {h["metadata"]["actor"] for h in result["hits"]} == {"user", "assistant"}
    assert result["abstained"] is not (same_session and same_workspace)
    assert "greenhouse-discussion" not in str(result) and "garden-plans" not in str(result)


@pytest.mark.parametrize("claim, question, own, public_search", [
    ("I bought my microscope at Botanics.", "Where did I buy my microscope?",
     "I bought my microscope at Sundial.", "Find the note about Botanics."),
    ("My manager is Botanics.", "Who is my manager?", "My manager is Sundial.", "Who mentioned Botanics?"),
    ("I live in Botanics.", "Where do I live?", "I live in Sundial.", "Find the note about Botanics."),
])
def test_shared_turns_cannot_answer_for_a_different_person(engine, claim, question, own, public_search):
    tenant, tools = uuid4().hex, MemoryTools(engine)

    def say(owner, text):
        cid = engine.append_evidence(Evidence(
            tenant, owner, "user", "chat", text, session_id="shared", trust_tier=1,
            access_policy={"tenant": tenant}, metadata={"user_id": "u"},
        ))
        project_direct_user_memory(engine, tenant, cid)
        return cid

    other = say("other", claim)
    assert other in {h["id"] for h in tools.search(tenant, public_search, user_id="u")["hits"]}
    before = tools.search(tenant, question, user_id="u")
    assert before["abstained"] and "Botanics" not in str(before["hits"])
    assert "Botanics" not in _prompt(tools, question, tenant)
    mine = say("u", own)
    for who, wanted, wrong in (("u", mine, "Botanics"), ("other", other, "Sundial")):
        result = tools.search(tenant, question, user_id=who, lean=True)
        assert not result["abstained"] and wanted in {h["id"] for h in result["hits"]}
        assert wrong not in str(result["hits"])
    prompt = _prompt(tools, question, tenant)
    assert "Sundial" in prompt and "Botanics" not in prompt


def test_shared_project_facts_still_help_with_the_readers_work(engine):
    tenant = uuid4().hex
    tools = MemoryTools(engine)
    public = engine.append_evidence(Evidence(
        tenant, "supervisor", "user", "note", "The Horizon project uses a teal logo.", trust_tier=1,
    ))
    hits = tools.search(tenant, "Which logo does my Horizon project use?", user_id="u")["hits"]
    assert public in {hit["id"] for hit in hits}


def test_external_user_id_remains_distinct_from_another_users_database_key(engine):
    from mnemosyne.ids import stable_uuid

    tenant, tools = uuid4().hex, MemoryTools(engine)
    engine.append_evidence(Evidence(tenant, stable_uuid("user", "u"), "user", "chat", "I live in Paterson."))
    assert tools.search(tenant, "Where do I live?", user_id="u")["abstained"]
    assert "Paterson" not in _prompt(tools, "Where do I live?", tenant)


def test_foreign_first_person_copies_cannot_crowd_the_real_answer_out_of_search():
    engine = LocalMemoryEngine()
    tenant, start = "competition", datetime(2026, 4, 1, tzinfo=UTC)
    own = engine.append_evidence(Evidence(
        tenant, "u", "user", "chat", "I bought my microscope at Sundial.", created_at=start, trust_tier=1,
    ))
    for day in range(1, 151):
        engine.append_evidence(Evidence(
            tenant, f"shared-{day}", "user", "chat", f"I bought my microscope at Botanics {day}.",
            created_at=start + timedelta(days=day), trust_tier=1,
        ))
    tools = MemoryTools(engine)
    question = "Where did I buy my microscope?"
    result = tools.search(tenant, question, user_id="u", evaluated_at=(start + timedelta(days=180)).isoformat())
    assert not result["abstained"] and [h["id"] for h in result["hits"]] == [own]
    assert "Sundial" in _prompt(tools, question, tenant)


def test_a_shared_turn_keeps_its_speaker_in_general_recall_and_never_uses_a_supplied_owner_flag(engine):
    tenant, tools = uuid4().hex, MemoryTools(engine)
    for author, claim, spoof in [
        ("different", "I use Chroma for printing.", False),
        ("u", "I use Luster for printing.", True),
    ]:
        engine.append_evidence(Evidence(
            tenant, author, "user", "chat", claim, trust_tier=1, metadata={"shared_turn": spoof},
        ))
    shared = _prompt(tools, "Find the Chroma printing note.", tenant)
    assert "[OTHER USER |" in shared and "Chroma" in shared and "different" not in shared
    personal = _prompt(tools, "What do I use for printing?", tenant)
    assert "[USER |" in personal and "Luster" in personal and "Chroma" not in personal


def test_another_persons_chat_cannot_answer_a_question_about_our_exchange(engine):
    tenant, tools = uuid4().hex, MemoryTools(engine)
    question = "In our last chat about the greenhouse, what finish did you recommend?"
    for owner, finish in (("visitor", "wax"), ("u", "satin")):
        # Capture scopes byte-identical questions by owner. A bare, unsegmented
        # ledger append addresses both copies by their shared content.
        question_id = tools.capture(
            tenant, owner, "user", "chat", "The greenhouse needs a new finish.", session_id="shared-label",
        )["cid"]
        assert engine.get_evidence(tenant, question_id).user_id == owner
        engine.append_evidence(Evidence(
            tenant, owner, "assistant", "chat", f"I recommended a {finish} finish for the greenhouse.",
            session_id="shared-label", trust_tier=2,
        ))
        result = tools.search(tenant, question, user_id="u")
        assert "wax" not in str(result["hits"])
        assert result["abstained"] == (owner == "visitor")
    assert "satin" in str(result["hits"]) and "shared-label" not in str(result)
