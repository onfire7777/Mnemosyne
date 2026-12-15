import hashlib
import random
import string
import uuid

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.evidence_redaction import redact_secrets
from mnemosyne.experience.runtime import LearningRuntime
from mnemosyne.frameworks import AutoMemorySession

_RNG = random.Random(20261204)


def _token(length=32):
    # Synthetic, generated at test time: never a real credential.
    while True:
        value = "".join(_RNG.choice(string.ascii_letters + string.digits) for _ in range(length))
        if (sum(c.isupper() for c in value) >= 3 and sum(c.islower() for c in value) >= 3
                and sum(c.isdigit() for c in value) >= 2):
            return value


def _positives():
    key = _token()
    pem = "-----{} PRIVATE KEY-----".format
    return [
        ("a://b:c@", None),  # shortest URL carrying both a user and a password
        ("AuthORIZATION: BEARER " + _token(12), None),
        ("bearer " + _token(8), None),
        ("client-ſecret=abcdefgh", None),  # Python's Unicode case-insensitive matching
        ("APİ_KEY: abcdefgh", None),
        ("AUTH_TOKEN: abcdefgh", None),
        ("ſecret_key=abcdefgh", None),
        ("\n".join((pem("BEGIN"), key, pem("END"))), key),
        (pem("BEGIN"), None),
        ("ASIA" + "A" * 16, None),
        ("ghr_" + _token(20), None),
        ("hvs." + _token(20), None),
        ("sk-ant-" + _token(20), None),
        *((prefix + _token(32), None) for prefix in ("AIza", "glpat-", "npm_", "github_pat_", "gbrain_at_")),
        (f"use sk-{_token(40)} please", None),
        (f"ctx7sk_{_token(36)} is my context api key", None),
        (f"my api key is {key}", key),
        (f"the token is {key}", key),
        (f"export FOO_TOKEN={key}", key),
        ("AKIA" + "".join(_RNG.choice(string.ascii_uppercase + string.digits) for _ in range(16)), None),
        (f"xoxb-{_RNG.randrange(10**11)}-{_token(24)}", None),
        (f"eyJ{_token(20)}.eyJ{_token(20)}.{_token(30)}", None),
        (f"postgres://admin:{_token(12)}@db.example:5432/x", None),
        (f"api_key={_token(16)}", None),
        (f"rk_live_{_token(24)}", None),
        (f'{{"a":1,"cfg":{{"auth":"{key}"}}}}', key),
    ]


@pytest.mark.parametrize("text,secret", _positives())
def test_redact_secrets_covers_credential_shapes_idempotently(text, secret):
    redacted, counts = redact_secrets(text)
    assert redacted != text and counts
    assert secret is None or secret not in redacted
    assert redact_secrets(redacted)[0] == redacted


@pytest.mark.parametrize("text", [
    hashlib.sha256(b"x").hexdigest(),
    str(uuid.uuid4()),
    hashlib.sha1(b"x").hexdigest(),
    "src/mnemosyne/retrieval.py:12345: in _rank_candidates",
    "the token refresh_access_token_for_long_running_sessions_v2 failed",
    "key RetrievalPipelineConfigurationBuilder handles it",
    "model claude-opus-4-5-20251101 token budget",
    "the session token is expired",
    "the tokenizer loads SentencePieceBPE2024ModelV3x",
    "author: OAuth2ClientCredentialsV3Provider",
    '{"token_count": 12, "x": "' + "a" * 80 + '", "blob": "' + _token() + '"}',
])
def test_redact_secrets_leaves_ordinary_text_alone(text):
    assert redact_secrets(text) == (text, {})


def test_observe_turn_redacts_every_host_before_episode_and_evidence():
    engine = LocalMemoryEngine()
    runtime = LearningRuntime(engine)
    key = _token()
    user_text = f"My favourite editor is Helix. my api key is {key}"
    events = [{"source": "tool", "call_id": "c1", "tool": "shell", "output": f"FOO_TOKEN={key}"}]
    first = runtime.observe_turn("t", "u", "s", user_text, "noted", tool_events=events,
                                 observation_id="host:1")
    episode = runtime.writer.read("t")["episodes"][first["episode_id"]]
    assert key not in repr(episode)
    sources = [engine.get_evidence("t", cid) for cid in episode["source_cids"]]
    assert sources and all(key not in source.content for source in sources)
    assert any(s.actor == "user" and s.content == episode["user_text"] for s in sources)
    again = runtime.observe_turn("t", "u", "s", user_text, "noted", tool_events=events,
                                 observation_id="host:1")
    assert again["already_observed"] is True


def test_post_turn_capture_stores_redacted_turn_and_matches_its_source():
    engine = LocalMemoryEngine()
    key = _token()
    session = AutoMemorySession(engine, "t", "u", session_id="s", auto_consolidate=False)
    result = session.post_turn_capture(f"the token is {key}", "ok")
    episode = result["learning_episode"]
    assert "episode_id" in episode
    stored = [row for row in engine.export_tenant("t")["evidence"]]
    assert stored and all(key not in str(row.get("content")) for row in stored)


def test_privacy_backfill_scan_tags_stored_credentials_and_apply_clears_them():
    from mnemosyne.cli import _privacy_backfill_scan
    from mnemosyne.models import Evidence

    engine = LocalMemoryEngine()
    key = _token()
    cid = engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat",
                                          content=f"my api key is {key}", access_policy={"tenant": "t"}))
    engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat",
                                    content="I like tea.", access_policy={"tenant": "t"}))
    report = _privacy_backfill_scan(engine, tenant_id="t", branch="main", pii_sensitivity=3,
                                    include_clean=False)
    assert [f["cid"] for f in report["findings"]] == [cid]
    assert report["findings"][0]["pii_tags"] == ["credential"]
    assert key not in repr(report)
    assert engine.backfill_evidence_privacy("t", cid, ["credential"], pii_sensitivity=3)
    after = _privacy_backfill_scan(engine, tenant_id="t", branch="main", pii_sensitivity=3,
                                   include_clean=False)
    assert after["ok"] is True and engine.get_evidence("t", cid).sensitivity == 3


def test_derivation_deny_guards_use_shared_detector():
    from mnemosyne.consolidation import _redact_provider_string
    from mnemosyne.project_observations import _secret_value

    key = _token(28)  # shorter than consolidation's own 32+ base64 rule
    assert _secret_value(f"the token is {key}") and not _secret_value("the token is expired")
    assert key not in _redact_provider_string(f"export FOO_TOKEN={key}")
