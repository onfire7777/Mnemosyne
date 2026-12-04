"""Hosted-auth regressions: JWKS cache resilience and rate limits."""

import pytest

from mnemosyne.security import OidcJwtVerifier, SessionAuthError
from tests.test_security_sessions import AUDIENCE, ISSUER, oidc_payload, signed_oidc_token

NOW = 1_900_000_000


def _verifier(initial, loader, **kwargs):
    return OidcJwtVerifier(initial, issuer=ISSUER, audience=AUDIENCE, jwks_loader=loader,
                           jwks_cache_ttl_seconds=300, **kwargs)


def test_jwks_outage_and_unknown_kids_do_not_amplify_fetches() -> None:
    jwks, token = signed_oidc_token(oidc_payload())
    _, garbage = signed_oidc_token(oidc_payload())  # Same kid, wrong key.
    loads, idp_up = 0, True

    def load():
        nonlocal loads
        loads += 1
        if not idp_up:
            raise RuntimeError("idp down")
        return jwks

    verifier = _verifier(jwks, load)
    verifier.verify(token, now=NOW)
    loads, idp_up = 0, False
    for _ in range(50):
        with pytest.raises(SessionAuthError, match="signature"):
            verifier.verify(garbage, now=NOW + 301)
    assert loads == 1
    assert verifier.verify(token, now=NOW + 320).user_id == "user-a"
    assert loads == 1

    idp_up = True
    verifier.verify(token, now=NOW + 400)  # Recovery refetches once.
    loads = 0
    _, unknown = signed_oidc_token(oidc_payload(), kid="attacker-kid")
    for _ in range(50):
        with pytest.raises(SessionAuthError, match="kid is unknown"):
            verifier.verify(unknown, now=NOW + 400)
    assert loads == 1


def test_rotated_kid_is_accepted_on_first_use_and_removed_kid_rejected() -> None:
    old_jwks, old_token = signed_oidc_token(oidc_payload(), kid="k1")
    new_jwks, new_token = signed_oidc_token(oidc_payload(), kid="k2")
    published = {"keys": old_jwks["keys"] + new_jwks["keys"]}
    verifier = _verifier(old_jwks, lambda: published)
    assert verifier.verify(new_token, now=NOW).user_id == "user-a"
    assert verifier.verify(old_token, now=NOW).user_id == "user-a"

    published = new_jwks  # k1 revoked; the next successful fetch drops it at once.
    verifier.refresh_jwks(now=NOW + 301)
    with pytest.raises(SessionAuthError, match="kid is unknown"):
        verifier.verify(old_token, now=NOW + 302)


def test_bad_or_pin_mismatched_jwks_is_never_installed() -> None:
    import hashlib

    jwks, token = signed_oidc_token(oidc_payload())
    rogue, _ = signed_oidc_token(oidc_payload(), kid="rogue")
    published = jwks
    verifier = _verifier(jwks, lambda: published,
                         expected_kid_sha256=(hashlib.sha256(b"idp-key-1").hexdigest(),))
    verifier.verify(token, now=NOW)
    for at, published in ((NOW + 301, rogue), (NOW + 400, {"keys": []})):
        assert verifier.refresh_jwks(now=at) is False
        assert set(verifier.keys_by_id) == {"idp-key-1"}
        assert verifier.verify(token, now=at).user_id == "user-a"


def test_compiled_context_names_another_client_as_writer() -> None:
    from mnemosyne.compiler_context import compile_retrieved_context

    def hit(cid, agent=None):
        meta = {"actor": "user", **({"agent_id": agent} if agent else {})}
        return {"id": cid, "kind": "evidence", "text": f"deploy note {cid}", "metadata": meta,
                "created_at": "2026-12-01T00:00:00+00:00"}

    compiled = compile_retrieved_context(
        "deploy note", hits=[hit("a", "chatgpt"), hit("b", "codex"), hit("c")], reader_agent_id="codex")
    text = compiled["text"]
    assert "[USER via chatgpt | 2026-12-01 (Tue)" in text
    assert text.count("[USER via ") == 1  # The reader's own and unattributed records stay plain.
    assert text.count("[USER | ") == 2
