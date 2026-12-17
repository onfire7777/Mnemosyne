"""Focused regressions for lexical query-support grounding."""

from __future__ import annotations

import pytest

from mnemosyne.models import Hit
from mnemosyne.retrieval import QUERY_SUPPORT_THRESHOLD, query_support


def _hit(text: str, hit_id: str = "h1") -> Hit:
    return Hit(
        id=hit_id, kind="evidence", tenant_id="t", branch="main", text=text, score=0.8, channel="lexical"
    )


@pytest.mark.parametrize(("question", "supported", "incomplete"), [
    ("Does Mia play chess every Monday and Tuesday?",
     "Mia plays chess on Tuesdays and Mondays.", "Mia plays chess every Monday."),
    ("Does Mia play chess every week?",
     "Mia plays chess twice a week.", "Mia plays chess."),
    ("Does Mia play chess every Monday morning?",
     "Mia plays chess on Monday mornings.", "Mia plays chess every Monday night."),
    ("Does Mia play chess every other week?",
     "Mia plays chess every two weeks.", "Mia plays chess weekly."),
    ("Is my rent paid every month?",
     "My rent is paid monthly.", "My rent is paid every other month."),
    ("Did I run every day?",
     "I ran daily.", "I ran yesterday. Omar runs daily."),
    ("Does our group meet every Monday and Friday?",
     "Every Monday and Friday, Our group meets.", "Our group meets on Mondays."),
    ("Does Mia play chess every day?",
     "Mia and Omar play chess every morning.", "Mia plays chess, but Omar plays chess daily."),
    ("Does Omar swim every week?",
     "Omar swims weekly.", "Omar swims and Mia swims every week."),
    ("Did I call Mia every week?",
     "Mia was called by me every week.", "I called Mia while she called me every week."),
    ("Does Paul swim weekly?",
     "Paul swims on Thursdays.", "Paul swims monthly."),
    ("Does Sara practice guitar every Sunday?",
     "Sara practices guitar weekly on Sunday.", "Sara practices guitar weekly on Wednesday."),
    ("Does Mia play chess every month?",
     "Mia plays chess each month.", "Mia plays chess. She goes hiking every month."),
])
def test_schedule_confirmation_needs_the_recurrence_for_that_activity(question, supported, incomplete):
    assert query_support(question, [_hit(supported)])["score"] >= QUERY_SUPPORT_THRESHOLD
    report = query_support(question, [_hit(incomplete)])
    assert report["score"] < QUERY_SUPPORT_THRESHOLD
    assert "recurrence" in report["anchor_grounding"]["missing_arguments"]


@pytest.mark.parametrize(("question", "verb", "supported", "wrong_roles"), [
    ("Does Kai call Sam every week?", "call", "Kai calls Sam on Fridays.",
     "Kai calls Sam while Sam calls Kai weekly."),
    ("Does Ada meet Ian every Monday?", "meet", "Ada and Ian meet every Monday.",
     "Ada and Ian meet every student on Mondays."),
])
def test_scheduled_action_needs_the_correct_participants(question, verb, supported, wrong_roles):
    assert query_support(question, [_hit(supported)])["score"] >= QUERY_SUPPORT_THRESHOLD
    report = query_support(question, [_hit(wrong_roles)])
    assert report["score"] < QUERY_SUPPORT_THRESHOLD
    assert verb in report["anchor_grounding"]["missing_focal"]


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


