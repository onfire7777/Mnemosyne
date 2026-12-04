"""Focused regressions for lexical query-support grounding."""

from __future__ import annotations

import pytest

from mnemosyne.models import Hit
from mnemosyne.retrieval import QUERY_SUPPORT_THRESHOLD, query_support


def _hit(text: str, hit_id: str = "h1") -> Hit:
    return Hit(
        id=hit_id, kind="evidence", tenant_id="t", branch="main", text=text, score=0.8, channel="lexical"
    )


# Answer-type slot: "which/what <type>" is answered by evidence naming an instance.
@pytest.mark.parametrize(
    ("query", "evidence"),
    [
        (
            "Which database does the billing service use?",
            "We met on Tuesday. The billing service uses Postgres 16 in production.",
        ),
        ("What editor do I use?", "I use Neovim for everything."),
        ("Which city did I move to?", "Last spring I moved to Denver with my family."),
        ("What car do I drive?", "I drive a Subaru Outback these days."),
    ],
)
def test_wh_type_slot_is_supported_by_a_named_instance(query: str, evidence: str) -> None:
    res = query_support(query, [_hit(evidence)])
    # The type noun is never literally confirmed, so support sits exactly at the threshold.
    assert res["score"] == pytest.approx(QUERY_SUPPORT_THRESHOLD)


@pytest.mark.parametrize(
    ("query", "evidence"),
    [
        ("What car do I drive?", "I drive to work on Tuesdays."),
        ("Which city did I move to?", "I moved to a standing desk."),
        ("What messages did Nora delete yesterday?", "Nora deleted a draft yesterday."),
        ("What conversations did I say Nora recorded yesterday?", "Nora recorded a video yesterday."),
    ],
)
def test_wh_type_slot_without_a_named_instance_still_abstains(query: str, evidence: str) -> None:
    assert query_support(query, [_hit(evidence)])["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(
    ("query", "evidence"),
    [
        ("What movie did I watch with Dana?", "I watched the hockey game with Dana."),
        ("Which song did Leo recommend?", "Leo recommended a ramen place near the station."),
        ("What language does Priya speak?", "Priya speaks at the conference on Friday."),
        ("What is the capital budget for the lab?", "The lab has a budget review on Monday."),
        ("How much did I travel in March?", "In March I repainted the kitchen."),
    ],
)
def test_content_words_off_the_stoplist_count_as_missing(query: str, evidence: str) -> None:
    res = query_support(query, [_hit(evidence)])
    assert res["score"] < 1.0
    assert res["missing_terms"]


def test_cached_term_matchers_equal_uncached_and_keep_support_reports_identical() -> None:
    from mnemosyne import retrieval

    vocab = ["running", "ran", "runs", "told", "tell", "v1.2", "api_port", "co2", "carbon", "owned", "own",
             "colour", "color", "re-run", "10:30", "studied", "study", "cats", "cat", "Denver"]
    for a in vocab:
        assert retrieval.normalise_query_term(a) == retrieval.normalise_query_term.__wrapped__(a)
        for b in vocab:
            assert retrieval.similar_query_terms(a, b) == retrieval.similar_query_terms.__wrapped__(a, b)

    hits = [_hit("I ran the staging api on port 8443 and told Dana about it on Friday.", "c1"),
            _hit("My cats studied the colour of the carbon filter.", "c2")]
    queries = ["What port did I run the staging api on?", "Who did I tell about the api?", "What color is the filter?"]
    warm = [retrieval._compute_query_support(q, hits) for q in queries]
    retrieval.similar_query_terms.cache_clear()
    retrieval.normalise_query_term.cache_clear()
    assert [retrieval._compute_query_support(q, hits) for q in queries] == warm


_PP_CONTEXTS = [("", ""), ("I took some notes today. ", ""), ("", " The weather was nice."),
                ("I took some notes today. ", " The weather was nice.")]


