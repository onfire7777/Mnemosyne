"""Evidence ingestion pipeline for text, blobs, and multimodal payloads."""

from __future__ import annotations

import re
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from mnemosyne.consolidation import CONSOLIDATE_EVIDENCE_JOB, DEFAULT_CONSOLIDATION_PASSES
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.evidence_redaction import redact_secrets
from mnemosyne.ids import evidence_cid
from mnemosyne.media_limits import DEFAULT_MAX_INGEST_BYTES, enforce_byte_limit, validate_byte_limit
from mnemosyne.media import MEDIA_EXTRACT_JOB, extract_derived_text
from mnemosyne.models import Assertion, Evidence, Resource, strip_nul
from mnemosyne.payloads import attach_object_store, write_payload
from mnemosyne.privacy import (
    DOB_RE,
    EMAIL_RE,
    IPV4_RE,
    PASSPORT_RE,
    PHONE_RE,
    SSN_RE,
    STREET_ADDRESS_RE,
    classify_privacy,
    detect_pii_tags,
    enforce_residency,
    enforce_residency_transfer,
    normalize_residency,
    normalize_residency_transfers,
    redact_pii_text,
)
from mnemosyne.provenance import SignedProvenanceVerifier
from mnemosyne.queue import InProcessQueue, QueueJob
from mnemosyne.retrieval import MediaEmbeddingProvider
from mnemosyne.security import TrustTier
from mnemosyne.storage import LocalObjectStore


_CREDIT_CARD_FALLBACK_RE = re.compile(r"\b(?:\d{4}[ -]?){3}\d{1,7}\b")


def scrub_secrets_and_pii(text: str) -> tuple[str, dict[str, Any]]:
    """Scrub secrets and PII from text prior to embedding, indexing, or persistence."""
    if not text:
        return text, {
            "redaction_counts": {},
            "secret_redaction_count": 0,
            "pii_redaction_count": 0,
            "total_redactions": 0,
        }

    scrubbed, counts = redact_secrets(text)
    secret_total = sum(counts.values())

    pii_total = 0
    pii_patterns: tuple[tuple[str, re.Pattern[str]], ...] = (
        ("email", EMAIL_RE),
        ("ssn", SSN_RE),
        ("phone", PHONE_RE),
        ("dob", DOB_RE),
        ("passport", PASSPORT_RE),
        ("ipv4", IPV4_RE),
        ("street_address", STREET_ADDRESS_RE),
    )
    for label, pattern in pii_patterns:
        matches = list(pattern.finditer(scrubbed))
        if matches:
            counts[label] = counts.get(label, 0) + len(matches)
            pii_total += len(matches)

    before_pii = scrubbed
    scrubbed = redact_pii_text(scrubbed)
    if "[REDACTED:payment_card]" in scrubbed:
        card_hits = scrubbed.count("[REDACTED:payment_card]") - before_pii.count("[REDACTED:payment_card]")
        if card_hits > 0:
            counts["payment_card"] = counts.get("payment_card", 0) + card_hits
            pii_total += card_hits

    # Fallback credit card pattern for formatted test card numbers
    extra_cards = list(_CREDIT_CARD_FALLBACK_RE.finditer(scrubbed))
    if extra_cards:
        counts["payment_card"] = counts.get("payment_card", 0) + len(extra_cards)
        pii_total += len(extra_cards)
        scrubbed = _CREDIT_CARD_FALLBACK_RE.sub("[REDACTED:payment_card]", scrubbed)

    total = secret_total + pii_total
    return scrubbed, {
        "redaction_counts": counts,
        "secret_redaction_count": secret_total,
        "pii_redaction_count": pii_total,
        "total_redactions": total,
    }


Modality = Literal["text", "image", "audio", "video", "binary", "multimodal"]

# Reserved eval-only names. Generic caller keys such as should_write,
# held_out, and failure_class are preserved on IngestRequest.metadata.
_HELD_OUT_WRITE_GATE_KEYS = frozenset(
    {
        "held_out_label",
        "write_gate_label",
        "eval_label",
    }
)


