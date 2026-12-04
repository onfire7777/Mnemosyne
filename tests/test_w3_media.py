from __future__ import annotations

import struct
import zlib

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.ingestion import IngestRequest, IngestionPipeline
from mnemosyne.jobs import RuntimeJobHandlers
from mnemosyne.media import MEDIA_EXTRACT_JOB
from mnemosyne.queue import InProcessQueue, QueueWorker
from mnemosyne.storage import LocalObjectStore

TENANT = "tenant-w3-media"
USER = "user-w3-media"


def _png(*chunks: tuple[bytes, bytes]) -> bytes:
    out = b"\x89PNG\r\n\x1a\n"
    for ctype, body in (*chunks, (b"IEND", b"")):
        out += struct.pack(">I", len(body)) + ctype + body + struct.pack(">I", zlib.crc32(ctype + body))
    return out


def _ingest_and_extract(tmp_path, payload: bytes, media_type: str, modality: str):
    engine = LocalMemoryEngine()
    queue = InProcessQueue()
    object_store = LocalObjectStore(tmp_path / "objects")
    result = IngestionPipeline(engine, object_store, queue=queue).ingest(
        IngestRequest(
            tenant_id=TENANT,
            user_id=USER,
            actor="user",
            source_type=f"{modality}-capture",
            data=payload,
            modality=modality,  # type: ignore[arg-type]
            media_type=media_type,
        )
    )
    handlers = RuntimeJobHandlers(engine, queue, object_store=object_store)
    job = QueueWorker(queue, handlers.handlers()).run_once(MEDIA_EXTRACT_JOB)
    return engine, result, job


def test_default_extractor_indexes_embedded_png_description_not_software(tmp_path) -> None:
    payload = _png(
        (b"tEXt", b"Software\x00Adobe ImageReady"),
        (b"tEXt", b"Description\x00whiteboard sketch of the kafka retention architecture"),
    )
    engine, result, job = _ingest_and_extract(tmp_path, payload, "image/png", "image")

    assert result.warnings  # no caption supplied: the caller is told indexing depends on the job
    assert job.status == "complete"
    derived = engine.get_evidence(TENANT, job.result["details"]["derived_cid"])
    assert derived.content == "whiteboard sketch of the kafka retention architecture"
    assert "ImageReady" not in derived.content
    assert engine.retrieve("kafka retention whiteboard", TENANT, filt={"user_id": USER}).hits


def test_default_extractor_reads_webvtt_and_bare_png_stays_empty(tmp_path) -> None:
    vtt = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\ndeploy freeze starts friday\n"
    engine, _result, job = _ingest_and_extract(tmp_path / "vtt", vtt, "text/vtt", "binary")
    assert job.status == "complete"
    assert engine.get_evidence(TENANT, job.result["details"]["derived_cid"]).content == "deploy freeze starts friday"

    _engine, bare, bare_job = _ingest_and_extract(tmp_path / "bare", _png(), "image/png", "image")
    assert bare.warnings
    assert bare_job.result["details"]["reason"] == "empty_extraction"


def test_captioned_media_has_no_warning(tmp_path) -> None:
    result = IngestionPipeline(LocalMemoryEngine(), LocalObjectStore(tmp_path)).ingest(
        IngestRequest(
            tenant_id=TENANT,
            user_id=USER,
            actor="user",
            source_type="image-capture",
            data=_png(),
            modality="image",
            media_type="image/png",
            metadata={"caption": "receipt for the new bike"},
        )
    )
    assert result.warnings == []


def test_health_check_png_is_read_from_bytes_by_default_extractor() -> None:
    from argparse import Namespace

    from mnemosyne.cli import _PROVIDER_HEALTH_PNG, load_media_extractor

    extractor = load_media_extractor(Namespace(media_extractor_command=None))
    extracted = extractor.extract(_PROVIDER_HEALTH_PNG, media_type="image/png", modality="image", metadata={})
    assert extracted.text == "Mnemosyne provider health check"
    assert extracted.sources == ["png_text"]