@pytest.mark.parametrize("context", _PP_CONTEXTS)
@pytest.mark.parametrize(
    ("query", "evidence"),
    [
        ("When does Dana visit?", "Dana from accounting visits on Friday."),
        ("What does Priya manage?", "Priya on the platform team manages the billing service."),
        ("Does Leo play the cello?", "Leo from my old team plays the cello."),
        ("Did Dana move to Denver?", "Dana from sales moved to Denver in March 2024."),
        ("Which service does Priya run?", "Priya in operations runs the billing service."),
    ],
)
def test_pp_modified_subject_attests_the_predicate(query: str, evidence: str, context: tuple[str, str]) -> None:
    before, after = context
    assert query_support(query, [_hit(before + evidence + after)])["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(
    ("query", "predicate", "evidence"),
    [
        ("Does Leo play the cello?", "play", "Leo from my old team doesn't play the cello."),
        ("What does Priya manage?", "manage", "Priya on the platform team's lead manages the billing service."),
        ("Does Sam teach chemistry?", "teach", "Sam from the school where Lee teaches chemistry called."),
        ("What does Priya manage?", "manage", "Priya with the team Omar manages the billing service for is away."),
        ("When does Dana visit?", "visit", "Dana from accounting thinks the vendor visits on Friday."),
        ("Did Dana move to Denver?", "move", "Dana from sales moved to Denver Street."),
    ],
)
def test_directly_attested_predicate_rejects_other_clauses(query: str, predicate: str, evidence: str) -> None:
    from mnemosyne.retrieval import _directly_attested_predicate

    assert not _directly_attested_predicate(query, predicate, [evidence])


# Residual: comma/period-delimited interjections ("Hey,", "Thanks.", "Quick question:")
# still fail lexical coverage; they only stop blocking the semantic rescue.
_FIRST_WORD_EVIDENCE = [
    _hit("I am allergic to shellfish and I use pnpm with GitHub Actions for CI.", "a"),
    _hit("I moved to a standing desk last month.", "b"),
]
_GENERIC_PREFIXES = ["Quick question: ", "Curious ", "Honestly ", "Hey, ", "Please check ", "Remind me ",
                     "So ", "Then ", "But ", "Okay so ", "Actually, "]


@pytest.mark.parametrize("prefix", _GENERIC_PREFIXES)
def test_generic_first_word_is_never_a_missing_name(prefix: str) -> None:
    res = query_support(prefix + "what am I allergic to?", _FIRST_WORD_EVIDENCE)
    assert res["anchor_grounding"]["missing_proper"] == []


@pytest.mark.parametrize("prefix", _GENERIC_PREFIXES)
def test_generic_first_word_never_creates_support(prefix: str) -> None:
    assert query_support(prefix + "what is my cat's name?", _FIRST_WORD_EVIDENCE)["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(
    "query", ["Shall I use pnpm?", "Might I be allergic to shellfish?", "Curious what I am allergic to"]
)
def test_modal_pronoun_and_lead_wh_recasts_stay_supported(query: str) -> None:
    assert query_support(query, _FIRST_WORD_EVIDENCE)["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(
    ("query", "evidence"),
    [
        ("Zelda's dentist is who?", "My dentist is Dr. Park."),
        ("In Lisbon, what am I allergic to?", "I am allergic to shellfish."),
        ("Shall Marcus visit on Friday?", "Dana will visit on Friday."),
        ("Marcus, when does he visit?", "He visits on Friday."),
        ("Peanuts. Am I allergic?", "I am allergic to shellfish."),
        ("Tokyo trip dates", "The trip dates for my Lisbon trip are May 3 to May 10."),
        # A name followed by its verb stays a name, also when it spells a foreign interrogative.
        ("Omar is allergic to shellfish?", "Dana is allergic to shellfish."),
        ("Omar was born in Lisbon?", "Dana was born in Lisbon."),
        ("Omar has a dog named Rex?", "Dana has a dog named Rex."),
        ("Chi moved to Denver, didn't she?", "Omar moved to Denver last year."),
        ("Dove sang at the party?", "Omar sang at the party."),
    ],
)
def test_first_word_pinned_negatives_stay_unsupported(query: str, evidence: str) -> None:
    assert query_support(query, [_hit(evidence)])["score"] < QUERY_SUPPORT_THRESHOLD


def test_facet_backfill_with_memoised_hit_stems_matches_across_engines(tmp_path) -> None:
    from datetime import UTC, datetime

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence
    from mnemosyne.sqlite_engine import SqliteEngine

    mems = ["I bought a road bike for 900 dollars.", "The guitar lessons cost 40 dollars each.",
            "I paid 300 dollars for the kayak and the paddle.", "My sister visited in June."]
    query = "How much did I spend on the bike and the guitar and the kayak?"
    results = []
    for eng in (LocalMemoryEngine(), SqliteEngine(tmp_path / "m.sqlite")):
        for i, m in enumerate(mems):
            eng.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat",
                                         content=m, created_at=datetime(2026, 1, 1 + i, tzinfo=UTC)))
        results.append([h.text for h in eng.retrieve(query, "t", record_access=False).hits])
        eng.close()
    assert results[0] == results[1]
    for facet in ("bike", "guitar", "kayak"):
        assert any(facet in text for text in results[0])