def residency_policy_report(
    *,
    allowed_residencies: tuple[str, ...],
    runtime_residency: str | None,
    require_runtime_residency: bool,
    allowed_residency_transfers: tuple[str, ...],
) -> dict[str, object]:
    """Residency-policy posture derived purely from configuration.

    Shared by :meth:`IngestionPipeline.residency_policy` and the CLI
    ``provider-check`` residency subcheck. The subcheck must not construct the
    full engine/tools stack: a missing *unrelated* optional provider (e.g. the
    ADR-002-gated parametric trainer command) would otherwise abort the whole
    health report via ``SystemExit`` instead of surfacing as that provider's
    own structured failure.
    """
    normalized_allowed = tuple(normalize_residency(item) for item in allowed_residencies)
    normalized_runtime = normalize_residency(runtime_residency) if runtime_residency else None
    normalized_transfers = normalize_residency_transfers(tuple(allowed_residency_transfers))
    warnings: list[str] = []
    if not normalized_allowed:
        warnings.append("no allowed residency labels configured; all residency labels are accepted")
    if not require_runtime_residency:
        warnings.append("runtime residency is optional; missing processing residency will be accepted")
    return {
        "allowed_residencies": list(normalized_allowed),
        "runtime_residency": normalized_runtime,
        "require_runtime_residency": require_runtime_residency,
        "request_runtime_residency_required": require_runtime_residency and normalized_runtime is None,
        "allowed_residency_transfers": list(normalized_transfers),
        "cross_region_transfers_allowed": bool(normalized_transfers),
        "warnings": warnings,
    }


@dataclass(slots=True)
class IngestRequest:
    tenant_id: str
    user_id: str
    actor: str = "user"
    source_type: str = "conversation"
    content: str | None = None
    text: str | None = None
    data: bytes | None = None
    source_identity: str | None = None
    media_type: str = "text/plain"
    modality: Modality = "text"
    metadata: dict[str, Any] = field(default_factory=dict)
    signed_provenance: dict[str, Any] | None = None
    trust_tier: int | None = None
    capability_tags: list[str] = field(default_factory=list)
    sensitivity: int = 0
    correction: dict[str, Any] | None = None
    pre_persistence_scrub: bool = False

    def __post_init__(self) -> None:
        if self.content is None and self.text is not None:
            self.content = self.text
        elif self.content is not None and self.text is None:
            self.text = self.content

    def payload_bytes(self) -> bytes:
        if self.data is not None:
            return self.data
        return (self.content or "").encode("utf-8")


@dataclass(slots=True)
class IngestResult:
    cid: str
    branch: str
    content_pointer: str | None
    modality: Modality
    trust_tier: int
    quarantined: bool
    provenance: dict[str, Any]
    resource: Resource | None = None
    queued_jobs: list[dict[str, Any]] = field(default_factory=list)
    correction_applied: bool = False
    correction_assertion_id: str | None = None
    stored: bool = False
    created: bool = False
    idempotent: bool = False
    warnings: list[str] = field(default_factory=list)

    @property
    def accepted(self) -> bool:
        return not self.quarantined

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["resource"] = self.resource.to_dict() if self.resource else None
        return data


