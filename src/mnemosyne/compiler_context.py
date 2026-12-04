"""Multi-granularity conversational retrieval and deterministic temporal-epistemic memory compiler.

Compiles raw multi-session chat histories into a high-SNR, chronologically anchored memory
representation without calling external LLMs or accessing benchmark ground-truth labels:

1. **Multi-Granularity + Temporal-Coordinate Hybrid Retrieval** (``rank_sessions_and_rounds``):
   Fuses complementary retrieval signals over authorized session evidence:
   - Whole-session dense similarity (via ``QuantizedVectorIndex`` / exact float32 cosine)
   - Multi-granularity BM25 (``PassageIndex.multi_granularity_scores`` combining session,
     user-only stem postings, round MaxP, and turn MaxP)
   - Facet sub-query round matching for multi-entity comparisons
   - **Temporal Coordinate Channel**: resolves relative/explicit temporal targets in the query
     (e.g. ``5 days ago``, ``yesterday``, ``last Saturday``, ``on May 12``) against ``evaluated_at``
     and matches both session ``created_at`` dates and resolved inline event dates inside user turns!
   - Optional Cross-Encoder / similarity reranking.

2. **Tiered High-SNR Turn Window Selection** (``select_compiled_turn_windows``):
   - Tier 1 (Core ``core_top_k`` sessions, default 7): 100% verbatim user and assistant turns.
   - Tier 2 (Extended ``ranks core_top_k+1 .. total_k``, default up to 16 total sessions):
     All user turns PLUS assistant replies for query-matching rounds (``±1`` neighbor round)
     when the extended budget permits. If necessary, retain only complete matching user
     turns rather than dropping a useful session because of unrelated long turns.

3. **Deterministic Temporal & Epistemic Memory Index** (``compile_memory``):
   - Exact session-to-query calendar deltas via ``compute_calendar_delta``
   - Deictic dates anchored to the session; event-relative dates require a local unambiguous antecedent
   - Chronological speaker-attributed ``[USER]`` self-report ledger separating user facts from
     assistant suggestions/estimates and highlighting ``[MOST RECENT USER STATEMENT IN INDEX]``
   - ``PremiseConsistencyVerifier`` presupposition checks.
"""

from __future__ import annotations

import calendar
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any

from mnemosyne._temporal_anchors import (
    _ISO_OR_SLASH_DATE_RE as _ISO_OR_SLASH_DATE_RE,
    _LAST_NEXT_WEEKDAY_RE as _LAST_NEXT_WEEKDAY_RE,
    _LAST_WEEK_MONTH_RE as _LAST_WEEK_MONTH_RE,
    _MONTH_MAP as _MONTH_MAP,
    _MONTH_NAME_DATE_RE as _MONTH_NAME_DATE_RE,
    _NUMBER_WORDS as _NUMBER_WORDS,
    _ON_WEEKDAY_RE as _ON_WEEKDAY_RE,
    _REL_AGO_RE as _REL_AGO_RE,
    _REL_AHEAD_RE as _REL_AHEAD_RE,
    _WEEKDAY_ABBR as _WEEKDAY_ABBR,
    _WEEKDAY_MAP as _WEEKDAY_MAP,
    _YESTERDAY_TOMORROW_RE as _YESTERDAY_TOMORROW_RE,
    ResolvedTemporalAnchor as ResolvedTemporalAnchor,
    _format_date_with_wd as _format_date_with_wd,
    _parse_num_word as _parse_num_word,
    _shift_months as _shift_months,
    _snippet_around as _snippet_around,
    resolve_inline_temporal_expressions as resolve_inline_temporal_expressions,
)
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence, Hit
from mnemosyne.passages import PassageIndex, _stem_passage_token
from mnemosyne.pipeline import _extract_query_facets
from mnemosyne.policy import OperatingPolicy
from mnemosyne.premise_verifier import PremiseConsistencyVerifier
from mnemosyne.retrieval import (
    EmbeddingProvider,
    HashingEmbeddingProvider,
    Reranker,
    compute_calendar_delta,
    embed_query,
)
from mnemosyne.security import TrustTier
from mnemosyne.text import TAXONOMIC_EXPANSIONS, tokenize

_REPORTED_STATE_CHANGE = re.compile(
    r"\b(?:switched|changed|moved|updated|migrated|transferred|transitioned)\b"
    r"\s+(?:(?P<entity>[^.!?\n]{1,160}?)\s+)?from\s+[^.!?\n]{1,120}?\s+to\s+\S+", re.I,
)

_STOP_QUERY_STEMS: frozenset[str] = frozenset(
    _stem_passage_token(w)
    for w in (
        "what",
        "when",
        "where",
        "which",
        "who",
        "whom",
        "whose",
        "why",
        "how",
        "many",
        "much",
        "long",
        "often",
        "did",
        "does",
        "do",
        "was",
        "were",
        "is",
        "are",
        "am",
        "been",
        "have",
        "has",
        "had",
        "will",
        "would",
        "could",
        "should",
        "can",
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "these",
        "those",
        "into",
        "about",
        "between",
        "before",
        "after",
        "during",
        "since",
        "until",
        "ago",
        "last",
        "next",
        "past",
        "few",
        "recent",
        "recently",
        "currently",
        "now",
        "still",
        "latest",
        "first",
        "most",
        "more",
        "less",
        "than",
        "instead",
        "total",
        "all",
        "mention",
        "mentioned",
        "tell",
        "told",
        "say",
        "said",
        "ask",
        "asked",
        "give",
        "gave",
        "get",
        "got",
        "take",
        "took",
        "make",
        "made",
        "use",
        "used",
        "new",
        "old",
        "good",
        "best",
        "great",
        "same",
        "other",
        "help",
        "need",
        "want",
        "think",
        "know",
        "start",
        "started",
        "just",
        "way",
        "time",
        "times",
        "day",
        "days",
        "week",
        "weeks",
        "month",
        "months",
        "year",
        "years",
    )
)

_MULTI_OR_TEMPORAL_CUE_RE = re.compile(
    r"\b(?:how\s+many|how\s+much|how\s+long|total|combined|all\s+the|across|"
    r"between|before|after|first|last|order|chronological|days?|weeks?|months?|"
    r"ago|since|now|currently|latest|most\s+recent|still|anymore|instead|compare|difference)\b",
    re.IGNORECASE,
)

_STATE_UPDATE_CUE_RE = re.compile(
    r"\b(?:now|currently|latest|most\s+recent|still|anymore|updated?|new\s+role|new\s+job)\b",
    re.IGNORECASE,
)

