"""Focused regressions for lexical query-support grounding."""

from __future__ import annotations

import pytest

from mnemosyne.models import Hit
from mnemosyne.retrieval import QUERY_SUPPORT_THRESHOLD, query_support


def _hit(text: str, hit_id: str = "h1") -> Hit:
    return Hit(
        id=hit_id, kind="evidence", tenant_id="t", branch="main", text=text, score=0.8, channel="lexical"
    )


def test_month_comparison_keeps_years_and_anchor_provenance_separate():
    from mnemosyne.retrieval import _hit_query_anchor_matches

    query = "More in June 2024 than in November, December and January?"
    texts = [
        "June 2023. November 2020.",
        "June 11, 2024. January 2023 and May 2024.",
        "Two earlier entries.",
        "June 2024 02 29. December 2022.",  # The valid ISO date owns the year.
        "June 2024 02 30.",  # An invalid ISO date cannot displace June 2024.
    ]
    hits = [_hit(text, str(i)) for i, text in enumerate(texts)]
    hits[2].metadata["temporal_anchors"] = ["2023-01-02", "2024-06-19"]
    specs, terms, spans, _, matches = _hit_query_anchor_matches(query, hits, texts, texts, allow_assistant=False)
    labels = [query[start:end] for (start, end), *_ in specs]
    assert [{labels[i] for i in indices} for indices in matches] == [
        {"November"}, {"June 2024", "January"}, {"June 2024", "January"}, {"December"}, {"June 2024"},
    ]
    assert [query[start:end] for start, end in spans] == ["June 2024", "January"]
    assert terms == [set(), set(), {"june", "2024", "january"}, set(), set()]


@pytest.mark.parametrize(("query", "planned", "reported"), [
    ("Did surfing help Alice?", "Alice taught surfing to help the children.", "Surfing helped Alice."),
    ("Did training prevent injuries?", "Training was designed to prevent injuries.",
     "Training was shown to prevent injuries."),
    ("Did Ana pass the test?", "Ana trained to finally pass the test.", "Ana did not pass the test."),
    ("Did Omar buy the house?", "Omar saved money to buy the house.", "Omar bought the house."),
    ("Did Alice win the race?", "Alice wanted to win the race.", "Alice managed to win the race."),
    ("Did Mia visit Rome?", "Mia planned to visit Rome.", "Mia went to Italy and visited Rome."),
])
def test_a_goal_alone_cannot_answer_whether_it_happened(query, planned, reported):
    assert query_support(query, [_hit(planned)])["score"] < QUERY_SUPPORT_THRESHOLD
    # A negative result also answers a yes/no question. A goal must not hide a later result.
    assert query_support(query, [_hit(reported)])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support(query, [_hit(planned), _hit(reported, "later")])["score"] >= QUERY_SUPPORT_THRESHOLD


def test_a_goal_is_relevant_to_questions_about_the_plan_itself():
    assert query_support("Did Mia plan to visit Rome?", [_hit("Mia planned to visit Rome.")])["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(("verb", "subject", "object_", "report"), [
    ("win", "Alice", "the race", "Alice went on to win the race."),
    ("win", "Alice", "the race", "Alice happened to win the race."),
    ("own", "Alice", "the house", "Alice used to own the house."),
    ("help", "Training", "Mia", "Training proved to help Mia."),
    ("help", "Training", "Mia", "Training turned out to help Mia."),
])
def test_infinitive_can_report_a_result_or_previous_state(verb, subject, object_, report):
    assert query_support(f"Did {subject} {verb} {object_}?", [_hit(report)])["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(("question", "reversed_", "direct"), [
    ("Did cycling help Ana?", "Ana helped with cycling.", "Ana was helped by cycling."),
    ("Did Mia call Tom?", "Tom called Mia.", "Mia did not call Tom."),
    ("Did Mia invite Omar?", "Mia was invited by Omar.", "Omar was invited by Mia."),
    ("Did Nora hire Max?", "Max hired Nora.", "Nora hired Max."),
])
def test_a_directed_action_requires_the_right_participants(question, reversed_, direct):
    assert query_support(question, [_hit(reversed_)])["score"] < QUERY_SUPPORT_THRESHOLD
    assert query_support(question, [_hit(direct)])["score"] >= QUERY_SUPPORT_THRESHOLD
    for texts in ([reversed_, direct], [direct, reversed_]):
        assert query_support(question, [_hit(t, str(i)) for i, t in enumerate(texts)])["score"] >= QUERY_SUPPORT_THRESHOLD