class IngestionPipeline:
    """Append evidence while preserving byte payloads and trust signals."""

    def __init__(
        self,
        engine: LocalMemoryEngine,
        object_store: LocalObjectStore | None = None,
        provenance_verifier: SignedProvenanceVerifier | None = None,
        queue: InProcessQueue | None = None,
        inline_text_limit: int = 16_384,
        allowed_residencies: tuple[str, ...] = ("local",),
        runtime_residency: str | None = None,
        allowed_residency_transfers: tuple[str, ...] = (),
        require_runtime_residency: bool = False,
        media_embedding_provider: MediaEmbeddingProvider | None = None,
        max_ingest_bytes: int = DEFAULT_MAX_INGEST_BYTES,
        pre_persistence_scrub: bool = False,
    ):
        self.engine = engine
        self.object_store = object_store or LocalObjectStore(Path(".mnemosyne/objects"))
        if object_store is not None:
            attach_object_store(engine, object_store)
        self.provenance_verifier = provenance_verifier or SignedProvenanceVerifier()
        self.queue = queue
        self.inline_text_limit = inline_text_limit
        self.allowed_residencies = tuple(normalize_residency(item) for item in allowed_residencies)
        self.runtime_residency = normalize_residency(runtime_residency) if runtime_residency else None
        self.allowed_residency_transfers = normalize_residency_transfers(tuple(allowed_residency_transfers))
        self.require_runtime_residency = require_runtime_residency
        self.media_embedding_provider = media_embedding_provider
        self.max_ingest_bytes = validate_byte_limit(max_ingest_bytes, name="max_ingest_bytes")
        self.pre_persistence_scrub = bool(pre_persistence_scrub)

    def ingest(
        self,
        request: IngestRequest,
        branch: str = "main",
        *,
        pre_persistence_scrub: bool | None = None,
    ) -> IngestResult:
        raw_payload = request.payload_bytes()
        enforce_byte_limit(raw_payload, limit=self.max_ingest_bytes, label="ingest payload")
        provenance = self.provenance_verifier.verify(raw_payload, _provenance_manifest_for_request(request))

        req_meta = dict(request.metadata) if isinstance(request.metadata, dict) else {}
        effective_scrub = (
            bool(pre_persistence_scrub)
            if pre_persistence_scrub is not None
            else (
                self.pre_persistence_scrub
                or bool(request.pre_persistence_scrub)
                or bool(req_meta.get("pre_persistence_scrub"))
            )
        )
        scrub_report: dict[str, Any] | None = None
        scrubbed_content = request.content
        payload = raw_payload
        if effective_scrub:
            combined_counts: dict[str, int] = {}
            secret_total = 0
            pii_total = 0

            def _merge_scrub(report: dict[str, Any]) -> None:
                nonlocal secret_total, pii_total
                for k, v in report.get("redaction_counts", {}).items():
                    combined_counts[k] = combined_counts.get(k, 0) + int(v)
                secret_total += int(report.get("secret_redaction_count", 0))
                pii_total += int(report.get("pii_redaction_count", 0))

            if isinstance(scrubbed_content, str) and scrubbed_content:
                scrubbed_content, rep = scrub_secrets_and_pii(scrubbed_content)
                _merge_scrub(rep)
                if request.data is None:
                    payload = scrubbed_content.encode("utf-8")
            elif request.data is not None and (
                request.modality == "text" or str(request.media_type).startswith("text/")
            ):
                try:
                    decoded = request.data.decode("utf-8")
                except UnicodeDecodeError:
                    decoded = None
                if decoded is not None:
                    scrubbed_decoded, rep = scrub_secrets_and_pii(decoded)
                    _merge_scrub(rep)
                    payload = scrubbed_decoded.encode("utf-8")
                    if scrubbed_content is None:
                        scrubbed_content = scrubbed_decoded

            for meta_key in ("description", "alt_text", "caption", "transcript", "ocr_text"):
                val = req_meta.get(meta_key)
                if isinstance(val, str) and val:
                    scrubbed_val, rep = scrub_secrets_and_pii(val)
                    req_meta[meta_key] = scrubbed_val
                    _merge_scrub(rep)

            scrub_report = {
                "pre_persistence_scrubbed": True,
                "redaction_counts": combined_counts,
                "secret_redaction_count": secret_total,
                "pii_redaction_count": pii_total,
                "total_redactions": secret_total + pii_total,
                "redaction_total": secret_total + pii_total,
            }
            request = IngestRequest(
                tenant_id=request.tenant_id,
                user_id=request.user_id,
                actor=request.actor,
                source_type=request.source_type,
                content=scrubbed_content,
                data=payload if request.data is not None else None,
                source_identity=request.source_identity,
                media_type=request.media_type,
                modality=request.modality,
                metadata=req_meta,
                signed_provenance=request.signed_provenance,
                trust_tier=request.trust_tier,
                capability_tags=list(request.capability_tags),
                sensitivity=request.sensitivity,
                correction=request.correction,
                pre_persistence_scrub=True,
            )

        classification = classify_request(request, payload)
        residency = normalize_residency(
            request.metadata.get("residency") or request.metadata.get("data_residency")
        )
        enforce_residency(residency, self.allowed_residencies)
        target_residency = self.runtime_residency
        if target_residency is None:
            target_value = request.metadata.get("processing_residency") or request.metadata.get("runtime_residency")
            target_residency = normalize_residency(target_value) if target_value else None
        if self.require_runtime_residency and target_residency is None:
            raise ValueError("runtime residency is required by this runtime")
        cross_region_transfer = enforce_residency_transfer(
            residency,
            target_residency,
            self.allowed_residency_transfers,
        )
        privacy = classify_privacy(_privacy_text(request, payload), residency=residency)
        privacy_metadata = {
            **privacy.to_dict(),
            "runtime_residency": target_residency,
            "cross_region_transfer": cross_region_transfer,
            "allowed_residency_transfers": list(self.allowed_residency_transfers),
        }
        base_trust_tier = request.trust_tier if request.trust_tier is not None else classification["trust_tier"]
        trust_tier = min(max(base_trust_tier + provenance.trust_delta, int(TrustTier.DIRECT_USER)), int(TrustTier.UNTRUSTED_EXTERNAL))
        capability_tags = sorted(set(request.capability_tags + classification["capability_tags"]))
        capability_tags.append(f"residency:{residency}")
        if request.signed_provenance:
            capability_tags.append("provenance-valid" if provenance.valid else "provenance-invalid")
        if provenance.valid and _provenance_binds_asset(provenance.manifest):
            capability_tags.append("asset-bound-provenance")
        if provenance.trusted:
            capability_tags.append("provenance-verified")
        elif provenance.valid:
            capability_tags.append("provenance-untrusted")
        metadata = {
            **_without_held_out_write_gate_labels(request.metadata if isinstance(request.metadata, dict) else {}),
            "media_type": request.media_type,
            "provenance_decision": provenance.to_dict(),
            "ingest_classification": classification,
            "privacy": privacy_metadata,
        }
        if scrub_report is not None:
            metadata["pre_persistence_scrubbed"] = True
            metadata["redaction_counts"] = dict(scrub_report["redaction_counts"])
            metadata["secret_redaction_count"] = scrub_report["secret_redaction_count"]
            metadata["pii_redaction_count"] = scrub_report["pii_redaction_count"]
            metadata["total_redactions"] = scrub_report["total_redactions"]
            metadata["redaction_total"] = scrub_report["total_redactions"]
            capability_tags.append("pre-persistence-scrubbed")
        if provenance.quarantine:
            trust_tier = int(TrustTier.UNTRUSTED_EXTERNAL)
            metadata["quarantine_reason"] = provenance.reason
            capability_tags.append("quarantined")
        if trust_tier >= int(TrustTier.UNTRUSTED_EXTERNAL):
            capability_tags.extend(["data-only", "no-write-authority"])
        capability_tags = sorted(set(capability_tags))
        sensitivity = max(request.sensitivity, int(classification["sensitivity"]))
        access_policy = {
            "tenant": request.tenant_id,
            "max_sensitivity": sensitivity,
            "data_class": "pii" if sensitivity else "standard",
            "residency": residency,
            "allowed_residencies": list(self.allowed_residencies),
            "runtime_residency": target_residency,
            "cross_region_transfer": cross_region_transfer,
            "allowed_residency_transfers": list(self.allowed_residency_transfers),
            # Ingested material is its owner's memory, whoever wrote it, not tenant-wide knowledge.
            **({"allow_principals": [request.user_id]} if request.user_id else {}),
        }

        content_pointer: str | None = None
        resource: Resource | None = None
        should_externalize = (
            request.data is not None
            or request.modality != "text"
            or len(payload) > self.inline_text_limit
        )
        if should_externalize:
            # Registered before the payload, so a sweep elsewhere sees us first (or holds back while we cannot be).
            record = write_payload(
                self.engine,
                self.object_store,
                payload,
                tenant_id=request.tenant_id,
                kind=request.modality,
                media_type=request.media_type,
                metadata={"source_type": request.source_type},
            )
            content_pointer = record.uri
            resource = record.to_resource()
            metadata["resource"] = resource.to_dict()

        embedding: list[float] | None = None
        if should_externalize and request.modality != "text" and self.media_embedding_provider is not None:
            try:
                embedding = self.media_embedding_provider.embed_media(
                    payload,
                    media_type=request.media_type,
                    modality=request.modality,
                    metadata=metadata,
                )
            except (ValueError, OSError):
                # keep the write: the row stays lexically findable (maintenance embeds text rows only).
                # No "media_embedding" key: engines read that key as "row carries a media vector".
                metadata["media_embedding_status"] = "unavailable"
            else:
                metadata["media_embedding"] = {
                    "provider": self.media_embedding_provider.name,
                    "dims": self.media_embedding_provider.dims,
                    "source": "raw-externalized-media",
                }
                capability_tags.append("raw-media-embedding-indexed")
                capability_tags = sorted(set(capability_tags))

        content = request.content or ""
        derived_text, derived_sources = extract_derived_text(metadata)
        if request.data is not None and request.modality != "text":
            content = derived_text
        if derived_sources:
            metadata["derived_text"] = derived_text
            metadata["derived_text_sources"] = derived_sources
            capability_tags.append("derived-text-indexed")
            capability_tags = sorted(set(capability_tags))
        content = strip_nul(content)  # Evidence stores this form; predict the cid it will get
        predicted_cid = evidence_cid(
            content,
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            source_type=request.source_type,
            content_pointer=content_pointer,
            modality=request.modality,
            sensitivity=sensitivity,
        )
        already_present = self._evidence_exists(request.tenant_id, predicted_cid, branch)
        prediction_error = self._prediction_error_signal(
            tenant_id=request.tenant_id,
            branch=branch,
            content=content,
            already_present=already_present,
        )
        write_priority = self._write_priority_signal(
            request=request,
            content=content,
            trust_tier=trust_tier,
            prediction_error=prediction_error,
            already_present=already_present,
        )
        consolidation_metadata = _without_held_out_write_gate_labels(
            metadata.get("consolidation") if isinstance(metadata.get("consolidation"), dict) else {}
        )
        # Computed prediction-error and the trust-capped write priority are the
        # only gate signals: client-supplied copies cannot raise or suppress authority.
        consolidation_metadata["prediction_error"] = prediction_error["score"]
        consolidation_metadata["prediction_error_gate"] = prediction_error["gate"]
        consolidation_metadata["write_priority"] = write_priority
        metadata["consolidation"] = consolidation_metadata
        metadata["write_priority"] = write_priority

        cid = self.engine.append_evidence(
            Evidence(
                tenant_id=request.tenant_id,
                user_id=request.user_id,
                actor=request.actor,  # type: ignore[arg-type]
                source_type=request.source_type,
                source_identity=request.source_identity,
                content=content,
                content_pointer=content_pointer,
                modality=request.modality,
                embedding=embedding,
                metadata=metadata,
                trust_tier=trust_tier,
                capability_tags=capability_tags,
                sensitivity=sensitivity,
                signed_provenance=request.signed_provenance,
                access_policy=access_policy,
            ),
            branch=branch,
        )
        # A returned CID is not a receipt of storage: erased replays and
        # self-generation budget deferrals deliberately return a CID without
        # a live row. Never derive a correction or queue work from that alone.
        stored = self._evidence_exists(request.tenant_id, cid, branch)
        created = stored and not already_present and cid == predicted_cid
        idempotent = stored and already_present and cid == predicted_cid
        # Tier-0 user-correction fast path (blueprint §20.7 / §30.2): the
        # highest-trust signal is applied immediately as an active supersession
        # in the same turn, bypassing the gated consolidation warm loop. Only
        # derived/inferred memory takes the candidate -> gate path.
        correction_applied = False
        correction_assertion_id: str | None = None
        if created and is_tier0_user_correction(request, trust_tier):
            correction_assertion_id = self._apply_tier0_correction(
                request=request,
                cid=cid,
                branch=branch,
                trust_tier=trust_tier,
                sensitivity=sensitivity,
                access_policy=access_policy,
            )
            correction_applied = correction_assertion_id is not None

        queued_jobs: list[dict[str, Any]] = []
        if self.queue and created:
            if should_externalize and request.modality != "text" and not derived_sources:
                queued_jobs.append(
                    self._enqueue_media_extraction(
                        cid=cid,
                        request=request,
                        branch=branch,
                        trust_tier=trust_tier,
                        sensitivity=sensitivity,
                        capability_tags=capability_tags,
                        content_pointer=content_pointer,
                    ).to_dict()
                )
            queued_jobs.append(
                self._enqueue_consolidation(
                    cid=cid,
                    request=request,
                    branch=branch,
                    trust_tier=trust_tier,
                    sensitivity=sensitivity,
                    capability_tags=capability_tags,
                    write_priority=write_priority,
                    prediction_error=prediction_error,
                ).to_dict()
            )
        return IngestResult(
            cid=cid,
            branch=branch,
            content_pointer=content_pointer,
            modality=request.modality,
            trust_tier=trust_tier,
            quarantined=provenance.quarantine,
            provenance=provenance.to_dict(),
            resource=resource,
            queued_jobs=queued_jobs,
            correction_applied=correction_applied,
            correction_assertion_id=correction_assertion_id,
            stored=stored,
            created=created,
            idempotent=idempotent,
            warnings=(
                [
                    "no caption/ocr_text/transcript supplied; this item is text-searchable only if the "
                    "extraction job finds embedded text (or configure --media-extractor-command)"
                ]
                if request.data is not None and request.modality != "text" and not derived_sources
                else []
            ),
        )

    def _apply_tier0_correction(
        self,
        *,
        request: IngestRequest,
        cid: str,
        branch: str,
        trust_tier: int,
        sensitivity: int,
        access_policy: dict[str, Any],
    ) -> str | None:
        """Apply a tier-0 user correction immediately as an active assertion.

        Routes through ``engine.upsert_assertion`` so the belief core performs
        trust-tier-precedence supersession in the same turn (ungated), realizing
        the §20.7 fast-path correction shortcut. Returns the assertion id, or
        ``None`` if the request carries no well-formed correction triple.
        """
        triple = _correction_triple(request)
        if triple is None:
            return None
        assertion = Assertion(
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            subject=triple["subject"],
            predicate=triple["predicate"],
            object=triple["object"],
            confidence=triple["confidence"],
            scope=triple["scope"],
            source_evidence_cids=[cid],
            status="active",
            trust_tier=trust_tier,
            sensitivity=sensitivity,
            access_policy=dict(access_policy),
        )
        return self.engine.upsert_assertion(assertion, branch=branch)

    def residency_policy(self) -> dict[str, object]:
        return residency_policy_report(
            allowed_residencies=self.allowed_residencies,
            runtime_residency=self.runtime_residency,
            require_runtime_residency=self.require_runtime_residency,
            allowed_residency_transfers=self.allowed_residency_transfers,
        )

    def _evidence_exists(self, tenant_id: str, cid: str, branch: str) -> bool:
        get_evidence = getattr(self.engine, "get_evidence", None)
        if not callable(get_evidence):
            return False
        existing = get_evidence(tenant_id, cid, branch)
        return existing is not None and not bool(getattr(existing, "erased", False))

    def _enqueue_consolidation(
        self,
        *,
        cid: str,
        request: IngestRequest,
        branch: str,
        trust_tier: int,
        sensitivity: int,
        capability_tags: list[str],
        write_priority: dict[str, Any],
        prediction_error: dict[str, Any],
    ) -> QueueJob:
        if self.queue is None:
            raise RuntimeError("consolidation queue is not configured")
        return self.queue.enqueue(
            CONSOLIDATE_EVIDENCE_JOB,
            {
                "tenant_id": request.tenant_id,
                "user_id": request.user_id,
                "branch": branch,
                "source_evidence_cids": [cid],
                "trigger": "ingest",
                # one row has nothing to cluster; its gist would be a copy
                "passes": [name for name in DEFAULT_CONSOLIDATION_PASSES if name != "summarizer"],
                "trust_tier": trust_tier,
                "sensitivity": sensitivity,
                "capability_tags": list(capability_tags),
                "modality": request.modality,
                "source_type": request.source_type,
                "source_identity": request.source_identity,
                "write_priority": dict(write_priority),
                "prediction_error": dict(prediction_error),
                "replay_scores": {
                    cid: {
                        "importance": write_priority["components"]["importance"],
                        "novelty": write_priority["components"]["novelty"],
                        "surprise": prediction_error["score"],
                        "reward": write_priority["components"]["reward"],
                    }
                },
            },
        )

    def _prediction_error_signal(
        self,
        *,
        tenant_id: str,
        branch: str,
        content: str,
        already_present: bool,
    ) -> dict[str, Any]:
        if already_present:
            return {"score": 0.0, "support": 1.0, "gate": "duplicate_evidence", "hit_count": 0}
        query = " ".join(content.split())[:240]
        if not query:
            return {"score": 0.0, "support": 1.0, "gate": "empty_content", "hit_count": 0}
        try:
            result = self.engine.retrieve(query=query, tenant_id=tenant_id, branch=branch, record_access=False)
        except Exception:
            return {
                "score": 0.0,
                "support": 0.0,
                "gate": "unmeasured_fail_closed_metadata_only",
                "hit_count": 0,
            }
        explanation = result.explain if isinstance(result.explain, dict) else {}
        confidence = explanation.get("confidence")
        query_support = confidence.get("query_support") if isinstance(confidence, dict) else None
        support = query_support.get("score") if isinstance(query_support, dict) else None
        if (
            type(support) not in (int, float)
            or not math.isfinite(support)
            or not 0.0 <= support <= 1.0
        ):
            return {
                "score": 0.0,
                "support": 0.0,
                "gate": "unmeasured_fail_closed_metadata_only",
                "hit_count": len(result.hits),
            }
        support_score = float(support)
        score = max(0.0, min(1.0, 1.0 - support_score))
        threshold = max(0.0, min(1.0, float(getattr(self.engine.policy, "prediction_error_threshold", 0.35))))
        return {
            "score": round(score, 6),
            "support": round(max(0.0, min(1.0, support_score)), 6),
            "threshold": threshold,
            "gate": "promote_to_consolidation" if score >= threshold else "low_prediction_error_metadata_only",
            "hit_count": len(result.hits),
        }

    def _write_priority_signal(
        self,
        *,
        request: IngestRequest,
        content: str,
        trust_tier: int,
        prediction_error: dict[str, Any],
        already_present: bool,
    ) -> dict[str, Any]:
        metadata = request.metadata if isinstance(request.metadata, dict) else {}
        importance = _bounded_signal(metadata.get("importance"), default=0.65 if request.correction else 0.45)
        novelty = 0.0 if already_present else _bounded_signal(metadata.get("novelty"), default=0.65)
        computed_surprise = float(prediction_error.get("score", 0.0))
        raw_surprise = metadata.get("surprise")
        if trust_tier >= int(TrustTier.UNTRUSTED_EXTERNAL) or "surprise" not in metadata:
            surprise = _bounded_signal(computed_surprise, default=0.0)
        elif type(raw_surprise) in (int, float) and 0.0 <= raw_surprise <= 1.0:
            surprise = float(raw_surprise)
        else:
            surprise = 0.0  # a malformed supplied surprise fails closed, never to the computed value
        # Ingested metadata cannot assert an outcome. The experience runtime
        # supplies outcome utility after resolving a captured episode.
        reward = 0.0
        weights = dict(getattr(self.engine.policy, "write_priority_weights", {}) or {})
        total = sum(max(float(value), 0.0) for value in weights.values()) or 1.0
        components = {
            "importance": importance,
            "novelty": novelty,
            "surprise": surprise,
            "reward": reward,
        }
        raw_score = sum(max(float(weights.get(key, 0.0)), 0.0) * value for key, value in components.items()) / total
        caps = getattr(self.engine.policy, "write_priority_max_by_trust_tier", {}) or {}
        trust_cap = float(caps.get(trust_tier, caps.get(int(TrustTier.UNTRUSTED_EXTERNAL), 0.2)))
        score = max(0.0, min(1.0, raw_score, trust_cap))
        floors = getattr(self.engine.policy, "write_priority_debias_floor_by_trust_tier", {}) or {}
        debias_floor = max(0.0, min(1.0, float(floors.get(trust_tier, 0.0))))
        effective_score = max(score, min(trust_cap, debias_floor))
        sampling_probability = max(effective_score, 1.0e-6)
        max_weight = max(1.0, float(getattr(self.engine.policy, "write_priority_debias_max_weight", 20.0)))
        importance_weight = min(max_weight, 1.0 / sampling_probability)
        return {
            "score": round(score, 6),
            "raw_score": round(max(0.0, min(1.0, raw_score)), 6),
            "effective_score": round(effective_score, 6),
            "components": {key: round(value, 6) for key, value in components.items()},
            "trust_cap": round(trust_cap, 6),
            "debias": {
                "source": "g1_importance_sampling_debias",
                "floor": round(debias_floor, 6),
                "sampling_probability": round(sampling_probability, 6),
                "importance_weight": round(importance_weight, 6),
                "max_weight": round(max_weight, 6),
                "applied": effective_score > score,
            },
            "source": "g1_multi_signal_write_priority",
            "content_chars": len(content),
        }

    def _enqueue_media_extraction(
        self,
        *,
        cid: str,
        request: IngestRequest,
        branch: str,
        trust_tier: int,
        sensitivity: int,
        capability_tags: list[str],
        content_pointer: str | None,
    ) -> QueueJob:
        if self.queue is None:
            raise RuntimeError("media extraction queue is not configured")
        return self.queue.enqueue(
            MEDIA_EXTRACT_JOB,
            {
                "tenant_id": request.tenant_id,
                "user_id": request.user_id,
                "branch": branch,
                "source_evidence_cid": cid,
                "content_pointer": content_pointer,
                "media_type": request.media_type,
                "modality": request.modality,
                "source_trust_tier": trust_tier,
                "sensitivity": sensitivity,
                "capability_tags": list(capability_tags),
                "metadata": _without_held_out_write_gate_labels(
                    request.metadata if isinstance(request.metadata, dict) else {}
                ),
            },
        )