def test_mcp_path_ingest_is_stdio_only_and_root_confined(tmp_path, monkeypatch) -> None:
    import os

    import pytest

    from mnemosyne.mcp_server import MnemosyneMcpServer

    root = tmp_path / "root"
    (root / ".ssh").mkdir(parents=True)
    image = root / "shot.png"
    image.write_bytes(_png((b"tEXt", b"Title\x00roadmap screenshot")))
    (root / ".ssh" / "id.png").write_bytes(_png())
    outside = tmp_path / "outside.png"
    outside.write_bytes(_png())
    (root / "escape.png").symlink_to(outside)
    monkeypatch.setenv("MNEMOSYNE_INGEST_ROOTS", str(root))
    base = {"tenant_id": TENANT, "user_id": USER, "actor": "user", "source_type": "file"}

    with MnemosyneMcpServer(backend="sqlite", store_path=str(tmp_path / "hosted")) as hosted:
        with pytest.raises(PermissionError):
            hosted.call_tool("ingest", {**base, "path": str(image)})

    with MnemosyneMcpServer(backend="sqlite", store_path=str(tmp_path / "store"), local_file_ingest=True) as server:
        result = server.call_tool("ingest", {**base, "path": str(image)})
        assert result["created"] is True
        assert result["modality"] == "image"
        assert result["content_pointer"]
        assert str(root) not in repr(server.engine.get_evidence(TENANT, result["cid"]))
        for bad in (outside, root / "escape.png", root / ".ssh" / "id.png"):
            with pytest.raises(PermissionError):
                server.call_tool("ingest", {**base, "path": str(bad)})
        with pytest.raises(ValueError):
            server.call_tool("ingest", {**base, "path": str(image), "content": "x"})
        os.truncate(image, 64 * 1024 * 1024)
        with pytest.raises(ValueError, match="byte limit"):
            server.call_tool("ingest", {**base, "path": str(image)})


def test_failing_media_embedder_keeps_the_write_without_a_media_vector(tmp_path) -> None:
    import sys

    from mnemosyne.retrieval import CommandMediaEmbeddingProvider

    engine = LocalMemoryEngine()
    pipeline = IngestionPipeline(
        engine,
        LocalObjectStore(tmp_path),
        media_embedding_provider=CommandMediaEmbeddingProvider(
            [sys.executable, "-c", "raise SystemExit(3)"], dims=4
        ),
    )
    result = pipeline.ingest(
        IngestRequest(
            tenant_id=TENANT,
            user_id=USER,
            actor="user",
            source_type="image-capture",
            data=_png(),
            modality="image",
            media_type="image/png",
            metadata={"caption": "receipt for the new bike"},
        )
    )
    stored = engine.get_evidence(TENANT, result.cid)
    assert result.created and stored.content == "receipt for the new bike"
    assert "media_embedding" not in stored.metadata
    assert stored.metadata["media_embedding_status"] == "unavailable"
    assert "raw-media-embedding-indexed" not in stored.capability_tags
    assert engine.retrieve("receipt bike", TENANT, filt={"user_id": USER}).hits