def test_reciprocal_actions_can_be_reported_in_either_direction():
    assert query_support("Did Mia meet Omar?", [_hit("Omar met Mia.")])["score"] >= QUERY_SUPPORT_THRESHOLD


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
        ("What book am I currently reading?", "I am reading Dune."),
        ("Which series am I watching?", "I'm currently watching The Expanse."),
        ("What language am I learning?", "I've been learning Icelandic."),
        ("Which game am I playing now?", "I'm playing 'outer wilds'."),
        ("Which series am I watching?", "I'm halfway through watching The Expanse."),
        ("Which language are we currently learning?", "We're learning Portuguese."),
    ],
)
def test_wh_type_slot_is_supported_by_a_named_instance(query: str, evidence: str) -> None:
    res = query_support(query, [_hit(evidence)])
    # The type noun is never literally confirmed, so support sits exactly at the threshold.
    assert res["score"] == pytest.approx(QUERY_SUPPORT_THRESHOLD)


@pytest.mark.parametrize("texts", [
    ["My favourite series is The Wire.", "I watched a documentary last week."],
    ["My sister is watching the series Dark."],
    ["I am not watching the series Dark."],
    ["I stopped watching the series Dark."],
    ["user: Can you suggest a series?\nassistant: I am watching the series Dark."],
    ["I am watching a lecture about the series Dark."],
    ["Which series am I watching?"],
])
def test_current_personal_activity_requires_the_right_actor_and_action(texts):
    hits = [_hit(t, str(i)) for i, t in enumerate(texts)]
    report = query_support("Which series am I watching?", hits)
    assert report["score"] < QUERY_SUPPORT_THRESHOLD
    assert not report["anchor_grounding"]["satisfied"]


def test_current_activity_respects_attribution_and_inverted_statements():
    query = "What book am I reading?"
    hit = _hit("Dune is the book I'm currently reading.")
    assert query_support(query, [hit])["score"] >= QUERY_SUPPORT_THRESHOLD
    hit.metadata["actor"] = "assistant"
    assert query_support(query, [hit])["score"] < QUERY_SUPPORT_THRESHOLD
    assert query_support(query, [_hit("I am reading 2 books.")])["score"] < QUERY_SUPPORT_THRESHOLD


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


@pytest.mark.parametrize(
    ("ending", "missing"),
    [("My mother adopted a hamster.", []), ("My mother adopted a vase.", ["pet"])],
)
def test_long_hits_preserve_category_matches_and_skip_unrelated_words(monkeypatch, ending, missing):
    from mnemosyne import retrieval

    similar = retrieval.similar_query_terms
    unrelated = 0

    def count(left, right):
        nonlocal unrelated
        unrelated += right.startswith("quartz")
        return similar(left, right)

    monkeypatch.setattr(retrieval, "similar_query_terms", count)
    noise = " ".join(f"quartz{i}" for i in range(300))
    report = query_support("Which pets did my parents adopt?", [_hit(f"{noise}. {ending}")])
    assert report["missing_terms"] == missing
    assert (report["score"] >= QUERY_SUPPORT_THRESHOLD) == (not missing)
    assert unrelated < 10


def test_term_matching_survives_cold_and_warm_caches() -> None:
    from mnemosyne import retrieval

    retrieval.similar_query_terms.cache_clear()
    retrieval.normalise_query_term.cache_clear()
    for _ in range(2):
        for word, stem in (("running", "run"), ("ran", "run"), ("told", "tell"), ("co2", "carbon"),
                           ("studied", "study"), ("cats", "cat"), ("api_port", "api_port")):
            assert retrieval.normalise_query_term(word) == stem
        for left, right in (("ate", "eat"), ("owned", "own"), ("dad", "father"), ("api.post", "api")):
            assert retrieval.similar_query_terms(left, right)
        for left, right in (("co2", "carbon"), ("re-run", "run"), ("v1.2", "v1"), ("10:30", "10")):
            assert not retrieval.similar_query_terms(left, right)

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


def test_category_matching_is_directional_and_does_not_retokenize_every_pair(monkeypatch):
    from mnemosyne import retrieval

    calls = []
    tokenize = retrieval.tokenize

    def record(word):
        calls.append(word)
        return tokenize(word)

    monkeypatch.setattr(retrieval, "tokenize", record)
    retrieval.similar_query_terms.cache_clear()
    assert retrieval.similar_query_terms("pets", "hamster")
    assert not retrieval.similar_query_terms("hamster", "pets")
    assert retrieval.similar_query_terms("parents", "mother")
    for n in range(64):
        assert not retrieval.similar_query_terms("pet", f"budget{n}")
    assert len(calls) == len(set(calls)), "each category phrase should be tokenized at most once"


