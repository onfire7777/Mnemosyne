"""Focused regression coverage for useful, authorized foreground memory."""

import pytest

from mnemosyne.answering import AnswerReadContext
from mnemosyne.context_composer import _history_request, compose_context, is_conversational_request
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience.runtime import LearningRuntime
from mnemosyne.knowledge_maintenance import KnowledgeMaintenanceWorker, read_knowledge_context
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Assertion, Evidence
from mnemosyne.mcp_server import MnemosyneMcpServer
from mnemosyne.security import SessionIdentity, SessionTokenVerifier
from mnemosyne.sqlite_engine import SqliteEngine


def _fact(engine, text, predicate, value, *, trust=1, user="u"):
    cid = engine.append_evidence(Evidence("t", user, "user", "chat", text, trust_tier=trust,
        access_policy={"tenant": "t", "allow_principals": [user]}))
    row = Assertion("t", "Atlas", predicate, value, user_id=user, status="active", trust_tier=trust,
        source_evidence_cids=[cid], calibration={"epistemic_class": "observed_tool" if trust > 1 else "direct_user",
            "projection_kind": "project_observation" if trust > 1 else "direct_user",
            "source_spans": [{"cid": cid, "start": 0, "end": len(text), "quote": text}]})
    engine.upsert_assertion(row)
    return row


def test_operator_provenance_does_not_narrow_foreground_source_read_policy():
    engine = LocalMemoryEngine()
    engine.policy.max_trust_tier = 3
    engine.policy.learning_modes["exploration"] = "off"
    engine.policy.token_budget = 16000
    _fact(engine, "Atlas uses SQLite.", "uses", "SQLite", trust=3)
    _fact(engine, "Atlas stores durable records.", "stores", "durable records", trust=3)
    context = AnswerReadContext("t", user_id="u", role="agent", max_trust_tier=3)
    assert KnowledgeMaintenanceWorker(engine, context).run_once()["created"] == 1
    tools = MemoryTools(engine)
    packet = tools.prepare_context("t", "u", "s", "Atlas durable storage", source_trust_tier=0)
    assert len(packet["knowledge_pages"]) == 1
    assert not tools.prepare_context("t", "other", "s2", "Atlas durable storage", source_trust_tier=0).get("knowledge_pages")
    engine.policy.max_trust_tier = 0
    assert not tools.prepare_context("t", "u", "s", "Atlas durable storage", source_trust_tier=0).get("knowledge_pages")


def test_signed_reflect_reads_eligible_sources_without_laundering_authority(tmp_path):
    from tests.test_reflect import FixtureProvider, call_reflect, seed
    secret = "test-memory-read-provenance"
    server = MnemosyneMcpServer(store_path=tmp_path / "memory.json", session_secret=secret,
        require_session=True, object_store=str(tmp_path / "objects"))
    try:
        seed(server.engine, "Project Zephyr launches Friday.", trust=3)
        server.engine.policy.max_trust_tier = 3
        server.tools = MemoryTools(server.engine, grounded_provider_factory=FixtureProvider)
        token = SessionTokenVerifier(secret).sign(SessionIdentity(
            "tenant-a", "user-a", "reader", 0, session_id="s"))
        args = {"session_token": token, "question": "When does Project Zephyr launch?"}
        result = call_reflect(server, args)
        assert result["structuredContent"]["answer"] == "Friday"
        restricted = call_reflect(server, {**args, "max_trust_tier": 0})
        assert restricted["structuredContent"]["abstained"] is True
    finally:
        server.close()


def test_saved_model_keeps_legacy_read_ceiling_without_disappearing():
    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    saved = tools.mental_model_create("t", "u", "Atlas", "What does Atlas use?",
                                      source_trust_tier=0, max_trust_tier=0)
    loaded = tools.mental_model_get("t", "u", saved["model_id"], source_trust_tier=0)
    assert loaded["model_id"] == saved["model_id"]
    assert engine.get_mental_model_record("t", saved["model_id"])["scope"]["max_trust_tier"] == 0
    assert saved["model_id"] in {row["model_id"] for row in tools.mental_model_list("t", "u", source_trust_tier=0)}


def test_repeated_current_questions_do_not_crowd_grounded_answers():
    packet = {"hits": [
        {"id": "echo1", "kind": "evidence", "text": "What are the biggest remaining issues with Atlas memory?"},
        {"id": "echo2", "kind": "evidence", "text": "What are the issues with Atlas memory now?"},
        {"id": "fact", "kind": "assertion", "text": "Atlas memory requires explicit source provenance."},
    ]}
    result = compose_context("What are the biggest remaining issues with Atlas memory now?", packet, 1600)
    assert [row["id"] for row in result["packet"]["hits"]] == ["fact"]


def test_historical_questions_and_contradictory_facts_remain_distinct():
    packet = {"hits": [
        {"id": "request", "kind": "evidence", "text": "What are the Atlas storage requirements?"},
        {"id": "positive", "kind": "assertion", "text": "Atlas requires replication."},
        {"id": "negative", "kind": "assertion", "text": "Atlas does not require replication."},
    ]}
    result = compose_context("What did I ask about Atlas storage requirements?", packet, 2400)
    assert {row["id"] for row in result["packet"]["hits"]} == {"request", "positive", "negative"}


def test_native_grounded_utility_survives_final_context_composition():
    packet = {"hits": [
        {"id": "low", "kind": "assertion", "text": "Atlas uses SQLite.", "learning_utility": .8},
        {"id": "high", "kind": "assertion", "text": "Atlas requires backups.", "learning_utility": 1.2},
    ]}
    result = compose_context("Atlas", packet, 1600)
    assert [row["id"] for row in result["packet"]["hits"]] == ["high", "low"]


def test_durable_decision_and_commitment_survive_recent_fact_flood():
    engine = LocalMemoryEngine()
    _fact(engine, "Atlas chose SQLite to support offline work.", "chose", "SQLite to support offline work")
    _fact(engine, "Atlas plans a restore drill on Friday.", "plans", "a restore drill on Friday")
    for n in range(30):
        _fact(engine, f"Atlas component {n} has a recent observation.", f"component_{n}", "recent observation")
    context = AnswerReadContext("t", user_id="u", role="agent", max_trust_tier=3)
    assert KnowledgeMaintenanceWorker(engine, context, max_claims=2).run_once()["created"] == 1
    [page] = read_knowledge_context(engine, context, "Atlas")
    assert {claim["section"] for claim in page["claims"]} == {"Decisions", "Pending commitments"}
    assert "offline" in page["text"] and "Friday" in page["text"]