@pytest.mark.parametrize(("question", "supported", "unrelated"), [
    ("Did Mia meet Omar?", "Omar met Mia.", "Mia met Ana. Omar met Ben."),
    ("Did Mia meet Omar?", "Omar never met Mia.", "Mia met Omar’s manager."),
    ("Did Mia meet Omar?", "Omar met with Mia after work.", "Mia met Ana in Omar's office."),
    ("Did Mia meet Omar?", "Mia and Omar met.", "Nora met Omar. Mia was there."),
    ("Did Mia meet Omar?", "Omar met Jen and Mia.", "I met Mia and Omar."),
    ("Did Mia meet Omar?", "Omar was met by Mia.", "Mia was met by Ben. Omar left."),
    ("Did I meet Omar?", "Omar met me.", "I met Omar’s sister."),
    ("Did Omar meet me?", "I met Omar.", "Omar met my mother."),
    ("Did Mia marry Omar?", "Omar married Mia.", "Mia married Ana. Omar moved away."),
    ("Did Mia Chen meet Omar Jones?", "Omar Jones met Mia Chen.", "Mia Chen left. Omar Jones met Mia Evans."),
    ("Did Mia call Omar?", "Mia called Ben and Omar.", "Mia called Ava before Omar arrived."),
    ("Did Mia hire Omar?", "Omar was hired by Mia.", "Mia hired Omar's assistant."),
    ("Did Mia call Omar?", "Mia called Omar.", "Mia called Alex and Omar left."),
    ("Did Mia lead Omar?", "Omar was led by Mia.", "Mia’s manager led Omar."),
    ("Did Mia lead Omar?", "Mia led Omar.", "Mia bought an LED lamp for Omar."),
    ("Did Mia hire Omar?", "Omar was recently hired by Mia.", "Mia was recently hired by Omar."),
    ("Did Mia call Omar?", "Mia called Ben, Omar and Lee.", "Mia called Ben and Omar soon left."),
    ("Did Mia meet Omar?", "Mia and Omar met in May.", "Mia and Omar met Ben."),
    ("Did Mia meet Omar?", "Mia met Omar and Luke.", "Mia met Omar or Luke."),
    ("Did Mia marry Omar?", "Mia and Omar got married.", "Mia married Omar to Sam."),
])
def test_both_participants_belong_to_the_same_action(question, supported, unrelated):
    assert query_support(question, [_hit(supported)])["score"] >= QUERY_SUPPORT_THRESHOLD
    assert query_support(question, [_hit(unrelated)])["score"] < QUERY_SUPPORT_THRESHOLD


def test_other_speakers_can_clarify_names_without_attesting_to_my_action(monkeypatch):
    from mnemosyne import retrieval

    seen = []
    tokenize = retrieval._action_words

    def trace(clause):
        if "Leona" in clause:
            seen.append(clause)
        return tokenize(clause)

    monkeypatch.setattr(retrieval, "_action_words", trace)
    hits = ["assistant: I met Leona and Rose.", "user: I planted a rose."]
    personal = [retrieval._extract_user_grounding_text(t, require_user=True) for t in hits]
    names, rows = retrieval._verb_context(["Did", "I", "meet"], ["did", "i", "meet"], [(2,)], hits, personal)
    assert not any(candidates for _, candidates in rows)
    assert not seen
    assert "leona" in names and "rose" not in names
    assert len(seen) == 1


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
    ("What brand of detergent do I use?", "I use the Lotus brand of soap."),
    ("Which model of camera do I currently use?", "I use the North model of printer."),
    ("What color of jacket do I wear?", "I wear the green color of hoodie."),
    ("What make of truck do I drive?", "I drive the Socket make of tractor."),
    ("What brand of paint do I use?", "user: I use the Lake brand of varnish.\nassistant: Try this paint."),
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


def _support_with_distractors(monkeypatch, query, texts, *, supported):
    from mnemosyne import retrieval

    similar = retrieval.similar_query_terms
    unrelated = 0

    def count(left, right):
        nonlocal unrelated
        unrelated += right.startswith("quartz")
        return similar(left, right)

    monkeypatch.setattr(retrieval, "similar_query_terms", count)
    hits = [_hit(text, str(i)) for i, text in enumerate(texts)]
    report = query_support(query, hits)
    assert (report["score"] >= QUERY_SUPPORT_THRESHOLD) == supported
    assert unrelated < 10
    return report


@pytest.mark.parametrize(
    ("ending", "missing"),
    [("My mother adopted a hamster.", []), ("My mother adopted a vase.", ["pet"])],
)
def test_long_hits_preserve_category_matches_and_skip_unrelated_words(monkeypatch, ending, missing):
    noise = " ".join(f"quartz{i}" for i in range(300))
    report = _support_with_distractors(
        monkeypatch, "Which pets did my parents adopt?", [f"{noise}. {ending}"], supported=not missing,
    )
    assert report["missing_terms"] == missing


@pytest.mark.parametrize(("phrase", "supported"), [("the longest", True), ("in the forest", False)])
def test_superlative_work_does_not_scale_with_unrelated_words(monkeypatch, phrase, supported):
    text = "Bob slept in a tent. " + " ".join(f"quartz{i}" for i in range(256))
    _support_with_distractors(
        monkeypatch, "Did Alice sleep better than Bob?", [f"Alice slept {phrase}.", text], supported=supported,
    )