def test_support_reuses_the_same_hit_across_token_lengths(monkeypatch):
    from mnemosyne import retrieval

    conversions = []
    expand = retrieval._numeral_extras

    def count(text):
        conversions.append(text)
        return expand(text)

    monkeypatch.setattr(retrieval, "_numeral_extras", count)
    hit = _hit("I met Liam in Boston. My mother adopted a hamster.")
    report = query_support("Do my parents have any pets?", [hit])
    assert report["matched_terms"] == ["parent", "pet"]
    assert conversions.count(hit.text) <= 1


@pytest.mark.parametrize(
    ("first", "second", "supported"),
    [
        ("Alice slept on 2026-04-10.", "Bob slept on 2026-04-11.", False),
        ("Alice slept last Monday.", "Bob slept last Friday.", False),
        ("Alice slept 8 hours on 2026-04-10.", "Bob slept 7 hours on 2026-04-11.", True),
        ("Alice slept well.", "Bob slept poorly.", True),
        ("Alice slept well.", "Bob slept well.", False),
    ],
)
def test_comparison_masks_dates_once_and_requires_a_real_difference(monkeypatch, first, second, supported):
    from mnemosyne import retrieval

    iso, *rest = retrieval._DATE_MASK_PATS
    scanned = []

    class TraceDates:
        def sub(self, replacement, text):
            scanned.append(text)
            return iso.sub(replacement, text)

    monkeypatch.setattr(retrieval, "_DATE_MASK_PATS", (TraceDates(), *rest))
    report = query_support("Did Alice sleep better than Bob?", [_hit(first, "a"), _hit(second, "b")])
    assert (report["score"] >= QUERY_SUPPORT_THRESHOLD) == supported
    assert max(scanned.count(first), scanned.count(second)) <= 1


@pytest.mark.parametrize(("verb", "past", "negative"), [
    ("sleep", "slept", "did not sleep well"),
    ("run", "ran", "didn't run very well"),
    ("sing", "sang", "never sang well"),
    ("recover", "recovered", "rarely recovered well"),
    ("work", "worked", "didn’t work well"),
    ("perform", "performed", "performed not very well"),
])
def test_comparison_distinguishes_positive_and_negated_predicates(verb, past, negative):
    def supported(left, right):
        hits = [_hit(f"Mia {left}.", "a"), _hit(f"Chloe {right}.", "b")]
        return query_support(f"Did Mia {verb} better than Chloe?", hits)["score"] >= QUERY_SUPPORT_THRESHOLD

    assert supported(f"{past} well", negative)
    assert not supported(negative, f"{past} well")
    assert not supported(negative, negative)


@pytest.mark.parametrize(("other", "supported"), [
    ("did not sleep well in March 2026", True),
    ("did not sleep well in April 2026", False),
    ("may not sleep well in March 2026", False),
    ("did not complain. She slept well in March 2026", False),
    ("slept well in March 2026. She did not sing well", False),
    ("slept well in March 2026. She sang poorly", False),
])
def test_manner_evidence_must_describe_the_requested_action_and_time(other, supported):
    hits = [_hit("Mia slept well in March 2026.", "a"), _hit(f"Chloe {other}.", "b")]
    score = query_support("Did Mia sleep better than Chloe in March 2026?", hits)["score"]
    assert (score >= QUERY_SUPPORT_THRESHOLD) == supported


@pytest.mark.parametrize(("extra", "supported"), [
    ("Mia did not sleep well in March 2026.", False),
    ("Chloe slept well in March 2026.", False),
    ("Chloe did sleep well in March 2026.", False),
    ("Mia slept poorly in March 2026.", False),
    ("Mia did not sleep well in February 2026.", True),
    ("Chloe did not sleep well in March 2026.", True),
    ("Mia lost her keys in March 2026.", True),
])
def test_comparison_requires_consistent_reports_in_the_requested_period(extra, supported):
    query = "Did Mia sleep better than Chloe in March 2026?"
    hits = [_hit("Mia slept well in March 2026.", "a"),
            _hit("Chloe did not sleep well in March 2026.", "b"), _hit(extra, "c")]
    for ordered in (hits, hits[::-1]):
        assert (query_support(query, ordered)["score"] >= QUERY_SUPPORT_THRESHOLD) == supported


@pytest.mark.parametrize("other", [
    "Mia Chloe did not sleep well.",
    "Chloe did not sleep well yesterday, but slept very well last night.",
    "Chloe did not sleep well in April when Mia slept worse.",
    "Chloe did not sleep well in the morning, Mia slept poorly.",
])
def test_comparison_does_not_join_speakers_or_clauses(other):
    hits = [_hit("Mia slept well.", "a"), _hit(other, "b")]
    assert query_support("Did Mia sleep better than Chloe?", hits)["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(("statement", "supported"), [
    ("Chloe slept poorly while Mia slept well.", True),
    ("Mia slept well but Chloe slept badly.", True),
    ("Mia slept well, but Chloe slept poorly.", True),
    ("Chloe did not sleep well if Mia slept well.", False),
    ("Chloe slept poorly, but Mia slept poorly.", False),
    ("Chloe slept poorly while Mia also slept poorly.", False),
    ("Chloe slept well while Owen slept poorly.", False),
    ("Mia slept poorly but Chloe slept well.", False),
])
def test_comparison_keeps_each_named_outcome_with_its_subject(statement, supported):
    hits = [_hit("Mia slept well.", "a"), _hit(statement, "b")]
    score = query_support("Did Mia sleep better than Chloe?", hits)["score"]
    assert (score >= QUERY_SUPPORT_THRESHOLD) == supported