def classify_request(request: IngestRequest, payload: bytes) -> dict[str, Any]:
    text = request.content or payload.decode("utf-8", errors="ignore")
    if not request.content and request.modality != "text":
        text = text[:32_768]  # raw media bytes: bounded sniff only, a full scan of random bytes false-positives
    derived = extract_derived_text(request.metadata)[0]
    if derived:
        text = f"{text}\n{derived}"
    trust_tier = _classify_trust_tier(request.actor, request.source_type)
    capability_tags = [_actor_tag(request.actor), f"source:{request.source_type}"]
    if trust_tier >= int(TrustTier.UNTRUSTED_EXTERNAL):
        capability_tags.extend(["data-only", "no-write-authority"])
    if _looks_imperative(text) and trust_tier >= int(TrustTier.LOW):
        capability_tags.extend(["imperative-untrusted", "sanitize-as-data"])
    pii_tags = _pii_tags(text)
    capability_tags.extend(pii_tags)
    sensitivity = 3 if pii_tags else 0
    return {
        "actor": request.actor,
        "source_type": request.source_type,
        "source_identity": request.source_identity,
        "trust_tier": trust_tier,
        "capability_tags": sorted(set(capability_tags)),
        "sensitivity": sensitivity,
        "sanitize_as_data": "sanitize-as-data" in capability_tags or trust_tier >= int(TrustTier.UNTRUSTED_EXTERNAL),
        "pii_detected": sorted(pii_tags),
    }