def test_long_term_list_keeps_typos_at_both_ends_and_rejects_unrelated_words(monkeypatch):
    labels = " ".join(f"document{i}" for i in range(24))
    noise = " ".join(f"quartz{i}" for i in range(300))
    report = _support_with_distractors(
        monkeypatch, f"questionnaire quicksand quantity quietude {labels}",
        [f"qestionnaire quicksnad quantities {labels} {noise}"], supported=True,
    )
    assert report["missing_terms"] == ["quietude"]


def test_numbered_names_accept_extensions_but_not_different_numbers():
    # The invalid suffix sorts before the real file. A prefix search must keep looking.
    for count in (0, 40, 300):
        noise = " ".join(f"registry{i}" for i in range(200, 200 + count))
        for name, found in (
            ("registry13", True), ("registry13.csv", True), ("registry13.0 and registry13.txt.bak", True),
            ("registry139.csv", False), ("registry013", False), ("registry130", False),
        ):
            report = query_support("Where did I save registry13?", [_hit(f"I saved {name} in the blue folder. {noise}")])
            assert (report["score"] >= QUERY_SUPPORT_THRESHOLD) is found, (count, name)
            assert ("registry13" in report["matched_terms"]) is found, (count, name)


def test_term_matching_survives_cold_and_warm_caches() -> None:
    from mnemosyne import retrieval

    retrieval.similar_query_terms.cache_clear()
    retrieval.normalise_query_term.cache_clear()
    for _ in range(2):
        for word, stem in (("running", "run"), ("ran", "run"), ("told", "tell"), ("co2", "carbon"),
                           ("studied", "study"), ("cats", "cat"), ("api_port", "api_port")):
            assert retrieval.normalise_query_term(word) == stem
        for left, right in (("ate", "eat"), ("owned", "own"), ("dad", "father"), ("api.post", "api"),
                            ("panic", "panicked"), ("vote", "voting"), ("dye", "dyeing"), ("die", "dying"),
                            ("ship", "shipping"), ("approve", "approval"), ("signal", "signalling")):
            assert retrieval.similar_query_terms(left, right) and retrieval.similar_query_terms(right, left)
        for left, right in (("co2", "carbon"), ("re-run", "run"), ("v1.2", "v1"), ("10:30", "10"),
                            ("dye", "dying"), ("apart", "apartment"), ("quest", "question"),
                            ("politic", "political"), ("v1", "v11")):
            assert not (retrieval.similar_query_terms(left, right) or retrieval.similar_query_terms(right, left))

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
    expand = retrieval._support_words

    def count(canon, text):
        conversions.append(text)
        return expand(canon, text)

    monkeypatch.setattr(retrieval, "_support_words", count)
    hit = _hit("I met Liam in Boston. My mother adopted a hamster.")
    report = query_support("Do my parents have any pets?", [hit])
    assert report["matched_terms"] == ["parent", "pet"]
    assert conversions == [hit.text]


