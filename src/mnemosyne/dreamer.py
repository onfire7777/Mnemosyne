"""Sandboxed generative replay primitives.

The dreamer is deliberately shadow-only: it recombines already-retained
evidence into low-trust candidates for later gates, but never writes to the
ledger, never changes active beliefs, and never participates in answer
retrieval.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import partial
from heapq import nlargest
from itertools import combinations, islice, pairwise
from operator import attrgetter, itemgetter
from typing import Any

from .models import Evidence, record_dict
from .text import tokenize


@dataclass(frozen=True, slots=True)
class DreamCandidate:
    """Low-trust replay hypothesis produced from existing evidence."""

    id: str
    tenant_id: str
    branch: str
    content: str
    source_evidence_cids: tuple[str, ...]
    reality_class: str = "self_generated"
    trust_tier: int = 5
    shadow_only: bool = True
    promotion_required: bool = True
    critical_path: bool = False
    surprise_score: float = 0.0
    candidate_kind: str = "hypothesis"
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def hypothesis(self) -> str:
        return self.content

    def to_dict(self) -> dict[str, Any]:
        return record_dict(self, source_evidence_cids=list(self.source_evidence_cids))


@dataclass(frozen=True, slots=True)
class DreamReport:
    """Replay output contract for G3 shadow generativity."""

    tenant_id: str
    branch: str
    candidates: tuple[DreamCandidate, ...]
    source_count: int
    shadow_only: bool = True
    production_mutation: bool = False
    critical_path: bool = False
    promotion_gate_required: bool = True

    def __iter__(self):
        return iter(self.candidates)

    def __len__(self) -> int:
        return len(self.candidates)

    def __getitem__(self, index: int) -> DreamCandidate:
        return self.candidates[index]

    def to_dict(self) -> dict[str, Any]:
        return record_dict(self, candidates=[candidate.to_dict() for candidate in self.candidates])


_NEGATION_TOKENS = frozenset(
    {
        "not", "never", "no", "none", "cannot", "cant", "wont", "doesnt", "didnt", "isnt", "arent",
        "wasnt", "werent", "without", "disabled", "disable", "off", "false", "failed", "rejected",
        "deprecated", "removed", "dropped", "prohibited", "forbidden", "dislike", "dislikes", "hate",
        "hates", "inactive", "offline", "unencrypted", "unsupported",
    }
)

_STATE_WORDS = {
    side: frozenset(words.split())
    for i, pair in enumerate((
        ("enabled enable on true active", "disabled disable off false inactive deprecated"),
        ("online up healthy reachable", "offline down unhealthy unreachable"),
        ("allowed permitted required mandatory supported", "prohibited forbidden banned unsupported rejected"),
        ("passed succeeded approved accepted", "failed errored rejected denied"),
        ("likes like loves love prefers prefer enjoys", "dislikes dislike hates hate avoids avoid"),
        ("encrypted", "unencrypted"),
        ("public", "private"),
        ("synchronous sync", "asynchronous async"),
        ("dark", "light"),
    ), 1)
    for side, words in zip((i, -i), pair, strict=True)
}


@dataclass(frozen=True, slots=True)
class SandboxedDreamer:
    """Deterministic low-trust generative replay specialist."""

    max_candidates: int = 3
    min_sources: int = 2
    max_sources: int = 64
    max_source_chars: int = 4096

    def dream(
        self,
        evidence: str | Iterable[Evidence | Mapping[str, Any]],
        maybe_evidence: Iterable[Evidence | Mapping[str, Any]] | None = None,
        *,
        tenant_id: str | None = None,
        branch: str = "dream-shadow",
        max_candidates: int | None = None,
    ) -> DreamReport:
        sources = maybe_evidence if isinstance(evidence, str) else evidence
        if isinstance(evidence, str) and sources is not None:
            tenant_id = evidence
        limit = int(self.max_candidates if max_candidates is None else max_candidates)
        pool = self._pool(sources if sources is not None else (), tenant_id, branch, prepare=limit > 0)
        limit = min(limit, math.comb(pool.count, 2))
        selected = {}
        for candidate in pool.ranked(limit):
            selected.setdefault(candidate.source_evidence_cids, candidate)
            if len(selected) == limit:
                break
        return DreamReport(pool.tenant_id, branch, tuple(selected.values()), pool.count)

    def discover_structural_holes(
        self,
        evidence: Iterable[Evidence | Mapping[str, Any]],
        *,
        tenant_id: str,
        branch: str = "dream-shadow",
    ) -> list[DreamCandidate]:
        if not tenant_id:
            return []
        pool = self._pool(evidence, tenant_id, branch)
        return pool.best(pool.structural_holes())

    def detect_contradictions(
        self,
        evidence: Iterable[Evidence | Mapping[str, Any]],
        *,
        tenant_id: str,
        branch: str = "dream-shadow",
        limit: int | None = None,
    ) -> list[DreamCandidate]:
        if not tenant_id or (limit is not None and limit <= 0):
            return []
        pool = self._pool(evidence, tenant_id, branch)
        return pool.best(pool.contradictions(), limit)

    def _pool(self, evidence, tenant_id, branch, *, prepare=True):
        from .retrieval import _evidence_live, is_retired_summary_metadata

        # Bound the input before filtering. An inaccessible first tenant still
        # fixes the scope, and the caller's tenant never supplies a missing ACL.
        rows, disputed = {}, set()
        for index, item in enumerate(islice(evidence, max(0, self.max_sources))):
            get = partial(getattr, item) if isinstance(item, Evidence) else item.get
            tenant = str(get("tenant_id", "") or "")
            if tenant_id is None and tenant:
                tenant_id = tenant
            if not tenant or tenant != tenant_id or get("erased", False):
                continue
            access, meta = get("access_policy", None), get("metadata", None) or {}
            if not isinstance(access, Mapping) or str(access.get("tenant") or "") != tenant:
                continue
            if (not isinstance(meta, Mapping) or meta.get("quarantine_reason")
                    or is_retired_summary_metadata(meta) or not _evidence_live(item)):
                continue
            cid, content = str(get("cid", "") or ""), str(get("content", "") or "")
            if not cid or not content or self.max_source_chars <= 0 or cid in disputed:
                continue
            if cid in rows:
                # One immutable source cannot corroborate itself. Ignore both
                # versions when the input disagrees about the actual text.
                if rows[cid][0] != content:
                    disputed.add(cid)
                    del rows[cid]
                continue
            session = (get("session_id", None) or meta.get("session_id") or get("source_identity", None)
                       or get("source_type", None) or f"session-{index}")
            rows[cid] = content, str(session)
        prepare = prepare and len(rows) >= self.min_sources
        return _Replay("default" if tenant_id is None else tenant_id, branch, rows, prepare, self.max_source_chars)


_STOP = frozenset(
    "about across after before evidence from into that their there this with have were been "
    "does did will would could should".split()
)


@dataclass(slots=True)
class _Note:
    """Text features shared by every pair in one replay. Nothing persists across reads."""

    cid: str
    session_id: str
    ranked: list[str]
    salient: set[str]
    states: dict[int, str]
    negated: bool
    numbers: set[str]

    @classmethod
    def from_text(cls, text: str, cid: str = "", session_id: str = "") -> _Note:
        tokens = tokenize(text)
        counts = Counter(t for t in tokens if len(t) >= 4 and t not in _STOP)
        ranked = sorted(counts, key=lambda term: (-counts[term], term))[:24]
        words = set(tokens)
        # Opposites have the same index with a different sign. Keep only
        # observed states in priority order, including both sides of a change.
        states = {side: min(found) for side, group in _STATE_WORDS.items() if (found := words & group)}
        negated = not words.isdisjoint(_NEGATION_TOKENS) or bool(re.search(r"(?i)\b(?:n't|not|never|no\s+longer)\b", text))
        return cls(cid, session_id, ranked, set(ranked[:12]), states, negated, set(re.findall(r"\b\d+(?:\.\d+)?\b", text)))


class _Replay:
    def __init__(self, tenant_id, branch, rows, prepare, max_chars):
        self.tenant_id, self.branch = tenant_id, branch
        self.count = len(rows)
        self.notes = [
            _Note.from_text(text[:max_chars], cid, session) for cid, (text, session) in rows.items()
        ] if prepare else []
        counts = Counter(term for note in self.notes for term in note.ranked)
        self.idf = {
            term: round(math.log((self.count + 1.0) / (count + 0.5)) + 1.0, 4)
            for term, count in counts.items()
        }

    def _proposal(self, left, right, kind, content, score, **metadata):
        cids = (left.cid, right.cid)
        return score, _candidate_id(self.tenant_id, self.branch, content, cids), cids, kind, content, metadata

    def _candidate(self, proposal):
        score, identity, cids, kind, content, metadata = proposal
        return DreamCandidate(
            id=identity, tenant_id=self.tenant_id, branch=self.branch, content=content,
            source_evidence_cids=cids, surprise_score=score, candidate_kind=kind,
            metadata={"kind": kind, **metadata, "surprise_score": score},
        )

    def best(self, proposals, limit=None):
        # An exhaustive review needs every candidate. A bounded one only
        # materializes the winners, with exactly the same score and ID order.
        if limit is None or limit >= math.comb(self.count, 2):
            return sorted(map(self._candidate, proposals), key=attrgetter("surprise_score", "id"), reverse=True)
        return list(map(self._candidate, nlargest(limit, proposals, key=itemgetter(0, 1))))

    def ranked(self, limit):
        # Within each group, every source pair occurs at most once.
        yield from self.best(self.contradictions(), limit)
        yield from self.best(self.structural_holes(), limit)
        for left, right in pairwise(self.notes):
            if left.ranked and right.ranked:
                yield self._candidate(self._proposal(
                    left, right, "hypothesis",
                    f"Sandbox replay hypothesis: {left.ranked[0]} may relate to {right.ranked[0]} across retained evidence.",
                    _pair_surprise_score(left, right, self.idf, left.session_id != right.session_id),
                ))

    def contradictions(self):
        for left, right in combinations(self.notes, 2):
            conflict = _detect_pair_contradiction(left, right, idf_map=self.idf)
            if conflict is None:
                continue
            subject, description, score = conflict
            yield self._proposal(
                left, right, "contradiction",
                f"Sandbox replay hypothesis (contradiction on {subject}): "
                f"{subject} has conflicting evidence ({description}) across retained evidence.",
                score, subject=subject, conflict=description,
            )

    def structural_holes(self):
        # Compute the strongest link for each pair once, including adjacent pairs
        # which may bridge two non-adjacent notes. Keep source order for tied paths.
        terms = [set(note.ranked[:10]) for note in self.notes]
        links: list[dict[int, str]] = [{} for _ in terms]
        for i, j in combinations(range(len(terms)), 2):
            if shared := terms[i] & terms[j]:
                links[i][j] = links[j][i] = max(shared, key=lambda t: (self.idf[t], t))

        def rarest(words):
            return min(words, key=lambda term: (-self.idf[term], term), default=None)

        for i, j in combinations(range(len(terms)), 2):
            left, right = self.notes[i], self.notes[j]
            if j == i + 1 and left.session_id == right.session_id:
                continue
            first, second = rarest(terms[i] - terms[j]), rarest(terms[j] - terms[i])
            if not first or not second:
                continue
            if j in links[i]:
                bridge = max(terms[i] & terms[j], key=lambda t: (self.idf[t], len(t), t))
                score = _pair_surprise_score(left, right, self.idf, True)
                path = {"hop_count": 1}
            else:
                best = 0.0
                for k, a in links[i].items():
                    b = links[j].get(k)
                    if b and self.idf[a] + self.idf[b] > best:
                        best = self.idf[a] + self.idf[b]
                        bridge = f"{a}/{b}"
                        path = {"bridge_cid": self.notes[k].cid, "hop_count": 2}
                if not best:
                    continue
                score = round(min(0.97, max(0.45, 0.35 + 0.15 * best)), 4)
            yield self._proposal(
                left, right, "structural_hole",
                f"Sandbox replay hypothesis (structural hole via {bridge}): "
                f"{first} may relate to {second} across retained evidence.",
                score, bridge_term=bridge, **path,
            )


def _pair_surprise_score(left: _Note, right: _Note, idf: Mapping[str, float], cross_session: bool) -> float:
    shared = left.salient & right.salient
    union = len(left.salient) + len(right.salient) - len(shared)
    novelty = 1.0 - len(shared) / union
    bridge = max((idf[t] for t in shared), default=1.0)
    raw = (bridge / (bridge + 1.2)) * (0.4 + 0.6 * novelty) * (1.2 if cross_session else 1.0)
    return round(min(0.98, max(0.15, raw)), 4)


def _detect_pair_contradiction(
    left_text: str | _Note,
    right_text: str | _Note,
    *,
    idf_map: Mapping[str, float],
) -> tuple[str, str, float] | None:
    left = _Note.from_text(left_text) if isinstance(left_text, str) else left_text
    right = _Note.from_text(right_text) if isinstance(right_text, str) else right_text
    shared = left.salient & right.salient
    if not shared:
        return None
    for side, term in left.states.items():
        if opposite := right.states.get(-side):
            conflict, score = f"{term} vs {opposite}", 0.78
            break
    else:
        if len(shared) < 2:
            return None
        if left.negated != right.negated:
            conflict, score = "affirmative vs negated claim", 0.76
        elif (left.numbers and right.numbers and (a := left.numbers - right.numbers)
              and (b := right.numbers - left.numbers)):
            conflict, score = f"numeric value {min(a)} vs {min(b)}", 0.75
        else:
            return None
    subject = max(shared, key=lambda t: (idf_map.get(t, 1.0), len(t), t))
    bonus = 0.08 * min(idf_map.get(subject, 1.0), 2.5)
    return subject, conflict, round(score + bonus, 4)


def _candidate_id(tenant_id: str, branch: str, content: str, source_cids: tuple[str, ...]) -> str:
    payload = "\n".join([tenant_id, branch, content, *source_cids]).encode("utf-8")
    return "dream:" + hashlib.sha256(payload).hexdigest()[:24]