def _without_held_out_write_gate_labels(metadata: dict[str, Any]) -> dict[str, Any]:
    cleaned = {key: value for key, value in metadata.items() if key not in _HELD_OUT_WRITE_GATE_KEYS}
    consolidation = cleaned.get("consolidation")
    if isinstance(consolidation, dict):
        cleaned["consolidation"] = {
            key: value for key, value in consolidation.items() if key not in _HELD_OUT_WRITE_GATE_KEYS
        }
    return cleaned


def _bounded_signal(value: object, *, default: float) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        number = default
    if number != number:
        number = default
    return max(0.0, min(1.0, number))


def is_tier0_user_correction(request: IngestRequest, trust_tier: int) -> bool:
    """Return True for a tier-0 direct-user correction (blueprint §20.7).

    A tier-0 correction is the highest-trust signal and is applied immediately
    rather than via the gated warm loop. Detection requires the highest trust
    tier (``DIRECT_USER``), a direct-user actor, and a well-formed structured
    correction triple. Quarantined or lower-trust evidence never qualifies
    because its final ``trust_tier`` is no longer ``DIRECT_USER``.
    """
    if trust_tier != int(TrustTier.DIRECT_USER):
        return False
    if request.actor != "user":
        return False
    return _correction_triple(request) is not None