def test_embedded_text_keeps_xmp_description_and_drops_tool_noise_and_reads_srt() -> None:
    from mnemosyne.media_embedded_text import extract_embedded_text

    xmp = (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:xmp="http://ns.adobe.com/xap/1.0/" '
        'xmp:CreatorTool="Adobe Photoshop"><dc:description><rdf:Alt><rdf:li xml:lang="x-default">'
        "quarterly roadmap whiteboard</rdf:li></rdf:Alt></dc:description></rdf:Description></rdf:RDF></x:xmpmeta>"
    )
    itxt = b"XML:com.adobe.xmp\x00\x00\x00\x00\x00" + xmp.encode()
    png = _png((b"tEXt", b"Software\x00Adobe ImageReady"), (b"iTXt", itxt))
    assert extract_embedded_text(png) == ("quarterly roadmap whiteboard", ["xmp"])
    assert extract_embedded_text(_png((b"tEXt", b"Software\x00Adobe ImageReady"))) == ("", [])
    doctype = '<!DOCTYPE x [<!ENTITY e "boom">]>' + xmp
    assert extract_embedded_text(_png((b"iTXt", b"XML:com.adobe.xmp\x00\x00\x00\x00\x00" + doctype.encode()))) == ("", [])

    srt = b"1\n00:00:01,000 --> 00:00:02,500\ndeploy freeze on the fourteenth\n\n2\n00:00:03,000 --> 00:00:04,000\nrollback window\n"
    assert extract_embedded_text(srt) == ("deploy freeze on the fourteenth\nrollback window", ["subtitle"])
    assert extract_embedded_text(b"\xef\xbb\xbfWEBVTT\n\n00:00.000 --> 00:01.000\nhello vtt\n")[0] == "hello vtt"


def test_textless_media_is_no_uri_hit_and_derived_hits_cite_their_source(tmp_path) -> None:
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = SqliteEngine(tmp_path / "store")
    queue = InProcessQueue()
    object_store = LocalObjectStore(tmp_path / "objects")
    pipeline = IngestionPipeline(engine, object_store, queue=queue)
    base = {"tenant_id": TENANT, "user_id": USER, "actor": "user"}
    pdf = pipeline.ingest(
        IngestRequest(**base, source_type="document", data=b"%PDF-1.4 acme plumbing", modality="binary",
                      media_type="application/pdf")
    )
    image = pipeline.ingest(
        IngestRequest(**base, source_type="image-capture", data=_png((b"tEXt", b"Title\x00acme plumbing invoice")),
                      modality="image", media_type="image/png")
    )
    handlers = RuntimeJobHandlers(engine, queue, object_store=object_store)
    worker = QueueWorker(queue, handlers.handlers())
    while worker.run_once(MEDIA_EXTRACT_JOB) is not None:
        pass

    hits = engine.retrieve("acme plumbing invoice", TENANT, filt={"user_id": USER}).hits
    assert hits and not any(hit.text.startswith("local-object://") for hit in hits)
    assert pdf.cid not in {hit.id for hit in hits}
    derived = next(hit for hit in hits if hit.text == "acme plumbing invoice")
    assert derived.metadata["source_evidence_cid"] == image.cid
    assert derived.metadata["source_modality"] == "image"
    assert derived.metadata["media_type"] == "image/png"
    assert image.cid not in derived.provenance


def test_evidence_hit_text_names_media_type_instead_of_pointer() -> None:
    from mnemosyne._engine_common import evidence_hit_text

    resource = {"resource": {"metadata": {"media_type": "application/pdf"}}}
    assert evidence_hit_text("", "local-object://sha256/x", "binary", resource) == "[binary application/pdf with no extracted text]"
    assert evidence_hit_text("", "s3://bucket/key", "text", {}) == "s3://bucket/key"


def _c2pa_stub(tmp_path, report: dict) -> str:
    import stat
    import sys

    script = tmp_path / "report.py"
    script.write_text(f"import json\nprint(json.dumps({report!r}))\n", encoding="utf-8")
    tool = tmp_path / "c2patool-stub.sh"
    tool.write_text(f"#!/usr/bin/env bash\nexec {sys.executable} {script}\n", encoding="utf-8")
    tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
    return str(tool)


def _c2pa_verify(tmp_path, report: dict, policy: dict):
    import hashlib

    from mnemosyne import provenance as prov

    payload = b"c2pa asset bytes"
    asset = tmp_path / "asset.jpg"
    asset.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    verifier = prov.C2paToolVerifier(
        tool_path=_c2pa_stub(tmp_path, {**report, "asset_sha256": sha}),
        trust_policy=prov.ProvenanceTrustPolicy.from_dict(policy),
    )
    return verifier.verify(payload, {"asset_path": str(asset), "sha256": sha})


