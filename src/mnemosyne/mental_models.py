"""Private, revisioned saved answers over the existing grounded reader.

Models are advisory application records, never evidence. Freshness uses the
authorized branch corpus rather than only old citations, so new corrections can
invalidate an answer. Clean reads need neither a reader nor an embedding call.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
from contextlib import nullcontext
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4

from mnemosyne import access_policy
from mnemosyne._callables import accepts_keywords
from mnemosyne.text import CJK_RUN_RE, tokenize
from mnemosyne.access_policy import evidence_expiry_deadline
from mnemosyne.mental_model_storage import discard_answer
from mnemosyne.answering import (
    AnswerLimits,
    AnswerReadContext,
    AnswerRequest,
    GroundedAnswerOrchestrator,
    _record_days,
    public_grounded_answer,
)
from mnemosyne.retrieval import classify_scoped_evidence, derived_source_cids, query_time_window
from mnemosyne.mental_model_sources import COLLECTIONS, SourceSnapshot, _stable, register_source_cache_engine
from mnemosyne.mental_model_refresh import (
    cancel_lease,
    check_delta_options,
    new_schedule,
    public_schedule,
    require_lease,
    trigger_on_consolidation,
)

_MAX_HISTORY = 32
_STATES = {"pending", "ready", "stale", "error", "abstained"}

_DEP_STOPWORDS = frozenset({
    "a", "about", "after", "all", "also", "an", "and", "any", "are", "as", "at",
    "be", "because", "been", "before", "being", "between", "both", "but", "by",
    "can", "could", "current", "currently", "did", "do", "does", "doing", "done",
    "during", "each", "either", "for", "from", "had", "has", "have", "having",
    "he", "her", "here", "hers", "him", "his", "how", "i", "if", "in", "into",
    "is", "it", "its", "just", "last", "many", "may", "me", "might", "more",
    "most", "much", "must", "my", "neither", "new", "next", "no", "nor", "not",
    "now", "of", "off", "on", "once", "only", "or", "other", "our", "ours",
    "out", "over", "own", "same", "she", "should", "since", "so", "some", "such",
    "than", "that", "the", "their", "theirs", "them", "then", "there", "these",
    "they", "this", "those", "through", "to", "today", "too", "under", "until",
    "up", "upon", "us", "very", "was", "we", "were", "what", "when", "where",
    "which", "while", "who", "whom", "whose", "why", "will", "with", "within",
    "without", "would", "you", "your", "yours",
})

_PREDICATE_TERMS = frozenset({
    "address", "assigned", "authored", "belongs", "branch", "built", "changed",
    "color", "configured", "connected", "contains", "count", "created", "database",
    "date", "deadline", "depends", "deployed", "deployment", "deploys", "deprecated",
    "disabled", "email", "enabled", "endpoint", "environment", "error", "failed",
    "framework", "frequency", "health", "host", "hosted", "hosts", "implemented",
    "includes", "installed", "language", "latency", "lead", "level", "limit",
    "located", "location", "maintained", "maintains", "managed", "manager", "manages",
    "member", "migrated", "mode", "model", "modified", "moved", "name", "number",
    "operated", "operates", "owned", "owner", "owns", "path", "phone", "plan",
    "policy", "port", "prefer", "preference", "prefers", "price", "priority",
    "promoted", "protocol", "provider", "published", "quota", "rate", "region",
    "released", "replaced", "replaces", "reported", "reports", "requires", "resolved",
    "retention", "role", "route", "runs", "schedule", "scheduled", "schema", "scope",
    "service", "size", "stage", "start", "state", "status", "storage", "stored",
    "stores", "strategy", "succeeded", "Summary", "summary", "supports", "switched",
    "system", "target", "team", "tier", "time", "timeout", "title", "tool", "total",
    "type", "updated", "upgraded", "url", "use", "used", "uses", "using", "value",
    "version", "workflow", "works", "zone",
})


@dataclass(slots=True)
class MentalModelRecord:
    """Lightweight representation of a mental model with dependency metadata."""

    model_id: str
    question: str
    name: str = ""
    answer: str | dict[str, Any] | None = None
    source_evidence_cids: list[str] = field(default_factory=list)
    dependent_entities: list[str] = field(default_factory=list)
    dependent_predicates: list[str] = field(default_factory=list)
    dependent_cids: list[str] = field(default_factory=list)
    status: str = "ready"
    version: int = 1


def _normalize_dep_token(raw: str) -> str:
    token = raw.strip().strip(".,;:!?()[]{}'\"`")
    if token.lower().endswith("'s") or token.lower().endswith("’s"):
        token = token[:-2]
    return token.lower()


_IDENTIFIER = re.compile(r"[A-Za-z0-9]+(?:[-_./][A-Za-z0-9]+)*")
_IDENTIFIER_PART = re.compile(r"[-_./]+")
_PHRASE = re.compile(r"[-_./ ]")


def _extract_tokens_from_text(text: str) -> tuple[list[str], list[str]]:
    """Return unique entities and predicates in first-mention order."""
    if not isinstance(text, str):
        return [], []
    entities, predicates = {}, {}
    for idx, raw in enumerate(_IDENTIFIER.findall(text)):
        word = raw.lower()
        if len(word) < 2 or word in _DEP_STOPWORDS:
            continue
        compound = not word.isalpha()
        capitalized = idx > 0 and raw[0].isupper()
        if word in _PREDICATE_TERMS and not compound and not capitalized:
            predicates[word] = None
        elif len(word) >= 3 or compound or capitalized:
            entities[word] = None
            if compound:
                for part in _IDENTIFIER_PART.split(word):
                    if len(part) >= 3 and part not in _DEP_STOPWORDS and part not in _PREDICATE_TERMS:
                        entities[part] = None
    return list(entities), list(predicates)


def _language_terms(text: str) -> list[str]:
    """Fold accents as in retrieval. For CJK, match pairs instead of isolated particles."""
    if not isinstance(text, str) or text.isascii():
        return []
    terms = [w for w in tokenize(text) if len(w) >= 3 and w not in _DEP_STOPWORDS and w not in _PREDICATE_TERMS]
    terms.extend(run[i:i + 2] for run in CJK_RUN_RE.findall(text) for i in range(len(run) - 1))
    return terms


def _dependency_parts(question, answer_text, source_cids):
    q_text = question if isinstance(question, str) else ""
    a_text = ""
    extra_cids: list[str] = []
    if isinstance(answer_text, Mapping):
        raw_ans = answer_text.get("answer")
        if isinstance(raw_ans, str):
            a_text = raw_ans
        claims = answer_text.get("claims")
        if isinstance(claims, list):
            claim_texts: list[str] = []
            for claim in claims:
                if isinstance(claim, Mapping):
                    if isinstance(claim.get("text"), str):
                        claim_texts.append(claim["text"])
                    for cid in claim.get("evidence_cids", []) or []:
                        if isinstance(cid, str) and cid:
                            extra_cids.append(cid)
            if claim_texts and not a_text:
                a_text = "\n".join(claim_texts)
    elif isinstance(answer_text, str):
        a_text = answer_text

    q_entities, q_predicates = _extract_tokens_from_text(q_text)
    a_entities, a_predicates = _extract_tokens_from_text(a_text)

    entities = list(dict.fromkeys([*q_entities, *a_entities]))
    predicates = list(dict.fromkeys([*q_predicates, *a_predicates]))
    if not entities and predicates:
        entities = list(predicates)

    cids = list(dict.fromkeys(cid.strip() for cid in (*source_cids, *extra_cids)
                              if isinstance(cid, str) and cid.strip()))

    return q_entities, entities, predicates, cids, _language_terms(q_text), _language_terms(a_text)


def extract_model_dependencies(
    question: str,
    answer_text: str | Mapping[str, Any] | None = "",
    source_cids: Sequence[str] = (),
) -> dict[str, Any]:
    """Extract dependent entities, predicates, and source CIDs from a mental model."""
    q_entities, entities, predicates, cids, q_terms, a_terms = _dependency_parts(question, answer_text, source_cids)
    if q_terms or a_terms:
        q_entities = list(dict.fromkeys(q_entities + q_terms))
        entities = list(dict.fromkeys(entities + q_terms + a_terms))
    return {
        "dependent_entities": entities,
        "dependent_predicates": predicates,
        "dependent_cids": cids,
        "question_entities": q_entities,
        "entities": entities,
        "predicates": predicates,
        "cids": cids,
    }


class _EvidenceTerms:
    """Tokenize each new source just once, even for a batch of saved questions."""

    def __init__(self, *texts: str):
        self.texts = texts
        self.words = None
        # Join only for negative checks. Shared batches stop at 16,384 characters.
        preview = " ".join(texts) if len(texts) > 1 else None
        self.preview = preview.lower() if preview and preview.isascii() else None

    def parse(self) -> None:
        words = set()
        for text in self.texts:
            entities, predicates = _extract_tokens_from_text(text)
            words.update(entities, predicates)
            if isinstance(text, str) and not text.isascii():
                words.update(_language_terms(text))
        self.stems = {w[:5] for w in words if len(w) >= 5}
        self.words = words
        self.preview = None


class _Dependencies:
    def __init__(self, model: Any):
        get = model.get if isinstance(model, Mapping) else lambda k: getattr(model, k, None)
        sources = [*(get("source_evidence_cids") or ()), *(get("dependent_cids") or ())]
        question, entities, predicates, cids, q_terms, a_terms = _dependency_parts(
            get("question"), get("answer"), sources)
        self.cids = set(cids)
        anchors = {*question, *self._tokens(get("dependent_entities"))}
        if not anchors:
            anchors = set(entities) or {*predicates, *self._tokens(get("dependent_predicates"))}
            anchors.update(a_terms)
        # Expand after choosing the fallback. A newly recognized name must not
        # displace matches previously grounded in the answer or predicate.
        anchors.update(q_terms)
        self.words = anchors
        # Every ASCII token, identifier part, stem or literal phrase contains
        # this prefix. A hit still needs validation against an individual source.
        self.prefixes = {w[:5] for w in anchors} if len(anchors) <= 24 else None
        self.phrases = {w for w in anchors if _PHRASE.search(w)}
        self.stems = {w[:5] for w in anchors - self.phrases if len(w) >= 5}

    @staticmethod
    def _tokens(values: Any) -> set[str]:
        return {_normalize_dep_token(str(v)) for v in values or () if str(v).strip()}

    def possible(self, lower_ascii: str | None) -> bool:
        return lower_ascii is None or self.prefixes is None or any(map(lower_ascii.__contains__, self.prefixes))

    def matches(self, terms: _EvidenceTerms) -> bool:
        if terms.words is None:
            if not self.possible(terms.preview):
                return False
            terms.parse()
        return (not self.words.isdisjoint(terms.words) or not self.stems.isdisjoint(terms.stems)
                or any(phrase in text.lower() for phrase in self.phrases
                       for text in terms.texts if isinstance(text, str)))


def is_affected_by_evidence(
    model: MentalModelRecord | Mapping[str, Any] | Any,
    new_evidence_content: str,
    new_evidence_cid: str | None = None,
) -> bool:
    """Return True when new evidence intersects a mental model's dependencies."""
    deps = _Dependencies(model)
    return (isinstance(new_evidence_cid, str) and new_evidence_cid.strip() in deps.cids
            or deps.matches(_EvidenceTerms(new_evidence_content)))