def test_actual_question_demand_changes_page_selection_without_becoming_fact():
    engine = LocalMemoryEngine()
    _fact(engine, "Atlas backup retention is seven days.", "backup_retention", "seven days")
    for n in range(12):
        _fact(engine, f"Atlas component {n} has a recent observation.", f"component_{n}", "recent observation")
    engine.append_evidence(Evidence("t", "u", "user", "chat", "What is Atlas backup retention?", trust_tier=1))
    context = AnswerReadContext("t", user_id="u", role="agent", max_trust_tier=3)
    assert KnowledgeMaintenanceWorker(engine, context, max_claims=2).run_once()["created"] == 1
    [page] = read_knowledge_context(engine, context, "Atlas backup retention")
    assert any(claim["predicate"] == "backup_retention" for claim in page["claims"])
    assert "What is" not in page["text"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Is Atlas running?", True),
        ("Should we use Postgres?", True),
        ("Do we use JWT?", True),
        ("Atlas backup retention?", True),
        ("How do we deploy", True),
        ("What is the port", True),
        ("Please run the tests", True),
        ("Can you inspect Atlas", True),
        ("Could you explain this.", True),
        ("Would you summarize the diff", True),
        ("Will you retry the job", True),
        ("continue", True),
        ("resume", True),
        ("proceed", True),
        ("retry", True),
        ("skip", True),
        ("verify that Postgres is running", True),
        ("verify the server is running", True),
        ("check logs", True),
        ("run pytest", True),
        ("fix the recall bug", True),
        ("debug this", True),
        ("inspect the schema", True),
        ("explain how Atlas works", True),
        ("summarize the diff", True),
        ("investigate the failure", True),
        ("analyze latency", True),
        ("trace the request", True),
        ("audit the rules", True),
        ("lint the codebase", True),
        ("refactor the helper", True),
        ("revert that commit", True),
        ("rerun the tests", True),
        ("show me the config", True),
        ("tell me the port", True),
        ("give me a summary", True),
        ("help me debug this", True),
        ("help us fix this", True),
        ("help with the deploy", True),
        ("help", True),
        ("go ahead", True),
        ("try again", True),
        ("How do we deploy? What is the port?", True),
        ("How do we deploy? Postgres is on port 5432.", False),
        ("Atlas uses SQLite. Should we migrate?", False),
        ("Please fix the bug. The port is 8080.", False),
        ("Please fully improve all those issues. Make the pixelated game character jump higher.", False),
        ("Debug logging is enabled.", False),
        ("Search latency is 10ms.", False),
        ("Test coverage is 90%.", False),
        ("Update: port is 5432.", False),
        ("Fix: latency is fixed.", False),
        ("Check constraints are enforced.", False),
        ("Audit logs are retained for 90 days.", False),
        ("Help desk is open.", False),
        ("Please always respond in JSON.", False),
        ("Please never auto-commit.", False),
        ("Please remember to use TLS.", False),
        ("Please use JSON.", False),
        ("Always run ruff before committing.", False),
        ("PostgreSQL 16 is our production database.", False),
        ("test the migration", True),
        ("list the active endpoints", True),
        ("run unit tests", True),
        ("list active endpoints", True),
        ("Can we use e.g. Redis?", True),
        ("Is Dr. Smith on call?", True),
        ("Do not use Postgres?", True),
        ("Remember to use TLS?", True),
        ("Please run ruff before we merge.", True),
        ("Check constraints prevent duplicate rows.", False),
        ("Retry policies handle transient 503 errors.", False),
        ("Audit events flow into BigQuery.", False),
        ("Trace headers propagate across microservices.", False),
        ("Lint rules forbid wildcard imports.", False),
        ("Run queues drain every 5 seconds.", False),
        ("Fix commits target the release branch.", False),
        ("Debug symbols bloat the Docker image.", False),
        ("Skip markers disable flaky tests.", False),
        ("Revert PRs restore the previous schema.", False),
        ("Summarize steps aggregate daily metrics.", False),
        ("Explain plans reveal full table scans.", False),
        ("Trace output shows port 8080.", False),
        ("Please write unit tests for new modules.", False),
        ("PostgreSQL 16 is our production database\nWhat is our backup schedule?", False),
        ("Please check the following:\n- Atlas runs on port 5432.", False),
        ("When I lived in Tokyo, I worked at Sony.", False),
        ("What we use is PostgreSQL.", False),
        ("check production logs now", True),
        ("check CI logs now", True),
        ("run unit tests locally", True),
        ("run unit tests again", True),
        ("test migration scripts carefully", True),
        ("fix broken imports please", True),
        ("list active endpoints quickly", True),
        ("audit open prs today", True),
        ("summarize recent commits again", True),
        ("inspect failed jobs immediately", True),
        ("debug memory leaks first", True),
        ("verify TLS certs now", True),
        ("fix parser bugs now", True),
        ("list active endpoints now", True),
        ("inspect server logs please", True),
        ("run integration tests twice", True),
        ("test new features thoroughly", True),
        ("check production logs for errors", True),
        ("run unit tests before deploying", True),
        ("check constraints in Postgres", True),
        ("list endpoints on staging servers now", True),
        ("check constraints in Postgres for duplicate rows", True),
        ("Please check the logs on all nodes.", True),
        ("Please run pytest for all new tests.", True),
        ("Please fix warnings in every file.", True),
        ("Check constraints in Postgres prevent duplicate rows.", False),
        ("Retry policies for HTTP clients handle transient 503 errors.", False),
        ("Audit events from production servers flow into BigQuery.", False),
        ("Trace headers across services propagate request context.", False),
        ("Debug endpoints on staging servers expose internal metrics.", False),
        ("Inspect queues for background workers hold unverified jobs.", False),
        ("Please review security rules for every PR.", False),
        ("Trace output shows locally cached entries.", False),
        ("Test coverage dropped yesterday.", False),
        ("fix bugs in the auth module", True),
        ("check constraints in the staging database now", True),
        ("list endpoints on the staging server", True),
        ("check logs in my local folder", True),
        ("run tests in the new environment", True),
        ("check logs in the prod environment", True),
        ("check logs in staging right now", True),
        ("check errors from last build again", True),
        ("run tests on python backend code", True),
        ("list endpoints that are active", True),
        ("fix broken tests that failed", True),
        ("check logs containing errors", True),
        ("list endpoints using HTTP", True),
        ("run newly added tests", True),
        ("fix recently introduced bugs", True),
        ("check user saved preferences", True),
        ("debug local cached responses", True),
        ("check CI failed jobs", True),
        ("list feature enabled flags", True),
        ("check locally stored tokens", True),
        ("verify user can login", True),
        ("list bugs reported yesterday", True),
        ("check logs stored in Postgres", True),
        ("check production logs right now", True),
        ("run unit tests this afternoon", True),
        ("fix parser bugs and retry", True),
        ("debug memory leaks using valgrind", True),
        ("test migration scripts via docker", True),
        ("check production logs and errors", True),
        ("run integration tests very quickly", True),
        ("check unit tests too often", True),
        ("check logs monthly", True),
        ("Check constraints in Postgres and MySQL prevent duplicate rows.", False),
        ("Check constraints in the primary database table prevent duplicate rows.", False),
        ("Retry policies for HTTP clients also handle transient 503 errors.", False),
        ("Check constraints on tables without indexes cause slow queries.", False),
        ("Check constraints in Postgres work.", False),
        ("Check constraints work.", False),
        ("Trace data grew over time.", False),
        ("Check engine status reports errors.", False),
        ("Check engine status works.", False),
        ("Trace output shows assembly.", False),
        ("Check script updates monthly.", False),
        ("Debug logging in prod is enabled.", False),
        ("Trace output from Postgres shows errors.", False),
        # Determiner-headed PP homographs & coordinated PPs
        ("fix bugs in the test run", True),
        ("fix bugs in the test run on staging", True),
        ("check status in the test passes", True),
        ("check status in the test runs", True),
        ("check errors in the local build", True),
        ("check errors in the last build", True),
        ("check errors in the failed build", True),
        ("check errors in the new build", True),
        ("check errors in the latest build", True),
        ("check errors in the nightly build", True),
        ("check logs in the auth flow", True),
        ("check logs in the user store", True),
        ("check logs in the CI run", True),
        ("check logs in the API cache", True),
        ("check bugs in the prod cache and staging store", True),
        ("fix bugs in the primary auth module and secondary billing flow", True),
        ("Check status in the test passes the suite.", False),
        # Pure past participles vs past/participle homographs
        ("check CI broken jobs", True),
        ("fix user written scripts", True),
        ("check team chosen tools", True),
        ("inspect system driven events", True),
        ("list user given inputs", True),
        ("check known issues", True),
        ("check previously shown errors", True),
        ("fix newly broken tests", True),
        ("Search engine found Atlas results.", False),
        ("Check script wrote logs to disk.", False),
        ("Check engine built the cache indexes.", False),
        # Pre-verbal -ly adverbs, mutate, pure/ambiguous 3sg verbs
        ("Retry policies for HTTP clients gracefully handle transient 503 errors.", False),
        ("Check constraints automatically enforce schema rules.", False),
        ("Audit logs silently record SSH logins.", False),
        ("Check script disables the cache.", False),
        ("Check script enables the cache.", False),
        ("Check script implements the protocol.", False),
        ("Check script mutates the state.", False),
        ("Check rules mutate the payload.", False),
        ("Check script documents the workflow.", False),
        ("Check counter increments the value.", False),
        ("Check counter decrements the value.", False),
        ("check user documents", True),
        ("check system documents in prod", True),
        ("check counter increments", True),
        ("run unit tests locally now", True),
        ("run unit tests locally and exit", True),
        ("run unit tests locally before deploying", True),
        # Non-alphanumeric PP tokens, backticks, this/every/frequency adverbs, proper nouns vs acronyms
        ("Audit logs in /var/log/auth.log record SSH logins.", False),
        ("Trace headers in HTTP/2 propagate context.", False),
        ("Check endpoints at https://api.example.com return JSON.", False),
        ("Check `config.yaml` stores settings.", False),
        ("Debug `api/v1` logs show errors.", False),
        ("run unit tests this weekend", True),
        ("run unit tests this quarter", True),
        ("run unit tests this session", True),
        ("Check server logs daily.", True),
        ("check logs weekly", True),
        ("check logs nightly", True),
        ("check logs hourly", True),
        ("run unit tests every morning", True),
        ("run unit tests every weekend", True),
        ("run unit tests every sprint", True),
        ("Check Postgres support for JSON.", True),
        ("Check Kubernetes cluster health.", True),
        ("Check Jenkins build status.", True),
        ("Check Windows firewall rules.", True),
        ("Check APIs return JSON payloads.", False),
        # Multi-token PP compounds, multi-word trailing adverbials, mixed punctuation, -es acronyms & new plural verbs
        ("fix bugs in the Atlas test run log", True),
        ("fix bugs in the local cache store layer", True),
        ("fix bugs in the test run script", True),
        ("check errors in CI build check job", True),
        ("check errors in the ring buffer pool", True),
        ("check errors in the batch dispatch queue", True),
        ("fix bugs in Atlas test run script", True),
        ("check logs in the user auth handler", True),
        ("check unit tests once more", True),
        ("check unit tests once again", True),
        ("check unit tests one more time", True),
        ("check unit tests tomorrow morning", True),
        ("check unit tests yesterday evening", True),
        ("run unit tests next week", True),
        ("run unit tests last month", True),
        ("run unit tests each sprint", True),
        ("Please check logs. `foo` is broken.", False),
        ("Please check logs. *Note*: Redis is down.", False),
        ("Please check logs. [INFO] Redis is down.", False),
        ("Please check Redis, etc. The cache is broken.", False),
        ("Please check Redis, etc. and restart.", True),
        ("e.g. run pytest", True),
        ("i.e. check production logs now", True),
        ("e.g. Postgres uses port 5432.", False),
        ("Check OSes support IPv6.", False),
        ("Check VCSes track commits.", False),
        ("Check SaaS limits on API calls.", True),
        ("Check NixOS cluster health.", True),
        ("Audit trails in S3 preserve compliance.", False),
        ("Check queues in RabbitMQ buffer incoming webhooks.", False),
        ("Audit events in Kafka collect trace spans.", False),
        ("Worker pools in Celery dispatch background jobs.", False),
        ("API gateways in Envoy process incoming requests.", False),
        ("Watchdogs in systemd maintain service health.", False),
        ("Clients in gRPC implement retry logic.", False),
        ("Probes in Kubernetes detect liveness failures.", False),
        ("Brokers in Redis publish event streams.", False),
        ("Consumers in Kafka subscribe to topics.", False),
        ("Monitors in Datadog notify on-call engineers.", False),
        # Iteration 7: PP compound/identifier tails, 3sg homographs, weekdays/<N> more times,
        # open-world mass/abstract declaratives, frequency adjectives & intransitive plural verbs
        ("fix bugs in the test run v2", True),
        ("fix bugs in the test run auth-flow", True),
        ("fix bugs in the test run v2 script", True),
        ("fix bugs in the test run log_v2", True),
        ("Test runners in the pipeline support v2.", False),
        ("Clients in the cluster use auth-v2.", False),
        ("Test runners in CI track cpu-usage.", False),
        ("check auth in user stores", True),
        ("check status in CI passes", True),
        ("check status in CI passes now", True),
        ("fix bug in worker holds on staging", True),
        ("check user stores", True),
        ("Test runner in CI passes all checks.", False),
        ("Audit log in S3 stores user events.", False),
        ("Test runner in CI stores output.", False),
        ("Test runners in CI store output.", False),
        ("Check scripts in prod track memory.", False),
        ("Check constraints in Postgres guard integrity.", False),
        ("Audit logs in S3 record history.", False),
        ("Test runners in the pipeline store output.", False),
        ("Check tools in the repo track code.", False),
        ("Audit rules in the gateway guard security.", False),
        ("Audit log in S3 recorded history.", False),
        ("Check scripts in prod monitor uptime.", False),
        ("Audit logs in S3 guarantee durability.", False),
        ("Test runners in CI use cache.", False),
        ("Check tools in the repo track raw output.", False),
        ("Audit logs in worker pools store cache.", False),
        ("check unit tests next Friday", True),
        ("run unit tests this Monday", True),
        ("run unit tests next Friday morning", True),
        ("run unit tests two more times", True),
        ("run unit tests three more times", True),
        ("run unit tests 2 more times", True),
        ("run unit tests a few more times", True),
        ("run unit tests several times", True),
        ("run unit tests twice more", True),
        ("Check constraints target Friday.", False),
        ("Check nightly builds pass.", False),
        ("Check daily metrics show growth.", False),
        ("Check Atlas nightly builds pass.", False),
        ("Check Atlas daily metrics show growth.", False),
        ("Test suites in CI run nightly.", False),
        ("Test suites in Atlas CI run nightly.", False),
        ("Check nightly builds.", True),
        ("Check script updates daily.", True),
        # Iteration 8: negated auxiliaries/contractions, singular runs + PP,
        # active regular -ed past verbs + PP, singular PP + store/build + cache, and succeed
        ("Audit logs cannot leak secrets.", False),
        ("Check constraints cannot fail silently.", False),
        ("Test runners cannot access production.", False),
        ("Debug logging isn't enabled in prod.", False),
        ("Debug logging isn’t enabled in prod.", False),
        ("Test coverage wasn't updated.", False),
        ("Trace headers won't cross proxies.", False),
        ("Audit trails don't expire automatically.", False),
        ("Explain plans don't execute the query.", False),
        ("Summarize jobs aren't scheduled yet.", False),
        ("Test runners can't access S3.", False),
        ("Test runners can’t access S3.", False),
        ("List endpoints shouldn't return internal IDs.", False),
        ("Check script doesn't mutate state.", False),
        ("Test runners didn't pass yesterday.", False),
        ("Retry policies wouldn't drop requests.", False),
        ("Trace headers couldn't cross proxies.", False),
        ("Audit logs weren't rotated.", False),
        ("Check engine hasn't flushed buffers.", False),
        ("Test runners haven't finished yet.", False),
        ("Audit trails hadn't been archived.", False),
        ("Check constraints mustn't be bypassed.", False),
        ("Test runners shan't access prod.", False),
        ("check logs that don't have timestamps", True),
        ("check if the test doesn't pass", True),
        ("Test runner runs on Linux.", False),
        ("Debug server runs in prod.", False),
        ("Audit worker runs on cron.", False),
        ("Trace collector runs in Docker.", False),
        ("Lint hook runs before commit.", False),
        ("Test suite runs in 5 seconds.", False),
        ("Test suite v2 runs on Linux.", False),
        ("Check script runs on port 8080.", False),
        ("check test runs", True),
        ("check status in CI runs", True),
        ("fix bugs in the test runs", True),
        ("Debug server listened on port 9090.", False),
        ("Test runner connected to Redis.", False),
        ("Audit log rotated at midnight.", False),
        ("Test suite completed in 5s.", False),
        ("Debug servers connected to Redis.", False),
        ("Audit logs rotated at midnight.", False),
        ("Test suites completed in 5s.", False),
        ("check jobs queued in Redis", True),
        ("list endpoints exposed in prod", True),
        ("Audit logs in S3 store cache.", False),
        ("Test runners in CI store cache.", False),
        ("Check scripts in prod build cache.", False),
        ("fix bugs in the test run cache", True),
        ("fix bugs in CI test run cache", True),
        ("Check Orion nightly builds succeed.", False),
        # Iteration 9: participial modifier rejection in open-ended -s fallback (Fix 1A),
        # pure 3sg operational verbs + PP (Fix 1B), and proceed (Fix 1C)
        ("check Atlas logs stored in Postgres", True),
        ("check server logs stored in Postgres", True),
        ("fix Atlas bugs reported yesterday", True),
        ("run Atlas tests failing in CI", True),
        ("check Python tests added yesterday", True),
        ("run Docker builds cached in CI", True),
        ("check Redis keys stored in memory", True),
        ("fix unit tests broken by PR", True),
        ("check background jobs queued in Redis", True),
        ("check worker tasks running in prod", True),
        ("check service logs written to disk", True),
        ("check build artifacts stored in S3", True),
        ("check Atlas logs containing errors", True),
        ("fix Atlas bugs caused by timeouts", True),
        ("list API routes added in v2", True),
        ("list Atlas endpoints exposed in prod", True),
        ("Check script logs failed jobs.", False),
        ("Check script logs incoming requests.", False),
        ("Check Atlas script disables the cache.", False),
        ("Check Atlas engine status reports errors.", False),
        ("Check Atlas tests passed yesterday.", False),
        ("Debug server binds to 127.0.0.1.", False),
        ("Debug server listens on port 9090.", False),
        ("Test runner connects to Redis.", False),
        ("Audit log rotates at midnight.", False),
        ("Test suite completes in 5s.", False),
        ("Test runner defaults to SQLite.", False),
        ("Test runner migrates to Postgres 16.", False),
        ("Audit worker replicates to us-west-2.", False),
        ("Debug session terminates after 30s.", False),
        ("Test runner exits with code 1.", False),
        ("Test runner authenticates via mTLS.", False),
        ("Worker pool reconnects to Postgres.", False),
        ("Service container initializes on boot.", False),
        ("Consensus state converges in 200ms.", False),
        ("Health endpoint responds with 200.", False),
        ("Liveness probe detects failures.", False),
        ("Telemetry agent captures metrics.", False),
        ("Consensus layer guarantees ordering.", False),
        ("Background job reconciles state.", False),
        ("Check Orion nightly builds proceed smoothly.", False),
        ("Test Orion nightly builds proceed smoothly.", False),
        ("proceed to step 2", True),
    ],
)
def test_conversational_request_classifier_cases(text: str, expected: bool) -> None:
    assert is_conversational_request(text) is expected