def test_c2pa_trust_ignores_author_written_claim_generator_and_assertion_roots(tmp_path) -> None:
    root = "ab" * 32
    report = {
        "active_manifest": "m1",
        "manifests": {
            "m1": {
                "claim_generator": "Trusted Newsroom/1.0",
                "assertions": [{"label": "custom", "data": {"trust": {"root": root}}}],
                "signature_info": {"issuer": "Self-Signed Attacker"},
            }
        },
    }
    policy = {
        "trusted_issuers": ["Trusted Newsroom/1.0"],
        "trusted_roots": [root],
        "require_trusted_issuer": True,
        "require_trusted_root": True,
    }
    decision = _c2pa_verify(tmp_path, report, policy)
    assert decision.trusted is False
    assert decision.quarantine is True


def test_c2pa_real_report_trusts_signature_issuer(tmp_path) -> None:
    import json
    from pathlib import Path

    fixture = Path(__file__).parent / "completion" / "artifacts" / "c2patool-report.valid.json"
    report = json.loads(fixture.read_text(encoding="utf-8"))
    decision = _c2pa_verify(tmp_path, report, {"trusted_issuers": ["Mnemosyne Test Signer"], "require_trusted_issuer": True})
    assert decision.trusted is True
    assert decision.diagnostics["signer"] == "Mnemosyne Test Signer"


def test_c2pa_wrapper_injects_root_only_after_trust_anchor_validation(tmp_path) -> None:
    import base64
    import json
    import os
    import stat
    import subprocess
    import sys
    from pathlib import Path

    wrapper = Path(__file__).resolve().parents[1] / "infra" / "c2pa" / "c2pa-verify.py"
    pem = tmp_path / "root.pem"
    pem.write_text(
        "-----BEGIN CERTIFICATE-----\n" + base64.b64encode(b"root-der").decode() + "\n-----END CERTIFICATE-----\n"
    )
    asset = tmp_path / "asset.jpg"
    asset.write_bytes(b"asset")

    def run(status: list[dict], trust_root: str) -> subprocess.CompletedProcess:
        stub = tmp_path / "c2patool.py"
        stub.write_text(
            "import json, sys\n"
            f"print(json.dumps({{'argv': sys.argv[1:], 'validation_status': {status!r}}}))\n"
        )
        tool = tmp_path / "c2patool"
        tool.write_text(f"#!/usr/bin/env bash\nexec {sys.executable} {stub} \"$@\"\n")
        tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
        env = {**os.environ, "C2PATOOL_BIN": str(tool), "C2PA_TRUST_ROOT": trust_root}
        return subprocess.run(
            [sys.executable, str(wrapper), str(asset), "--json"], env=env, capture_output=True, text=True
        )

    untrusted = run([{"code": "signingCredential.untrusted"}], str(pem))
    assert untrusted.returncode != 0
    assert "certificate_roots" not in untrusted.stdout

    trusted = json.loads(run([], str(pem)).stdout)
    assert trusted["argv"][-3:] == ["trust", "--trust_anchors", str(pem)]
    assert trusted["certificate_roots"]

    bare = json.loads(run([], "").stdout)
    assert "certificate_roots" not in bare and "signer" not in bare


def test_png_ztxt_decompression_is_bounded() -> None:
    import zlib

    from mnemosyne.media_embedded_text import _MAX_INFLATED, extract_embedded_text

    bomb = zlib.compress(b"a" * (64 << 20), 9)
    text, _ = extract_embedded_text(_png((b"zTXt", b"Description\x00\x00" + bomb), (b"zTXt", b"Comment\x00\x00" + bomb)))
    assert len(text) <= _MAX_INFLATED + 1