@pytest.mark.parametrize(("question", "left", "right"), [
    ("run faster", "ran well", "ran not as well"),
    ("dig deeper", "dug well", "did not dig well"),
    ("sleep better", "slept next to Dana’s well", "slept not as well"),
    ("sleep better", "slept as well as expected", "slept not as well"),
    ("sleep better", "did not think she slept well", "did not sleep well"),
    ("sleep better", "may sleep well", "didn't sleep well"),
    ("sleep better", "expected to sleep well", "did not sleep well"),
    ("sleep better", "sang well. She slept elsewhere", "did not sleep well"),
    ("sleep better", "slept in a tent", "did not sleep well"),
    ("sleep better", "slept after singing well", "didn't sleep well"),
])
def test_negated_well_does_not_supply_a_missing_measure_or_a_positive_counterpart(question, left, right):
    hits = [_hit(f"Mia {left}.", "a"), _hit(f"Chloe {right}.", "b")]
    assert query_support(f"Did Mia {question} than Chloe?", hits)["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(
    ("phrase", "supported"),
    [
        ("in the smallest tent", False),
        ("in a better tent", False),
        ("in their newer tent", False),
        ("on the best mattress", False),
        ("with the strongest fan", False),
        ("in the most expensive tent", False),
        ("for the longest time", True),
        ("for the most hours", True),
        ("in the smallest tent and slept well", True),
        ("better in a smaller tent", True),
    ],
)
def test_comparison_attributes_a_modifier_to_its_object(phrase, supported):
    hits = [_hit(f"Alice slept {phrase}.", "a"), _hit("Bob slept in a tent.", "b")]
    report = query_support("Did Alice sleep better than Bob?", hits)
    assert (report["score"] >= QUERY_SUPPORT_THRESHOLD) == supported
    if phrase == "in a better tent":
        report = query_support("Did Alice sleep in a better tent than Bob?", hits)
        assert report["score"] >= QUERY_SUPPORT_THRESHOLD


def test_superlative_work_does_not_scale_with_unrelated_words(monkeypatch):
    from mnemosyne import retrieval

    roots = retrieval._er_positive_roots
    calls = []

    def track(word):
        calls.append(word)
        return roots(word)

    monkeypatch.setattr(retrieval, "_er_positive_roots", track)
    text = "Bob slept in a tent. " + " ".join(f"quartz{i}" for i in range(256))
    hits = [_hit("Alice slept the longest.", "a"), _hit(text, "b")]
    assert query_support("Did Alice sleep better than Bob?", hits)["score"] >= QUERY_SUPPORT_THRESHOLD
    assert calls.count("longer") < 10


def test_repeated_compounds_have_bounded_normalization_cost(monkeypatch):
    from mnemosyne import retrieval

    normalize = retrieval._normalise_token_variants
    calls = 0

    def count(token):
        nonlocal calls
        if token.lower() == "database":
            calls += 1
        return normalize(token)

    monkeypatch.setattr(retrieval, "_normalise_token_variants", count)
    hit = _hit("data base. " * 200 + "The data base runs on SQLite.")
    report = query_support("Which database runs on SQLite?", [hit])
    assert "database" in report["matched_terms"]
    assert calls < 10
    split = query_support("Which database runs on SQLite?", [_hit("data. Base runs on SQLite.")])
    assert "database" not in split["matched_terms"]


def test_comparison_skips_impossible_verb_patterns(monkeypatch):
    """A plain pair of results needs no new verb regex for each comparative."""
    from mnemosyne import retrieval

    compile_pattern = retrieval.re.compile
    templates = []

    def track(pattern, *args, **kwargs):
        if isinstance(pattern, str) and "better" in pattern:
            templates.append(pattern)
        return compile_pattern(pattern, *args, **kwargs)

    monkeypatch.setattr(retrieval.re, "compile", track)
    hits = [_hit("Mia slept well.", "a"), _hit("Chloe slept poorly.", "b")]
    assert query_support("Did Mia sleep better than Chloe?", hits)["score"] >= QUERY_SUPPORT_THRESHOLD
    assert not templates