@pytest.mark.parametrize("query", ["Где работает моя сестра?", "Πού δουλεύει η αδερφή μου;", "сестра работает"])
def test_non_latin_queries_do_not_crash_support(query: str) -> None:
    assert 0.0 <= query_support(query, [_hit("Моя сестра работает в больнице.")])["score"] <= 1.0


@pytest.mark.parametrize(
    ("query", "evidence"),
    [
        ("¿Dónde trabaja mi hermana?", "Mi hermana trabaja en el hospital de Valencia."),
        ("Wo arbeitet meine Schwester?", "Meine Schwester arbeitet im Krankenhaus in Hamburg."),
        ("Où travaille ma sœur?", "Ma sœur travaille à l'hôpital de Lyon."),
        ("Where does Müller work?", "Müller works at Siemens."),
        ("what port does the staging api listen on", "Staging config: API_PORT=8443 on the staging host."),
        ("what did I set retry max attempts to", "I set retry.maxAttempts = 5 in the client config."),
    ],
)
def test_latin_extended_and_identifier_evidence_is_supported(query: str, evidence: str) -> None:
    assert query_support(query, [_hit(evidence)])["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(
    ("query", "evidence"),
    [
        ("Wo arbeitet mein Bruder?", "Meine Schwester arbeitet im Krankenhaus in Hamburg."),
        ("Where does Müller work?", "Schmidt works at Siemens."),
        ("Tokyo trip dates", "The trip dates for my Lisbon trip are May 3 to May 10."),
        ("What is my cat's name?", "My dog is called Rex."),
        ("version 14 release", "We pinned numpy at 3.14 for the release."),
    ],
)
def test_latin_extended_and_identifier_near_misses_stay_unsupported(query: str, evidence: str) -> None:
    assert query_support(query, [_hit(evidence)])["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(
    ("query", "evidence"),
    [
        ("What is my favorite artist?", "My favorite song is Yesterday."),
        ("Who is my favorite artist?", "My favorite album is Abbey Road."),
        ("Remind me who my favorite artist is.", "My favorite song is Yesterday."),
    ],
)
def test_a_song_or_album_is_not_an_artist(query: str, evidence: str) -> None:
    assert query_support(query, [_hit(evidence)])["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(
    ("query", "evidence"),
    [
        ("What was the significant business milestone I mentioned?",
         "user: I finally finished the business plan and bought my first stapler."),
        ("What musical instrument did I say I play?", "user: I love music and I play tennis."),
        ("What political party did I join?", "user: I read about politics and joined a book club."),
    ],
)
def test_descriptive_terms_are_not_inferred_from_loose_examples(query: str, evidence: str) -> None:
    assert query_support(query, [_hit(evidence)])["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(
    ("question", "statement", "expected"),
    [
        ("Which hikers reached the summit first?", "user: Hikers reached the summit first on the north route.", True),
        ("What dog barked at the mail carrier?", "Dog barked at the mail carrier again, it was Rex.", True),
        ("Which station reports the highest rainfall?", "Station reports the highest rainfall in Kew.", True),
        ("Which station reports the highest rainfall?", "Station unit 4 reports the highest rainfall.", False),
        ("Which hikers reached the summit first?", "Hikers reached the summit first if the weather held.", False),
    ],
)
def test_attested_wh_subject_needs_a_verbatim_repeat(question: str, statement: str, expected: bool) -> None:
    from mnemosyne.retrieval import _attested_wh_subject

    assert _attested_wh_subject(question, [statement]) is expected


def test_referenced_exchange_quantity_has_no_template_only_guard() -> None:
    # The removed guard fired only on one sentence template; paraphrases must agree.
    dialogue = _hit("User: How many panels for the north greenhouse?\nAssistant: Use twelve panels.")
    forms = [
        "In our previous chat about the north greenhouse, how many panels did you recommend?",
        "When we talked about the north greenhouse, how many panels did you recommend?",
        "How many panels did you recommend in our last chat about the north greenhouse?",
    ]
    verdicts = {query_support(q, [dialogue])["score"] >= QUERY_SUPPORT_THRESHOLD for q in forms}
    assert verdicts == {True}