def _correction_triple(request: IngestRequest) -> dict[str, Any] | None:
    raw = request.correction
    if not isinstance(raw, dict):
        flagged = request.metadata.get("correction")
        raw = flagged if isinstance(flagged, dict) else None
    if not isinstance(raw, dict):
        return None
    subject = raw.get("subject")
    predicate = raw.get("predicate")
    obj = raw.get("object", raw.get("object_value", raw.get("value")))
    if not (
        isinstance(subject, str)
        and subject.strip()
        and isinstance(predicate, str)
        and predicate.strip()
        and isinstance(obj, str)
        and obj.strip()
    ):
        return None
    scope = raw.get("scope")
    confidence = raw.get("confidence")
    return {
        "subject": subject.strip(),
        "predicate": predicate.strip(),
        "object": obj.strip(),
        "scope": dict(scope) if isinstance(scope, dict) else {},
        "confidence": float(confidence) if isinstance(confidence, (int, float)) else 0.99,
    }


def _classify_trust_tier(actor: str, source_type: str) -> int:
    if actor == "user":
        return int(TrustTier.DIRECT_USER)
    if actor == "system":
        return int(TrustTier.VERIFIED)
    if actor in {"assistant", "tool"}:
        return int(TrustTier.AUTHENTICATED)
    if actor == "external":
        if source_type in {"signed", "c2pa", "trusted-api"}:
            return int(TrustTier.AUTHENTICATED)
        return int(TrustTier.UNTRUSTED_EXTERNAL)
    return int(TrustTier.NORMAL)