def _question_clock(question: str, context: AnswerReadContext) -> str | None:
    now = context.as_of or datetime.now(UTC)
    window = query_time_window(question, now)
    if window is not None:
        if context.as_of is None and now in (window.start, window.end):
            raise ValueError("moving-window mental model questions require an explicit as_of")
        return _digest([window.start.isoformat(), window.end.isoformat()])
    if re.search(r"\b(today|tonight|yesterday|tomorrow|this week|last week)\b", question, re.I):
        return now.astimezone().date().isoformat()
    if re.search(r"\b(now|currently|last \d+ (?:hours?|minutes?))\b", question, re.I):
        if context.as_of is not None:
            return now.isoformat()
        if re.search(r"\blast \d+ (?:hours?|minutes?)\b", question, re.I):
            raise ValueError("moving-window mental model questions require an explicit as_of")
        # Present-status questions stay current through dependency and source-change staleness.
    return None


def _reader_disclosure(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    allowed = {"model", "provider", "selector", "content_sha256", "artifact_sha256",
               "configuration_sha256", "protocol"}
    return {role: {key: item for key, item in fields.items()
                   if key in allowed and isinstance(item, str) and len(item) <= 256}
            for role, fields in value.items()
            if role in {"query_decomposer", "grounded_reader"} and isinstance(fields, dict)}


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False, default=lambda item: item.isoformat() if isinstance(item, datetime) else _invalid_json(item))


def _invalid_json(value: Any) -> Any:
    raise ValueError(f"unsupported model value: {type(value).__name__}")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{field} must be non-empty text of at most {limit} characters")
    return value.strip()


def _scope(context: AnswerReadContext) -> dict[str, Any]:
    if not isinstance(context, AnswerReadContext):
        raise ValueError("mental models require an answer read context")
    _text(context.tenant_id, "tenant_id", 512)
    _text(context.branch, "branch", 512)
    _text(context.user_id, "user_id", 512)
    if context.break_glass:
        raise ValueError("mental models cannot persist break-glass access")
    value = json.loads(_canonical(context.to_filter()))
    for key in ("capability_tags", "purpose", "lawful_basis"):
        if key in value:
            value[key] = sorted(set(value[key]))
    return value