def test_history_request_and_zero_overlap_historical_context() -> None:
    assert _history_request("What did we decide about Redis?") is False
    assert _history_request("What did we decide previously about Redis?") is False
    assert _history_request("What did I ask earlier?") is True
    assert _history_request("What did I previously prompt about Atlas?") is True
    assert _history_request("Show previous questions") is True
    assert _history_request("earlier requests") is True

    packet = {
        "hits": [
            {
                "id": "q1",
                "kind": "evidence",
                "text": "Do we support Redis?",
                "metadata": {"memory_role": "conversational_request"},
            },
            {
                "id": "q2",
                "kind": "evidence",
                "text": "Please check if CI is green.",
            },
            {
                "id": "fact",
                "kind": "assertion",
                "text": "We decided to use Redis 7 for session caching.",
            },
        ]
    }
    decision = compose_context("What did we decide about Redis?", packet, 4096)
    assert [row["id"] for row in decision["packet"]["hits"]] == ["fact"]

    for hist_query in ("What did I ask earlier?", "Show previous questions", "earlier requests"):
        hist = compose_context(hist_query, packet, 4096)
        assert {row["id"] for row in hist["packet"]["hits"]} == {"q1", "q2"}

    topic_hist = compose_context("What did I ask earlier about Redis?", packet, 4096)
    assert [row["id"] for row in topic_hist["packet"]["hits"]][0] in {"fact", "q1"}
    assert {row["id"] for row in topic_hist["packet"]["hits"]} == {"fact", "q1", "q2"}