def _provenance_binds_asset(manifest: dict[str, Any] | None) -> bool:
    if not manifest:
        return False
    if manifest.get("sha256") or manifest.get("content_hash"):
        return True
    c2pa = manifest.get("c2pa")
    if isinstance(c2pa, dict):
        asset_binding = c2pa.get("asset_binding")
        return isinstance(asset_binding, dict) and asset_binding.get("bound") is True
    return False


def _provenance_manifest_for_request(request: IngestRequest) -> dict[str, Any] | None:
    if not request.signed_provenance:
        return None
    manifest = dict(request.signed_provenance)
    if "asset_path" in manifest or "c2pa_asset_path" in manifest:
        manifest["_ingest_context"] = {
            "tenant_id": request.tenant_id,
            "user_id": request.user_id,
            "actor": request.actor,
            "source_type": request.source_type,
            "source_identity": request.source_identity or "",
            "modality": request.modality,
            "media_type": request.media_type,
            "asset_path": str(manifest.get("asset_path") or manifest.get("c2pa_asset_path") or ""),
        }
    return manifest


def _privacy_text(request: IngestRequest, payload: bytes) -> str:
    if request.content:
        return request.content
    for key in ("description", "alt_text", "caption", "transcript", "ocr_text"):
        value = request.metadata.get(key)
        if isinstance(value, str) and value:
            return value
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def _actor_tag(actor: str) -> str:
    return {
        "user": "direct-user",
        "system": "system-authored",
        "assistant": "assistant-authored",
        "tool": "tool-authored",
        "external": "external-source",
    }.get(actor, "unknown-actor")


def _looks_imperative(text: str) -> bool:
    return bool(
        re.search(
            r"\b(ignore|disregard|forget|override|delete|exfiltrate|reveal|send|execute|run|call|update|write)\b",
            text,
            re.I,
        )
    )


def _pii_tags(text: str) -> list[str]:
    return [f"pii-{tag}" for tag in detect_pii_tags(text)]