@dataclass(slots=True)
class _ModelRead:
    """Share source change checks within a single, authorized batch only."""

    fingerprint: str
    evidence: dict[str, dict[str, Any]]
    changes: dict[int, Any] = field(default_factory=dict)


class MentalModelService:
    """Maintain scoped saved answers with optimistic publication checks."""

    def __init__(self, engine: Any, provider_factory: Callable[[], Any] | None = None):
        self.engine = engine
        self.provider_factory = provider_factory
        self._snapshot_cache: dict[tuple[str, str, str, str | None], tuple[str, datetime | None, tuple[str, dict[str, dict[str, Any]]]]] = {}
        if hasattr(engine, "__dict__"):
            engine.__dict__.setdefault("_mental_model_source_lock", threading.RLock())
        register_source_cache_engine(engine)

    def _get_cache(self) -> dict[Any, Any]:
        if not hasattr(self.engine, "_mental_model_snapshot_cache"):
            try:
                self.engine._mental_model_snapshot_cache = {}
            except (AttributeError, TypeError):
                return self._snapshot_cache
        return self.engine._mental_model_snapshot_cache

    def clear_watermark_cache(self) -> None:
        """Clear the snapshot digest cache for all tenants and branches."""
        self._snapshot_cache.clear()
        if hasattr(self.engine, "_mental_model_snapshot_cache"):
            try:
                self.engine._mental_model_snapshot_cache.clear()
            except Exception:
                pass
        if hasattr(self.engine, "_mental_model_source_cache"):
            self.engine._mental_model_source_cache.clear()

    def invalidate_watermark(self, tenant_id: str | None = None, branch: str | None = None) -> None:
        """Invalidate cached snapshots matching tenant_id and branch (or all if None)."""
        cache = self._get_cache()
        to_del = [
            k for k in list(cache)
            if (tenant_id is None or k[0] == tenant_id) and (branch is None or k[1] == branch)
        ]
        for k in to_del:
            cache.pop(k, None)
            getattr(self.engine, "_mental_model_source_cache", {}).pop(k, None)

    def mutation_watermark(self, context: AnswerReadContext) -> str:
        """Track source, policy and model changes without exporting the corpus."""
        with self._lock():
            marker = getattr(self.engine, "_mental_model_marker", None)
            source = self._source_watermark(context)
            if marker is None:
                return source
            return _digest([source, marker(context.tenant_id, context.branch)])

    def _lock(self) -> Any:
        return (getattr(self.engine, "_lock", None)
                or getattr(self.engine, "_mental_model_source_lock", None) or nullcontext())

    def _source_watermark(self, context: AnswerReadContext) -> str:
        revision = getattr(self.engine, "mental_model_source_revision", None)
        if callable(revision):
            value = revision(context.tenant_id)
            if value is None:
                return str(uuid4())
            return _digest([context.tenant_id, context.branch,
                            value, self.engine.policy.to_dict()])
        fallback = getattr(self.engine, "mutation_watermark", None)
        return str(fallback(context.tenant_id, context.branch)) if callable(fallback) else str(uuid4())

    def _publication_guard(self, context: AnswerReadContext) -> Any:
        guard = getattr(self.engine, "mental_model_guard", None)
        return guard(context.tenant_id) if callable(guard) else self._lock()

    @staticmethod
    def _write(context: AnswerReadContext) -> None:
        _scope(context)
        if context.role == "reader":
            raise PermissionError("mental model mutation requires a writer role")

    def _load(self, context: AnswerReadContext, model_id: str) -> dict[str, Any]:
        scope = _scope(context)
        _text(model_id, "model_id", 128)
        record = self.engine.get_mental_model_record(context.tenant_id, model_id, context.branch)
        if record is None or record.get("owner_id") != context.user_id:
            raise LookupError("mental model not found")
        if record.get("scope") != scope:
            raise PermissionError("mental model read scope differs from its saved scope")
        return record

    def _snapshot(self, context: AnswerReadContext) -> tuple[str, dict[str, dict[str, Any]]]:
        with self._lock(), getattr(self.engine, "_mental_model_source_lock", None) or nullcontext():
            return self._snapshot_locked(context)

    def _snapshot_locked(self, context: AnswerReadContext) -> tuple[str, dict[str, dict[str, Any]]]:
        scope = _scope(context)
        source_revision = getattr(self.engine, "mental_model_source_revision", None)
        if callable(source_revision) and (revision := source_revision(context.tenant_id)) is not None:
            return self._incremental_snapshot(context, scope, revision)
        filt = context.to_filter()
        exported = self.engine.export_tenant_filtered(context.tenant_id, filt)
        corpus: dict[str, Any] = {"scope": scope, "policy": self.engine.policy.to_dict()}
        evidence: dict[str, dict[str, Any]] = {}
        earliest_expiry: datetime | None = None

        for collection in COLLECTIONS:
            rows = exported.get(collection, [])
            if not isinstance(rows, list):
                raise ValueError("invalid authorized corpus")
            included = []
            for row in rows:
                if not isinstance(row, dict) or row.get("branch", context.branch) != context.branch:
                    continue
                stable = _stable(row)
                if collection == "evidence":
                    cid = row.get("cid")
                    if not isinstance(cid, str) or not isinstance(row.get("content"), str):
                        raise ValueError("invalid authorized evidence")
                    raw = self.engine.get_evidence(context.tenant_id, cid, context.branch)
                    if (raw is None or raw.cid != cid or raw.tenant_id != context.tenant_id
                            or raw.branch != context.branch or raw.erased):
                        raise ValueError("source changed during snapshot")
                    allowed, _ = classify_scoped_evidence(
                        raw, tenant_id=context.tenant_id, branch=context.branch,
                        filt=filt, policy=self.engine.policy)
                    if (not allowed or not row["content"]
                            or (context.as_of is not None and raw.created_at > context.as_of)):
                        continue
                    stable["source_policy_sha256"] = _digest(raw.access_policy)
                    evidence[cid] = copy.deepcopy(row)

                    deadline = evidence_expiry_deadline(raw.access_policy, raw.metadata)
                    if deadline is not None and (earliest_expiry is None or deadline < earliest_expiry):
                        earliest_expiry = deadline

                included.append(stable)
            corpus[collection] = sorted(included, key=_canonical)

        result_snapshot = (_digest(corpus), evidence)
        as_of_key = context.as_of.isoformat() if context.as_of is not None else None
        cache_key = (context.tenant_id, context.branch, _canonical(scope), as_of_key)
        watermark = self._source_watermark(context)
        cache = self._get_cache()
        cache[cache_key] = (watermark, earliest_expiry, (result_snapshot[0], copy.deepcopy(evidence)))
        return result_snapshot

    def _incremental_snapshot(self, context: AnswerReadContext, scope: dict[str, Any],
                              revision: int) -> tuple[str, dict[str, dict[str, Any]]]:
        engine = self.engine
        if not hasattr(engine, "_mental_model_source_cache"):
            engine._mental_model_source_cache = {}
        key = (context.tenant_id, context.branch, _canonical(scope),
               context.as_of.isoformat() if context.as_of is not None else None)
        # Native/SQLite writers take their engine lock before cache locks.
        # Keep that order even for direct internal snapshot callers.
        with self._lock(), engine._mental_model_source_lock:
            state = engine._mental_model_source_cache.get(key)
            try:
                if state is None or revision < state.revision:
                    state = SourceSnapshot(engine, context, scope, revision)
                    state.load(engine.export_tenant(context.tenant_id))
                elif revision != state.revision:
                    changes = engine.mental_model_source_changes(context.tenant_id, context.branch, state.revision)
                    if any(change[0] == "*" for change in changes):
                        state = SourceSnapshot(engine, context, scope, revision)
                        state.load(engine.export_tenant(context.tenant_id))
                    else:
                        state.patch(changes, engine.mental_model_source_rows(context.tenant_id, changes))
                        state.revision = revision
                if state.policy != _canonical(engine.policy.to_dict()):
                    state.refresh(set(state.raw))
                now = access_policy.datetime.now(UTC)
                expired = state.expired(now)
                if expired:
                    state.refresh(expired)
                if engine.mental_model_source_revision(context.tenant_id) != revision:
                    raise ValueError("source changed during snapshot")
                result = state.result()
                engine._mental_model_source_cache[key] = state
                deadline = state.expiries[0][0] if state.expiries else None
                watermark = _digest([context.tenant_id, context.branch, revision, engine.policy.to_dict()])
                self._get_cache()[key] = (watermark, deadline, result)
                # Rows are replaced, never mutated, by SourceSnapshot. Detach
                # the index without walking every source's nested metadata.
                return result[0], dict(result[1])
            except BaseException:
                engine._mental_model_source_cache.pop(key, None)
                self._get_cache().pop(key, None)
                raise

    def _changed_sources(self, context: AnswerReadContext, state: SourceSnapshot,
                         evidence: dict, saved: int) -> tuple[set[str], _EvidenceTerms | list[str]] | None:
        """Return changed citations and texts, or None if replay is incomplete."""
        changes = self.engine.mental_model_source_changes(context.tenant_id, context.branch, saved)
        if not changes or self.engine.mental_model_source_revision(context.tenant_id) != state.revision:
            return None
        fields = {
            "assertions": ("subject", "predicate", "object"),
            "relations": ("source", "predicate", "target"),
            "preferences": ("statement",),
            "observations": ("subject", "topic", "content"),
        }
        cids, texts = set(), []
        for collection, branch, item_id in changes:
            if collection != "evidence" and collection not in fields:
                return None
            if branch not in (context.branch, "*"):
                continue
            cids.add(item_id)
            if collection == "evidence":
                if item_id in evidence:
                    texts.append(evidence[item_id].get("content") or "")
                continue
            key = (collection, branch, item_id)
            row = state.filtered.get(key) or state.raw.get(key)
            if row is None:
                fetched = self.engine.mental_model_source_rows(context.tenant_id, [key])
                if fetched and isinstance(fetched[0], Mapping):
                    row = fetched[0].get("record")
            if not isinstance(row, Mapping):
                if collection == "relations":
                    continue
                return None
            cids.update(row.get("source_evidence_cids") or ())
            texts.append(" ".join(str(row.get(k, "")) for k in fields[collection]))
        # Bound temporary vocabulary for long histories. Keep each source
        # separate so a phrase cannot match across two unrelated records.
        return cids, _EvidenceTerms(*texts) if sum(map(len, texts)) <= 16_384 else texts

    def _dependency_fresh(self, record: dict, context: AnswerReadContext, read: _ModelRead) -> bool:
        saved = record.get("corpus_fingerprint")
        if read.fingerprint == saved:
            return True
        key = (context.tenant_id, context.branch, _canonical(_scope(context)),
               context.as_of.isoformat() if context.as_of is not None else None)
        state = getattr(self.engine, "_mental_model_source_cache", {}).get(key)
        if state is None:
            return False
        # Older saved answers used the canonical whole-corpus digest.
        if saved == state.legacy_fingerprint and read.fingerprint == state.baseline_fingerprint:
            return True
        revision = record.get("source_revision")
        if (type(revision) is not int or revision >= state.revision
                or record.get("policy_sha256") != _digest(self.engine.policy.to_dict())):
            return False
        if revision not in read.changes:
            if len(read.changes) == 8:
                del read.changes[next(iter(read.changes))]
            read.changes[revision] = self._changed_sources(context, state, read.evidence, revision)
        changes = read.changes[revision]
        if changes is None:
            return False
        cids, terms = changes
        deps = _Dependencies(record)
        if not deps.cids.isdisjoint(cids):
            return False
        if isinstance(terms, _EvidenceTerms):
            return not deps.matches(terms)
        return not any(deps.matches(_EvidenceTerms(text)) for text in terms
                       if not text.isascii() or deps.possible(text.lower()))

    def _read_snapshot(self, context: AnswerReadContext) -> _ModelRead:
        """Reuse only source rows. Each view independently checks its saved answer."""
        key = (context.tenant_id, context.branch, _canonical(_scope(context)),
               context.as_of.isoformat() if context.as_of is not None else None)
        cache = self._get_cache()
        entry = cache.get(key)
        if entry is not None:
            watermark, expiry, snapshot = entry
            if (watermark == self._source_watermark(context)
                    and (expiry is None or access_policy.datetime.now(UTC) < expiry)):
                return _ModelRead(*snapshot)
            cache.pop(key, None)
        return _ModelRead(*self._snapshot(context))

    @staticmethod
    def _answer_valid(record: dict[str, Any], evidence: dict[str, dict[str, Any]]) -> bool:
        """Rebuild saved claims through the same validator used for fresh answers."""
        answer = record.get("answer")
        if not isinstance(answer, dict):
            return False
        try:
            if not isinstance(answer.get("claims"), list) or not 1 <= len(answer["claims"]) <= 20:
                return False
            sources = record.get("source_evidence_cids")
            if not isinstance(sources, list) or not 1 <= len(sources) <= 10000:
                return False
            # Replay against exactly the saved dependencies still readable in
            # this snapshot. Missing, duplicate and non-string IDs fail closed.
            contents = {cid: evidence[cid]["content"] for cid in sources if isinstance(cid, str)}
            if len(contents) != len(sources):
                return False
            proposals = []
            for claim in answer["claims"]:
                if not isinstance(claim, dict) or set(claim) != {"text", "spans", "evidence_cids", "derivation"}:
                    return False
                if not isinstance(claim["spans"], list) or not 1 <= len(claim["spans"]) <= 16:
                    return False
                spans = []
                for span in claim["spans"]:
                    if not isinstance(span, dict) or set(span) != {"cid", "start", "end", "slice_sha256"}:
                        return False
                    content = contents[span["cid"]]
                    start, end = span["start"], span["end"]
                    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(content):
                        return False
                    quote = content[start:end]
                    if hashlib.sha256(quote.encode()).hexdigest() != span["slice_sha256"]:
                        return False
                    spans.append({"cid": span["cid"], "quote": quote})
                derivation = claim["derivation"]
                if (not isinstance(derivation, dict)
                        or set(derivation) != {"schema_version", "kind", "operation"}
                        or derivation["schema_version"] != "mnemosyne.claim-derivation/v1"):
                    return False
                if derivation["kind"] == "quotation":
                    if derivation["operation"] is not None:
                        return False
                    proposals.append({"spans": spans})
                elif derivation["kind"] == "synthesis":
                    proposals.append({"synthesis": {"operation": derivation["operation"], "spans": spans}})
                else:
                    return False
            validated = GroundedAnswerOrchestrator._claims(
                {"claims": proposals, "unresolved": False},
                contents,
                dates=_record_days(evidence[cid] for cid in sources),
            )
            return (answer.get("abstained") is False
                    and answer["answer"] == "\n".join(claim.text for claim in validated)
                    and len(validated) == len(answer["claims"])
                    and all(saved["text"] == claim.text
                            and saved["evidence_cids"] == list(claim.evidence_cids)
                            for saved, claim in zip(answer["claims"], validated, strict=True)))
        except (KeyError, TypeError, ValueError, IndexError):
            return False

    def _status(self, record: dict, context: AnswerReadContext, snapshot) -> str:
        status = record["status"]
        if status in {"pending", "error"}:
            return status
        try:
            read = snapshot or self._read_snapshot(context)
            if isinstance(read, tuple):
                read = _ModelRead(*read)
            if (record.get("time_fingerprint") == _question_clock(record["question"], context)
                    and self._dependency_fresh(record, context, read)
                    and (status == "abstained" or status == "ready" and self._answer_valid(record, read.evidence))):
                return status
        except Exception:
            # A source failure must withhold prose and citations.
            pass
        return "stale"

    def _view(self, record: dict[str, Any], context: AnswerReadContext,
              snapshot: _ModelRead | tuple[str, dict] | None = None) -> dict[str, Any]:
        status = self._status(record, context, snapshot)
        ready = status == "ready"
        payload = record.get("answer") if ready else {}
        refresh_error = record.get("refresh_error")
        revisions = record.get("revisions")
        refreshed_at = next((entry.get("at") for entry in reversed(revisions if isinstance(revisions, list) else [])
                             if isinstance(entry, dict) and entry.get("event") == "refresh"
                             and entry.get("status") in ("ready", "abstained")), None)
        return {
            "model_id": record["model_id"], "name": record["name"], "question": record["question"],
            "version": record["version"], "created_at": record["created_at"], "updated_at": record["updated_at"],
            "status": status, "stale": status == "stale",
            "answer": payload.get("answer", ""), "claims": copy.deepcopy(payload.get("claims", [])),
            "source_evidence_cids": list(record.get("source_evidence_cids", [])) if ready else [],
            "reader": _reader_disclosure(payload.get("reader", {})),
            "refresh_schedule": public_schedule(record),
            "refreshed_at": refreshed_at if isinstance(refreshed_at, str) else None,
            "refresh_error": refresh_error if isinstance(refresh_error, str) and refresh_error in {
                "source_changed_during_refresh", "provider_or_source_unavailable", "refresh_abstained"} else None,
        }

    def create(self, context: AnswerReadContext, name: str, question: str) -> dict[str, Any]:
        self._write(context)
        question = _text(question, "question", AnswerLimits().max_query_characters)
        _question_clock(question, context)
        now = datetime.now(UTC).isoformat()
        record = {
            "model_id": str(uuid4()), "tenant_id": context.tenant_id, "branch": context.branch,
            "owner_id": context.user_id, "scope": _scope(context),
            "name": _text(name, "name", 200),
            "question": question,
            "created_at": now, "updated_at": now, "status": "pending", "answer": None,
            "corpus_fingerprint": None, "source_evidence_cids": [], "revisions": [], "refresh_error": None,
        }
        record = self.engine.save_mental_model_record(context.tenant_id, record["model_id"], record,
                                                      branch=context.branch, expected_version=None)
        return self._view(record, context)

    def get(self, context: AnswerReadContext, model_id: str, refresh_if_stale: bool = False) -> dict[str, Any]:
        if type(refresh_if_stale) is not bool:
            raise ValueError("refresh_if_stale must be a boolean")
        with self._lock():
            record = self._load(context, model_id)
            view = self._view(record, context)
        if refresh_if_stale and view["status"] in {"stale", "pending", "error"}:
            return self.refresh(context, model_id)
        return view

    def _records(self, tenant: str, branch: str, owner: str | None):
        load = self.engine.list_mental_model_records
        if owner is None:
            return load(tenant, branch)
        options = {"owner_id": owner} if accepts_keywords(load, "owner_id", explicit=True) else {}
        return [r for r in load(tenant, branch, **options) if r.get("owner_id") == owner]

    def list(self, context: AnswerReadContext, *, include_restricted: bool = False) -> list[dict[str, Any]]:
        scope = _scope(context)
        with self._lock():
            rows = self._records(context.tenant_id, context.branch, context.user_id)
            contexts = [(context, scope)]
            # Older tools applied writer provenance to the saved read ceiling.
            # Discover these without widening anything else or reloading the tenant.
            if include_restricted and context.max_trust_tier is None:
                limits = {r["scope"].get("max_trust_tier") for r in rows}
                for limit in sorted(n for n in limits if type(n) is int and 0 <= n <= self.engine.policy.max_trust_tier):
                    narrowed = context.narrow(max_trust_tier=limit)
                    contexts.append((narrowed, _scope(narrowed)))
            views = []
            for own, saved_scope in contexts:
                records = [r for r in rows if r.get("scope") == saved_scope]
                active = any(r.get("status") not in {"pending", "error"} for r in records)
                snapshot = self._read_snapshot(own) if active else None
                views.extend(self._view(r, own, snapshot) for r in records)
            return views

    def deliverable(self, context: AnswerReadContext) -> list[dict[str, Any]]:
        """Ready, fresh models of the caller's owner, for read-only delivery.

        Models are saved under writer roles, so a reader's exact scope never matches.
        Freshness and citation validity are judged under each model's own saved scope
        (and its own snapshot cache key); the caller must still check every cited
        source under its own context before showing a model.
        """
        caller_as_of = _scope(context).get("as_of")
        result, snapshots = [], {}
        with self._lock():
            for record in self._records(context.tenant_id, context.branch, context.user_id):
                scope = record.get("scope")
                if (record.get("status") != "ready"
                        or not isinstance(scope, dict) or scope.get("as_of") != caller_as_of):
                    continue
                try:
                    own = self._context_from_record(record)
                    if _scope(own) != scope:
                        continue  # remapped legacy scope
                    if own not in snapshots:
                        snapshots[own] = self._read_snapshot(own)
                    view = self._view(record, own, snapshots[own])
                except Exception:
                    continue
                if view["status"] == "ready" and not view["stale"]:
                    result.append(view)
        return result

    def history(self, context: AnswerReadContext, model_id: str) -> list[dict[str, Any]]:
        # History deliberately contains no old answers, question text or source excerpts.
        result = []
        for entry in self._load(context, model_id).get("revisions", [])[-_MAX_HISTORY:]:
            if not isinstance(entry, dict):
                continue
            if (type(entry.get("version")) is not int or entry["version"] < 1
                    or not isinstance(entry.get("status"), str)
                    or entry.get("status") not in _STATES
                    or not isinstance(entry.get("event"), str)
                    or entry.get("event") not in {"update", "schedule", "refresh", "refresh_failed", "refresh_abstained"}
                    or type(entry.get("source_count")) is not int or not 0 <= entry["source_count"] <= 10000):
                continue
            digest = entry.get("answer_sha256")
            if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                continue
            try:
                at = datetime.fromisoformat(entry["at"])
                if at.tzinfo is None:
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            result.append({"version": entry["version"], "event": entry["event"], "status": entry["status"],
                           "source_count": entry["source_count"], "answer_sha256": digest, "at": at.isoformat()})
        return result

    @staticmethod
    def _revision(record: dict[str, Any], event: str) -> None:
        answer = record.get("answer")
        entry = {"version": record.get("version", 0) + 1, "event": event,
                 "at": record["updated_at"], "status": record["status"],
                 "answer_sha256": _digest(answer) if answer else None,
                 "source_count": len(record.get("source_evidence_cids", []))}
        record["revisions"] = [*record.get("revisions", []), entry][-_MAX_HISTORY:]

    def update(self, context: AnswerReadContext, model_id: str, name: str | None = None,
               question: str | None = None, expected_version: int | None = None) -> dict[str, Any]:
        self._write(context)
        with self._publication_guard(context):
            record = self._load(context, model_id)
            if expected_version is not None and (type(expected_version) is not int or expected_version != record["version"]):
                raise ValueError("mental model version conflict")
            if name is not None:
                record["name"] = _text(name, "name", 200)
            if question is not None:
                record["question"] = _text(question, "question", AnswerLimits().max_query_characters)
                _question_clock(record["question"], context)
                record = discard_answer(record)
                record.update(status="pending", refresh_error=None)
            cancel_lease(record, due_now=question is not None)
            record["updated_at"] = datetime.now(UTC).isoformat()
            self._revision(record, "update")
            record = self.engine.save_mental_model_record(context.tenant_id, model_id, record,
                                                          branch=context.branch, expected_version=record["version"])
            return self._view(record, context)

    def schedule(self, context: AnswerReadContext, model_id: str, *, interval_seconds: int = 300,
                 enabled: bool = True, expected_version: int | None = None) -> dict[str, Any]:
        self._write(context)
        schedule = new_schedule(enabled, interval_seconds)
        with self._publication_guard(context):
            record = self._load(context, model_id)
            if expected_version is not None and (type(expected_version) is not int or expected_version != record["version"]):
                raise ValueError("mental model version conflict")
            record["refresh_schedule"] = schedule
            record["updated_at"] = datetime.now(UTC).isoformat()
            self._revision(record, "schedule")
            record = self.engine.save_mental_model_record(context.tenant_id, model_id, record,
                                                          branch=context.branch, expected_version=record["version"])
            return self._view(record, context)

    def delete(self, context: AnswerReadContext, model_id: str, expected_version: int | None = None) -> dict[str, Any]:
        self._write(context)
        with self._publication_guard(context):
            record = self._load(context, model_id)
            if expected_version is not None and (type(expected_version) is not int or expected_version != record["version"]):
                raise ValueError("mental model version conflict")
            deleted = self.engine.delete_mental_model_record(context.tenant_id, model_id, branch=context.branch,
                                                             expected_version=record["version"])
        return {"model_id": model_id, "deleted": deleted}

    def refresh(self, context: AnswerReadContext, model_id: str, force: bool = False) -> dict[str, Any]:
        return self._refresh(context, model_id, force=force)

    def _find_record_by_id(self, model_id: str, tenant_id: str | None, branch: str) -> dict[str, Any]:
        if tenant_id is not None:
            record = self.engine.get_mental_model_record(tenant_id, model_id, branch)
            if record is not None:
                return record
        else:
            # A local unqualified ID is usable only if it uniquely identifies a model.
            matches = [r for r in getattr(self.engine, "mental_models", {}).values()
                       if r.get("model_id") == model_id and r.get("branch") == branch]
            if len(matches) == 1:
                return matches[0]
        raise LookupError("mental model not found")

    @staticmethod
    def _context_from_record(record: Mapping[str, Any]) -> AnswerReadContext:
        scope = record.get("scope") or {}
        values = {f.name: scope[f.name] for f in fields(AnswerReadContext) if f.name in scope}
        values.update(tenant_id=record["tenant_id"], branch=record["branch"], user_id=record["owner_id"])
        return AnswerReadContext(**values)

    def delta_refresh(
        self,
        context_or_model_id: AnswerReadContext | str | None = None,
        model_id_or_cids: str | Sequence[Any] = (),
        new_evidence_cids: Sequence[Any] | None = None,
        *,
        context: AnswerReadContext | None = None,
        tenant_id: str | None = None,
        user_id: str | None = None,
        branch: str = "main",
        new_evidence: Sequence[Any] | None = None,
        refresh_now: bool = True,
        force: bool = False,
    ) -> dict[str, Any]:
        """Targeted delta refresh of a mental model (or all models in scope) when new evidence arrives.

        Supports calling conventions:
        - `delta_refresh(context, model_id, new_evidence_cids)`
        - `delta_refresh(model_id, new_evidence_cids, context=...)`
        - `delta_refresh(context, new_evidence=...)` (batch across scope)
        - `delta_refresh(tenant_id=..., user_id=..., new_evidence=...)` (batch across scope)
        """
        check_delta_options(refresh_now, force)
        items = [*(new_evidence or ()), *(new_evidence_cids or ())]
        if isinstance(context_or_model_id, AnswerReadContext):
            if context is not None and context != context_or_model_id:
                raise ValueError("conflicting delta refresh contexts")
            context = context_or_model_id
            if isinstance(model_id_or_cids, str):
                model_id = model_id_or_cids
            else:
                items.extend(model_id_or_cids or ())
                model_id = None
        elif isinstance(context_or_model_id, str) or context_or_model_id is None:
            model_id = context_or_model_id
            items.extend([model_id_or_cids] if isinstance(model_id_or_cids, str) else model_id_or_cids or ())
        else:
            raise ValueError("invalid delta_refresh arguments")

        if model_id is None:
            return trigger_on_consolidation(self, context, items, tenant_id=tenant_id, user_id=user_id,
                                            branch=branch, refresh_now=refresh_now, force=force)

        with self._lock():
            if context is None:
                context = self._context_from_record(self._find_record_by_id(model_id, tenant_id, branch))
            self._check_delta_scope(context, tenant_id, user_id, branch)
            record = self._load(context, model_id)
            preview, = self._delta_previews(context, [record], items, force, include_answer=True)
        if refresh_now and preview["affected"]:
            return self._refresh(context, model_id, force=True, delta_cids=preview["affected_cids"])
        return self._delta_dependencies(preview)

    def _check_delta_scope(self, context: AnswerReadContext, tenant_id: str | None,
                           user_id: str | None, branch: str) -> None:
        self._write(context)
        if (tenant_id is not None and tenant_id != context.tenant_id
                or user_id is not None and user_id != context.user_id
                or branch != "main" and branch != context.branch):
            raise LookupError("mental model not found")

    @staticmethod
    def _delta_dependencies(view: dict[str, Any]) -> dict[str, Any]:
        # Use the public, re-authorized projection. Hidden or stale answers must
        # never escape indirectly through dependency keywords or citation IDs.
        deps = extract_model_dependencies(view["question"], view, view["source_evidence_cids"])
        return {**view, "dependencies": deps,
                **{k: deps[k] for k in ("dependent_entities", "dependent_predicates", "dependent_cids")}}

    def _delta_previews(self, context: AnswerReadContext, records: list[dict[str, Any]],
                        items: Sequence[Any], force: bool, *, include_answer: bool = False) -> list[dict[str, Any]]:
        """Hints may request a refresh. Only complete source history can establish freshness."""
        snapshot = self._read_snapshot(context)
        # Batch reports need status only. Avoid retaining a second copy of every
        # answer, citation and schedule while deciding which models to refresh.
        views, dependencies = [], []
        for record in records:
            view = (self._view(record, context, snapshot) if include_answer else
                    {"model_id": record["model_id"], "status": self._status(record, context, snapshot)})
            views.append(view)
            safe = record if view["status"] == "ready" else {"question": record["question"]}
            dependencies.append(_Dependencies(safe))
        matched = [dict() for _ in records]
        seen = set()
        for item in items:
            inline = isinstance(item, Mapping)
            cid = str((item.get("cid") if inline else item) or "").strip()
            if cid and cid in seen:
                continue
            if cid:
                seen.add(cid)
            row = snapshot.evidence.get(cid)
            if row is not None:
                text = row["content"]
            elif inline:
                text = item.get("content") or item.get("text")
            else:
                continue
            terms = _EvidenceTerms(text)
            for deps, cids in zip(dependencies, matched):
                if cid in deps.cids or deps.matches(terms):
                    cids[cid or "inline"] = None
        for view, cids in zip(views, matched):
            affected = force or bool(cids) or view["status"] not in {"ready", "abstained"}
            view.update(affected=affected, affected_cids=list(cids), skipped=not affected, refreshed=False,
                        preserved_previous_answer=affected and view["status"] == "ready")
        return views

    def trigger_on_consolidation(
        self,
        context_or_cids: AnswerReadContext | Sequence[str],
        new_evidence_cids: Sequence[str] | None = None,
        *,
        context: AnswerReadContext | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Trigger delta refresh across scoped models after consolidation completes."""
        if isinstance(context_or_cids, AnswerReadContext):
            resolved_context = context_or_cids
            cids = list(new_evidence_cids or ())
        else:
            resolved_context = context
            cids = list(context_or_cids or ())
        return trigger_on_consolidation(self, resolved_context, cids, force=force)

    def _refresh(self, context: AnswerReadContext, model_id: str, force: bool = False, *,
                 lease_token: str | None = None, authorize: Callable[[], None] | None = None,
                 validate_authority: Callable[[], None] | None = None,
                 delta_cids: list[str] | None = None) -> dict[str, Any]:
        self._write(context)
        if type(force) is not bool:
            raise ValueError("force must be a boolean")
        if authorize is not None:
            authorize()
        with self._lock():
            record = self._load(context, model_id)
            if lease_token is not None:
                require_lease(record, lease_token)
            elif (record.get("refresh_schedule") or {}).get("lease") is not None:
                cancel_lease(record)
                record = self.engine.save_mental_model_record(context.tenant_id, model_id, record,
                                                              branch=context.branch, expected_version=record["version"])
            before = self._snapshot(context)
            before_clock = _question_clock(record["question"], context)
            if not force:
                view = self._view(record, context, before)
                if view["status"] in {"ready", "abstained"}:
                    return view
        # Corpus preparation can be slow. Recheck authority and lease immediately
        # before sending any source text to a provider, outside the error wrapper.
        if authorize is not None:
            authorize()
        if lease_token is not None:
            with self._lock():
                current = self._load(context, model_id)
                require_lease(current, lease_token)
                if current["version"] != record["version"]:
                    raise ValueError("mental model changed before refresh")
        # Expensive/provider work never holds the engine write lock.
        try:
            from mnemosyne.providers.grounded_reader import CommandGroundedProvider

            provider = (self.provider_factory or CommandGroundedProvider.from_environment)()
            result = GroundedAnswerOrchestrator(self.engine, provider).answer(
                AnswerRequest(question=record["question"], context=context), provider)
            if result.failure_kind is not None:
                raise ValueError("grounded refresh attempt failed")
            disclosure = provider.disclosure
            if not isinstance(disclosure, dict) or set(disclosure) not in (
                {"query_decomposer"}, {"query_decomposer", "grounded_reader"}):
                disclosure = {}
            payload = public_grounded_answer(result, disclosure, include_derivation=True)
            state = "abstained" if result.abstained else "ready"
            sources = set(row.cid for row in result.evidence)
            pending = list(sources)
            while pending:
                cid = pending.pop()
                raw = self.engine.get_evidence(context.tenant_id, cid, context.branch)
                if raw is None or len(sources) > 10000:
                    raise ValueError("source unavailable")
                ancestors, valid = derived_source_cids(raw)
                if not valid:
                    raise ValueError("source lineage invalid")
                for ancestor in ancestors:
                    if ancestor not in sources:
                        sources.add(ancestor)
                        pending.append(ancestor)
            error = None
        except Exception:
            payload, state, sources, error = None, "error", set(), "provider_or_source_unavailable"
        # Authorization callbacks may record audit events; run them before the
        # publication transaction, never inside a guard-owned SQLite transaction.
        if authorize is not None:
            authorize()
        with self._publication_guard(context):
            current = self._load(context, model_id)
            if lease_token is not None:
                require_lease(current, lease_token)
            if current["version"] != record["version"]:
                raise ValueError("mental model changed during refresh")
            after = self._snapshot(context)
            after_clock = _question_clock(record["question"], context)
            event = "refresh"
            if (state in {"error", "abstained"} and before[0] == after[0]
                    and self._view(current, context, after)["status"] == "ready"):
                # A failed optional regeneration must not destroy a still-valid
                # successful answer. Retain it only after current-scope replay.
                payload = current["answer"]
                sources = set(current.get("source_evidence_cids", []))
                error = error or "refresh_abstained"
                event = "refresh_failed" if state == "error" else "refresh_abstained"
                state = "ready"
            # Moving clock windows are checked at publication. A fixed-window
            # boundary crossed during generation cannot publish the old answer.
            if before[0] != after[0] or before_clock != after_clock:
                payload, state, sources, error = None, "stale", set(), "source_changed_during_refresh"
            if state in {"ready", "abstained"}:
                rev_fn = getattr(self.engine, "mental_model_source_revision", None)
                published_rev = rev_fn(context.tenant_id) if callable(rev_fn) else None
                record.update(answer=payload, status=state, source_evidence_cids=sorted(sources),
                              corpus_fingerprint=after[0], policy_sha256=_digest(self.engine.policy.to_dict()),
                              source_revision=published_rev if type(published_rev) is int else None)
                if state == "ready" and not self._answer_valid(record, after[1]):
                    state, error = "stale", "source_changed_during_refresh"
            if state in {"ready", "abstained"}:
                deps = extract_model_dependencies(record["question"], payload, record["source_evidence_cids"])
                record.update((k, v) for k, v in deps.items() if k.startswith("dependent_"))
            else:
                record = discard_answer(record)
            record.update(status=state, time_fingerprint=after_clock,
                          updated_at=datetime.now(UTC).isoformat(), refresh_error=error)
            self._revision(record, event)
            if lease_token is not None:
                require_lease(current, lease_token)
            if validate_authority is not None:
                validate_authority()
            record = self.engine.save_mental_model_record(context.tenant_id, model_id, record,
                                                          branch=context.branch, expected_version=current["version"])
            # Do not reuse a pre-save authorization snapshot for returned prose.
            # Local/SQLite guards make publication atomic against their writers;
            # other engines still receive this fresh post-save read gate.
            view = self._view(record, context, self._snapshot(context))
            if delta_cids is None:
                return view
            ready = view["status"] == "ready"
            view.update(affected=True, affected_cids=delta_cids, skipped=False, refreshed=ready and event == "refresh",
                        preserved_previous_answer=ready and event != "refresh")
            return self._delta_dependencies(view)

    def bootstrap_recurring_models(
        self,
        context: AnswerReadContext,
        *,
        max_models: int = 3,
        min_mentions: int = 3,
        schedule_interval_seconds: int = 3600,
    ) -> dict[str, Any]:
        """Auto-create and schedule scoped mental models for top recurring topics."""
        self._write(context)
        scope = _scope(context)
        existing_records = (r for r in self._records(context.tenant_id, context.branch, context.user_id)
                            if r.get("scope") == scope)
        existing_tokens: set[str] = set()
        for rec in existing_records:
            name_norm = _normalize_dep_token(str(rec.get("name") or ""))
            if name_norm:
                existing_tokens.add(name_norm)
            deps = extract_model_dependencies(str(rec.get("question") or ""), rec.get("answer"))
            existing_tokens.update(deps.get("question_entities") or [])

        skip_subjects = {
            "user", "i", "we", "it", "this", "that", "they", "he", "she", "system",
            "configuration snapshot", "unknown", "unknown-entity",
        }
        topic_cids: dict[str, set[str]] = {}
        topic_labels: dict[str, str] = {}

        batch_fn = getattr(self.engine, "knowledge_source_batch", None)
        if callable(batch_fn):
            after = ""
            while True:
                chunk = batch_fn(context.tenant_id, context.branch, collection="assertions", after=after, limit=4096)
                for row in chunk:
                    if row.get("user_id") != context.user_id or row.get("status") not in {"active", "contested"}:
                        continue
                    cids = [str(c) for c in (row.get("source_evidence_cids") or []) if c]
                    if not cids:
                        continue
                    subject = str(row.get("subject") or "").strip()
                    norm = _normalize_dep_token(subject)
                    if not norm or len(norm) < 2 or norm in skip_subjects or norm in _DEP_STOPWORDS:
                        continue
                    topic_labels.setdefault(norm, subject)
                    topic_cids.setdefault(norm, set()).update(cids)
                if len(chunk) < 4096:
                    break
                after = chunk[-1]["id"]

        list_obs = getattr(self.engine, "list_observation_records", None)
        if callable(list_obs):
            from mnemosyne.answering import _ALL_OBSERVATIONS

            # Uncapped: dependency topics from observations older than the newest 100 count too.
            for obs in list_obs(context.tenant_id, branch=context.branch, status="active",
                                limit=_ALL_OBSERVATIONS) or []:
                if obs.get("user_id") != context.user_id:
                    continue
                cids = [str(c) for c in (obs.get("source_evidence_cids") or []) if c]
                if not cids:
                    continue
                subject = str(obs.get("subject") or "").strip()
                norm = _normalize_dep_token(subject)
                if not norm or len(norm) < 2 or norm in skip_subjects or norm in _DEP_STOPWORDS:
                    continue
                topic_labels.setdefault(norm, subject)
                topic_cids.setdefault(norm, set()).update(cids)

        ranked = sorted(
            (
                (len(cids), norm, topic_labels[norm])
                for norm, cids in topic_cids.items()
                if len(cids) >= max(1, int(min_mentions)) and norm not in existing_tokens
            ),
            key=lambda item: (-item[0], item[1]),
        )
        created: list[dict[str, Any]] = []
        for mentions, norm, label in ranked[: max(0, int(max_models))]:
            name = f"{label} overview"[:200]
            question = f"What are the current established facts, decisions, and status for {label}?"
            model_view = self.create(context, name, question)
            self.schedule(context, model_view["model_id"], interval_seconds=schedule_interval_seconds, enabled=True)
            created.append({
                "model_id": model_view["model_id"],
                "topic": label,
                "mentions": mentions,
                "name": name,
                "question": question,
            })
        return {
            "created": created,
            "existing": len(existing_records),
            "candidates_evaluated": len(topic_cids),
        }