def test_partial_overlap_conversational_requests_excluded_unless_historical_or_required() -> None:
    packet = {
        "hits": [
            {"id": "q1", "kind": "evidence", "text": "How do we deploy?"},
            {"id": "q2", "kind": "evidence", "text": "What is the port?"},
            {"id": "q3", "kind": "evidence", "text": "Should we use Postgres?"},
            {"id": "cmd1", "kind": "evidence", "text": "fix the bug"},
            {"id": "cmd2", "kind": "evidence", "text": "run pytest"},
            {"id": "cmd3", "kind": "evidence", "text": "please check this"},
            {"id": "cmd4", "kind": "evidence", "text": "summarize the diff"},
            {"id": "cmd5", "kind": "evidence", "text": "can you inspect Atlas"},
            {
                "id": "tagged",
                "kind": "evidence",
                "text": "Atlas migration checklist note",
                "metadata": {"memory_role": "conversational_request"},
            },
            {
                "id": "req",
                "kind": "evidence",
                "text": "Atlas deployment checklist?",
                "required": True,
                "metadata": {"memory_role": "conversational_request"},
            },
            {"id": "fact", "kind": "assertion", "text": "Atlas runs on port 5432."},
        ]
    }
    res = compose_context("Atlas SQLite production port deployment", packet, 4096)
    assert [row["id"] for row in res["packet"]["hits"]] == ["req", "fact"]

    for hist_query in (
        "What did I ask about Atlas port?",
        "Show my previous questions about Atlas port",
        "List past requests for Atlas deployment",
        "Show earlier prompts about Atlas",
    ):
        hist_res = compose_context(hist_query, packet, 4096)
        hist_ids = {row["id"] for row in hist_res["packet"]["hits"]}
        assert "req" in hist_ids
        if "port" in hist_query:
            assert "q2" in hist_ids
        if "deployment" in hist_query or "Atlas" in hist_query:
            assert "tagged" in hist_ids or "cmd5" in hist_ids
        for row in hist_res["packet"]["hits"]:
            if row["id"] == "tagged":
                assert row["metadata"]["memory_role"] == "conversational_request"


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_observe_turn_tags_requests_and_prepare_context_hydrates_exclusion(tmp_path, backend: str) -> None:
    engine = LocalMemoryEngine() if backend == "local" else SqliteEngine(tmp_path / "db")
    try:
        # Exercise request filtering against the whole fixture, including low-ranked facts.
        engine.policy.top_k = 64
        engine.policy.token_budget = 16000
        engine.policy.learning_modes["exploration"] = "off"
        runtime = LearningRuntime(engine)

        runtime.observe_turn("t", "u", "s1", "Is Atlas using SQLite?", "Would you like me to check?")
        runtime.observe_turn("t", "u", "s2", "summarize the Atlas diff", "Sure, checking now.")
        runtime.observe_turn("t", "u", "s3", "I prefer dark mode.", "Noted.")
        runtime.observe_turn("t", "u", "s4", "Please always respond in JSON.", "Understood.")
        runtime.observe_turn("t", "u", "s5", "I prefer PostgreSQL. What is our Atlas port?", "Port 5432.")
        runtime.observe_turn("t", "u", "s6", "Atlas runs on port 5432.", "Got it.")
        runtime.observe_turn("t", "u", "s7", "Debug logging is enabled for Atlas.", "OK.")
        runtime.observe_turn("t", "u", "s8", "Check constraints prevent duplicate rows in Atlas.", "Understood.")
        runtime.observe_turn("t", "u", "s8b", "check Atlas production logs now", "Checking.")
        runtime.observe_turn("t", "u", "s8c", "Check constraints in Atlas Postgres prevent duplicate rows.", "Noted.")
        runtime.observe_turn("t", "u", "s8d", "Please check the Atlas logs on all nodes.", "Checking.")
        runtime.observe_turn("t", "u", "s8e", "Please write Atlas unit tests for new modules.", "Understood.")
        runtime.observe_turn("t", "u", "s8f", "fix bugs in the Atlas auth module", "Fixing.")
        runtime.observe_turn("t", "u", "s8g", "run newly added Atlas tests", "Running.")
        runtime.observe_turn(
            "t",
            "u",
            "s8h",
            "Check constraints in Atlas Postgres and MySQL prevent duplicate rows.",
            "Noted.",
        )
        runtime.observe_turn(
            "t",
            "u",
            "s8i",
            "Check Atlas engine status reports errors.",
            "Noted.",
        )

        all_ev = (
            list(engine.evidence.values())
            if backend == "local"
            else [
                engine.get_evidence("t", row[0])
                for row in engine._connect("t").execute("SELECT cid FROM evidence").fetchall()
            ]
        )
        by_content = {(ev.actor, ev.content): ev for ev in all_ev if ev is not None}

        assert by_content[("user", "Is Atlas using SQLite?")].metadata.get("memory_role") == "conversational_request"
        assert by_content[("user", "summarize the Atlas diff")].metadata.get("memory_role") == "conversational_request"
        assert by_content[("user", "check Atlas production logs now")].metadata.get("memory_role") == "conversational_request"
        assert by_content[("user", "Please check the Atlas logs on all nodes.")].metadata.get("memory_role") == "conversational_request"
        assert by_content[("user", "fix bugs in the Atlas auth module")].metadata.get("memory_role") == "conversational_request"
        assert by_content[("user", "run newly added Atlas tests")].metadata.get("memory_role") == "conversational_request"
        assert by_content[("assistant", "Would you like me to check?")].metadata.get("memory_role") != "conversational_request"

        for non_req in (
            "I prefer dark mode.",
            "Please always respond in JSON.",
            "I prefer PostgreSQL. What is our Atlas port?",
            "Atlas runs on port 5432.",
            "Debug logging is enabled for Atlas.",
            "Check constraints prevent duplicate rows in Atlas.",
            "Check constraints in Atlas Postgres prevent duplicate rows.",
            "Please write Atlas unit tests for new modules.",
            "Check constraints in Atlas Postgres and MySQL prevent duplicate rows.",
            "Check Atlas engine status reports errors.",
        ):
            assert by_content[("user", non_req)].metadata.get("memory_role") != "conversational_request"

        # Non-historical prepare_context excludes the conversational request turns
        # while keeping declarative facts.
        prepared = runtime.prepare_context("t", "u", "s9", "Atlas SQLite port")
        hit_texts = {row.get("text", "") for row in prepared["hits"]}
        assert "Is Atlas using SQLite?" not in hit_texts
        assert "summarize the Atlas diff" not in hit_texts
        assert "Atlas runs on port 5432." in hit_texts
        assert "Is Atlas using SQLite?" not in prepared["_context_text"]

        prepared_adv = runtime.prepare_context("t", "u", "s9b", "Atlas production logs nodes")
        adv_texts = {row.get("text", "") for row in prepared_adv["hits"]}
        assert "check Atlas production logs now" not in adv_texts
        assert "Please check the Atlas logs on all nodes." not in adv_texts

        prepared_np = runtime.prepare_context("t", "u", "s10", "duplicate rows check constraints Atlas Postgres MySQL")
        np_texts = {row.get("text", "") for row in prepared_np["hits"]}
        assert "Check constraints prevent duplicate rows in Atlas." in np_texts
        assert "Check constraints in Atlas Postgres prevent duplicate rows." in np_texts
        assert "Check constraints in Atlas Postgres and MySQL prevent duplicate rows." in np_texts

        prepared_pp_imp = runtime.prepare_context("t", "u", "s10b", "bugs Atlas auth module newly added tests")
        pp_imp_texts = {row.get("text", "") for row in prepared_pp_imp["hits"]}
        assert "fix bugs in the Atlas auth module" not in pp_imp_texts
        assert "run newly added Atlas tests" not in pp_imp_texts

        # Not the stored sentence verbatim: an exact echo of the prompt is never re-injected.
        prepared_eng = runtime.prepare_context("t", "u", "s10c", "Check Atlas engine status reporting errors")
        assert "Check Atlas engine status reports errors." in {row.get("text", "") for row in prepared_eng["hits"]}

        decided = runtime.prepare_context("t", "u", "s11", "What did we decide about Atlas SQLite?")
        assert "Is Atlas using SQLite?" not in {row.get("text", "") for row in decided["hits"]}

        # Historical prepare_context retains past conversational requests.
        historical = runtime.prepare_context("t", "u", "s12", "What did I ask about Atlas SQLite?")
        hist_texts = {row.get("text", "") for row in historical["hits"]}
        assert "Is Atlas using SQLite?" in hist_texts

        hist_prev = runtime.prepare_context("t", "u", "s13", "What did I previously prompt about Atlas auth module?")
        assert "fix bugs in the Atlas auth module" in {row.get("text", "") for row in hist_prev["hits"]}

        runtime.observe_turn("t", "u", "s14", "fix bugs in the Atlas test run", "Checking.")
        runtime.observe_turn("t", "u", "s15", "check Atlas CI broken jobs", "Checking.")
        runtime.observe_turn("t", "u", "s16", "Check Atlas server logs daily.", "Checking.")
        runtime.observe_turn("t", "u", "s17", "Check Atlas Postgres support for JSON.", "Checking.")
        runtime.observe_turn(
            "t",
            "u",
            "s18",
            "Audit logs in /var/log/auth.log record Atlas SSH logins.",
            "Noted.",
        )
        runtime.observe_turn("t", "u", "s19", "Check Atlas script disables the cache.", "Noted.")
        runtime.observe_turn(
            "t",
            "u",
            "s20",
            "Retry policies for Atlas clients gracefully handle transient 503 errors.",
            "Noted.",
        )

        hardened_req = runtime.prepare_context(
            "t",
            "u",
            "s21",
            "Atlas test run CI broken jobs server logs Postgres JSON",
        )
        hardened_req_texts = {row.get("text", "") for row in hardened_req["hits"]}
        assert "fix bugs in the Atlas test run" not in hardened_req_texts
        assert "check Atlas CI broken jobs" not in hardened_req_texts
        assert "Check Atlas server logs daily." not in hardened_req_texts
        assert "Check Atlas Postgres support for JSON." not in hardened_req_texts

        hardened_dec = runtime.prepare_context(
            "t",
            "u",
            "s22",
            "Atlas SSH logins script disables cache Retry policies 503",
        )
        hardened_dec_texts = {row.get("text", "") for row in hardened_dec["hits"]}
        assert "Audit logs in /var/log/auth.log record Atlas SSH logins." in hardened_dec_texts
        assert "Check Atlas script disables the cache." in hardened_dec_texts
        assert "Retry policies for Atlas clients gracefully handle transient 503 errors." in hardened_dec_texts

        runtime.observe_turn("t", "u", "s23", "fix bugs in the Atlas test run log", "Checking.")
        runtime.observe_turn("t", "u", "s24", "check Atlas unit tests once more", "Checking.")
        runtime.observe_turn("t", "u", "s25", "e.g. run pytest on Atlas", "Running.")
        runtime.observe_turn("t", "u", "s26", "Audit trails in S3 preserve Atlas compliance.", "Noted.")
        runtime.observe_turn("t", "u", "s27", "Check queues in RabbitMQ buffer Atlas webhooks.", "Noted.")
        runtime.observe_turn("t", "u", "s28", "Check Atlas OSes support IPv6.", "Noted.")

        iter6_req = runtime.prepare_context(
            "t", "u", "s29", "Atlas test run log unit tests pytest"
        )
        iter6_req_texts = {row.get("text", "") for row in iter6_req["hits"]}
        assert "fix bugs in the Atlas test run log" not in iter6_req_texts
        assert "check Atlas unit tests once more" not in iter6_req_texts
        assert "e.g. run pytest on Atlas" not in iter6_req_texts

        iter6_dec = runtime.prepare_context(
            "t", "u", "s30", "Audit trails S3 compliance RabbitMQ webhooks OSes IPv6"
        )
        iter6_dec_texts = {row.get("text", "") for row in iter6_dec["hits"]}
        assert "Audit trails in S3 preserve Atlas compliance." in iter6_dec_texts
        assert "Check queues in RabbitMQ buffer Atlas webhooks." in iter6_dec_texts
        assert "Check Atlas OSes support IPv6." in iter6_dec_texts

        runtime.observe_turn("t", "u", "s31", "fix bugs in the Atlas test run v2", "Checking.")
        runtime.observe_turn("t", "u", "s32", "check Atlas auth in user stores", "Checking.")
        runtime.observe_turn("t", "u", "s33", "check Atlas status in CI passes now", "Checking.")
        runtime.observe_turn("t", "u", "s34", "check Atlas unit tests next Friday", "Checking.")
        runtime.observe_turn("t", "u", "s35", "run Atlas unit tests two more times", "Running.")
        runtime.observe_turn("t", "u", "s36", "Test runners in Atlas CI store output.", "Noted.")
        runtime.observe_turn("t", "u", "s37", "Check Atlas nightly builds pass.", "Noted.")
        runtime.observe_turn("t", "u", "s38", "Check Atlas daily metrics show growth.", "Noted.")
        runtime.observe_turn("t", "u", "s39", "Test suites in Atlas CI run nightly.", "Noted.")

        iter7_req = runtime.prepare_context(
            "t",
            "u",
            "s40",
            "Atlas test run v2 auth user stores status CI passes unit tests Friday",
        )
        iter7_req_texts = {row.get("text", "") for row in iter7_req["hits"]}
        assert "fix bugs in the Atlas test run v2" not in iter7_req_texts
        assert "check Atlas auth in user stores" not in iter7_req_texts
        assert "check Atlas status in CI passes now" not in iter7_req_texts
        assert "check Atlas unit tests next Friday" not in iter7_req_texts
        assert "run Atlas unit tests two more times" not in iter7_req_texts

        iter7_dec = runtime.prepare_context(
            "t",
            "u",
            "s41",
            "Atlas Test runners output nightly builds daily metrics growth Test suites",
        )
        iter7_dec_texts = {row.get("text", "") for row in iter7_dec["hits"]}
        assert "Test runners in Atlas CI store output." in iter7_dec_texts
        assert "Check Atlas nightly builds pass." in iter7_dec_texts
        assert "Check Atlas daily metrics show growth." in iter7_dec_texts
        assert "Test suites in Atlas CI run nightly." in iter7_dec_texts

        runtime.observe_turn("t", "u", "s42", "Audit logs cannot leak Atlas secrets.", "Noted.")
        runtime.observe_turn("t", "u", "s43", "Debug logging for Atlas isn't enabled in prod.", "Noted.")
        runtime.observe_turn("t", "u", "s44", "Test runner for Atlas runs on Linux.", "Noted.")
        runtime.observe_turn("t", "u", "s45", "Test runner for Atlas connected to Redis.", "Noted.")
        runtime.observe_turn("t", "u", "s46", "Audit logs in Atlas S3 store cache.", "Noted.")
        runtime.observe_turn("t", "u", "s47", "Check Atlas nightly builds succeed.", "Noted.")
        runtime.observe_turn("t", "u", "s48", "check Atlas test runs", "Checking.")
        runtime.observe_turn("t", "u", "s49", "check logs stored in Atlas Postgres", "Checking.")
        runtime.observe_turn("t", "u", "s50", "fix bugs in Atlas CI test run cache", "Fixing.")

        iter8_dec = runtime.prepare_context(
            "t",
            "u",
            "s51",
            "Atlas secrets prod Linux Redis S3 store cache nightly builds succeed",
        )
        iter8_dec_texts = {row.get("text", "") for row in iter8_dec["hits"]}
        assert "Audit logs cannot leak Atlas secrets." in iter8_dec_texts
        assert "Debug logging for Atlas isn't enabled in prod." in iter8_dec_texts
        assert "Test runner for Atlas runs on Linux." in iter8_dec_texts
        assert "Test runner for Atlas connected to Redis." in iter8_dec_texts
        assert "Audit logs in Atlas S3 store cache." in iter8_dec_texts
        assert "Check Atlas nightly builds succeed." in iter8_dec_texts

        iter8_req = runtime.prepare_context(
            "t",
            "u",
            "s52",
            "Atlas test runs logs stored Postgres CI test run cache",
        )
        iter8_req_texts = {row.get("text", "") for row in iter8_req["hits"]}
        assert "check Atlas test runs" not in iter8_req_texts
        assert "check logs stored in Atlas Postgres" not in iter8_req_texts
        assert "fix bugs in Atlas CI test run cache" not in iter8_req_texts

        # Iteration 9 E2E coverage: participial modifier imperatives excluded while
        # pure-3sg operational declaratives, proceed, and failed-jobs control are retained.
        runtime.observe_turn("t", "u", "s53", "check Atlas logs stored in Postgres", "Checking.")
        runtime.observe_turn("t", "u", "s54", "fix Atlas bugs reported yesterday", "Fixing.")
        runtime.observe_turn("t", "u", "s55", "run Atlas tests failing in CI", "Running.")
        runtime.observe_turn("t", "u", "s56", "check background jobs queued in Redis", "Checking.")
        runtime.observe_turn("t", "u", "s57", "fix unit tests broken by PR", "Fixing.")
        runtime.observe_turn("t", "u", "s58", "check Atlas logs containing errors", "Checking.")
        runtime.observe_turn("t", "u", "s59", "Check script logs Atlas failed jobs.", "Noted.")
        runtime.observe_turn("t", "u", "s60", "Debug server for Atlas binds to 127.0.0.1.", "Noted.")
        runtime.observe_turn("t", "u", "s61", "Test runner for Atlas connects to Redis.", "Noted.")
        runtime.observe_turn("t", "u", "s62", "Debug server for Atlas listens on port 9090.", "Noted.")
        runtime.observe_turn("t", "u", "s63", "Check Atlas nightly builds proceed smoothly.", "Noted.")

        iter9_req = runtime.prepare_context(
            "t",
            "u",
            "s64",
            "Atlas logs stored Postgres bugs reported tests failing CI background jobs queued Redis unit tests broken PR containing errors",
        )
        iter9_req_texts = {row.get("text", "") for row in iter9_req["hits"]}
        assert "check Atlas logs stored in Postgres" not in iter9_req_texts
        assert "fix Atlas bugs reported yesterday" not in iter9_req_texts
        assert "run Atlas tests failing in CI" not in iter9_req_texts
        assert "check background jobs queued in Redis" not in iter9_req_texts
        assert "fix unit tests broken by PR" not in iter9_req_texts
        assert "check Atlas logs containing errors" not in iter9_req_texts

        iter9_dec = runtime.prepare_context(
            "t",
            "u",
            "s65",
            "Atlas script logs failed jobs binds 127.0.0.1 connects Redis listens port 9090 nightly builds proceed smoothly",
        )
        iter9_dec_texts = {row.get("text", "") for row in iter9_dec["hits"]}
        assert "Check script logs Atlas failed jobs." in iter9_dec_texts
        assert "Debug server for Atlas binds to 127.0.0.1." in iter9_dec_texts
        assert "Test runner for Atlas connects to Redis." in iter9_dec_texts
        assert "Debug server for Atlas listens on port 9090." in iter9_dec_texts
        assert "Check Atlas nightly builds proceed smoothly." in iter9_dec_texts
    finally:
        engine.close()