@pytest.mark.parametrize(
    ("first", "second", "supported"),
    [
        ("Alice slept on 2026-04-10.", "Bob slept on 2026-04-11.", False),
        ("Alice slept on Jan. 3rd.", "Bob slept on 4 February.", False),
        ("Alice slept ３ days ago.", "Bob slept 5 days ago.", False),
        ("Alice slept 8 hours on May 1.", "Bob slept 8 hours on June 2.", False),
        ("Alice slept 8 hours on May 1.", "Bob slept 7 hours on June 2.", True),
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
    ("sleep", "slept", "slept not as well"),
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


def test_repeated_compounds_have_bounded_normalization_cost(monkeypatch):
    from mnemosyne import retrieval

    normalize = retrieval.normalise_query_term
    calls = []

    def count(token):
        if token in {"data", "database"}:
            calls.append(token)
        return normalize(token)

    monkeypatch.setattr(retrieval, "normalise_query_term", count)

    def work(repeats):
        calls.clear()
        hit = _hit("data base. " * repeats + "The data base runs on SQLite.")
        report = query_support("Which database runs on SQLite?", [hit])
        assert "database" in report["matched_terms"]
        assert set(calls) == {"data", "database"}
        return len(calls)

    assert work(200) <= work(2)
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


def test_linked_fact_extends_a_dated_hit_but_cannot_supply_its_date():
    query = "Who was Arthur's father on May 1, 2024?"
    dated = _hit("On May 1, 2024 Arthur was born in Tintagel.")
    wrong_day = _hit("On May 2, 2024 Arthur was born in Tintagel.")
    fact = "Arthur was the son of Uther, his biological father."
    assert query_support(query, [dated])["score"] < QUERY_SUPPORT_THRESHOLD
    complete = query_support(query, [dated], [fact])
    assert complete["date_specs_matched"] and complete["score"] >= QUERY_SUPPORT_THRESHOLD
    for hits in ([], [wrong_day], [_hit("Arthur was born in Tintagel.")]):
        partial = query_support(query, hits, [dated.text, fact])
        assert not partial["date_specs_matched"] and not partial["syntactic_nli_eligible"]
        assert partial["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize("question", [
    "In our previous chat about the north greenhouse, how many panels did you recommend?",
    "When we talked about the north greenhouse, how many panels did you recommend?",
    "How many panels did you recommend in our last conversation about the north greenhouse?",
])
def test_distinct_conversations_cannot_jointly_confirm_one_exchange(question):
    place = _hit("The north greenhouse needs ventilation.", "a")
    advice = _hit("I recommended six panels for the south greenhouse.", "b")
    place.metadata["session_id"] = "spring"
    advice.metadata["session_id"] = "summer"
    assert query_support(question, [place, advice])["score"] < QUERY_SUPPORT_THRESHOLD
    advice.text = "I recommended six panels."
    advice.metadata["session_id"] = "spring"
    assert query_support(question, [place, advice])["score"] >= QUERY_SUPPORT_THRESHOLD
    place.metadata["user_id"] = "alex"
    advice.metadata["user_id"] = "sam"
    assert query_support(question, [place, advice])["score"] < QUERY_SUPPORT_THRESHOLD
    del place.metadata["user_id"], advice.metadata["user_id"]
    del place.metadata["session_id"], advice.metadata["session_id"]
    assert query_support(question, [place, advice])["score"] < QUERY_SUPPORT_THRESHOLD


def test_unmentioned_terms_still_count_against_each_conversations_coverage():
    query = "cedar orchard harvest recipe stove copper basket plum"
    # Both pairs establish six of eight terms about the same project. Only
    # the second has enough support within a single record.
    for left, right, coherent in [
        ("cedar orchard harvest", "recipe stove copper", False),
        ("cedar orchard harvest recipe", "stove copper", True),
    ]:
        report = query_support(query, [_hit(f"The Arbor project: {left}"), _hit(f"The Arbor records: {right}", "b")])
        assert set(report["missing_terms"]) == {"basket", "plum"}
        assert (report["score"] >= QUERY_SUPPORT_THRESHOLD) is coherent


def test_a_shared_subject_does_not_merge_different_topics_or_hide_an_actual_answer():
    question = "In our earlier conversation about the oak dining table, which finish did you suggest?"
    partial = [_hit("We built the oak bookcase.", "a"), _hit("I suggested a satin finish for a pine dining table.", "b")]
    assert query_support(question, partial)["score"] < QUERY_SUPPORT_THRESHOLD
    answer = _hit("For the oak dining table I suggested a wax finish.", "c")
    assert query_support(question, [*partial, answer])["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(("name", "other"), [
    ("Al", "Alice"), ("Li", "Alison"), ("Jo", "Major"), ("Ed", "Redwood"),
    ("Ann", "Joanne"), ("Eve", "Steve"), ("Ada", "Adams"), ("AI", "Trail"),
])
def test_embedded_letters_cannot_stand_in_for_a_named_subject(name, other):
    question = f"Where does {name} work?"
    for subject in (other, name):
        report = query_support(question, [_hit(f"{subject} works at the red bicycle shop in Madrid.")])
        assert (name in report["anchor_grounding"]["missing_proper"]) is (subject == other)
        assert (report["score"] >= QUERY_SUPPORT_THRESHOLD) is (subject == name)


