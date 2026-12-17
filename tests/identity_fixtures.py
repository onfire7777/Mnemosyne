"""Issue per-test identities. Keep the CLI and HTTP tenant and lifetime scenarios distinct."""

import base64
import ipaddress
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

IDP_ISSUER = "https://idp.example.test/"
IDP_AUDIENCE = "mnemosyne-production"
MFA_ACR = "urn:mnemosyne:mfa"
MFA_RULE = {
    "required_acr": MFA_ACR,
    "required_amr": "mfa",
    "max_auth_age_seconds": 300,
}


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def signed_oidc_token(
    payload: dict[str, object],
    *,
    kid: str = "idp-key-1",
    alg: str = "RS256",
    private_key: rsa.RSAPrivateKey | None = None,
) -> tuple[dict[str, object], str]:
    key = private_key or rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_numbers = key.public_key().public_numbers()
    jwks = {
        "keys": [
            {
                "kty": "RSA",
                "kid": kid,
                "alg": "RS256",
                "use": "sig",
                "n": b64url(public_numbers.n.to_bytes((public_numbers.n.bit_length() + 7) // 8, "big")),
                "e": b64url(public_numbers.e.to_bytes((public_numbers.e.bit_length() + 7) // 8, "big")),
            }
        ]
    }
    header = {"alg": alg, "kid": kid, "typ": "JWT"}
    header_b64 = b64url(json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    payload_b64 = b64url(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return jwks, f"{header_b64}.{payload_b64}.{b64url(signature)}"


def idp_claims(tenant: str, user: str, token_id: str, /, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "iss": IDP_ISSUER,
        "aud": IDP_AUDIENCE,
        "sub": user,
        "tenant_id": tenant,
        "mnemosyne_role": "operator",
        "mnemosyne_source_trust_tier": 0,
        "exp": 2_000_000_000,
        "auth_time": int(time.time()) - 30,
        "acr": MFA_ACR,
        "amr": ["pwd", "mfa"],
        "jti": token_id,
    }
    payload.update(overrides)
    return payload


def _tls_material(tmp_path: Path, *, mutual: bool, server_days: int) -> dict[str, Path]:
    now = datetime.now(UTC)
    start = now - (timedelta(minutes=1) if mutual else timedelta(days=1))
    paths = {}

    def subject(name):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])

    ca_name = subject("Mnemosyne test CA" if mutual else "Mnemosyne Test CA")
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def issue(label, name, lifetime, usage=None, names=None):
        ca = usage is None
        key = ca_key if ca else rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = key.public_key()
        builder = (
            x509.CertificateBuilder().subject_name(name).issuer_name(ca_name)
            .public_key(public).serial_number(x509.random_serial_number())
            .not_valid_before(start).not_valid_after(now + timedelta(days=lifetime))
        )
        if ca or mutual:
            builder = builder.add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        builder = builder.add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=not ca, data_encipherment=False,
            key_agreement=False, key_cert_sign=ca, crl_sign=ca, encipher_only=False, decipher_only=False,
        ), critical=True).add_extension(x509.SubjectKeyIdentifier.from_public_key(public), critical=False)
        if not ca:
            builder = (
                builder.add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
                .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
            )
            if names:
                builder = builder.add_extension(x509.SubjectAlternativeName(names), critical=False)
            key_file = paths[f"{label}_key"] = tmp_path / f"{label}-key.pem"
            key_file.write_bytes(key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
            ))
        cert_file = paths[f"{label}_cert"] = tmp_path / f"{label}.pem"
        cert_file.write_bytes(builder.sign(ca_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM))

    issue("ca", ca_name, 1 if mutual else 365)
    names = [x509.DNSName("localhost")]
    if mutual:
        names.append(x509.IPAddress(ipaddress.ip_address("127.0.0.1")))
    issue("server", subject("localhost"), server_days, ExtendedKeyUsageOID.SERVER_AUTH, names)
    if mutual:
        issue("client", subject("mnemosyne-test-client"), 1, ExtendedKeyUsageOID.CLIENT_AUTH)
    return paths


def make_tls_material(tmp_path: Path) -> dict[str, Path]:
    return _tls_material(tmp_path, mutual=True, server_days=1)


def write_tls_fixture(tmp_path: Path, *, server_days_valid: int = 45) -> tuple[Path, Path, Path]:
    paths = _tls_material(tmp_path, mutual=False, server_days=server_days_valid)
    return paths["ca_cert"], paths["server_cert"], paths["server_key"]