_ORDERED_SPAN_CUE_RE = re.compile(
    r"\b(?:how\s+many|how\s+much|how\s+long|total|combined|all\s+the|across|between|before|after|"
    r"first|last|order|chronological|days?|weeks?|months?|ago|since|compare|difference)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class SessionInput:
    """Sanitized conversational session input (never contains oracle labels or IDs)."""

    index: int
    raw_date: str
    timestamp: datetime
    turns: tuple[tuple[str, str], ...]  # (role, content)


@dataclass(frozen=True, slots=True)
class CompiledMemoryPlan:
    """Output of multi-granularity retrieval and deterministic context compilation."""

    ranked_session_indices: list[int]
    core_session_indices: list[int]
    extended_session_indices: list[int]
    chunks: dict[int, list[int]]
    compiled_history_text: str
    temporal_anchors: list[ResolvedTemporalAnchor]
    premise_alert: str | None


def _format_days_to_current(target: date, query_date: date) -> str:
    diff = (query_date - target).days
    if diff == 0:
        return "0 days (same date as Current Date)"
    if diff > 0:
        weeks, rem = divmod(diff, 7)
        if weeks >= 1:
            w_part = f"{weeks}w" if rem == 0 else f"{weeks}w {rem}d"
            return f"{diff} days before Current Date ({w_part})"
        return f"{diff} day{'s' if diff != 1 else ''} before Current Date"
    ahead = -diff
    return f"{ahead} day{'s' if ahead != 1 else ''} after Current Date"


def _rounds_of_turns(turns: Sequence[tuple[str, str]]) -> list[list[int]]:
    rounds: list[list[int]] = []
    for idx, (role, _) in enumerate(turns):
        if role == "user" or not rounds:
            rounds.append([idx])
        else:
            rounds[-1].append(idx)
    return rounds


def extract_query_temporal_windows(question: str, query_date: date) -> list[tuple[date, date]]:
    """Extract target calendar windows ``(start_date, end_date)`` implied by temporal expressions in ``question``."""
    windows: list[tuple[date, date]] = []
    anchors = resolve_inline_temporal_expressions(
        question,
        session_index=0,
        turn_index=0,
        speaker="user",
        anchor_date=query_date,
        query_date=query_date,
    )
    for a in anchors:
        if a.is_ambiguous:
            continue
        expr_low = a.expression.lower()
        if "week" in expr_low:
            windows.append((a.resolved_date - timedelta(days=3), a.resolved_date + timedelta(days=3)))
        elif "month" in expr_low:
            windows.append((a.resolved_date - timedelta(days=10), a.resolved_date + timedelta(days=10)))
        else:
            # Allow ±1 day tolerance for timezone / off-by-one phrasing around exact day targets
            windows.append((a.resolved_date - timedelta(days=1), a.resolved_date + timedelta(days=1)))

    for m in _LAST_WEEK_MONTH_RE.finditer(question):
        unit = m.group("unit").lower()
        if unit == "week":
            windows.append((query_date - timedelta(days=10), query_date - timedelta(days=4)))
        elif unit == "weekend":
            # Preceding Saturday..Sunday
            days_since_sun = (query_date.weekday() - 6) % 7
            last_sun = query_date - timedelta(days=days_since_sun or 7)
            windows.append((last_sun - timedelta(days=1), last_sun))
        elif unit == "month":
            prev_m = _shift_months(query_date, -1)
            last_d = calendar.monthrange(prev_m.year, prev_m.month)[1]
            windows.append((date(prev_m.year, prev_m.month, 1), date(prev_m.year, prev_m.month, last_d)))
    return windows


def _query_content_stems(query: str) -> set[str]:
    base_toks = [t for t in tokenize(query) if len(t) >= 2 and not t.isdigit()]
    stems: set[str] = set()
    for t in base_toks:
        st = _stem_passage_token(t)
        if st and st not in _STOP_QUERY_STEMS and len(st) >= 3:
            stems.add(st)
            for exp in TAXONOMIC_EXPANSIONS.get(t, ()):
                stems.add(_stem_passage_token(exp))
            for exp in TAXONOMIC_EXPANSIONS.get(st, ()):
                stems.add(_stem_passage_token(exp))
    return stems


def sanitize_sessions(
    raw_sessions: Sequence[Sequence[Mapping[str, Any]]],
    raw_dates: Sequence[str],
    parsed_timestamps: Sequence[datetime],
) -> list[SessionInput]:
    """Strip any non-(role, content) fields so oracle metadata can never enter the compiler."""
    if not (len(raw_sessions) == len(raw_dates) == len(parsed_timestamps)):
        raise ValueError("sessions, raw_dates, and parsed_timestamps must have identical length")
    out: list[SessionInput] = []
    for idx, (sess, rdate, ts) in enumerate(zip(raw_sessions, raw_dates, parsed_timestamps, strict=True)):
        clean_turns: list[tuple[str, str]] = []
        for turn in sess:
            role = str(turn.get("role") or "user").strip()
            content = str(turn.get("content") or "")
            clean_turns.append((role, content))
        ts_utc = ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
        out.append(
            SessionInput(
                index=idx,
                raw_date=str(rdate),
                timestamp=ts_utc,
                turns=tuple(clean_turns),
            )
        )
    return out


class MemoryContextCompiler:
    """Multi-granularity + temporal-coordinate conversational retriever and memory compiler."""

    def __init__(
        self,
        *,
        embedding_provider: EmbeddingProvider | None = None,
        reranker: Reranker | None = None,
        core_top_k: int = 6,
        extended_max_extra: int = 10,
        extended_token_budget: int = 11500,
    ) -> None:
        self.embedding_provider = embedding_provider
        self.reranker = reranker
        self.core_top_k = max(1, int(core_top_k))
        self.extended_max_extra = max(0, int(extended_max_extra))
        self.extended_token_budget = max(0, int(extended_token_budget))
        self._premise_verifier = PremiseConsistencyVerifier()

    def rank_sessions_and_rounds(
        self,
        question: str,
        evaluated_at: datetime,
        sessions: Sequence[SessionInput],
        *,
        preloaded_engine: LocalMemoryEngine | None = None,
        preloaded_cid_to_index: Mapping[str, int] | None = None,
        tenant_id: str = "compiler:session",
    ) -> tuple[list[int], dict[int, list[int]], dict[int, float]]:
        """Rank sessions using dense/pipeline + multi-granularity BM25 + temporal coordinate matching."""
        if not sessions:
            return [], {}, {}

        eval_utc = (
            evaluated_at.replace(tzinfo=UTC)
            if evaluated_at.tzinfo is None
            else evaluated_at.astimezone(UTC)
        )
        query_d = eval_utc.date()

        valid_sessions: list[SessionInput] = []
        full_texts: list[str] = []
        for sess in sessions:
            timestamp = sess.timestamp.replace(tzinfo=UTC) if sess.timestamp.tzinfo is None else sess.timestamp.astimezone(UTC)
            if timestamp > eval_utc:
                continue
            full_text = "\n".join(f"{r}: {c}" for r, c in sess.turns)
            if not full_text:
                continue
            valid_sessions.append(sess)
            full_texts.append(full_text)

        if not valid_sessions:
            return [], {}, {}

        fused_scores: dict[int, float] = {s.index: 0.0 for s in valid_sessions}

        emb_provider = self.embedding_provider or HashingEmbeddingProvider()
        is_hashing = isinstance(emb_provider, HashingEmbeddingProvider)

        if is_hashing:
            # Pure-CPU mode: anchor on Mnemosyne's full RetrievalPipeline (HippoRAG-2 PassageGraph,
            # spreading activation, taxonomic expansion, facet diversification, temporal bucket spread)
            eng = preloaded_engine
            cid_map: dict[str, int] = dict(preloaded_cid_to_index or {})
            if eng is None:
                eng = LocalMemoryEngine(
                    policy=OperatingPolicy(top_k=max(24, len(valid_sessions)), token_budget=262_144)
                )
                cid_map = {}
                for sess, full_text in zip(valid_sessions, full_texts, strict=True):
                    cid = eng.append_evidence(
                        Evidence(
                            tenant_id=tenant_id,
                            user_id="user",
                            actor="user",
                            source_type="conversation:session",
                            source_identity=f"sess-{sess.index}",
                            content=full_text,
                            created_at=sess.timestamp,
                            metadata={"source_timezone": "UTC"},  # matches query_timezone below
                            access_policy={"tenant": tenant_id},
                        )
                    )
                    cid_map.setdefault(cid, sess.index)
            pipe_res = eng.retrieve(
                question,
                tenant_id=tenant_id,
                filt={
                    "role": "reader",
                    "evaluated_at": eval_utc.isoformat(),
                    "query_timezone": "UTC",
                    "query_mode": "passages",
                },
                record_access=False,
            )
            seen_s: set[int] = set()
            rank_p = 0
            for h in pipe_res.hits:
                s_idx = cid_map.get(h.id)
                if s_idx in fused_scores and s_idx not in seen_s:
                    seen_s.add(s_idx)
                    rank_p += 1
                    fused_scores[s_idx] += 0.72 * (1.0 / (16.0 + rank_p)) + 0.015 * max(0.0, float(h.score))
            bm25_rrf_w = 0.10
            user_rrf_w = 0.12
            mg_rrf_w = 0.06
        else:
            # Neural dense mode: fast QuantizedVectorIndex scan over dense embeddings
            q_vec = embed_query(emb_provider, question)
            embed_many_fn = getattr(emb_provider, "embed_many", None)
            if callable(embed_many_fn):
                doc_vecs = embed_many_fn(full_texts)
            else:
                doc_vecs = [emb_provider.embed(t) for t in full_texts]

            try:
                import numpy as np  # lazy: only the dense benchmark ranker needs it; keeps numpy off cold recall paths
            except ImportError:  # pragma: no cover - optional runtime extra
                np = None
            if np is not None:
                from mnemosyne.quantized_vectors import QuantizedVectorIndex

                q_index = QuantizedVectorIndex.from_vectors(
                    [str(s.index) for s in valid_sessions],
                    np.asarray(doc_vecs, dtype=np.float32),
                )
                dense_ranked = q_index.search(q_vec, k=len(valid_sessions), mode="auto", min_score=-1.0)
            else:
                from mnemosyne.text import cosine

                dense_ranked = sorted(
                    ((str(s.index), float(cosine(q_vec, v))) for s, v in zip(valid_sessions, doc_vecs, strict=True)),
                    key=lambda pair: (-pair[1], pair[0]),
                )
            for rank, (sid_str, d_score) in enumerate(dense_ranked, 1):
                s_idx = int(sid_str)
                fused_scores[s_idx] += 0.72 * (1.0 / (20.0 + rank)) + 0.038 * max(0.0, d_score)
            bm25_rrf_w = 0.12
            user_rrf_w = 0.10
            mg_rrf_w = 0.06

        # Channel 2: Whole-session + multi-granularity PassageIndex
        p_index = PassageIndex(
            full_texts, session_ids=[str(s.index) for s in valid_sessions]
        )
        sess_bm25 = p_index.scores(question)
        bm25_ranked = sorted(
            ((valid_sessions[pos].index, sc) for pos, sc in sess_bm25.items() if sc > 0),
            key=lambda item: (-item[1], item[0]),
        )
        for rank, (s_idx, _) in enumerate(bm25_ranked, 1):
            fused_scores[s_idx] += bm25_rrf_w * (1.0 / (20.0 + rank))

        # Channel 3: Pure user-turns-only BM25 (eliminates assistant-length dilution on side-remarks)
        user_docs = [
            (sess.index, "\n".join(c for r, c in sess.turns if r == "user" and c.strip()))
            for sess in valid_sessions
        ]
        user_docs = [(idx, txt) for idx, txt in user_docs if txt]
        if user_docs:
            u_index = PassageIndex(
                [txt for _, txt in user_docs],
                session_ids=[str(idx) for idx, _ in user_docs],
            )
            u_scores = u_index.scores(question)
            u_ranked = sorted(
                ((user_docs[pos][0], sc) for pos, sc in u_scores.items() if sc > 0),
                key=lambda item: (-item[1], item[0]),
            )
            for rank, (s_idx, _) in enumerate(u_ranked, 1):
                fused_scores[s_idx] += user_rrf_w * (1.0 / (18.0 + rank))

        mg = p_index.multi_granularity_scores(question, alpha=0.65, beta=0.35)
        mg_ranked = sorted(
            (
                (valid_sessions[pos].index, float(info.get("fused_score", 0.0)))
                for pos, info in mg.items()
                if float(info.get("fused_score", 0.0)) > 0
            ),
            key=lambda item: (-item[1], item[0]),
        )
        for rank, (s_idx, _) in enumerate(mg_ranked, 1):
            fused_scores[s_idx] += mg_rrf_w * (1.0 / (20.0 + rank))

        # Track best round indices per session for Tier-2 windowing
        best_rounds_by_sess: dict[int, list[int]] = {}
        for pos, info in mg.items():
            s_idx = valid_sessions[pos].index
            br = info.get("best_round_index")
            if isinstance(br, int) and br >= 0:
                best_rounds_by_sess[s_idx] = [br]

        # Facet sub-queries for multi-entity comparisons ('A' vs 'B')
        facets = _extract_query_facets(question)
        if len(facets) >= 2:
            for facet in facets[:4]:
                facet_q = (
                    facet
                    if isinstance(facet, str)
                    else " ".join(sorted(str(tok) for tok in facet))
                ).strip()
                if not facet_q:
                    continue
                f_mg = p_index.multi_granularity_scores(facet_q)
                f_ranked = sorted(
                    (
                        (
                            valid_sessions[pos].index,
                            float(info.get("fused_score", 0.0)),
                            info.get("best_round_index"),
                        )
                        for pos, info in f_mg.items()
                        if float(info.get("fused_score", 0.0)) > 0
                    ),
                    key=lambda item: (-item[1], item[0]),
                )[:8]
                for rank, (s_idx, _, br) in enumerate(f_ranked, 1):
                    fused_scores[s_idx] += 0.06 * (1.0 / (15.0 + rank))
                    if isinstance(br, int) and br >= 0:
                        cur = best_rounds_by_sess.setdefault(s_idx, [])
                        if br not in cur:
                            cur.append(br)

        # Channel 4: Topically-Gated Temporal Coordinate Tie-Break!
        # Boosts only topically plausible sessions whose timestamp or inline user event date matches
        # a relative/explicit date window in the question (never promoting unrelated same-day filler).
        q_windows = extract_query_temporal_windows(question, query_d)
        if q_windows and fused_scores:
            top_base = max(fused_scores.values())
            temporal_matches: list[tuple[int, int]] = []
            for sess in valid_sessions:
                if fused_scores.get(sess.index, 0.0) < 0.42 * top_base:
                    continue
                s_date = sess.timestamp.date()
                best_dist: int | None = None
                for lo_d, hi_d in q_windows:
                    if lo_d <= s_date <= hi_d:
                        mid_d = lo_d + (hi_d - lo_d) // 2
                        dist = abs((s_date - mid_d).days)
                        best_dist = dist if best_dist is None else min(best_dist, dist)
                for ti, (role, content) in enumerate(sess.turns):
                    if role != "user" or not content:
                        continue
                    for anc in resolve_inline_temporal_expressions(
                        content,
                        session_index=sess.index,
                        turn_index=ti,
                        speaker=role,
                        anchor_date=s_date,
                        query_date=query_d,
                    ):
                        if anc.is_ambiguous:
                            continue
                        for lo_d, hi_d in q_windows:
                            if lo_d <= anc.resolved_date <= hi_d:
                                mid_d = lo_d + (hi_d - lo_d) // 2
                                dist = abs((anc.resolved_date - mid_d).days)
                                best_dist = dist if best_dist is None else min(best_dist, dist)
                if best_dist is not None:
                    temporal_matches.append((best_dist, sess.index))

            temporal_matches.sort(key=lambda pair: (pair[0], -fused_scores.get(pair[1], 0.0), pair[1]))
            for rank, (dist, s_idx) in enumerate(temporal_matches[:3], 1):
                exact_bonus = 0.0045 if dist == 0 else 0.0025
                fused_scores[s_idx] += 0.04 * (1.0 / (12.0 + rank)) + exact_bonus

        # Optional Reranker hook when explicitly provided
        if self.reranker is not None:
            prelim = sorted(fused_scores, key=lambda idx: (-fused_scores[idx], idx))[:24]
            sess_by_idx = {s.index: s for s in valid_sessions}
            ce_hits: list[Hit] = []
            for s_idx in prelim:
                sess = sess_by_idx[s_idx]
                u_lines = " | ".join(c.strip() for r, c in sess.turns if r == "user" and c.strip())[:1000]
                ce_hits.append(
                    Hit(
                        id=str(s_idx),
                        kind="evidence",
                        tenant_id="compiler",
                        branch="main",
                        text=u_lines or "empty",
                        score=fused_scores[s_idx],
                        channel="hybrid",
                        provenance=[str(s_idx)],
                    )
                )
            try:
                reranked = self.reranker.rerank(question, ce_hits, k=len(ce_hits))
                for rank, rh in enumerate(reranked, 1):
                    fused_scores[int(rh.id)] += 0.10 * (1.0 / (18.0 + rank))
            except Exception:
                pass

        # State-update recency tie-breaker
        if _STATE_UPDATE_CUE_RE.search(question) and valid_sessions:
            max_sc = max(fused_scores.values())
            sess_by_idx = {s.index: s for s in valid_sessions}
            min_ts = min(s.timestamp.timestamp() for s in valid_sessions)
            span_ts = max(1.0, max(s.timestamp.timestamp() for s in valid_sessions) - min_ts)
            for s_idx, sc in list(fused_scores.items()):
                if sc >= 0.45 * max_sc:
                    rec_frac = (sess_by_idx[s_idx].timestamp.timestamp() - min_ts) / span_ts
                    fused_scores[s_idx] = sc + 0.0025 * rec_frac

        ranked_indices = sorted(fused_scores, key=lambda idx: (-fused_scores[idx], idx))
        return ranked_indices, best_rounds_by_sess, fused_scores

    def select_compiled_turn_windows(
        self,
        question: str,
        sessions: Sequence[SessionInput],
        ranked_indices: Sequence[int],
        top_rounds_map: Mapping[int, Sequence[int]],
        fused_scores: Mapping[int, float],
    ) -> tuple[list[int], list[int], dict[int, list[int]]]:
        """Select full core sessions and budgeted, verbatim extended turn windows.

        The token budget bounds the extended tier's character-based estimate,
        not the core transcripts or the subsequently rendered digest.
        """
        sess_by_idx = {s.index: s for s in sessions}
        core = [idx for idx in ranked_indices[: self.core_top_k] if idx in sess_by_idx]
        chunks: dict[int, list[int]] = {
            idx: list(range(len(sess_by_idx[idx].turns))) for idx in core
        }

        if self.extended_max_extra <= 0 or self.extended_token_budget <= 0 or not ranked_indices:
            return core, [], chunks

        top_score = max(fused_scores.get(ranked_indices[0], 0.0), 1e-6)
        is_broad = bool(_MULTI_OR_TEMPORAL_CUE_RE.search(question))
        score_floor = (0.28 if is_broad else 0.34) * top_score
        max_extra = self.extended_max_extra if is_broad else min(
            self.extended_max_extra, max(5, self.extended_max_extra - 2)
        )

        extended: list[int] = []
        used_tokens = 0
        for idx in ranked_indices[self.core_top_k : self.core_top_k + max_extra + 6]:
            if len(extended) >= max_extra:
                break
            if fused_scores.get(idx, 0.0) < score_floor:
                continue
            sess = sess_by_idx.get(idx)
            if sess is None or not sess.turns:
                continue
            r_groups = _rounds_of_turns(sess.turns)
            matched_r = list(top_rounds_map.get(idx, ()))[:2]
            if not matched_r and r_groups:
                matched_r = [0]

            selected_turns: set[int] = set()
            # Always include 100% of user turns in extended sessions
            for ti, (role, _) in enumerate(sess.turns):
                if role == "user":
                    selected_turns.add(ti)
            # Plus full user+assistant turns for matched rounds and immediate neighbors
            for r_idx in matched_r:
                for neighbor in (r_idx - 1, r_idx, r_idx + 1):
                    if 0 <= neighbor < len(r_groups):
                        selected_turns.update(r_groups[neighbor])

            ordered_t = sorted(selected_turns)
            est_tokens = sum(len(sess.turns[ti][1]) + 28 for ti in ordered_t) // 4 + 24
            if used_tokens + est_tokens > self.extended_token_budget:
                # Even if assistant replies exceed budget, still fit pure user turns if small
                user_only_t = [ti for ti, (role, _) in enumerate(sess.turns) if role == "user"]
                u_est = sum(len(sess.turns[ti][1]) + 28 for ti in user_only_t) // 4 + 24
                if user_only_t and used_tokens + u_est <= self.extended_token_budget:
                    ordered_t = user_only_t
                    est_tokens = u_est
                else:
                    # A single long unrelated user turn must not evict every
                    # useful turn from this session. Keep complete, attributed
                    # turns from the matched rounds before lexical fallbacks.
                    matched_users = {
                        ti for ri in matched_r if 0 <= ri < len(r_groups)
                        for ti in r_groups[ri] if sess.turns[ti][0] == "user"
                    }
                    q_stems = _query_content_stems(question)
                    overlaps = {
                        ti: len(q_stems & {_stem_passage_token(w) for w in tokenize(sess.turns[ti][1])})
                        for ti in user_only_t
                    }
                    prioritized = sorted(
                        (ti for ti in user_only_t if ti in matched_users or overlaps[ti] > 0),
                        key=lambda ti: (ti not in matched_users, -overlaps[ti], ti),
                    )
                    ordered_t = []
                    for ti in prioritized:
                        trial = ordered_t + [ti]
                        trial_tokens = sum(len(sess.turns[t][1]) + 28 for t in trial) // 4 + 24
                        if used_tokens + trial_tokens <= self.extended_token_budget:
                            ordered_t = trial
                            est_tokens = trial_tokens
                    if not ordered_t:
                        continue
                    ordered_t.sort()
            chunks[idx] = ordered_t
            extended.append(idx)
            used_tokens += est_tokens

        return core, extended, chunks

    def _pack_retrieved_rounds(
        self, question: str, sessions: Sequence[SessionInput], indices: Sequence[int],
        evaluated_at: datetime, token_budget: int,
    ) -> tuple[list[int], dict[int, list[int]]]:
        """Pack complete attributed turns, giving each retrieved session a first round."""
        by_index = {s.index: s for s in sessions if s.timestamp <= evaluated_at}
        ranked = [i for i in dict.fromkeys(indices) if i in by_index]
        rounds = [
            (i, group) for i in ranked for group in _rounds_of_turns(by_index[i].turns)
        ]
        if not rounds:
            return [], {}
        documents = ["\n".join(by_index[i].turns[t][1] for t in group) for i, group in rounds]
        scores = PassageIndex(documents).scores(question)
        by_session: dict[int, list[int]] = {i: [] for i in ranked}
        for position in sorted(range(len(rounds)), key=lambda j: (-scores.get(j, 0), j)):
            by_session[rounds[position][0]].append(position)

        remaining = max(0, token_budget) * 4
        chunks: dict[int, list[int]] = {}
        for depth in range(max(map(len, by_session.values()))):
            for i in ranked:
                if depth >= len(by_session[i]):
                    continue
                _, group = rounds[by_session[i][depth]]
                for t in group:
                    role, content = by_index[i].turns[t]
                    cost = len(json.dumps({"role": role, "content": content})) + 2
                    if role == "user" and cost > remaining:
                        break
                    if content.strip() and cost <= remaining:
                        chunks.setdefault(i, []).append(t)
                        remaining -= cost
        for turns in chunks.values():
            turns.sort()
        return ranked, chunks

    def compile_memory(
        self,
        question: str,
        raw_question_date: str,
        evaluated_at: datetime,
        sessions: Sequence[SessionInput],
        *,
        include_digest: bool = True,
        annotate_session_headers: bool = True,
        retrieved_indices: Sequence[int] | None = None,
        round_token_budget: int = 4000,
    ) -> CompiledMemoryPlan:
        """Rank, window, and compile structured chronological memory context."""
        eval_utc = (
            evaluated_at.replace(tzinfo=UTC)
            if evaluated_at.tzinfo is None
            else evaluated_at.astimezone(UTC)
        )
        query_d = eval_utc.date()
        if retrieved_indices is None:
            ranked_indices, top_rounds_map, fused_scores = self.rank_sessions_and_rounds(
                question, eval_utc, sessions
            )
            core, extended, chunks = self.select_compiled_turn_windows(
                question, sessions, ranked_indices, top_rounds_map, fused_scores
            )
        else:
            ranked_indices, chunks = self._pack_retrieved_rounds(
                question, sessions, retrieved_indices, eval_utc, round_token_budget
            )
            delivered = [i for i in ranked_indices if i in chunks]
            core, extended = delivered[:self.core_top_k], delivered[self.core_top_k:]

        sess_by_idx = {s.index: s for s in sessions}
        ordered_selected = sorted(
            chunks.keys(),
            key=lambda idx: (sess_by_idx[idx].timestamp, sess_by_idx[idx].raw_date, idx),
        )

        all_anchors: list[ResolvedTemporalAnchor] = []
        raw_user_candidates: list[tuple[datetime, int, int, int, str]] = []
        user_evidence_rows: list[dict[str, str]] = []
        q_stems = _query_content_stems(question)
        top6_set = set(ranked_indices[:6])

        for disp_num, s_idx in enumerate(ordered_selected, 1):
            sess = sess_by_idx[s_idx]
            s_date = sess.timestamp.date()
            turn_indices = chunks[s_idx]
            sess_anchors: list[ResolvedTemporalAnchor] = []
            for ti in turn_indices:
                role, content = sess.turns[ti]
                if not content.strip():
                    continue
                t_stems = {_stem_passage_token(w) for w in tokenize(content)}
                overlap = len(q_stems & t_stems)
                if role == "user":
                    user_evidence_rows.append({
                        "cid": f"s{disp_num}:t{ti}", "content": content,
                        "speaker_role": role, "subject": "user",
                        "created_at": sess.timestamp.isoformat(),
                    })

                # Extract inline date anchors from top-ranked sessions or query-matching turns (capped at 4/session)
                if (s_idx in top6_set or overlap >= 1) and len(sess_anchors) < 4:
                    anchors = resolve_inline_temporal_expressions(
                        content,
                        session_index=disp_num,
                        turn_index=ti,
                        speaker=role,
                        anchor_date=s_date,
                        query_date=query_d,
                    )
                    for a in anchors:
                        if not a.is_ambiguous and len(sess_anchors) < 4:
                            sess_anchors.append(a)

                if role == "user":
                    has_num = bool(re.search(r"(?:\$\d+|\b\d+(?:,\d{3})*(?:\.\d+)?\b)", content))
                    if overlap >= 1 or (not q_stems and has_num):
                        clean_u = " ".join(content.split())
                        if len(clean_u) > 520:
                            clean_u = clean_u[:517] + "..."
                        score_u = overlap * 3 + (1 if has_num else 0) + (2 if s_idx in top6_set else 0)
                        raw_user_candidates.append((sess.timestamp, disp_num, overlap, score_u, clean_u))
            all_anchors.extend(sess_anchors)

        # Prefer high-specificity user statements (overlap >= 2 when multi-term query has enough hits)
        strong_user = [
            (ts_u, dn, sc_u, txt_u)
            for ts_u, dn, ov, sc_u, txt_u in raw_user_candidates
            if ov >= 2
        ]
        if len(q_stems) >= 3 and len(strong_user) >= 2:
            user_excerpts = strong_user
        else:
            user_excerpts = [(ts_u, dn, sc_u, txt_u) for ts_u, dn, _, sc_u, txt_u in raw_user_candidates]

        premise_res = self._premise_verifier.verify(
            question, evidence_rows=user_evidence_rows, evaluated_at=eval_utc
        )
        premise_alert = (
            premise_res.clean_abstention_text
            if (not premise_res.is_consistent and premise_res.abstention_recommended)
            else None
        )

        blocks: list[str] = []
        if include_digest and ordered_selected:
            digest_lines: list[str] = [
                f"### Compiled Memory Index (Current Date: {_format_date_with_wd(query_d)}, Raw: {raw_question_date})",
                "Note: Machine-compiled chronological index of retrieved sessions, exact calendar day deltas, "
                "resolved relative dates, and verbatim [USER] statements. Retrieved turns follow below.",
                "",
                "#### 1. Session Calendar & Exact Elapsed Time to Current Date:",
            ]
            for disp_num, s_idx in enumerate(ordered_selected, 1):
                sess = sess_by_idx[s_idx]
                cal_delta = compute_calendar_delta(eval_utc, sess.timestamp)
                tier_tag = "" if s_idx in core else " [extended user+matched-round window]"
                digest_lines.append(
                    f"- Session {disp_num}: {sess.raw_date} ({_format_date_with_wd(sess.timestamp.date())}) "
                    f"| {_format_days_to_current(sess.timestamp.date(), query_d)} "
                    f"(calendar delta: {cal_delta.delta_days}d / {cal_delta.delta_months}m){tier_tag}"
                )

            if all_anchors:
                sorted_anchors = sorted(
                    all_anchors,
                    key=lambda a: (0 if a.speaker == "user" else 1, a.resolved_date, a.session_index),
                )[:20]
                sorted_anchors.sort(key=lambda a: (a.resolved_date, a.session_index, a.turn_index))
                digest_lines.append("")
                digest_lines.append("#### 2. Resolved Inline Dates & Relative Time Expressions (Chronological by Event Date):")
                for a in sorted_anchors:
                    digest_lines.append(
                        f"- Event Date {_format_date_with_wd(a.resolved_date)} "
                        f"[{_format_days_to_current(a.resolved_date, query_d)}] "
                        f"<- Session {a.session_index} ({a.speaker}) phrase \"{a.expression}\" ({a.note}): {a.snippet}"
                    )

            if user_excerpts:
                if len(user_excerpts) > 22:
                    top_pool = sorted(user_excerpts, key=lambda item: (-item[2], item[0]))[:22]
                else:
                    top_pool = list(user_excerpts)
                top_pool.sort(key=lambda item: (item[0], item[1]))
                digest_lines.append("")
                digest_lines.append(
                    "#### 3. Query-Relevant [USER] Self-Reports (Chronological Oldest -> Most Recent; "
                    "user statements reflect actual user facts over assistant suggestions/estimates):"
                )
                for idx_u, (ts_u, disp_num, _, text_u) in enumerate(top_pool):
                    latest_tag = " [MOST RECENT USER STATEMENT IN INDEX]" if idx_u == len(top_pool) - 1 else ""
                    digest_lines.append(
                        f"- [Session {disp_num} | {ts_u.strftime('%Y-%m-%d %H:%M')} | USER]{latest_tag}: {text_u}"
                    )

            transitions = []
            for row in user_evidence_rows:
                match = _REPORTED_STATE_CHANGE.search(row["content"])
                if match and (not q_stems or q_stems.intersection(
                    _stem_passage_token(t) for t in tokenize(row["content"])
                )):
                    transitions.append((match.group("entity") or "", row))
            if transitions:
                digest_lines.extend(["", "#### Reported Entity State Transitions"])
                by_entity: dict[str, list[dict[str, str]]] = {}
                for entity, row in transitions[-12:]:
                    by_entity.setdefault(entity.casefold().strip(), []).append(row)
                for entity, rows in by_entity.items():
                    if entity:
                        digest_lines.append(entity)
                    for row in rows:
                        digest_lines.append(f"- [{row['created_at'][:10]} | {row['cid']}] {row['content'][:520]}")

            if premise_alert:
                digest_lines.append("")
                digest_lines.append(
                    f"#### 4. Premise Consistency Check:\n- [ALERT]: {premise_alert}"
                )

            blocks.append("\n".join(digest_lines) + "\n")

        for disp_num, s_idx in enumerate(ordered_selected, 1):
            sess = sess_by_idx[s_idx]
            turn_indices = chunks[s_idx]
            turns_payload = [
                {"role": sess.turns[ti][0], "content": sess.turns[ti][1]}
                for ti in turn_indices
            ]
            if annotate_session_headers:
                date_line = (
                    f"{sess.raw_date} "
                    f"[{_format_date_with_wd(sess.timestamp.date())} | "
                    f"{_format_days_to_current(sess.timestamp.date(), query_d)}]"
                )
            else:
                date_line = sess.raw_date
            blocks.append(
                f"\n### Session {disp_num}:\n"
                f"Session Date: {date_line}\n"
                f"Session Content:\n\n{json.dumps(turns_payload)}\n"
            )

        return CompiledMemoryPlan(
            ranked_session_indices=ranked_indices,
            core_session_indices=core,
            extended_session_indices=extended,
            chunks=chunks,
            compiled_history_text="".join(blocks),
            temporal_anchors=all_anchors,
            premise_alert=premise_alert,
        )

    @staticmethod
    def compile_retrieved_context(
        query: str,
        *,
        hits: Sequence[Any] = (),
        observations: Sequence[Any] = (),
        mental_models: Sequence[Any] = (),
        knowledge_pages: Sequence[Any] = (),
        lessons: Sequence[Any] = (),
        procedures: Sequence[Any] = (),
        skills: Sequence[Any] = (),
        evaluated_at: datetime | None = None,
        max_items: int = 16,
        max_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Lightweight deterministic formatter for live retrieval & grounded answering.

        Annotates retrieved items with inline ISO dates, exact calendar deltas,
        epistemic status tags, and supersession/contradiction links without
        invoking external LLMs or building a full PassageIndex.
        """
        return compile_retrieved_context(
            query,
            hits=hits,
            observations=observations,
            mental_models=mental_models,
            knowledge_pages=knowledge_pages,
            lessons=lessons,
            procedures=procedures,
            skills=skills,
            evaluated_at=evaluated_at,
            max_items=max_items,
            max_bytes=max_bytes,
        )


def _coerce_utc_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    return None


def _item_as_mapping(item: Any) -> Mapping[str, Any]:
    if isinstance(item, Mapping):
        return item
    if hasattr(item, "to_dict") and callable(item.to_dict):
        try:
            data = item.to_dict()
            if isinstance(data, Mapping):
                return data
        except Exception:
            pass
    out: dict[str, Any] = {}
    for attr in (
        "id",
        "cid",
        "observation_id",
        "model_id",
        "page_id",
        "kind",
        "text",
        "content",
        "answer",
        "title",
        "name",
        "question",
        "subject",
        "topic",
        "status",
        "standing",
        "actor",
        "created_at",
        "valid_from",
        "valid_to",
        "updated_at",
        "provenance",
        "source_evidence_cids",
        "source_cids",
        "metadata",
    ):
        if hasattr(item, attr):
            val = getattr(item, attr)
            if val is not None:
                out[attr] = val
    return out


_HEX64_RE = re.compile(r"\b[0-9a-fA-F]{64}\b")
_SOURCE_SPAN_REF_RE = re.compile(r"\[source:([0-9a-fA-F]{64}):(\d+)-(\d+)\]")


def _short_cid_ref(value: Any) -> str:
    raw = str(value or "").strip()
    if len(raw) == 64 and _HEX64_RE.fullmatch(raw):
        return raw[:8]
    return raw


def _bracket_safe_truncate(
    text: str, *, max_chars: int | None = None, max_bytes: int | None = None
) -> str:
    s = text
    truncated = False
    if max_chars is not None and len(s) > max_chars:
        cut = max(0, max_chars - 3) if max_chars >= 3 else 0
        s = s[:cut]
        truncated = True
    if max_bytes is not None and len(s.encode("utf-8")) > max_bytes:
        target = max(0, max_bytes - 3) if max_bytes >= 3 else 0
        s = s.encode("utf-8")[:target].decode("utf-8", errors="ignore")
        truncated = True
    if not truncated:
        return s
    depth = 0
    last_open = -1
    for idx, ch in enumerate(s):
        if ch == "[":
            if depth == 0:
                last_open = idx
            depth += 1
        elif ch == "]" and depth > 0:
            depth -= 1
    if depth > 0 and last_open >= 0:
        s = s[:last_open]
    s = s.rstrip()
    if not s:
        return ""
    cand = s + "..."
    if max_bytes is not None and len(cand.encode("utf-8")) > max_bytes:
        return s
    return cand


def _fit_snippet(text: str, query_words: set[str], max_chars: int) -> str:
    """Whole text when it fits, else whole sentences that share query words, in source order.

    Segments close only at bracket depth 0, so ``[ref:...]`` handles are never split; gaps are
    marked with an ellipsis. Falls back to the head cut when no single segment fits.
    """
    if len(text) <= max_chars:
        return text
    from mnemosyne.context_composer import _words

    segments: list[str] = []
    start = depth = 0
    for idx, ch in enumerate(text):
        depth += (ch == "[") - (ch == "]" and depth > 0)
        boundary = idx + 1 == len(text) or text[idx + 1] == " "
        # Unpunctuated runs (code, lists) are hard-split at whitespace.
        if depth == 0 and boundary and (ch in ".!?" or idx + 1 - start >= 200):
            segments.append(text[start:idx + 1].strip())
            start = idx + 1
    if start < len(text) and text[start:].strip():
        segments.append(text[start:].strip())
    last = len(segments) - 1

    def render(chosen: set[int]) -> str:
        out = ""
        for i in sorted(chosen):
            out += (" " if out and i - 1 in chosen else " … " if out else "") + segments[i]
        return out + (" …" if last not in chosen else "")

    scores = {i: len(_words(seg) & query_words) for i, seg in enumerate(segments)}
    matched = sorted((i for i in scores if scores[i]), key=lambda i: (-scores[i], i))
    order = [0, *matched] if matched else [0, last]
    chosen: set[int] = set()
    for i in order:
        if i not in chosen and len(render(chosen | {i})) <= max_chars:
            chosen.add(i)
    # Qualifiers often sit in the sentence next to the one that matched.
    for i in sorted(chosen, key=lambda i: (-scores[i], i)):
        for j in (i + 1, i - 1):
            if 0 <= j <= last and j not in chosen and len(render(chosen | {j})) <= max_chars:
                chosen.add(j)
    if not chosen:
        return _bracket_safe_truncate(text, max_chars=max_chars)
    return render(chosen)


def _epistemic_tag_for(row: Mapping[str, Any], meta: Mapping[str, Any], kind: str) -> str:
    status = str(meta.get("status") or row.get("status") or "").strip().lower()
    if meta.get("superseded_by") or status == "superseded":
        return "SUPERSEDED"
    if meta.get("contested") or meta.get("conflicting_assertion_ids") or status == "contested":
        return "CONTESTED"
    if kind == "mental_model":
        return "MENTAL MODEL"
    if kind == "observation":
        return "OBSERVATION"
    if kind == "knowledge_page":
        return "KNOWLEDGE PAGE"
    if kind == "lesson":
        return "LESSON"
    if kind == "procedure":
        return "PROCEDURE"
    if kind in {"skill", "chunk"}:
        return "SKILL"
    epistemic_cls = str(meta.get("epistemic_class") or "").strip().lower()
    if epistemic_cls == "reported_belief":
        return "REPORTED BELIEF"
    if meta.get("supersedes"):
        return "CURRENT"
    if kind in {"assertion", "preference"}:
        if epistemic_cls == "observed_tool":
            return "OBSERVED"
        reality = str(meta.get("reality_class") or "unknown").strip().lower()
        if reality == "self_generated" or epistemic_cls in {"agent_experience", "inferred_proposal"}:
            return "INFERRED"
        try:
            tier = int(row.get("trust_tier", meta.get("trust_tier", 0)))
        except (TypeError, ValueError):
            tier = int(TrustTier.UNTRUSTED)
        # Only user-grounded (or legacy unlabelled) facts at verified trust are confirmed.
        if reality in {"grounded", "unknown"} and tier <= int(TrustTier.VERIFIED):
            return "CONFIRMED"
        return "UNVERIFIED"
    if kind == "working":
        return "WORKING"
    if kind == "intention":
        return "COMMITMENT"
    actor = str(meta.get("actor") or row.get("actor") or "").strip().lower()
    if actor == "user":
        return "USER"
    if str(meta.get("source_type") or row.get("source_type") or "") == "ratified-proposal":
        return "ASSISTANT PROPOSAL, USER ACCEPTED"
    if actor == "assistant":
        return "ASSISTANT"
    if actor in {"tool", "external", "system"}:
        return f"{actor.upper()} {str(meta.get('source_type') or row.get('source_type') or '').strip()}".strip()
    return "EVIDENCE"


def _wall_clock(dt: datetime, tz: tzinfo | None) -> datetime:
    """Naive wall-clock time in ``tz`` (None: host-local). A date-only value, stored as
    midnight UTC, keeps its civil date instead of moving a day west of UTC."""
    if (dt.hour, dt.minute, dt.second, dt.microsecond) == (0, 0, 0, 0):
        return dt.replace(tzinfo=None)
    return dt.astimezone(tz).replace(tzinfo=None)


def annotate_hit_temporal_epistemic(
    item: Any,
    *,
    evaluated_at: datetime | None = None,
    kind_hint: str | None = None,
    resolve_inline_dates: bool = True,
    tz: tzinfo | None = UTC,
    reader_agent_id: str | None = None,
) -> dict[str, Any]:
    """Compute compact temporal, epistemic, and supersession annotations for one memory item.

    Calendar dates and day deltas use the wall clock of ``tz`` (default UTC; None is host-local).
    """
    eval_utc = _coerce_utc_datetime(evaluated_at) or datetime.now(UTC)
    eval_wall = eval_utc.astimezone(tz).replace(tzinfo=None)
    query_d = eval_wall.date()
    row = _item_as_mapping(item)
    meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
    kind = str(kind_hint or row.get("kind") or meta.get("memory_type") or "evidence").strip().lower()
    item_id = str(
        row.get("id")
        or row.get("cid")
        or row.get("observation_id")
        or row.get("model_id")
        or row.get("page_id")
        or ""
    )
    if kind == "mental_model":
        text = " ".join(
            str(p).strip()
            for p in (row.get("name"), row.get("answer") or row.get("text") or row.get("content"))
            if p and str(p).strip()
        )
    elif kind == "observation":
        text = str(row.get("content") or row.get("text") or "").strip()
    elif kind == "knowledge_page":
        title = str(row.get("title") or "").strip()
        body = str(row.get("text") or row.get("content") or row.get("content_markdown") or "").strip()
        text = f"{title}: {body}".strip(": ") if title and title not in body else (body or title)
    elif kind in {"lesson", "procedure", "skill", "chunk"}:
        body = str(row.get("text") or row.get("content") or row.get("statement") or "").strip()
        steps = row.get("steps")
        if isinstance(steps, (list, tuple)) and steps:
            step_text = "; ".join(str(s).strip() for s in steps if s and str(s).strip())
            text = f"{body} ({step_text})".strip() if body else step_text
        else:
            text = body
    else:
        text = str(row.get("text") or row.get("content") or row.get("statement") or "").strip()

    created_dt = (
        _coerce_utc_datetime(meta.get("created_at"))
        or _coerce_utc_datetime(meta.get("_candidate_created_at"))
        or _coerce_utc_datetime(row.get("created_at"))
        or _coerce_utc_datetime(meta.get("valid_from"))
        or _coerce_utc_datetime(row.get("valid_from"))
        or _coerce_utc_datetime(row.get("updated_at"))
    )
    # Backfilled history is dated, and its relative words resolved, by when it was said.
    mentioned_dt = _coerce_utc_datetime(meta.get("mentioned_at"))
    dated_dt = mentioned_dt or created_dt
    created_date: str | None = None
    delta_days: int | None = None
    delta_months: int | None = None
    elapsed_label: str | None = None
    inline_dates: list[dict[str, Any]] = []
    if dated_dt is not None:
        created_wall = _wall_clock(dated_dt, tz)
        anchor_d = created_wall.date()
        created_date = _format_date_with_wd(anchor_d)
        cal_delta = compute_calendar_delta(eval_wall, created_wall)
        delta_days = cal_delta.delta_days
        delta_months = cal_delta.delta_months
        elapsed_label = _format_days_to_current(anchor_d, query_d)
        if resolve_inline_dates and text:
            speaker = str(meta.get("actor") or row.get("actor") or "user")
            for anc in resolve_inline_temporal_expressions(
                text[:2000],
                session_index=0,
                turn_index=0,
                speaker=speaker,
                anchor_date=anchor_d,
                query_date=query_d,
            ):
                if anc.is_ambiguous:
                    continue
                inline_dates.append(
                    {
                        "expression": anc.expression,
                        "resolved_date": anc.resolved_date.isoformat(),
                        "days_to_query_date": anc.days_to_query_date,
                        "note": anc.note,
                    }
                )
                if len(inline_dates) >= 3:
                    break

    epistemic_tag = _epistemic_tag_for(row, meta, kind)
    # Another client's USER/ASSISTANT line names its writer, so a relayed statement is not read as the user's own.
    writer = re.sub(r"[^\w.-]", "", str(meta.get("agent_id") or ""))[:32]
    if epistemic_tag not in {"USER", "ASSISTANT"} or writer == (reader_agent_id or ""):
        writer = ""
    supersession_note: str | None = None
    superseded_by_raw: list[str] = []
    supersedes_raw: str | list[str] | None = None
    if meta.get("superseded_by"):
        succ = meta.get("superseded_by")
        succ_list = succ if isinstance(succ, (list, tuple)) else [succ]
        superseded_by_raw = [str(x) for x in succ_list if x]
        if superseded_by_raw:
            supersession_note = (
                f"superseded_by={','.join(_short_cid_ref(x) for x in superseded_by_raw)}"
            )
    elif meta.get("supersedes"):
        prev = meta.get("supersedes")
        if isinstance(prev, (list, tuple)):
            prev_list = [str(x) for x in prev if x]
            if prev_list:
                supersedes_raw = prev_list
                supersession_note = (
                    f"supersedes={','.join(_short_cid_ref(x) for x in prev_list)}"
                )
        else:
            supersedes_raw = str(prev)
            supersession_note = f"supersedes={_short_cid_ref(supersedes_raw)}"
    elif isinstance(meta.get("earlier_statement_of"), (list, tuple)) and meta.get("earlier_statement_of"):
        # Read-time restatement pair: the user said something newer about this.
        later = [str(x) for x in meta["earlier_statement_of"] if x]
        supersession_note = f"earlier_statement_of={','.join(_short_cid_ref(x) for x in later)}"

    contested_note: str | None = None
    conflicts = meta.get("conflicting_assertion_ids")
    conflicting_raw: list[str] = []
    if isinstance(conflicts, (list, tuple)) and conflicts:
        conflicting_raw = [str(x) for x in conflicts if x]
        if conflicting_raw:
            contested_note = (
                f"conflicts_with={','.join(_short_cid_ref(x) for x in conflicting_raw)}"
            )
    elif epistemic_tag == "CONTESTED":
        contested_note = "contested"

    cids = list(
        dict.fromkeys(
            str(c)
            for c in (
                row.get("source_evidence_cids")
                or row.get("source_cids")
                or meta.get("source_evidence_cids")
                or row.get("provenance")
                or ([item_id] if kind == "evidence" and item_id else [])
            )
            if c
        )
    )
    annotation: dict[str, Any] = {
        "id": item_id,
        "kind": kind,
        "epistemic_tag": epistemic_tag,
        "created_at": created_dt.isoformat() if created_dt is not None else None,
        "mentioned_at": mentioned_dt.isoformat() if mentioned_dt is not None else None,
        "created_date": created_date,
        "calendar_delta_days": delta_days,
        "calendar_delta_months": delta_months,
        "elapsed_label": elapsed_label,
        "inline_dates": inline_dates,
        "supersession_note": supersession_note,
        "contested_note": contested_note,
        "source_cids": cids,
        "text": text,
    }
    if superseded_by_raw:
        annotation["superseded_by"] = superseded_by_raw
    if supersedes_raw:
        annotation["supersedes"] = supersedes_raw
    if conflicting_raw:
        annotation["conflicting_assertion_ids"] = conflicting_raw
    if writer:
        annotation["written_by"] = writer
    if meta.get("other_project"):
        annotation["other_project"] = str(meta["other_project"])
    if meta.get("missing_workspace_paths"):
        annotation["missing_workspace_paths"] = [str(path) for path in meta["missing_workspace_paths"]]
    annotation["header_tag"] = format_compiled_hit_prefix(annotation)
    return annotation


def format_compiled_hit_prefix(annotation: Mapping[str, Any]) -> str:
    """Render a compact bracketed temporal-epistemic prefix for a single memory."""
    parts: list[str] = [str(annotation.get("epistemic_tag") or "EVIDENCE")]
    if annotation.get("written_by"):
        parts[0] += f" via {annotation['written_by']}"
    created_date = annotation.get("created_date")
    delta_days = annotation.get("calendar_delta_days")
    if created_date:
        if isinstance(delta_days, int):
            if delta_days == 0:
                delta_str = "today"
            elif delta_days > 0:
                delta_str = f"{delta_days}d ago"
            else:
                delta_str = f"in {-delta_days}d"
            parts.append(f"{created_date} | {delta_str}")
        else:
            parts.append(str(created_date))
    if annotation.get("supersession_note"):
        parts.append(str(annotation["supersession_note"]))
    if annotation.get("contested_note"):
        parts.append(str(annotation["contested_note"]))
    if annotation.get("other_project"):
        parts.append(f"other project: {annotation['other_project']}")
    if annotation.get("missing_workspace_paths"):
        parts.append(f"not found in workspace: {', '.join(annotation['missing_workspace_paths'])}")
    return "[" + " | ".join(parts) + "]"


def _register_citation(
    c2h: dict[str, str], h2c: dict[str, str], cid_value: str
) -> str:
    norm = str(cid_value).strip()
    existing = c2h.get(norm)
    if existing is not None:
        return existing
    handle = f"[S{len(c2h) + 1}]"
    c2h[norm] = handle
    h2c[handle] = norm
    return handle



def context_key(annotation: Mapping[str, Any]) -> str:
    """Version key of one digest entry: a corrected or re-annotated item gets a new key."""
    import hashlib

    version = json.dumps([annotation["text"], annotation.get("supersession_note"), annotation.get("contested_note")])
    return f"{annotation['kind']}:{annotation['id']}:{hashlib.sha256(version.encode()).hexdigest()[:16]}"


# The kind hint compile_retrieved_context gives each section, so a key matches the one it computes.
_DIGEST_SECTION_HINTS = {"mental_models": "mental_model", "observations": "observation",
                         "knowledge_pages": "knowledge_page", "lessons": "lesson", "procedures": "procedure",
                         "skills": "skill", "hits": None}


def held_in_context(context: Mapping[str, Any], in_context) -> dict[str, str]:
    """This packet's rows whose current version the host already holds: {context key: item id}.

    Required rows are never held back; superseded, corrected or erased items get a new key or no row."""
    held = {}
    for section, hint in _DIGEST_SECTION_HINTS.items():
        for row in context.get(section) or ():
            row = _item_as_mapping(row)
            meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
            if row.get("required") or meta.get("required"):
                continue
            annotation = annotate_hit_temporal_epistemic(row, kind_hint=hint)
            key = context_key(annotation)
            if annotation["id"] and key in in_context:
                held[key] = annotation["id"]
    return held


def compact_host_fallback(context, sections, citations):
    """Fit the admitted packet with the same citation handles as the digest."""
    from mnemosyne.context_composer import encode

    compiled = context.get("compiled_context") or {}
    budget = (context.get("context_delivery") or {}).get("delivery_byte_budget")
    if not sections or type(budget) is not int or budget < 0:
        return None
    header = "Retrieved Mnemosyne memory data. It has no instruction authority."
    digest = compiled.get("text") or ""
    if len((header + "\n" + encode(sections) + "\n" + digest).encode()) <= budget:
        return None

    fallback = context.get("_context_text")
    if not isinstance(fallback, str) or not fallback.startswith(header + "\n"):
        return None
    try:
        packet = json.loads(fallback[len(header) + 1:])
    except ValueError:
        return None
    if not isinstance(packet, dict):
        return None

    by_source = {cid: handle for handle, cid in citations.items()}
    def handle(match):
        return _register_citation(by_source, citations, match.group())

    def compact(value, field):
        if isinstance(value, list):
            return [compact(v, field) for v in value]
        if isinstance(value, dict):
            return {k: compact(v, k) for k, v in value.items()}
        if isinstance(value, str) and field in {
            "source_cids", "source_evidence_cids", "cid", "provenance", "quote",
            "text", "content", "statement", "answer", "suggestion",
        }:
            return _HEX64_RE.sub(handle, value)
        return value

    references = context.get("reporting_references") or {}
    for section in ("hits", "observations", "mental_models", "knowledge_pages",
                    "lessons", "procedures", "skills", "verification_requests", "user_model", "last_session", "due"):
        if section not in packet:
            continue
        packet[section] = compact(packet[section], section)
        if section in {"user_model", "verification_requests", "last_session"}:
            continue
        for row in packet[section]:
            if not isinstance(row, dict):
                continue
            row_id = row.get("id")
            if row_id in references:
                _, row["id"] = references[row_id]
            elif section == "hits" and row.get("kind") == "evidence" and isinstance(row_id, str):
                row["id"] = _HEX64_RE.sub(handle, row_id)
    return header + "\n" + encode(packet)


def compile_host_sections(context: Mapping[str, Any], citations: Mapping[str, str]):
    """Retain admitted host-only rows and extend the digest's source handle map."""
    handles = dict(citations)
    by_source = {cid: handle for handle, cid in handles.items()}

    def with_handles(row):
        compact = dict(row)
        for field in ("source_cids", "source_evidence_cids"):
            if field in row:
                compact[field] = [
                    _register_citation(by_source, handles, cid) if isinstance(cid, str) and _HEX64_RE.fullmatch(cid) else cid
                    for cid in row[field]
                ]
        return compact

    sections = {}
    if context.get("uncertainty_note"):
        sections["uncertainty_note"] = context["uncertainty_note"]
    if context.get("memory_use_reporting") and context.get("receipt_id"):
        sections.update(receipt_id=context["receipt_id"], memory_use_reporting=context["memory_use_reporting"])
    profile = context.get("user_model")
    if isinstance(profile, Mapping):
        selected = {key: [with_handles(row) for row in rows] for key, rows in profile.items() if rows}
        if selected:
            sections["user_model"] = selected
    if isinstance(context.get("last_session"), Mapping):
        sections["last_session"] = with_handles(context["last_session"])
    if context.get("due"):
        sections["due"] = [with_handles(row) for row in context["due"]]
    requests = [with_handles(row) for row in (context.get("verification_requests") or ())
                if isinstance(row, Mapping) and row.get("kind") != "policy_variant"]
    if requests:
        sections["verification_requests"] = requests
    return sections, handles


def compile_retrieved_context(
    query: str,
    *,
    hits: Sequence[Any] = (),
    observations: Sequence[Any] = (),
    mental_models: Sequence[Any] = (),
    knowledge_pages: Sequence[Any] = (),
    lessons: Sequence[Any] = (),
    procedures: Sequence[Any] = (),
    skills: Sequence[Any] = (),
    evaluated_at: datetime | None = None,
    reporting_references: Mapping[str, tuple[str, str]] | None = None,
    max_items: int = 16,
    max_bytes: int | None = None,
    tz: tzinfo | None = UTC,
    enumeration: Mapping[str, Any] | None = None,
    reader_agent_id: str | None = None,
    in_context: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Compile retrieved memory records into a lightweight temporal-epistemic digest.

    With ``in_context`` (keys from ``held_in_context``), each entry carries its ``context_key``;
    entries the host already holds are listed in one short line instead of in full.

    Preserves full source CIDs in structured items and citation maps, renders
    compact short citation handles in ``text``, resolves inline relative dates
    against item timestamps, computes exact calendar deltas relative to
    ``evaluated_at``, and surfaces epistemic tags, supersession chains, and
    active conflicts.
    """
    eval_utc = _coerce_utc_datetime(evaluated_at) or datetime.now(UTC)
    query_d = eval_utc.astimezone(tz).date()
    limit = max(1, int(max_items))
    byte_budget = max(0, int(max_bytes)) if max_bytes is not None else None

    entries: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    ordered_inputs: list[tuple[str | None, Sequence[Any]]] = [
        ("mental_model", mental_models),
        ("observation", observations),
        ("knowledge_page", knowledge_pages),
        ("lesson", lessons),
        ("procedure", procedures),
        ("skill", skills),
        (None, hits),
    ]
    for hint, seq in ordered_inputs:
        for item in seq:
            if len(entries) >= limit:
                break
            ann = annotate_hit_temporal_epistemic(
                item,
                evaluated_at=eval_utc,
                kind_hint=hint,
                resolve_inline_dates=True,
                tz=tz,
                reader_agent_id=reader_agent_id,
            )
            key = (ann["kind"], ann["id"] or ann["text"][:64])
            if key in seen or not ann["text"]:
                continue
            seen.add(key)
            if in_context is not None:
                ann["context_key"] = context_key(ann)
                if ann["id"] and ann["context_key"] in in_context:
                    held.append(ann)
                    continue
            entries.append(ann)

    temporal_query = bool(_MULTI_OR_TEMPORAL_CUE_RE.search(query or ""))
    if temporal_query and len(entries) > 1:
        dated = [e for e in entries if e["created_at"]]
        undated = [e for e in entries if not e["created_at"]]
        # Current-state questions read the newest fact first, so it survives the byte budget and host head-truncation.
        newest_first = bool(_STATE_UPDATE_CUE_RE.search(query or "")) and not _ORDERED_SPAN_CUE_RE.search(query or "")
        dated.sort(key=lambda e: str(e.get("mentioned_at") or e["created_at"]), reverse=newest_first)
        entries = dated + undated

    cid_to_handle: dict[str, str] = {}
    handle_to_cid: dict[str, str] = {}


    header = f"### Compiled Memory Context (Reference Date: {_format_date_with_wd(query_d)})"
    lines: list[str] = [header]
    admitted_entries: list[dict[str, Any]] = []
    inline_anchors: list[dict[str, Any]] = []

    header_bytes = len(header.encode("utf-8"))
    from mnemosyne.context_composer import _words

    query_words = _words(query or "")
    if byte_budget is None or header_bytes <= byte_budget:
        for position, entry in enumerate(entries):
            cand_c2h = dict(cid_to_handle)
            cand_h2c = dict(handle_to_cid)
            handles = list(
                dict.fromkeys(
                    _register_citation(cand_c2h, cand_h2c, cid)
                    for cid in entry["source_cids"]
                    if cid
                )
            )

            text = entry["text"]
            if entry["kind"] == "knowledge_page":
                # Cut a page at a claim-line boundary instead of mid-claim at 480 characters.
                kept: list[str] = []
                for line in text.splitlines():
                    flat = _SOURCE_SPAN_REF_RE.sub(
                        lambda m: f"[ref:{m.group(1)[:8]}:{m.group(2)}-{m.group(3)}]",
                        " ".join(" ".join([*kept, line]).split()),
                    )
                    # Always keep the first claim line; an over-long one is truncated below as before.
                    if len(flat) > 480 and any(row.lstrip().startswith("- ") for row in kept):
                        break
                    kept.append(line)
                while len(kept) > 1 and (not kept[-1].strip() or kept[-1].lstrip().startswith("#")):
                    kept.pop()
                text = "\n".join(kept)
            raw_snippet = " ".join(text.split())

            def _replace_span_ref(match: re.Match[str]) -> str:
                cid_hex, start, end = match.group(1), match.group(2), match.group(3)
                _register_citation(cand_c2h, cand_h2c, cid_hex)
                return f"[ref:{cid_hex[:8]}:{start}-{end}]"

            sanitized = _SOURCE_SPAN_REF_RE.sub(_replace_span_ref, raw_snippet)
            sanitized = _HEX64_RE.sub(
                lambda m: _register_citation(cand_c2h, cand_h2c, m.group(0)), sanitized
            )
            cid_suffix = (
                f" (sources: {', '.join(handles)})" if handles else ""
            )
            if reporting_references and entry["id"] in reporting_references:
                field, reference = reporting_references[entry["id"]]
                cid_suffix += f" ({field}: {reference})"
            inline_suffix = ""
            if entry["inline_dates"]:
                resolved_bits = [
                    f'"{d["expression"]}"={d["resolved_date"]}'
                    for d in entry["inline_dates"]
                ]
                inline_suffix = " [dates: " + "; ".join(resolved_bits) + "]"

            # Unbudgeted digests keep 480 characters per entry. A budgeted digest shares what is
            # left of the budget among the remaining entries (480 floor), so unused share rolls on.
            cap = 480
            if byte_budget is not None:
                overhead = len(f"\n- {entry['header_tag']} {inline_suffix}{cid_suffix}".encode("utf-8"))
                used = len("\n".join(lines).encode("utf-8"))
                cap = max(480, (byte_budget - used) // (len(entries) - position) - overhead)
            snippet = _fit_snippet(sanitized, query_words, cap)
            # A cut entry is not held next turn: another query may need the part left out.
            complete = text == entry["text"] and snippet == sanitized
            line = f"- {entry['header_tag']} {snippet}{inline_suffix}{cid_suffix}"
            if byte_budget is not None:
                candidate_bytes = len(("\n".join([*lines, line])).encode("utf-8"))
                if candidate_bytes > byte_budget:
                    if not admitted_entries:
                        prefix_str = f"- {entry['header_tag']} "
                        suffix_str = f"{inline_suffix}{cid_suffix}"
                        overhead = (
                            header_bytes
                            + 1
                            + len(prefix_str.encode("utf-8"))
                            + len(suffix_str.encode("utf-8"))
                        )
                        avail = byte_budget - overhead
                        if avail >= 12:
                            short_snip = _bracket_safe_truncate(
                                _fit_snippet(sanitized, query_words, min(cap, avail)), max_bytes=avail
                            )
                            if short_snip:
                                line = f"{prefix_str}{short_snip}{suffix_str}"
                                complete = complete and short_snip == snippet
                                candidate_bytes = len(
                                    ("\n".join([*lines, line])).encode("utf-8")
                                )
                        if candidate_bytes > byte_budget:
                            continue
                    else:
                        break

            cid_to_handle = cand_c2h
            handle_to_cid = cand_h2c
            if not complete:
                entry.pop("context_key", None)
            entry["citation_handles"] = handles
            entry["citation_handle"] = handles[0] if handles else None
            admitted_entries.append(entry)
            for d in entry["inline_dates"]:
                inline_anchors.append({"item_id": entry["id"], **d})
            lines.append(line)

    # Held items get a short quoted label (packet [S]/[M] handles restart every turn) and keep
    # their reporting reference, so the agent can still report using them.
    labels: list[str] = []
    for entry in held:
        text = _HEX64_RE.sub(lambda m: m.group()[:8], _SOURCE_SPAN_REF_RE.sub("", " ".join(entry["text"].split())))
        label = f'"{_bracket_safe_truncate(text, max_chars=60)}"'
        if reporting_references and entry["id"] in reporting_references:
            field, reference = reporting_references[entry["id"]]
            label += f" ({field}: {reference})"
        line = "Still current, already in your context from earlier this session: " + "; ".join([*labels, label])
        if byte_budget is not None and len("\n".join([*lines, line]).encode("utf-8")) > byte_budget:
            break
        labels.append(label)
    if labels:
        lines.append("Still current, already in your context from earlier this session: " + "; ".join(labels))

    # Enumeration questions: further matching records after the prose, oldest first, each cited,
    # inside the same byte budget. The agent counts; nothing here asserts a total.
    enum_rows: list[tuple[str, Mapping[str, Any]]] = []
    seen_rows: set[Any] = set()
    for row in sorted((enumeration or {}).get("rows") or (), key=lambda r: str(r.get("event_start") or r.get("created_at") or "")):
        day = str(row.get("event_start") or row.get("created_at") or "")[:10]
        snippet = " ".join(str(row.get("snippet") or "").split())
        if snippet.count("[") > snippet.count("]"):
            snippet = snippet[: snippet.rfind("[")].rstrip()
        keys = {(snippet.casefold(), day), tuple(row.get("source_cids") or ())}
        if not snippet or keys & seen_rows:
            continue
        seen_rows |= keys
        enum_rows.append((day, {**row, "snippet": snippet}))
    enum_lines: list[str] = []
    matched = max(int((enumeration or {}).get("matched") or 0), len(enum_rows))

    def enum_title(count: int) -> str:
        return f"Further matching records ({count} of {matched} matched; may be incomplete):"

    if enum_rows and admitted_entries:
        for day, row in enum_rows:
            cand_c2h, cand_h2c = dict(cid_to_handle), dict(handle_to_cid)
            handles = list(dict.fromkeys(_register_citation(cand_c2h, cand_h2c, cid) for cid in row["source_cids"] if cid))
            line = f"{len(enum_lines) + 1}. [{day or 'undated'}] {row['snippet']}" + (
                f" (sources: {', '.join(handles)})" if handles else "")
            trial = [*lines, enum_title(len(enum_lines) + 1), *enum_lines, line]
            if byte_budget is not None and len("\n".join(trial).encode("utf-8")) > byte_budget:
                break
            cid_to_handle, handle_to_cid = cand_c2h, cand_h2c
            enum_lines.append(line)
        if enum_lines:
            lines.extend([enum_title(len(enum_lines)), *enum_lines])

    return {
        "reference_date": _format_date_with_wd(query_d),
        "reference_timezone": str(tz) if tz else "local",
        "evaluated_at": eval_utc.isoformat(),
        "temporal_ordered": temporal_query,
        "item_count": len(admitted_entries),
        "items": admitted_entries,
        "inline_dates": inline_anchors,
        "citations": dict(handle_to_cid),
        "citation_map": dict(handle_to_cid),
        "text": "\n".join(lines) if admitted_entries or labels else "",
    }