@pytest.mark.parametrize(("name", "actual"), [
    ("O'Neill", "O’Neill"), ("O’Neill", "O'Neill"), ("O’Neill", "O’Neill"),
    ("D'Arcy", "D’Arcy"), ("Li", "Li’s team"), ("Al", "Al-Hassan"), ("Al", "AlSmith"),
    ("Al", "AL_WORK"), ("Al", "Al.Smith"), ("Íris", "Íris"),
])
def test_proper_name_boundaries_preserve_equivalent_spelling_and_identifier_parts(name, actual):
    report = query_support(f"Where does {name} work?", [_hit(f"{actual} works at the new shop.")])
    assert not report["anchor_grounding"]["missing_proper"]
    assert report["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(("name", "actual"), [
    ("O’Neill", "O'Neill"), ("D'Arcy", "D’Arcy"), ("Zoë", "Zoë"),
    ("Álvaro", "A\u0301lvaro"), ("Íris", "Íris"), ("Al", "Al"),
])
def test_possessive_and_multiword_names_require_a_single_witness(name, actual):
    item = f"What color is {name}'s bike?"
    work = f"Where does Ada {name} work?"
    for query, fact, wrong, fragment in [
        (item, f"{actual}’s bike is red.", "Alice’s bike is red.", f"{actual} has a tent."),
        (work, f"Ada {actual} works at the library.", "Ada Allen works at the library.", f"{actual} plays drums."),
    ]:
        assert query_support(query, [_hit(fact)])["score"] >= QUERY_SUPPORT_THRESHOLD
        split = [_hit(wrong), _hit(fragment, "h2")]
        assert query_support(query, split)["score"] < QUERY_SUPPORT_THRESHOLD
    far = f"Ada works at the library in the village near {actual}."
    assert query_support(work, [_hit(far)])["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(("name", "text", "grounded"), [
    ("Ada Stone", "Stone employs Ada.", True),
    ("Ada Evelyn Stone", "word " * 63 + "Stone works for Evelyn and her Ada.", True),
    ("Ada Evelyn Stone", "word " * 63 + "Stone works for Evelyn and also for Ada.", False),
    ("Ada Stone", "Stone Labs tried to employ Ada.", False),
    ("Ada Evelyn Stone", "Stone Evelyn works for Ada.", True),
    ("Ada Evelyn Stone", "Evelyn works for Ada at Stone.", False),
    ("Ada Ada", "Ada works there.", False),
    ("Ada Ada", "Ada Ada works there.", True),
])
def test_short_names_need_a_chain_of_nearby_words(name, text, grounded):
    report = query_support(f"Where does {name} work?", [_hit(text)])
    assert (name not in report["anchor_grounding"]["missing_proper"]) is grounded
    assert (report["score"] >= QUERY_SUPPORT_THRESHOLD) is grounded


def test_long_identifier_names_require_one_witness_without_pairwise_expansion(monkeypatch):
    from mnemosyne import retrieval

    words = [f"item{1000 + i}" for i in range(48)]
    name = " ".join(words)
    variants, calls = retrieval._normalise_token_variants, 0

    def track(token):
        nonlocal calls
        calls += 1
        return variants(token)

    monkeypatch.setattr(retrieval, "_normalise_token_variants", track)
    together = query_support(name, [_hit(" ".join(reversed(words)))])
    assert together["score"] >= QUERY_SUPPORT_THRESHOLD
    assert calls <= 2 * len(words)

    split = query_support(name, [_hit(" ".join(words[:24])), _hit(" ".join(words[24:]), "h2")])
    assert name in split["anchor_grounding"]["missing_proper"]
    assert split["score"] < QUERY_SUPPORT_THRESHOLD


def test_known_name_at_start_avoids_testing_unrelated_words_for_proximity(monkeypatch):
    from mnemosyne import retrieval

    visited = []
    variants = retrieval._normalise_token_variants

    def track(token):
        if token.startswith("unrelated"):
            visited.append(token)
        return variants(token)

    monkeypatch.setattr(retrieval, "_normalise_token_variants", track)
    tail = "the " * 100 + " ".join(f"unrelated{i}" for i in range(256))
    report = query_support("Where does Ada Stone work?", [_hit(f"Ada Stone works at the hospital. {tail}")])
    assert report["score"] >= QUERY_SUPPORT_THRESHOLD
    assert not visited
