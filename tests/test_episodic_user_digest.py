"""Unit and integration tests for speaker-aware fact distillation and EpisodicUserDigest."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mnemosyne.episodic_facts import (
    DistilledFact,
    EpisodicUserDigest,
    build_episodic_user_digest,
    extract_episodic_facts,
    extract_open_domain_facts,
)
from mnemosyne.models import Assertion, Evidence


def test_speaker_filtering_assistant_turns_excluded() -> None:
    """Assistant turns with biographical facts must be categorized as agent_experience and excluded from user digest."""
    # Assistant claiming residence and family
    assistant_text = (
        "assistant: In 2018, I lived in Boston. My daughter is named Alice."
    )
    facts = extract_episodic_facts(assistant_text, speaker_role="assistant")

    # Assertions must have subject="assistant" and speaker_role="assistant"
    assert any(a.predicate == "residence" and a.object == "Boston" for a in facts.assertions)
    for a in facts.assertions:
        assert a.subject == "assistant"
        assert a.qualifiers.get("speaker_role") == "assistant"
        assert a.qualifiers.get("epistemic_class") == "agent_experience"

    digest = build_episodic_user_digest(facts)
    assert len(digest.facts) == 0

    rendered = digest.render_markdown()
    assert "Boston" not in rendered
    assert "Alice" not in rendered
    assert "(No active user facts recorded)" in rendered


def test_assistant_hypothetical_statements_not_extracted() -> None:
    """Assistant hypothetical scenarios must never be extracted as facts."""
    hypothetical_turns = [
        "assistant: Suppose you bought 3 guitars and spent $500 on bike repairs.",
        "assistant: Imagine you moved to Chicago next year.",
        "assistant: What if you lived in Tokyo?",
        "assistant: Let's say you paid $100 for dinner yesterday.",
    ]
    for turn in hypothetical_turns:
        facts = extract_episodic_facts(turn, speaker_role="assistant")
        digest = build_episodic_user_digest(facts)
        assert len(digest.facts) == 0
        md = digest.render_markdown()
        assert "guitar" not in md.lower()
        assert "chicago" not in md.lower()
        assert "tokyo" not in md.lower()
        assert "bike" not in md.lower()


def test_user_facts_extracted_and_digest_formatting() -> None:
    """User facts are extracted and cleanly formatted into an authoritative digest."""
    user_text = (
        "user: I live in San Diego. My wife Sarah and my pet dog Buster live with me. "
        "I bought 2 guitars and spent $450 on bike repairs."
    )
    facts = extract_episodic_facts(user_text, speaker_role="user")

    # Verify user facts extracted
    digest = build_episodic_user_digest(facts)
    assert isinstance(digest, EpisodicUserDigest)
    assert len(digest.facts) >= 4

    categories = {f.category for f in digest.facts}
    assert "residence" in categories
    assert "family_pet" in categories
    assert "expense" in categories
    assert "count" in categories

    rendered = digest.render_markdown()
    assert (
        "=== EPISODIC USER-FACT & STATE DIGEST (AUTHORITATIVE USER STATEMENTS) ==="
        in rendered
    )
    assert "NOTE: The facts below were authored by the user" in rendered
    assert "## Current State & Facts:" in rendered
    assert "- Residence: San Diego [CURRENT]" in rendered
    assert "- Family/Pet (has_family): Sarah [CURRENT]" in rendered
    assert "- Family/Pet (has_pet): Buster [CURRENT]" in rendered
    assert "- Quantity/Possession: 2 guitars [CURRENT]" in rendered
    assert "- Expense: $450 on bike repairs [CURRENT]" in rendered
    assert (
        "========================================================================"
        in rendered
    )


def test_multi_turn_mixed_dialogue_digest() -> None:
    """In a multi-turn conversation, only user statements are retained in the digest, with chronological tracking."""
    evidence_items = [
        Evidence(
            tenant_id="t1",
            user_id="u1",
            actor="user",
            source_type="conversation",
            cid="ev1",
            content="user: In 2020, I lived in Boise.",
            created_at=datetime(2020, 1, 1, 12, 0, tzinfo=UTC),
        ),
        Evidence(
            tenant_id="t1",
            user_id="u1",
            actor="assistant",
            source_type="conversation",
            cid="ev2",
            content="assistant: Nice city! I lived in Seattle before. Suppose you bought 5 cars, where would you park?",
            created_at=datetime(2020, 1, 1, 12, 5, tzinfo=UTC),
        ),
        Evidence(
            tenant_id="t1",
            user_id="u1",
            actor="user",
            source_type="conversation",
            cid="ev3",
            content="user: In 2024, I moved to San Diego. I bought 2 guitars.",
            created_at=datetime(2024, 1, 1, 12, 0, tzinfo=UTC),
        ),
        Evidence(
            tenant_id="t1",
            user_id="u1",
            actor="assistant",
            source_type="conversation",
            cid="ev4",
            content="assistant: San Diego has great beaches! I own a parrot myself.",
            created_at=datetime(2024, 1, 1, 12, 5, tzinfo=UTC),
        ),
    ]

    all_assertions: list[Assertion] = []
    for ev in evidence_items:
        role = "assistant" if ev.actor == "assistant" else "user"
        extracted = extract_episodic_facts(ev, speaker_role=role)
        all_assertions.extend(extracted.assertions)

    digest = build_episodic_user_digest(all_assertions)

    # Seattle and parrot from assistant must not be present
    rendered = digest.render_markdown()
    assert "Seattle" not in rendered
    assert "parrot" not in rendered
    assert "5 cars" not in rendered

    # Current user state
    assert "- Residence: San Diego [CURRENT]" in rendered
    assert "- Quantity/Possession: 2 guitars [CURRENT]" in rendered

    # Trajectories present
    assert "## Chronological State Trajectories:" in rendered
    assert "user.residence:" in rendered
    assert "Boise" in rendered
    assert "San Diego" in rendered


def test_episodic_user_digest_as_of_temporal_slicing() -> None:
    """as_of argument slices active facts at an arbitrary historical point in time."""
    assertions = [
        Assertion(
            tenant_id="t1",
            user_id="u1",
            branch="main",
            subject="user",
            predicate="residence",
            object="Boise",
            valid_from=datetime(2020, 1, 1, tzinfo=UTC),
            valid_to=datetime(2024, 1, 1, tzinfo=UTC),
            status="superseded",
            qualifiers={"speaker_role": "user"},
        ),
        Assertion(
            tenant_id="t1",
            user_id="u1",
            branch="main",
            subject="user",
            predicate="residence",
            object="San Diego",
            valid_from=datetime(2024, 1, 1, tzinfo=UTC),
            valid_to=None,
            status="active",
            qualifiers={"speaker_role": "user"},
        ),
    ]

    # As of 2022: Boise was current, San Diego had not happened yet
    digest_2022 = build_episodic_user_digest(
        assertions, as_of=datetime(2022, 6, 1, tzinfo=UTC)
    )
    current_2022 = [f for f in digest_2022.facts if f.is_current]
    assert len(current_2022) == 1
    assert current_2022[0].value == "Boise"

    # As of 2025: San Diego is current
    digest_2025 = build_episodic_user_digest(
        assertions, as_of=datetime(2025, 1, 1, tzinfo=UTC)
    )
    current_2025 = [f for f in digest_2025.facts if f.is_current]
    assert len(current_2025) == 1
    assert current_2025[0].value == "San Diego"


def test_distilled_fact_dataclass_contract() -> None:
    """DistilledFact maintains frozen slots and required attributes."""
    fact = DistilledFact(
        fact_id="f1",
        speaker_role="user",
        category="residence",
        subject="user",
        predicate="residence",
        value="Portland",
        valid_from=datetime(2023, 5, 1, tzinfo=UTC),
        valid_to=None,
        is_current=True,
        scope={"city": "Portland"},
    )
    assert fact.fact_id == "f1"
    assert fact.speaker_role == "user"
    assert fact.category == "residence"
    assert fact.subject == "user"
    assert fact.predicate == "residence"
    assert fact.value == "Portland"
    assert fact.is_current is True
    assert fact.scope == {"city": "Portland"}


def test_user_hypothetical_statements_excluded_from_digest() -> None:
    """User hypothetical statements ('suppose', 'what if', 'imagine') are tagged and excluded from digest."""
    turns = [
        "user: Suppose I moved to Chicago.",
        "user: What if I bought 5 cars?",
        "user: Imagine I lived in Tokyo next year.",
    ]
    for turn in turns:
        extracted = extract_episodic_facts(turn, speaker_role="user")
        for a in extracted.assertions:
            assert (
                a.qualifiers.get("is_hypothetical") is True
                or a.scope.get("is_hypothetical") is True
            )
        digest = build_episodic_user_digest(extracted)
        assert len(digest.facts) == 0
        md = digest.render_markdown()
        assert "chicago" not in md.lower()
        assert "5 cars" not in md.lower()
        assert "tokyo" not in md.lower()


def test_timezone_naive_and_aware_sorting_in_digest() -> None:
    """Assertions with mixed naive and UTC-aware datetimes sort cleanly without TypeError."""
    a1 = Assertion(
        tenant_id="t1",
        subject="user",
        predicate="residence",
        object="Boston",
        valid_from=datetime(2020, 1, 1),  # naive
        valid_to=datetime(2023, 1, 1),  # naive
        status="superseded",
        qualifiers={"speaker_role": "user"},
    )
    a2 = Assertion(
        tenant_id="t1",
        subject="user",
        predicate="residence",
        object="San Diego",
        valid_from=datetime(2023, 1, 1, tzinfo=UTC),  # aware
        status="active",
        qualifiers={"speaker_role": "user"},
    )
    digest = build_episodic_user_digest([a1, a2])
    assert len(digest.facts) == 2
    assert digest.facts[0].value == "Boston"
    assert digest.facts[1].value == "San Diego"
    assert digest.facts[1].is_current is True

    # as_of query with naive datetime
    digest_as_of = build_episodic_user_digest([a1, a2], as_of=datetime(2021, 1, 1))
    current_facts = [f for f in digest_as_of.facts if f.is_current]
    assert len(current_facts) == 1
    assert current_facts[0].value == "Boston"


def test_as_of_single_valued_deduplication() -> None:
    """Under point-in-time as_of lookup, multiple un-expired single-valued attributes deduplicate to the latest."""
    a1 = Assertion(
        tenant_id="t1",
        subject="user",
        predicate="residence",
        object="Boston",
        valid_from=datetime(2020, 1, 1, tzinfo=UTC),
        valid_to=None,  # omitted valid_to
        status="active",
        qualifiers={"speaker_role": "user"},
    )
    a2 = Assertion(
        tenant_id="t1",
        subject="user",
        predicate="residence",
        object="Chicago",
        valid_from=datetime(2022, 1, 1, tzinfo=UTC),
        valid_to=None,  # omitted valid_to
        status="active",
        qualifiers={"speaker_role": "user"},
    )

    # In 2021, only Boston occurred so only Boston is current
    digest_2021 = build_episodic_user_digest(
        [a1, a2], as_of=datetime(2021, 1, 1, tzinfo=UTC)
    )
    current_2021 = [f for f in digest_2021.facts if f.is_current]
    assert len(current_2021) == 1
    assert current_2021[0].value == "Boston"

    # In 2023, both occurred, but single-value attribute residence deduplicates to the latest (Chicago)
    digest_2023 = build_episodic_user_digest(
        [a1, a2], as_of=datetime(2023, 1, 1, tzinfo=UTC)
    )
    current_2023 = [f for f in digest_2023.facts if f.is_current]
    assert len(current_2023) == 1
    assert current_2023[0].value == "Chicago"


def test_open_domain_hypothetical_prefix_stripped_and_excluded_from_digest() -> None:
    """Hypothetical markers are stripped from subjects and open-domain hypothetical assertions are excluded from digest."""
    text = "user: Suppose Alice prefers dark mode. Hypothetically I work at Apple."
    facts = extract_episodic_facts(text, speaker_role="user")

    # Assertions must be extracted with cleaned subjects
    assert len(facts.assertions) == 2
    subjects = {a.subject for a in facts.assertions}
    assert "Alice" in subjects
    assert "user" in subjects
    assert "Suppose Alice" not in subjects
    assert "Hypothetically I" not in subjects

    # Must be flagged as is_hypothetical in both qualifiers and scope
    for a in facts.assertions:
        assert a.qualifiers.get("is_hypothetical") is True
        assert a.scope.get("is_hypothetical") is True

    # Must be filtered out of EpisodicUserDigest
    digest = build_episodic_user_digest(facts)
    current_facts = [f for f in digest.facts if f.is_current]
    assert len(current_facts) == 0
    assert len(digest.facts) == 0

    rendered = digest.render_markdown()
    assert "prefers" not in rendered.lower()
    assert "dark mode" not in rendered.lower()
    assert "apple" not in rendered.lower()


def test_direct_extract_open_domain_facts_strips_hypothetical_markers() -> None:
    """Direct calls to extract_open_domain_facts strip leading hypothetical triggers and tag is_hypothetical."""
    res1 = extract_open_domain_facts(
        "Suppose Alice prefers dark mode.", speaker_role="user"
    )
    assert len(res1.assertions) == 1
    a1 = res1.assertions[0]
    assert a1.subject == "Alice"
    assert a1.predicate == "prefers"
    assert a1.object == "dark mode"
    assert a1.qualifiers.get("is_hypothetical") is True
    assert a1.scope.get("is_hypothetical") is True

    res2 = extract_open_domain_facts(
        "Hypothetically I work at Apple.", speaker_role="user"
    )
    assert len(res2.assertions) == 1
    a2 = res2.assertions[0]
    assert a2.subject == "user"
    assert a2.predicate == "work_at"
    assert a2.object == "Apple"
    assert a2.qualifiers.get("is_hypothetical") is True
    assert a2.scope.get("is_hypothetical") is True


def test_mixed_real_and_hypothetical_open_domain_statements() -> None:
    """Real user statements are retained in the digest while hypothetical ones are excluded."""
    text = "user: Alice prefers dark mode. Suppose Bob likes coffee."
    facts = extract_episodic_facts(text, speaker_role="user")

    digest = build_episodic_user_digest(facts)
    current_facts = [f for f in digest.facts if f.is_current]
    assert len(current_facts) == 1
    assert current_facts[0].subject == "Alice"
    assert current_facts[0].predicate == "prefers"
    assert current_facts[0].value == "dark mode"

    rendered = digest.render_markdown()
    assert (
        "prefers: dark mode" in rendered.lower()
        or "dark mode [current]" in rendered.lower()
    )
    assert "bob" not in rendered.lower()
    assert "coffee" not in rendered.lower()


@pytest.mark.parametrize(
    "text",
    [
        "Mnemosyne is a memory.",
        "Python is a language.",
        "Python was a language.",
        "The project is a tool.",
        "A server is a program.",
        "My cat is a pet.",
        "Memory is a concept.",
        "Mnemosyne is Mnemosyne.",
        "Python is python.",
        "A test is a test.",
        "The system is a system.",
        "The backend is the backend.",
        "Our service is a service.",
        "Mnemosyne is a type of memory.",
        "The project is a simple tool.",
        "I am a user.",
        "I am a person.",
        "Atlas is something.",
        "Agents are programs.",
        "Databases are systems.",
        "Modules are tools.",
        "The tests are simple tests.",
        "The modules are basic utilities.",
        "The libraries are standard libraries.",
        "The services are things.",
        "Our services are basic services.",
        "The memory is memories.",
        "The entity is entities.",
        "The boxes are a box.",
        "Mnemosyne has been a memory.",
        "The service will be a service.",
        "The backend is a basic kind of system.",
        "The database is a simple kind of memory.",
        "The cache is caches.",
        "The caches are a cache.",
        "The niche is niches.",
        "The API is APIs.",
        "APIs are an API.",
        "The CLI is CLIs.",
        "The URI is URIs.",
        "The bus is buses.",
        "The buses are a bus.",
        "The library is a very simple library.",
        "The backend is a really basic system.",
        "The module is a simple generic tool.",
        "The modules are simple generic tools.",
        "Mnemosyne is just a memory.",
        "The backend is a really basic kind of system.",
        "The CLI has been a simple CLI.",
        "The CLI is a simple CLI.",
        "The API is a basic API.",
        "The backend is a simple backend.",
        "The cache is a basic cache.",
        "The node is basically a simple node.",
        "My backend is a simple backend.",
        "The backend is kind of a system.",
        "The alias is aliases.",
        "The status is statuses.",
        "The id is ids.",
        "The schema is schemas.",
        "The basis is bases.",
        "The base is bases.",
        "The axis is axes.",
        "The analysis is analyses.",
        "The thesis is theses.",
        "The crisis is crises.",
        "The index is indices.",
        "The matrix is matrices.",
        "The OS is OSes.",
        "The CLI is still a CLI.",
        "The CLI is still a simple CLI.",
        "The backend is still a kind of system.",
        "The backend is a kind of simple system.",
        "The quiz is quizzes.",
        "The phenomenon is phenomena.",
        "The criterion is criteria.",
        "Mnemosyne is types of memory.",
        "The CLI has always been a CLI.",
        "Mnemosyne has always been a memory.",
        "The CLI is always a CLI.",
    ],
)
def test_trivial_copular_tautologies_are_filtered(text: str) -> None:
    open_res = extract_open_domain_facts(text)
    assert open_res.assertions == []
    assert open_res.relations == []

    episodic_res = extract_episodic_facts(text)
    assert episodic_res.assertions == []
    assert episodic_res.relations == []


@pytest.mark.parametrize(
    ("text", "expected_triple"),
    [
        ("Pepper is a Beagle.", ("Pepper", "is", "a Beagle")),
        ("The backend is PostgreSQL 16.", ("backend", "is", "PostgreSQL 16")),
        ("The primary database is PostgreSQL 16.", ("primary database", "is", "PostgreSQL 16")),
        ("Alice is a staff engineer at Stripe.", ("Alice", "is", "a staff engineer at Stripe")),
        ("My dog is a golden retriever.", ("user", "dog", "a golden retriever")),
        ("My laptop is a MacBook Pro.", ("user", "laptop", "a MacBook Pro")),
        ("The service port is 8080.", ("service port", "is", "8080")),
        ("Our API is RESTful.", ("user", "api", "RESTful")),
        ("I am a software engineer.", ("user", "is_a", "software engineer")),
        ("Alice prefers dark mode.", ("Alice", "prefers", "dark mode")),
        ("We deployed the payment service on Kubernetes.", ("user", "deployed", "the payment service on Kubernetes")),
        ("I am allergic to shellfish.", ("user", "allergic_to", "shellfish")),
        ("The cache is Redis 7.2.", ("cache", "is", "Redis 7.2")),
        ("The memory engine is SQLite 3.45.", ("memory engine", "is", "SQLite 3.45")),
        ("The backend uses Python 3.12.", ("backend", "uses", "Python 3.12")),
        ("The endpoint is api.example.com.", ("endpoint", "is", "api.example.com")),
        ("The config file is settings.yaml.", ("config file", "is", "settings.yaml")),
        ("Alice works at v2.0 Labs.", ("Alice", "works_at", "v2.0 Labs")),
        ("Redis 7.2 is the cache.", ("Redis 7.2", "is", "the cache")),
        ("The new primary cache server is Redis.", ("new primary cache server", "is", "Redis")),
        ("The new primary cache server is Redis 7.2.", ("new primary cache server", "is", "Redis 7.2")),
        ("The new primary database engine is PostgreSQL 16.", ("new primary database engine", "is", "PostgreSQL 16")),
        ("Our workers are Python processes.", ("user", "workers", "Python processes")),
        ("The servers are Ubuntu 24.04 nodes.", ("servers", "are", "Ubuntu 24.04 nodes")),
        ("The endpoints are read-only.", ("endpoints", "are", "read-only")),
        ("The timeouts are 30 seconds.", ("timeouts", "are", "30 seconds")),
        ("Alice and Bob are staff engineers.", ("Alice and Bob", "are", "staff engineers")),
        ("The backend has been PostgreSQL 16.", ("backend", "has_been", "PostgreSQL 16")),
        ("The cache had been Redis 6.2.", ("cache", "had_been", "Redis 6.2")),
        ("The services have been stable.", ("services", "have_been", "stable")),
        ("The backend has used PostgreSQL 16.", ("backend", "has_used", "PostgreSQL 16")),
        ("The service will use Redis 7.2.", ("service", "will_use", "Redis 7.2")),
        ("The backend does not use SQLite.", ("backend", "does_not_use", "SQLite")),
        ("The test can run locally.", ("test", "can_run", "locally")),
        ("The workers have used Python 3.12.", ("workers", "have_used", "Python 3.12")),
        ("The system should support UTF-8.", ("system", "should_support", "UTF-8")),
        ("A user might prefer dark mode.", ("user", "might_prefer", "dark mode")),
        ("The service will not be a toy.", ("service", "will_not_be", "a toy")),
        ("The runs and retries are logged.", ("runs and retries", "are", "logged")),
        ("The basis is Redis.", ("basis", "is", "Redis")),
        ("The analysis is incomplete.", ("analysis", "is", "incomplete")),
        ("The test is a regression test.", ("test", "is", "a regression test")),
        ("The system is a distributed system.", ("system", "is", "a distributed system")),
        ("The cache is a fast Redis cache.", ("cache", "is", "a fast Redis cache")),
        ("The modules are very simple.", ("modules", "are", "very simple")),
        ("The backend is kind of slow.", ("backend", "is", "kind of slow")),
        ("The backend is kind of a PostgreSQL database.", ("backend", "is", "kind of a PostgreSQL database")),
        ("The backend uses PostgreSQL 16 and Redis 7.2.", ("backend", "uses", "PostgreSQL 16 and Redis 7.2")),
        ("The backend uses PostgreSQL and Redis.", ("backend", "uses", "PostgreSQL and Redis")),
        ("The service supports HTTP and gRPC.", ("service", "supports", "HTTP and gRPC")),
        ("The pipeline runs pytest and ruff.", ("pipeline", "runs", "pytest and ruff")),
        ("My team uses Python and Rust.", ("team", "uses", "Python and Rust")),
        ("The cache stores keys and values.", ("cache", "stores", "keys and values")),
        ("The server hosts Alice and Bob.", ("server", "hosts", "Alice and Bob")),
        ("The backend uses the cache.", ("backend", "uses", "the cache")),
        ("The backend uses this library.", ("backend", "uses", "this library")),
        ("The backend uses our cluster.", ("backend", "uses", "our cluster")),
        ("The service runs with Redis.", ("service", "runs_with", "Redis")),
        ("The service runs for hours.", ("service", "runs_for", "hours")),
        ("The server reads data from Postgres.", ("server", "reads", "data from Postgres")),
        ("The cache stores only strings.", ("cache", "stores", "only strings")),
        ("The app runs very fast.", ("app", "runs", "very fast")),
        ("The worker writes logs into S3.", ("worker", "writes", "logs into S3")),
        ("The backend handles errors after retries.", ("backend", "handles", "errors after retries")),
        ("The client connects with TLS.", ("client", "connects_with", "TLS")),
        ("The script runs there daily.", ("script", "runs", "there daily")),
        ("The service handles transient HTTP errors.", ("service", "handles", "transient HTTP errors")),
        ("The worker processes incoming batch jobs.", ("worker", "processes", "incoming batch jobs")),
        ("The cache stores serialized JSON payloads.", ("cache", "stores", "serialized JSON payloads")),
        ("The database holds active user sessions.", ("database", "holds", "active user sessions")),
        ("The server handles concurrent client requests.", ("server", "handles", "concurrent client requests")),
        ("The module exports helper utility functions.", ("module", "exports", "helper utility functions")),
        ("The backend uses fast Redis caching.", ("backend", "uses", "fast Redis caching")),
        ("The backend uses fast local caching.", ("backend", "uses", "fast local caching")),
        ("The system supports multiple storage engines.", ("system", "supports", "multiple storage engines")),
        ("Our service tracks daily active users.", ("service", "tracks", "daily active users")),
        ("My script parses raw log files.", ("script", "parses", "raw log files")),
        ("The API returns JSON over HTTP.", ("API", "returns", "JSON over HTTP")),
        ("The worker processes jobs in background.", ("worker", "processes", "jobs in background")),
        ("The worker processes handle jobs.", ("worker processes", "handle", "jobs")),
        ("The test runner runs tests.", ("test runner", "runs", "tests")),
        ("The test runs pass locally.", ("test runs", "pass", "locally")),
        ("The cache server stores keys.", ("cache server", "stores", "keys")),
        ("The server cache stores keys.", ("server cache", "stores", "keys")),
        ("The audit log shows errors.", ("audit log", "shows", "errors")),
        ("The server logs show errors.", ("server logs", "show", "errors")),
        ("The server logs every request.", ("server", "logs", "every request")),
        ("The updated config file uses YAML.", ("updated config file", "uses", "YAML")),
        ("The cached API responses use JSON.", ("cached API responses", "use", "JSON")),
        ("The newly added tests pass locally.", ("newly added tests", "pass", "locally")),
        ("The new primary cache server uses PostgreSQL 16.", ("new primary cache server", "uses", "PostgreSQL 16")),
        ("The server has fast caching.", ("server", "has", "fast caching")),
        ("Alice has fast caching.", ("Alice", "has", "fast caching")),
        ("The server cached old logs.", ("server", "cached", "old logs")),
        ("The script read the config file.", ("script", "read", "the config file")),
        ("The cache hit rate is high.", ("cache hit rate", "is", "high")),
        ("The workers open files.", ("workers", "open", "files")),
        ("The config files use YAML.", ("config files", "use", "YAML")),
        ("The work queues hold jobs.", ("work queues", "hold", "jobs")),
        ("The service queues batch jobs.", ("service", "queues", "batch jobs")),
        ("The service endpoints in prod return JSON.", ("service endpoints in prod", "return", "JSON")),
        ("The backend uses Python and Go tools daily.", ("backend", "uses", "Python and Go tools daily")),
        ("We support Python and Go modules that work.", ("user", "support", "Python and Go modules that work")),
        ("The backend uses Redis and Memcached servers locally.", ("backend", "uses", "Redis and Memcached servers locally")),
        ("I bought a laptop and a new updated monitor.", ("user", "bought", "a laptop and a new updated monitor")),
        ("We found a bug and a known fixed issue.", ("user", "found", "a bug and a known fixed issue")),
        ("We deployed a new API and a legacy cached endpoint.", ("user", "deployed", "a new API and a legacy cached endpoint")),
        ("Mnemosyne is a type of episodic memory.", ("Mnemosyne", "is", "a type of episodic memory")),
        ("Postgres is a kind of relational database.", ("Postgres", "is", "a kind of relational database")),
        ("Rust is a kind of systems language.", ("Rust", "is", "a kind of systems language")),
        ("Redis is a type of in-memory database.", ("Redis", "is", "a type of in-memory database")),
        ("Kafka is a kind of streaming platform.", ("Kafka", "is", "a kind of streaming platform")),
        ("FastAPI is a type of web framework.", ("FastAPI", "is", "a type of web framework")),
        ("The backend is still PostgreSQL 16.", ("backend", "is", "still PostgreSQL 16")),
        ("The backend is still a distributed system.", ("backend", "is", "still a distributed system")),
        ("The service runs on port 8080 and handles gRPC.", ("service", "runs_on", "port 8080 and handles gRPC")),
        ("The service logs to stdout and uses JSON.", ("service", "logs_to", "stdout and uses JSON")),
        ("The worker checks for errors and sends alerts.", ("worker", "checks_for", "errors and sends alerts")),
        ("The server logs and the cache metrics are noisy.", ("server logs and the cache metrics", "are", "noisy")),
        ("The unit tests in CI and the integration tests are logged.", ("unit tests in CI and the integration tests", "are", "logged")),
        ("The sessions cache uses Redis.", ("sessions cache", "uses", "Redis")),
        ("The jobs queue uses Redis.", ("jobs queue", "uses", "Redis")),
        ("The packages update broke CI.", ("packages update", "broke", "CI")),
        ("The permissions check failed today.", ("permissions check", "failed", "today")),
        ("The permissions check runs in CI.", ("permissions check", "runs_in", "CI")),
        ("The permissions check logs errors.", ("permissions check", "logs", "errors")),
        ("The events log stores audit trails.", ("events log", "stores", "audit trails")),
        ("The requests limit blocks abuse.", ("requests limit", "blocks", "abuse")),
        ("The sessions cache in prod uses Redis.", ("sessions cache in prod", "uses", "Redis")),
        ("The workers cache old keys.", ("workers", "cache", "old keys")),
        ("The workers run tests in CI.", ("workers", "run", "tests in CI")),
        ("The backend for the app uses PostgreSQL.", ("backend for the app", "uses", "PostgreSQL")),
        ("The backend for the workers uses Python.", ("backend for the workers", "uses", "Python")),
        ("The service in the cluster runs on port 8080.", ("service in the cluster", "runs_on", "port 8080")),
        ("The cache in the gateway stores tokens.", ("cache in the gateway", "stores", "tokens")),
        ("The backends of the app use PostgreSQL.", ("backends of the app", "use", "PostgreSQL")),
        ("The newly distributed cache held sessions.", ("newly distributed cache", "held", "sessions")),
        ("The test set in prod crashed yesterday.", ("test set in prod", "crashed", "yesterday")),
        ("The caches store serialized JSON payloads.", ("caches", "store", "serialized JSON payloads")),
        ("The user fixed the old cached build.", ("user", "fixed", "the old cached build")),
        ("The user reset the cached keys.", ("user", "reset", "the cached keys")),
        ("The server logs updated Redis.", ("server logs", "updated", "Redis")),
        ("The APIs use REST.", ("APIs", "use", "REST")),
        ("The schemas define tables.", ("schemas", "define", "tables")),
        ("The replicas sync state.", ("replicas", "sync", "state")),
        ("The repos host code.", ("repos", "host", "code")),
        ("The server logs report errors.", ("server logs", "report", "errors")),
        ("The API tokens expire daily.", ("API tokens", "expire", "daily")),
        ("The caches evict old keys.", ("caches", "evict", "old keys")),
        ("The wide lens adapter fits Canon.", ("wide lens adapter", "fits", "Canon")),
        ("The SLOs track uptime.", ("SLOs", "track", "uptime")),
        ("The CRDs define resources.", ("CRDs", "define", "resources")),
        ("I have a server and a user supplied config.", ("user", "have", "a server and a user supplied config")),
        ("We added a cache and a persistent encrypted storage.", ("user", "added", "a cache and a persistent encrypted storage")),
        ("We added a cache and a dedicated shared cache.", ("user", "added", "a cache and a dedicated shared cache")),
        ("The backend uses Redis and Memcached caches in prod.", ("backend", "uses", "Redis and Memcached caches in prod")),
        ("We run pytest and Jest tests in CI.", ("user", "run", "pytest and Jest tests in CI")),
        ("The workers process jobs.", ("workers", "process", "jobs")),
        ("The workers dispatch events.", ("workers", "dispatch", "events")),
        ("The scripts push artifacts.", ("scripts", "push", "artifacts")),
        ("The rules apply policies.", ("rules", "apply", "policies")),
        ("The workers copy files.", ("workers", "copy", "files")),
        ("The servers reply quickly.", ("servers", "reply", "quickly")),
        ("The teams branch repos.", ("teams", "branch", "repos")),
        ("The scripts commit changes.", ("scripts", "commit", "changes")),
        ("The handlers modify headers.", ("handlers", "modify", "headers")),
        ("The monitors notify engineers.", ("monitors", "notify", "engineers")),
        ("The schemas specify constraints.", ("schemas", "specify", "constraints")),
        ("The unit tests cover auth.", ("unit tests", "cover", "auth")),
        ("The server logs record events.", ("server logs", "record", "events")),
        ("The test runs measure latency.", ("test runs", "measure", "latency")),
        ("The caches retain tokens.", ("caches", "retain", "tokens")),
        ("The pipelines follow conventions.", ("pipelines", "follow", "conventions")),
        ("The workers share locks.", ("workers", "share", "locks")),
        ("The services employ retries.", ("services", "employ", "retries")),
        ("The workers drain RabbitMQ queues.", ("workers", "drain", "RabbitMQ queues")),
        ("The audit trails in S3 preserve compliance.", ("audit trails in S3", "preserve", "compliance")),
        ("The queues buffer incoming webhooks.", ("queues", "buffer", "incoming webhooks")),
        ("The SaaS uses Stripe.", ("SaaS", "uses", "Stripe")),
        ("The NixOS uses systemd.", ("NixOS", "uses", "systemd")),
        ("The PaaS runs containers.", ("PaaS", "runs", "containers")),
        ("The DDoS hit production.", ("DDoS", "hit", "production")),
        ("The Keras model uses TensorFlow.", ("Keras model", "uses", "TensorFlow")),
        ("The Windows server uses IIS.", ("Windows server", "uses", "IIS")),
        ("The OSes support IPv6.", ("OSes", "support", "IPv6")),
        ("The user updated the test config.", ("user", "updated", "the test config")),
        ("The user updated the log format.", ("user", "updated", "the log format")),
        ("The user fixed the route table.", ("user", "fixed", "the route table")),
        ("The service cached the query plan.", ("service", "cached", "the query plan")),
        ("The user updated test configs.", ("user", "updated", "test configs")),
        ("The legacy dedicated PostgreSQL server crashed yesterday.", ("legacy dedicated PostgreSQL server", "crashed", "yesterday")),
        ("The team deployed new signed packages.", ("team", "deployed", "new signed packages")),
        ("The backend returned raw parsed JSON.", ("backend", "returned", "raw parsed JSON")),
        ("The service exported compressed metrics.", ("service", "exported", "compressed metrics")),
        ("The cache stores compressed JSON payloads.", ("cache", "stores", "compressed JSON payloads")),
        ("The cache stores parsed JSON.", ("cache", "stores", "parsed JSON")),
        ("The workers cache signed packages.", ("workers", "cache", "signed packages")),
        ("The service updates signed packages.", ("service", "updates", "signed packages")),
        ("The newly distributed cache reset sessions.", ("newly distributed cache", "reset", "sessions")),
        ("The test set in prod cost $50.", ("test set in prod", "cost", "$50")),
        ("The harness tests cached responses.", ("harness", "tests", "cached responses")),
        ("The service for the users updates test fixtures.", ("service for the users", "updates", "test fixtures")),
        ("The service updates test fixtures.", ("service", "updates", "test fixtures")),
        ("The user builds test fixtures.", ("user", "builds", "test fixtures")),
        ("The service runs test suites.", ("service", "runs", "test suites")),
        ("The worker checks log files.", ("worker", "checks", "log files")),
        ("The cache stores query plans.", ("cache", "stores", "query plans")),
        ("The router maps route tables.", ("router", "maps", "route tables")),
        ("The service fixes build errors.", ("service", "fixes", "build errors")),
        ("The unit tests in CI and the integration tests passed yesterday.", ("unit tests in CI and the integration tests", "passed", "yesterday")),
        ("The unit tests in CI and the integration tests failed yesterday.", ("unit tests in CI and the integration tests", "failed", "yesterday")),
        ("The server logs and the cache metrics grew fast.", ("server logs and the cache metrics", "grew", "fast")),
        ("The backend and the frontend use TypeScript.", ("backend and the frontend", "use", "TypeScript")),
        ("The service in the cluster and the gateway in prod use TLS.", ("service in the cluster and the gateway in prod", "use", "TLS")),
        ("I bought a laptop and a newly built workstation.", ("user", "bought", "a laptop and a newly built workstation")),
        ("I have a server and a custom built router.", ("user", "have", "a server and a custom built router")),
        ("The server process and the worker thread are active.", ("server process and the worker thread", "are", "active")),
        ("The memory buffer and the cache are fast.", ("memory buffer and the cache", "are", "fast")),
        ("Mnemosyne is types of episodic memory.", ("Mnemosyne", "is", "types of episodic memory")),
        ("The backend has always been PostgreSQL 16.", ("backend", "has_always_been", "PostgreSQL 16")),
        ("The server has only 4GB RAM.", ("server", "has", "only 4GB RAM")),
    ],
)
def test_genuine_copular_and_attribute_assertions_preserved(
    text: str, expected_triple: tuple[str, str, str]
) -> None:
    open_res = extract_open_domain_facts(text)
    triples = [(a.subject, a.predicate, a.object) for a in open_res.assertions]
    assert expected_triple in triples

    episodic_res = extract_episodic_facts(text)
    ep_triples = [(a.subject, a.predicate, a.object) for a in episodic_res.assertions]
    assert expected_triple in ep_triples
    assert ("user", "has_pet", "is") not in ep_triples


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Mnemosyne is a memory and the backend is PostgreSQL 16.",
            [("backend", "is", "PostgreSQL 16")],
        ),
        (
            "I like tea and coffee and the cache is Redis 7.2.",
            [("user", "like", "tea and coffee"), ("cache", "is", "Redis 7.2")],
        ),
        (
            "I like apples and oranges and the backend is PostgreSQL 16.",
            [("user", "like", "apples and oranges"), ("backend", "is", "PostgreSQL 16")],
        ),
        (
            "Alice is tall and thin and Bob is short.",
            [("Alice", "is", "tall and thin"), ("Bob", "is", "short")],
        ),
        (
            "The cache is fast and reliable and the backend is PostgreSQL 16.",
            [("cache", "is", "fast and reliable"), ("backend", "is", "PostgreSQL 16")],
        ),
        (
            "Mnemosyne is a memory and a tool and the backend is PostgreSQL 16.",
            [("backend", "is", "PostgreSQL 16")],
        ),
        (
            "Mnemosyne is a memory and the backend uses PostgreSQL 16.",
            [("backend", "uses", "PostgreSQL 16")],
        ),
        (
            "Mnemosyne is a memory and Alice prefers dark mode.",
            [("Alice", "prefers", "dark mode")],
        ),
        (
            "Mnemosyne is a memory and Alice built the API.",
            [("Alice", "built", "the API")],
        ),
        (
            "Mnemosyne is a memory and the backend has been PostgreSQL 16.",
            [("backend", "has_been", "PostgreSQL 16")],
        ),
        (
            "Mnemosyne is a memory and the tests pass locally.",
            [("tests", "pass", "locally")],
        ),
        (
            "Mnemosyne is a memory and the logs show errors.",
            [("logs", "show", "errors")],
        ),
        (
            "Mnemosyne is a memory and the endpoints emit JSON.",
            [("endpoints", "emit", "JSON")],
        ),
        (
            "Mnemosyne is a memory and the cache sits in memory.",
            [("cache", "sits_in", "memory")],
        ),
        (
            "Mnemosyne is a memory and the service listens on port 8080.",
            [("service", "listens_on", "port 8080")],
        ),
        (
            "Mnemosyne is a memory and the client connects to Redis.",
            [("client", "connects_to", "Redis")],
        ),
        (
            "Mnemosyne is a memory and Alice commutes to Berlin.",
            [("Alice", "commutes_to", "Berlin")],
        ),
        (
            "Mnemosyne is a memory and Alice caught the bug.",
            [("Alice", "caught", "the bug")],
        ),
        (
            "Mnemosyne is a memory and the server logs show errors.",
            [("server logs", "show", "errors")],
        ),
        (
            "The kernel is Linux and it uses eBPF.",
            [("kernel", "is", "Linux")],
        ),
        (
            "I bought a laptop and it works.",
            [("user", "bought", "a laptop")],
        ),
        (
            "Mnemosyne is a memory and it uses SQLite.",
            [],
        ),
        (
            "The service runs on port 8080 and it handles gRPC.",
            [("service", "runs_on", "port 8080")],
        ),
        (
            "The APIs use REST and the CLIs use Python.",
            [("APIs", "use", "REST"), ("CLIs", "use", "Python")],
        ),
        (
            "Mnemosyne is a memory and Bob runs in marathons.",
            [("Bob", "runs_in", "marathons")],
        ),
        (
            "Mnemosyne is a memory and Alice logs into prod.",
            [("Alice", "logs_into", "prod")],
        ),
        (
            "Mnemosyne is a memory and Bob tests in production.",
            [("Bob", "tests_in", "production")],
        ),
        (
            "Mnemosyne is a memory and the server crashed.",
            [],
        ),
        (
            "Mnemosyne is a memory and the tests passed.",
            [],
        ),
        (
            "Mnemosyne is a memory and the server crashed today.",
            [("server", "crashed", "today")],
        ),
        (
            "The system uses Redis and Alice logs into prod.",
            [("system", "uses", "Redis"), ("Alice", "logs_into", "prod")],
        ),
        (
            "The API uses JSON and the harness tests cached responses.",
            [("API", "uses", "JSON"), ("harness", "tests", "cached responses")],
        ),
        (
            "Mnemosyne is a memory and the service updates test fixtures.",
            [("service", "updates", "test fixtures")],
        ),
        (
            "The service runs on port 8080 and Alice fixed gRPC.",
            [("service", "runs_on", "port 8080"), ("Alice", "fixed", "gRPC")],
        ),
        (
            "The service runs on port 8080 and the servers use TLS.",
            [("service", "runs_on", "port 8080"), ("servers", "use", "TLS")],
        ),
        (
            "Alice uses Redis and Bob runs in marathons.",
            [("Alice", "uses", "Redis"), ("Bob", "runs_in", "marathons")],
        ),
        (
            "Alice likes Python and Bob tests in production.",
            [("Alice", "likes", "Python"), ("Bob", "tests_in", "production")],
        ),
        (
            "Mnemosyne is a memory and the tests pass.",
            [],
        ),
        (
            "Zephyr is a tool and the workers drain RabbitMQ queues.",
            [("workers", "drain", "RabbitMQ queues")],
        ),
        (
            "The tests pass and the API is fast.",
            [("API", "is", "fast")],
        ),
    ],
)
def test_coordinated_mixed_copular_clause_drops_only_tautology(
    text: str, expected: list[tuple[str, str, str]]
) -> None:
    open_res = extract_open_domain_facts(text)
    assert [(a.subject, a.predicate, a.object) for a in open_res.assertions] == expected
    episodic_res = extract_episodic_facts(text)
    assert [(a.subject, a.predicate, a.object) for a in episodic_res.assertions] == expected


def test_coordinated_pet_object_np_does_not_emit_spurious_cat_named_clause() -> None:
    text = "I have a dog named Pepper and a cat named Miso."
    open_triples = [(a.subject, a.predicate, a.object) for a in extract_open_domain_facts(text).assertions]
    episodic_triples = [(a.subject, a.predicate, a.object) for a in extract_episodic_facts(text).assertions]
    assert ("cat", "named", "Miso") not in open_triples
    assert ("cat", "named", "Miso") not in episodic_triples
    assert ("user", "has_pet", "Pepper") in episodic_triples


def test_coordinated_copula_does_not_swallow_subject() -> None:
    for text in (
        "The backend is PostgreSQL and is fast.",
        "The server is old and is noisy.",
    ):
        open_res = extract_open_domain_facts(text)
        assert len(open_res.assertions) == 1
        assert "and" not in open_res.assertions[0].subject
        episodic_res = extract_episodic_facts(text)
        assert len(episodic_res.assertions) == 1
        assert "and" not in episodic_res.assertions[0].subject


@pytest.mark.parametrize(
    "text",
    [
        "The permissions check failed.",
        "The tests run failed.",
        "The endpoints test passed.",
        "The test set in prod crashed.",
        "The old cached entries expired.",
        "The new updated service crashed.",
        "The newly added feature worked.",
        "The test runs and retries failed.",
        "The newly added tests in CI and the legacy cached fixtures passed.",
        "The old cached logs in S3 and the new compressed metrics failed.",
        "The service crashes and the workers restart.",
        "The worker restarts and the queue drains.",
        "The tests pass and the clients reconnect.",
    ],
)
def test_zero_object_clauses_do_not_corrupt_into_spurious_svo_triples(text: str) -> None:
    open_res = extract_open_domain_facts(text)
    episodic_res = extract_episodic_facts(text)
    assert open_res.assertions == []
    assert open_res.relations == []
    assert episodic_res.assertions == []
    assert episodic_res.relations == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The services access Redis.", [("services", "access", "Redis")]),
        ("The requests bypass auth.", [("requests", "bypass", "auth")]),
        ("The packets cross boundaries.", [("packets", "cross", "boundaries")]),
        ("The workers reload configs.", [("workers", "reload", "configs")]),
        ("The jobs purge caches.", [("jobs", "purge", "caches")]),
        ("The clients reconnect quickly.", [("clients", "reconnect", "quickly")]),
        ("The MacBooks use M3.", [("MacBooks", "use", "M3")]),
        ("The ThinkPads run Linux.", [("ThinkPads", "run", "Linux")]),
        ("The GitHub Actions run tests.", [("GitHub Actions", "run", "tests")]),
        ("The Kubernetes Operators manage pods.", [("Kubernetes Operators", "manage", "pods")]),
        ("The Kubernetes Pods run containers.", [("Kubernetes Pods", "run", "containers")]),
        ("The Docker Containers expose ports.", [("Docker Containers", "expose", "ports")]),
        ("The GitHub Runners execute jobs.", [("GitHub Runners", "execute", "jobs")]),
        ("The AWS Lambdas process events.", [("AWS Lambdas", "process", "events")]),
        ("The GitOps uses ArgoCD.", [("GitOps", "uses", "ArgoCD")]),
        ("The Lucas uses Python.", [("Lucas", "uses", "Python")]),
        ("The automated optical sensors captured crisp spectra.", [("automated optical sensors", "captured", "crisp spectra")]),
        ("The automated optical sensors detect crisp spectra.", [("automated optical sensors", "detect", "crisp spectra")]),
        ("The telemetry nodes in LEO and the ground stations passed calibration.", [("telemetry nodes in LEO and the ground stations", "passed", "calibration")]),
        ("The cryo pumps in lab B and the vacuum valves operated smoothly.", [("cryo pumps in lab B and the vacuum valves", "operated", "smoothly")]),
        ("The pressure sensors in tank A and the relief valves opened automatically.", [("pressure sensors in tank A and the relief valves", "opened", "automatically")]),
        ("The cryo pumps in lab B and Chamber 2 operated smoothly.", [("cryo pumps in lab B and Chamber 2", "operated", "smoothly")]),
        ("The solar panels on the roof and the battery packs store energy.", [("solar panels on the roof and the battery packs", "store", "energy")]),
        ("The unit tests failed integration checks.", [("unit tests", "failed", "integration checks")]),
        ("The legacy sharded Postgres cluster dropped packets.", [("legacy sharded Postgres cluster", "dropped", "packets")]),
        ("The cloud hosted Redis cluster dropped connections.", [("cloud hosted Redis cluster", "dropped", "connections")]),
        ("The newly sharded Postgres cluster dropped packets.", [("newly sharded Postgres cluster", "dropped", "packets")]),
        ("The newly provisioned Redis cluster dropped connections.", [("newly provisioned Redis cluster", "dropped", "connections")]),
        ("The worker processed batch encrypted CSV.", [("worker", "processed", "batch encrypted CSV")]),
        ("The pipeline exported machine generated CSV.", [("pipeline", "exported", "machine generated CSV")]),
        ("The cached config file used JSON.", [("cached config file", "used", "JSON")]),
        ("The cloud hosted service used JSON.", [("cloud hosted service", "used", "JSON")]),
        ("The API fails and the workers retry jobs.", [("workers", "retry", "jobs")]),
        ("The tests pass and the clients reconnect quickly.", [("clients", "reconnect", "quickly")]),
        ("The test runs and retries failed yesterday.", [("test runs and retries", "failed", "yesterday")]),
        ("The test runs and retries failed in CI.", [("test runs and retries", "failed_in", "CI")]),
        ("The test runs and retries failed completely in CI.", [("test runs and retries", "failed", "completely in CI")]),
        ("The test runs and retries failed daily.", [("test runs and retries", "failed", "daily")]),
        ("The worker runs and retries failed jobs.", [("worker", "runs", "and retries failed jobs")]),
        ("The worker runs and retries failed nightly jobs.", [("worker", "runs", "and retries failed nightly jobs")]),
        ("The system reset script reloads configs.", [("system reset script", "reloads", "configs")]),
        ("The database reset job purges caches.", [("database reset job", "purges", "caches")]),
        ("The workers cannot access S3.", [("workers", "cannot_access", "S3")]),
        ("Alice cannot access S3.", [("Alice", "cannot_access", "S3")]),
        ("The server hasn't crashed since Monday.", [("server", "has_not_crashed", "since Monday")]),
        ("The server isn't ready yet.", [("server", "is", "not ready yet")]),
        ("The API uses JSON and the server restarts are frequent.", [("API", "uses", "JSON"), ("server restarts", "are", "frequent")]),
        # Iteration 9: "used to be" / "<verb> to be" / infinitive "to <verb>" preservation & tautology filtering
        ("My favorite color used to be blue.", [("favorite color", "used_to", "be blue")]),
        ("I used to be working as Field Botanist.", [("user", "used_to", "be working as Field Botanist")]),
        ("The backend used to be MySQL.", [("backend", "used_to", "be MySQL")]),
        ("My car used to be blue.", [("car", "used_to", "be blue")]),
        ("The server used to be in Frankfurt.", [("server", "used_to", "be in Frankfurt")]),
        ("The service used to be on Heroku.", [("service", "used_to", "be on Heroku")]),
        ("We used to be on AWS.", [("user", "used_to", "be on AWS")]),
        ("Atlas used to be slow.", [("Atlas", "used_to", "be slow")]),
        ("The service seems to be healthy.", [("service", "seems_to", "be healthy")]),
        ("The node appears to be offline.", [("node", "appears_to", "be offline")]),
        ("The workers used to use RabbitMQ.", [("workers", "used_to", "use RabbitMQ")]),
        ("The workers need to access S3.", [("workers", "need_to", "access S3")]),
        ("The team plans to migrate to Postgres.", [("team", "plans_to", "migrate to Postgres")]),
        ("Mnemosyne used to be a memory.", []),
        ("The CLI used to be a CLI.", []),
        # Iteration 10: passive / predicative participles after "used to be" / "<verb> to be"
        ("The service used to be deployed on Heroku.", [("service", "used_to", "be deployed on Heroku")]),
        ("The service used to be hosted on AWS.", [("service", "used_to", "be hosted on AWS")]),
        ("The service used to be called Atlas.", [("service", "used_to", "be called Atlas")]),
        ("The endpoint used to be disabled in prod.", [("endpoint", "used_to", "be disabled in prod")]),
        ("The cluster used to be managed by Terraform.", [("cluster", "used_to", "be managed by Terraform")]),
        ("The workers used to be deployed on Heroku.", [("workers", "used_to", "be deployed on Heroku")]),
        ("The service used to be widely used.", [("service", "used_to", "be widely used")]),
        ("The service used to be built with Bazel.", [("service", "used_to", "be built with Bazel")]),
        ("The workers used to be run on Kubernetes.", [("workers", "used_to", "be run on Kubernetes")]),
        ("The cache used to be reset every hour.", [("cache", "used_to", "be reset every hour")]),
        ("The service used to be fed by Kafka.", [("service", "used_to", "be fed by Kafka")]),
        ("The workers need to be deployed on Heroku.", [("workers", "need_to", "be deployed on Heroku")]),
        ("The service plans to be deployed on Heroku.", [("service", "plans_to", "be deployed on Heroku")]),
        ("The service actually continued to be hosted on AWS.", [("service actually", "continued_to", "be hosted on AWS")]),
        ("The service used to be deployed on Heroku and now runs on AWS.", [("service", "used_to", "be deployed on Heroku and now runs on AWS")]),
        ("The service used to be deployed on Heroku and the backend uses PostgreSQL 16.", [("service", "used_to", "be deployed on Heroku"), ("backend", "uses", "PostgreSQL 16")]),
        ("The service used to be a monolith.", [("service", "used_to", "be a monolith")]),
    ],
)
def test_iteration7_svo_morphology_coordination_and_negation(
    text: str, expected: list[tuple[str, str, str]]
) -> None:
    open_res = extract_open_domain_facts(text)
    episodic_res = extract_episodic_facts(text)
    open_triples = [(a.subject, a.predicate, a.object) for a in open_res.assertions]
    episodic_triples = [(a.subject, a.predicate, a.object) for a in episodic_res.assertions]
    assert open_triples == expected
    assert episodic_triples == expected


def test_speaker_prefixed_used_to_be_extracts_cleanly() -> None:
    ep = extract_episodic_facts("User: I used to be working as Field Botanist.")
    assert [(a.subject, a.predicate, a.object) for a in ep.assertions] == [
        ("user", "used_to", "be working as Field Botanist")
    ]


@pytest.mark.parametrize("actor, expected", [
    ("user", ["$3 on tea"]),
    ("assistant", []),
])
def test_multisentence_assistant_turn_does_not_donate_facts_to_the_user(actor, expected):
    facts = extract_episodic_facts(
        "Assistant: I live in Oslo. I paid $80 for dinner. I have 5 cats.\nUser: I paid $3 for tea.",
        speaker_role=actor,
    )
    expenses = [(a.subject, a.object) for a in facts.assertions if a.predicate == "expense"]
    assert ("assistant", "$80 on dinner") in expenses
    digest = build_episodic_user_digest(facts)
    assert [fact.value for fact in digest.facts] == expected


@pytest.mark.parametrize("actor", ["assistant", "tool", "system", "external"])
def test_author_cannot_be_overridden_by_user_labels_or_metadata(actor):
    record = Evidence("t", "u", actor, "chat", "User: I paid $75 for dinner. I live in Oslo.",
                      metadata={"speaker_role": "user"})
    facts = extract_episodic_facts(record)
    expenses = [(a.subject, a.object) for a in facts.assertions if a.predicate == "expense"]
    assert expenses == [(actor, "$75 on dinner")]
    assert not any(a.subject == "user" for a in facts.assertions)
    assert not build_episodic_user_digest(facts).facts


@pytest.mark.parametrize("speaker", ["Tool", "System", "Developer", "Observation", "Agent", "Bot", "User: Assistant"])
def test_only_user_expense_reaches_digest_or_personal_ledger(speaker):
    from mnemosyne.event_ledger import EventLedger

    text = f"{speaker}: I paid $77 for dinner.\nHuman: I paid $4 for tea."
    digest = build_episodic_user_digest(extract_episodic_facts(text))
    assert [fact.value for fact in digest.facts] == ["$4 on tea"]
    entries = EventLedger().extract_from_evidence([{"actor": "user", "cid": "c", "content": text}])
    assert len(entries) == 1 and "tea" in entries[0].quote_span