@pytest.mark.parametrize("query,rows,answer,excluded", [
    ("As of 2025-07-01, what was the dispatch office?", [
        "As of 2025-12-04, the dispatch office was set to Lima.",
        "As of 2025-01-20, the dispatch office was set to Oslo.",
        "As of 2024-05-12, the dispatch office was set to London.",
    ], "Oslo", ("London", "Lima")),
    ("What does the current parcel insurance policy require?", [
        "Updated policy effective 2025-03-01: the parcel insurance now requires a receipt.",
        "Earlier policy: the parcel insurance requires a deposit (noted 2024-11-01).",
        "Updated policy effective 2027-04-01: the parcel insurance now requires a witness.",
    ], "receipt", ("deposit", "witness")),
    ("Which project is led by the person Morgan reports to?", [
        "Morgan reports to Rina.", "Project Reef is led by Rina.", "Morgan is assigned to project Harbor.",
    ], "Reef", ("Harbor",)),
])
def test_focused_prompt_leaves_alternate_versions_and_unrelated_roles_in_search(engine, query, rows, answer, excluded):
    from uuid import uuid4
    from mnemosyne.models import parse_dt

    tenant = f"delivery-{uuid4()}"
    for text in rows:
        engine.append_evidence(Evidence(
            tenant, "u", "user", "note", text, created_at=parse_dt("2026-05-02T04:00:00Z"),
            trust_tier=3 if text.startswith("Earlier policy") else 0,
        ))
    scope = {"user_id": "u", "query_timezone": "UTC", "evaluated_at": "2026-06-12T05:00:00Z"}
    runtime = LearningRuntime(engine)
    result = runtime.prepare_context(tenant, "u", "s", query, record=False, read_scope=scope)
    text = result["_context_text"]
    assert answer in text
    assert all(word not in text for word in excluded)
    if answer == "Reef":
        assert "Morgan reports to Rina" in text
    # Search preserves history, including the versions omitted from the focused prompt.
    search = engine.retrieve(query, tenant, filt=scope, record_access=False)
    assert {hit.text for hit in search.hits} == set(rows)


def test_history_required_and_uncertain_versions_remain_available_in_context():
    def version(name, outside):
        return {"kind": "evidence", "id": name, "text": f"The dispatch office was set to {name}.",
                "metadata": {"temporal_match": {"axis": "state", "basis": "effective"},
                             "temporal_fallback": outside}}

    def delivered(query, *rows):
        context = compose_context(query, {"hits": rows}, 4000)
        return {row["id"] for row in context["packet"]["hits"]}

    old, new = version("Lima", True), version("Oslo", False)
    query = "What is the current dispatch office?"
    assert delivered(query, old, new) == {"Oslo"}
    assert delivered(query, old) == {"Lima"}
    assert delivered(query, {**old, "required": True}, new) == {"Oslo", "Lima"}
    assert delivered("List all versions of the dispatch office", old, new) == {"Oslo", "Lima"}
    assert delivered(query, old, new, version("Kyoto", False)) == {"Oslo", "Kyoto", "Lima"}
