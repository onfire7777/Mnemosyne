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
    assert engine.retrieve("kafka retention whiteboard", TENANT)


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
