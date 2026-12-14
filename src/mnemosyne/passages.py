"""Passage retrieval over already authorized, redacted source evidence.

Two rankers share this module:

* :class:`PassageIndex` - corpus BM25 over the caller's readable passages.
* :class:`PassageGraphIndex` - the HippoRAG 2 passage graph: OpenIE triples extracted from
  each passage, synonym edges between near-identical entity phrases, and Personalized
  PageRank seeded by the facts closest to the query plus dense passage scores.

The graph is an INDEX of what each passage says, never a belief. It is rebuilt from the
passages the caller may already read, so it can only reorder evidence the caller could see
anyway; extracted triples never become assertions and never leave this module as hits.
What it derives from passage text (triples, vectors) lives in a sidecar SQLite file keyed by
the sha256 of the text, so a passage two tenants both hold is extracted and embedded once; a
membership table (scope, evidence CID -> text hash) says which tenant holds which passage, and
what no remaining passage of any tenant derives is purged when a source passage is erased.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import struct
import threading
import time
import unicodedata
import zlib
from array import array
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from functools import lru_cache
from heapq import nsmallest
from itertools import chain, groupby
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from math import log
from pathlib import Path
from typing import Any, Literal

from mnemosyne import text as text_kernels
from mnemosyne._temporal_anchors import lexical_index_text_for_hit
from mnemosyne.models import Hit, is_passage, parse_dt, visible_tie_break
from mnemosyne.text import TAXONOMIC_EXPANSIONS, damerau_levenshtein_at_most_one, tokenize


@dataclass(slots=True)
class PassageRecord:
    passage_id: str
    text: str
    tenant_id: str = "default"
    branch: str = "main"
    metadata: dict[str, Any] = field(default_factory=dict)
    sensitivity: int = 0
    disclosable: bool = True
    created_at: datetime | None = None


@dataclass(slots=True)
class SubPassage:
    parent_id: str
    sub_id: str
    granularity: Literal["session", "round", "turn"]
    text: str
    round_index: int = 0
    turn_index: int = 0
    speaker: str = "user"
    metadata: dict[str, Any] = field(default_factory=dict)


_SPEAKER_PREFIX_RE = re.compile(
    r"^\s*(?:(?:\*{1,2}|\[)\s*(user|human|assistant|agent|ai|system)\s*:?\s*(?:\*{1,2}|\])\s*:?|(user|human|assistant|agent|ai|system)\s*[:\-])\s*(.*)$",
    re.IGNORECASE,
)


_PARAGRAPH_BREAK_RE = re.compile(r"\n\s*\n+")
_SENTENCE_BREAK_RE = re.compile(r"(?<=[.!?])\s+")
_LINE_BREAK_RE = re.compile("\n")
# Pasted logs, stack traces and tables have no blank lines and no sentence ends; whole lines
# are packed into blocks of at most this many chars, counted after ``_normalize_for_passage_index``
# (a longer single line stays one block).
# Mirrored by Rust ``passage_bm25::split_line_blocks``.
_LINE_BLOCK_MAX_CHARS = 2000


def _stripped_spans(
    text: str, separator: re.Pattern[str], start: int = 0, end: int | None = None,
) -> list[tuple[int, int]]:
    """Non-blank pieces of a split, expressed in the original text's coordinates."""
    spans = []
    if end is None:
        end = len(text)
    for match in chain(separator.finditer(text, start, end), (None,)):
        stop = match.start() if match else end
        piece = text[start:stop]
        stripped = piece.lstrip()
        if stripped:
            spans.append((stop - len(stripped), start + len(piece.rstrip())))
        if match:
            start = match.end()
    return spans


def window_spans(text: str, limit: int) -> list[tuple[int, int]]:
    """Keep paragraph and sentence boundaries where possible, including in long logs."""
    if limit < 1:
        raise ValueError("window size must be positive")
    paragraphs = _stripped_spans(text, _PARAGRAPH_BREAK_RE)
    if len(paragraphs) <= 1:
        paragraphs = _stripped_spans(text, _LINE_BREAK_RE)
    spans: list[tuple[int, int]] = []
    for start, end in paragraphs:
        if end - start <= limit:
            spans.append((start, end))
            continue
        for a, b in _stripped_spans(text, _SENTENCE_BREAK_RE, start, end):
            if spans and b - spans[-1][0] <= limit:
                spans[-1] = (spans[-1][0], b)
                continue
            while b - a > limit:
                # Very long words and languages without spaces still have a hard character budget.
                stop = a + limit
                space = max(text.rfind(c, a + 1, stop + 1) for c in " \t\n")
                spans.append((a, space if space > a else stop))
                a = space + 1 if space > a else stop
            if a < b:
                spans.append((a, b))
    return spans


def _prose_units(text: str) -> tuple[str | None, list[tuple[str, int, int]]]:
    """Units of untagged text as ``(metadata key, [(text, char_start, char_end)])``.

    Blank-line paragraphs, else 3-sentence windows (stride 2), else line blocks, else the
    whole text. Mirrored by Rust ``passage_bm25::extract_rounds_and_turns``.
    """
    paragraphs = _stripped_spans(text, _PARAGRAPH_BREAK_RE)
    if len(paragraphs) > 1:
        return "paragraph_index", [(text[s:e], s, e) for s, e in paragraphs]
    sentences = _stripped_spans(text, _SENTENCE_BREAK_RE)
    if len(sentences) > 3:
        windows = [sentences[i : i + 3] for i in range(0, len(sentences), 2)]
        return "window_index", [
            (" ".join(text[s:e] for s, e in w), w[0][0], w[-1][1]) for w in windows
        ]
    lines = _stripped_spans(text, _LINE_BREAK_RE)
    # Size blocks on the text the native index segments (casefold/accent folding can change
    # char counts), so both pick the same boundaries and native round indexes map back here.
    norm = _normalize_for_passage_index(text)
    sizes = _stripped_spans(norm, _LINE_BREAK_RE) if norm is not text else lines
    if len(sizes) != len(lines):
        sizes = lines
    blocks: list[tuple[int, int, int]] = []  # raw start, raw end, sized start
    for (s, e), (ns, ne) in zip(lines, sizes):
        if blocks and ne - blocks[-1][2] <= _LINE_BLOCK_MAX_CHARS:
            blocks[-1] = (blocks[-1][0], e, blocks[-1][2])
        else:
            blocks.append((s, e, ns))
    if len(blocks) > 1:
        return "line_block_index", [(text[s:e], s, e) for s, e, _ in blocks]
    return None, [(text, 0, len(text))]


def segment_text(text: str) -> list[tuple[str, int, int]]:
    """Round-level units of ``text`` as ``(unit text, char_start, char_end)``.

    The one segmentation rule passage BM25 indexes (speaker rounds, paragraphs, sentence
    windows, line blocks); ``text[char_start:char_end]`` is the source span of each unit.
    """
    return [
        (sp.text, sp.metadata["char_start"], sp.metadata["char_end"])
        for sp in extract_session_subpassages("", text)
        if sp.granularity == "round"
    ]


def extract_session_subpassages(
    session_id: str,
    text: str,
    *,
    metadata: Mapping[str, Any] | None = None,
) -> list[SubPassage]:
    """Extract conversational rounds (user + immediate assistant reply) and standalone user statements.

    Falls back to paragraph, sentence-window or line-block chunking for untagged text.
    Round and turn metadata carry ``char_start``/``char_end``, the unit's span in ``text``.
    Preserves parent session reference and emits fine-grained subpassages.
    """
    subpassages: list[SubPassage] = []
    base_meta = dict(metadata) if metadata else {}

    # Macro session-level subpassage
    subpassages.append(
        SubPassage(
            parent_id=session_id,
            sub_id=session_id,
            granularity="session",
            text=text,
            round_index=0,
            turn_index=0,
            speaker="user",
            metadata=dict(base_meta),
        )
    )

    lines = text.splitlines()
    has_speaker_tags = any(_SPEAKER_PREFIX_RE.match(line) is not None for line in lines)

    if has_speaker_tags:
        turns: list[dict[str, Any]] = []
        current_speaker: str | None = None
        current_lines: list[str] = []
        current_start = current_end = 0
        line_start = 0

        for line, raw_line in zip(lines, text.splitlines(keepends=True)):
            m = _SPEAKER_PREFIX_RE.match(line)
            if m:
                speaker_raw = None
                for g in m.groups()[:-1]:
                    if g is not None:
                        speaker_raw = g.lower()
                        break
                speaker = "user" if speaker_raw in ("user", "human") else "assistant"
                content = m.group(len(m.groups()))
                if current_speaker is not None:
                    t_text = "\n".join(current_lines).strip()
                    if t_text:
                        turns.append({"speaker": current_speaker, "text": t_text, "start": current_start, "end": current_end})
                current_speaker = speaker
                prefix_label = "User" if speaker == "user" else "Assistant"
                current_lines = (
                    [f"{prefix_label}: {content}".strip()]
                    if content
                    else [f"{prefix_label}:"]
                )
                current_start = line_start + len(line) - len(line.lstrip())
                current_end = line_start + len(line.rstrip())
            else:
                if current_speaker is not None:
                    current_lines.append(line)
                    if line.strip():
                        current_end = line_start + len(line.rstrip())
                elif line.strip():
                    current_lines.append(line)
            line_start += len(raw_line)

        if current_speaker is not None:
            t_text = "\n".join(current_lines).strip()
            if t_text:
                turns.append({"speaker": current_speaker, "text": t_text, "start": current_start, "end": current_end})

        round_idx = 0
        turn_idx = 0
        t_i = 0
        while t_i < len(turns):
            curr_turn = turns[t_i]
            if curr_turn["speaker"] == "user":
                turn_sub_id = f"{session_id}:turn:{turn_idx}"
                subpassages.append(
                    SubPassage(
                        parent_id=session_id,
                        sub_id=turn_sub_id,
                        granularity="turn",
                        text=curr_turn["text"],
                        round_index=round_idx,
                        turn_index=turn_idx,
                        speaker="user",
                        metadata={
                            **base_meta,
                            "turn_index": turn_idx,
                            "round_index": round_idx,
                            "char_start": curr_turn["start"],
                            "char_end": curr_turn["end"],
                        },
                    )
                )
                if t_i + 1 < len(turns) and turns[t_i + 1]["speaker"] == "assistant":
                    asst_turn = turns[t_i + 1]
                    round_text = f"{curr_turn['text']}\n{asst_turn['text']}"
                    round_span = {"char_start": curr_turn["start"], "char_end": asst_turn["end"]}
                    round_sub_id = f"{session_id}:round:{round_idx}"
                    subpassages.append(
                        SubPassage(
                            parent_id=session_id,
                            sub_id=round_sub_id,
                            granularity="round",
                            text=round_text,
                            round_index=round_idx,
                            turn_index=turn_idx,
                            speaker="user",
                            metadata={**base_meta, "round_index": round_idx, **round_span},
                        )
                    )
                    turn_idx += 1
                    t_i += 2
                else:
                    round_sub_id = f"{session_id}:round:{round_idx}"
                    subpassages.append(
                        SubPassage(
                            parent_id=session_id,
                            sub_id=round_sub_id,
                            granularity="round",
                            text=curr_turn["text"],
                            round_index=round_idx,
                            turn_index=turn_idx,
                            speaker="user",
                            metadata={
                                **base_meta,
                                "round_index": round_idx,
                                "char_start": curr_turn["start"],
                                "char_end": curr_turn["end"],
                            },
                        )
                    )
                    turn_idx += 1
                    t_i += 1
                round_idx += 1
            else:
                round_sub_id = f"{session_id}:round:{round_idx}"
                subpassages.append(
                    SubPassage(
                        parent_id=session_id,
                        sub_id=round_sub_id,
                        granularity="round",
                        text=curr_turn["text"],
                        round_index=round_idx,
                        turn_index=turn_idx,
                        speaker="assistant",
                        metadata={
                            **base_meta,
                            "round_index": round_idx,
                            "char_start": curr_turn["start"],
                            "char_end": curr_turn["end"],
                        },
                    )
                )
                round_idx += 1
                turn_idx += 1
                t_i += 1
    else:
        # Non-dialogue prose/document: paragraph, sentence-window or line-block chunking
        unit_key, units = _prose_units(text)
        for u_idx, (u_text, u_start, u_end) in enumerate(units):
            extra = {unit_key: u_idx} if unit_key else {}
            span = {"char_start": u_start, "char_end": u_end}
            subpassages.append(
                SubPassage(
                    parent_id=session_id,
                    sub_id=f"{session_id}:round:{u_idx}",
                    granularity="round",
                    text=u_text,
                    round_index=u_idx,
                    turn_index=u_idx,
                    speaker="user",
                    metadata={**base_meta, "round_index": u_idx, **extra, **span},
                )
            )
            subpassages.append(
                SubPassage(
                    parent_id=session_id,
                    sub_id=f"{session_id}:turn:{u_idx}",
                    granularity="turn",
                    text=u_text,
                    round_index=u_idx,
                    turn_index=u_idx,
                    speaker="user",
                    metadata={**base_meta, "turn_index": u_idx, **extra, **span},
                )
            )

    return subpassages


# Child vectors for long rows: a row below SEGMENT_MIN_CHARS keeps its one vector; longer rows
# also get at most SEGMENT_MAX_COUNT segment vectors of at most SEGMENT_MAX_CHARS each.
# Neighbouring pieces merge only while the merge stays under SEGMENT_PACK_CHARS: a one-line
# fact between two long paragraphs keeps a vector of its own instead of being averaged away.
SEGMENT_MIN_CHARS = 1500
SEGMENT_MAX_CHARS = 1000
SEGMENT_PACK_CHARS = 400
SEGMENT_MAX_COUNT = 64
# Weaker breaks for pieces still too long: blank line, line (logs, tables), sentence end, space.
_SEGMENT_BREAKS = tuple(re.compile(p) for p in (r"\n\s*\n", r"\n", r"(?<=[.!?])\s+", r"\s+"))


def segment_spans(text: str, max_chars: int = SEGMENT_MAX_CHARS) -> list[tuple[int, int]]:
    """Char spans of a long text's segments; [] when the text is short enough for one vector.

    Breaks where :func:`extract_session_subpassages` does (rounds of a user turn and its reply,
    turns, then paragraphs), then at single newlines and sentence ends inside pieces still over
    ``max_chars``. A round's pieces are packed back up to ``max_chars``, so a question stays
    with its answer; other neighbours merge only up to ``SEGMENT_PACK_CHARS``.
    """
    if len(text) < SEGMENT_MIN_CHARS:
        return []
    turns, rounds, offset = [0], {0}, 0
    for line in text.splitlines(keepends=True):
        match = _SPEAKER_PREFIX_RE.match(line)
        if offset and match:
            turns.append(offset)
            if (match.group(1) or match.group(2)).lower() in ("user", "human"):
                rounds.add(offset)
        offset += len(line)

    def split(start: int, end: int, level: int, out: list[tuple[int, int]]) -> None:
        if end - start <= max_chars:
            out.append((start, end))
        elif level == len(_SEGMENT_BREAKS):
            out.extend((at, min(at + max_chars, end)) for at in range(start, end, max_chars))
        else:
            cut = start
            for match in _SEGMENT_BREAKS[level].finditer(text, start, end):
                split(cut, match.start(), level + 1, out)
                cut = match.start()
            split(cut, end, level + 1, out)

    def pack(parts: list[tuple[int, int]], bound: int) -> list[tuple[int, int]]:
        packed: list[tuple[int, int]] = []
        for start, end in parts:
            if packed and end - packed[-1][0] <= bound:
                packed[-1] = (packed[-1][0], end)
            else:
                packed.append((start, end))
        return packed

    round_pieces: list[list[tuple[int, int]]] = []
    for start, end in zip(turns, [*turns[1:], len(text)]):
        if start in rounds:
            round_pieces.append([])
        split(start, end, 0, round_pieces[-1])
    inner, outer = (max_chars if len(turns) > 1 else SEGMENT_PACK_CHARS), SEGMENT_PACK_CHARS
    while True:
        spans = pack([span for parts in round_pieces for span in pack(parts, inner)], outer)
        if len(spans) <= SEGMENT_MAX_COUNT:
            break
        inner, outer = inner * 2, outer * 2
    trimmed = []
    for start, end in spans:
        piece = text[start:end]
        lead = len(piece) - len(piece.lstrip())
        if piece.strip():
            trimmed.append((start + lead, start + len(piece.rstrip())))
    return trimmed


class PassageGraph:
    """Incremental O(1) amortized PassageGraph maintenance wrapper with live IDF and adaptive compaction."""

    def __init__(self, index: PassageGraphIndex | None = None, *, lazy_stats: bool = False) -> None:
        self._index = index
        self._lazy_stats = lazy_stats
        self._pending_stats: dict[str, None] = {}
        self._passage_records: dict[str, PassageRecord] = {}
        self._branch_watermarks: dict[tuple[str, str], int] = {}
        self._doc_frequencies: Counter[str] = Counter()
        self._total_passages: int = 0
        self._mutations_since_compaction: int = 0
        self._cooccurrences: dict[str, Counter[str]] = defaultdict(Counter)
        self._bigrams: Counter[tuple[str, str]] = Counter()

    def _index_passage_stats(self, passage: PassageRecord) -> None:
        ordered_toks = [t for t in tokenize(passage.text) if len(t) > 2]
        for t in set(ordered_toks):
            self._doc_frequencies[t] += 1
        seen_bigrams: set[tuple[str, str]] = set()
        for i in range(len(ordered_toks) - 1):
            bg = (ordered_toks[i], ordered_toks[i + 1])
            if bg[0] != bg[1] and bg not in seen_bigrams:
                seen_bigrams.add(bg)
                self._bigrams[bg] += 1
        seen_pairs: set[tuple[str, str]] = set()
        for i, t1 in enumerate(ordered_toks):
            for t2 in ordered_toks[i + 1 : i + 6]:
                if t1 != t2:
                    pair = (t1, t2) if t1 < t2 else (t2, t1)
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        self._cooccurrences[t1][t2] += 1
                        self._cooccurrences[t2][t1] += 1

    def _flush_pending_stats(self) -> None:
        if not self._pending_stats:
            return
        pending = list(self._pending_stats)
        self._pending_stats.clear()
        for pid in pending:
            rec = self._passage_records.get(pid)
            if rec is not None:
                self._index_passage_stats(rec)

    def add_passage(self, passage: PassageRecord) -> None:
        """Incrementally appends a passage into the active graph and updates live statistics."""
        if passage.passage_id in self._passage_records:
            self.remove_passage(passage.passage_id)

        self._passage_records[passage.passage_id] = passage
        key = (passage.tenant_id, passage.branch)
        self._branch_watermarks[key] = self._branch_watermarks.get(key, 0) + 1
        self._total_passages += 1
        self._mutations_since_compaction += 1

        if self._lazy_stats:
            self._pending_stats[passage.passage_id] = None
        else:
            self._index_passage_stats(passage)

        if self._index is not None:
            self._index.incremental_add_passage(passage)

    def remove_passage(self, passage_id: str) -> None:
        """Removes or tombstones a passage and marks affected branch dirty."""
        rec = self._passage_records.pop(passage_id, None)
        if rec is not None:
            key = (rec.tenant_id, rec.branch)
            self._branch_watermarks[key] = self._branch_watermarks.get(key, 0) + 1
            if self._total_passages > 0:
                self._total_passages -= 1
            self._mutations_since_compaction += 1
            if passage_id in self._pending_stats:
                self._pending_stats.pop(passage_id, None)
            else:
                ordered_toks = [t for t in tokenize(rec.text) if len(t) > 2]
                for t in set(ordered_toks):
                    if self._doc_frequencies[t] > 1:
                        self._doc_frequencies[t] -= 1
                    else:
                        self._doc_frequencies.pop(t, None)

                seen_bigrams: set[tuple[str, str]] = set()
                for i in range(len(ordered_toks) - 1):
                    bg = (ordered_toks[i], ordered_toks[i + 1])
                    if bg[0] != bg[1] and bg not in seen_bigrams:
                        seen_bigrams.add(bg)
                        if self._bigrams[bg] > 1:
                            self._bigrams[bg] -= 1
                        else:
                            self._bigrams.pop(bg, None)

                seen_pairs: set[tuple[str, str]] = set()
                for i, t1 in enumerate(ordered_toks):
                    for t2 in ordered_toks[i + 1 : i + 6]:
                        if t1 != t2:
                            pair = (t1, t2) if t1 < t2 else (t2, t1)
                            if pair not in seen_pairs:
                                seen_pairs.add(pair)
                                if self._cooccurrences[t1][t2] > 1:
                                    self._cooccurrences[t1][t2] -= 1
                                else:
                                    self._cooccurrences[t1].pop(t2, None)
                                if self._cooccurrences[t2][t1] > 1:
                                    self._cooccurrences[t2][t1] -= 1
                                else:
                                    self._cooccurrences[t2].pop(t1, None)

            if self._index is not None:
                self._index.invalidate_for_mutation(rec.tenant_id, rec.branch)

    def invalidate_for_mutation(self, tenant_id: str, branch: str) -> None:
        """Invalidates graph cache upon retractions, erasures, or policy updates."""
        key = (tenant_id, branch)
        self._branch_watermarks[key] = self._branch_watermarks.get(key, 0) + 1
        if self._index is not None:
            self._index.invalidate_for_mutation(tenant_id, branch)

    def get_live_idf(self, term: str) -> float:
        """Dynamic corpus IDF log((N + 1) / (df + 0.5))."""
        self._flush_pending_stats()
        df = self._doc_frequencies.get(term.lower(), 0)
        n = max(self._total_passages, 1)
        return log((n + 1.0) / (df + 0.5))

    def get_corpus_cooccurrences(self, term: str, top_n: int = 5) -> list[str]:
        """Corpus-learned co-occurring terms for dynamic concept induction."""
        self._flush_pending_stats()
        counts = self._cooccurrences.get(term.lower())
        if not counts:
            return []
        return [t for t, _ in counts.most_common(top_n)]

    def compute_bigram_pmi(self, w1: str, w2: str) -> float:
        """Compute live Pointwise Mutual Information (PMI) for a two-word phrase in the corpus."""
        self._flush_pending_stats()
        t1, t2 = w1.lower(), w2.lower()
        n = max(self._total_passages, 1) + 2.0
        c12 = self._bigrams.get((t1, t2), 0) or self._cooccurrences.get(t1, {}).get(
            t2, 0
        )
        if c12 <= 0:
            return 0.0
        df1 = max(self._doc_frequencies.get(t1, 1), 1)
        df2 = max(self._doc_frequencies.get(t2, 1), 1)
        p12 = c12 / n
        p1 = df1 / n
        p2 = df2 / n
        return max(0.0, log(max(p12 / (p1 * p2), 1e-9)) / log(2.0))

    def high_pmi_phrases(
        self, query: str, min_pmi: float = 1.0
    ) -> list[tuple[str, str, float]]:
        """Dynamically detect high-PMI compound phrases in a query from live corpus statistics."""
        toks = [t for t in tokenize(query) if len(t) > 2]
        phrases: list[tuple[str, str, float]] = []
        for i in range(len(toks) - 1):
            w1, w2 = toks[i], toks[i + 1]
            if w1 == w2:
                continue
            pmi = self.compute_bigram_pmi(w1, w2)
            if pmi >= min_pmi:
                phrases.append((w1, w2, round(pmi, 4)))
        return phrases

    def discover_corpus_synonyms(
        self, term: str, top_k: int = 5, min_pmi: float = 0.5
    ) -> list[tuple[str, float]]:
        """Discover domain-specific associated terms/synonyms via Positive PMI over live co-occurrences."""
        self._flush_pending_stats()
        t = term.lower()
        neighbors = self._cooccurrences.get(t)
        if not neighbors:
            return []
        n = max(self._total_passages, 1) + 2.0
        df_t = max(self._doc_frequencies.get(t, 1), 1)
        scored: list[tuple[str, float]] = []
        for cand, co_count in neighbors.items():
            if co_count <= 0 or cand == t:
                continue
            df_c = max(self._doc_frequencies.get(cand, 1), 1)
            ppmi = log(max((co_count * n) / (df_t * df_c), 1e-9)) / log(2.0)
            if ppmi >= min_pmi:
                scored.append((cand, round(ppmi, 4)))
        scored.sort(key=lambda item: (-item[1], item[0]))
        return scored[: max(top_k, 0)]

    def corpus_contextual_embedding(self, text: str, dims: int = 64) -> list[float]:
        """Compute a live co-occurrence smoothed contextual vector embedding in offline mode."""
        self._flush_pending_stats()
        from mnemosyne.text import hashing_embedding

        base = hashing_embedding(text, dims=dims)
        toks = [t for t in tokenize(text) if len(t) > 2]
        if not toks or not self._cooccurrences:
            return base
        ctx_vec = [0.0] * dims
        for t in toks:
            for neighbor, ppmi in self.discover_corpus_synonyms(
                t, top_k=4, min_pmi=0.25
            ):
                n_vec = hashing_embedding(neighbor, dims=dims)
                weight = min(ppmi / 4.0, 0.5)
                for idx in range(dims):
                    ctx_vec[idx] += weight * n_vec[idx]
        combined = [0.75 * base[i] + 0.25 * ctx_vec[i] for i in range(dims)]
        norm = sum(x * x for x in combined) ** 0.5
        if norm <= 1e-12:
            return base
        return [x / norm for x in combined]

    def check_and_compact(self, drift_threshold: float = 0.25) -> bool:
        """Dynamically compacts graph when mutation drift exceeds drift_threshold."""
        if self._total_passages == 0:
            return False
        drift = self._mutations_since_compaction / max(self._total_passages, 1)
        if drift >= drift_threshold:
            self._mutations_since_compaction = 0
            if self._index is not None:
                for tenant_id, branch in list(self._branch_watermarks):
                    self._index.invalidate_for_mutation(tenant_id, branch)
            return True
        return False


_IRREGULAR_VERB_MAP = {
    "bought": "buy",
    "went": "go",
    "took": "take",
    "taken": "take",
    "spent": "spend",
    "made": "make",
    "gave": "give",
    "given": "give",
    "ate": "eat",
    "eaten": "eat",
    "saw": "see",
    "seen": "see",
    "got": "get",
    "gotten": "get",
    "sold": "sell",
    "ran": "run",
    "drove": "drive",
    "driven": "drive",
    "flew": "fly",
    "flown": "fly",
    "met": "meet",
    "paid": "pay",
    "wore": "wear",
    "worn": "wear",
}


@lru_cache(maxsize=65536)
def _stem_passage_token(tok: str) -> str:
    from mnemosyne.retrieval import normalise_query_term

    t = normalise_query_term(tok)
    if t in _IRREGULAR_VERB_MAP:
        t = _IRREGULAR_VERB_MAP[t]
    if (
        len(t) == 4
        and t.endswith("s")
        and not t.endswith(("ss", "us", "is", "as", "os", "yes", "was", "has", "his"))
    ):
        t = t[:-1]
    if len(t) >= 4 and t.endswith("e") and not t.endswith(("ee", "ie", "ye", "oe")):
        t = t[:-1]
    return text_kernels.truncate_non_ascii_stem(t)


def _extract_user_lines(text: str) -> str:
    lines = text.splitlines()
    has_tags = any(
        line.strip().lower().startswith(("user:", "assistant:")) for line in lines
    )
    if not has_tags:
        return text
    out: list[str] = []
    in_assistant = False
    for line in lines:
        sl = line.strip().lower()
        if sl.startswith("user:"):
            in_assistant = False
            out.append(line)
        elif sl.startswith("assistant:"):
            in_assistant = True
        elif not in_assistant:
            out.append(line)
    extracted = "\n".join(out).strip()
    return extracted if extracted else text


def _normalize_for_passage_index(text: str) -> str:
    """Fold case + Latin accents only for non-ASCII text to match ``_tokenize_pure``."""
    if text.isascii():
        return text
    return unicodedata.normalize(
        "NFC",
        text_kernels._ACCENT_RE.sub("", unicodedata.normalize("NFD", text.casefold())),
    )


_PASSAGE_SIDECAR_ENVELOPE_MAGIC = b"MNPH"
_PASSAGE_HEADER = struct.Struct("<4sBqI")
# Bound restart catch-up to at most 63 rows without rewriting the entire cache on every append.
_PASSAGE_CHECKPOINT = 64
# Bump on any change to _stem_passage_token or retrieval.normalise_query_term:
# persisted native sidecars hold stems from the Python stemmer.
_PASSAGE_STEMMER_VERSION = 2


def _owner_sidecar_info(
    owner: object, passages: Sequence[Hit]
) -> tuple[Path, int] | None:
    """Resolve ``(sidecar_path, source_rev)`` for persistent Rust passage sidecars."""
    if os.environ.get("MNEMOSYNE_PASSAGE_SIDECAR", "1") == "0":
        return None
    if not passages:
        return None
    tenant_id = passages[0].tenant_id
    branch = passages[0].branch
    if not tenant_id or not branch:
        return None
    for hit in passages:
        if hit.tenant_id != tenant_id or hit.branch != branch:
            return None
    base_dir = _sidecar_base_dir(owner)
    if base_dir is None:
        return None
    source_rev: int | None = None
    rev_fn = getattr(owner, "_source_revision_unlocked", None)
    connect_fn = getattr(owner, "_connect", None)
    owner_lock = getattr(owner, "_lock", None)
    if callable(rev_fn) and callable(connect_fn):
        try:
            conn = connect_fn(tenant_id)
            if owner_lock is not None:
                with owner_lock:
                    source_rev = int(rev_fn(conn, tenant_id))
            else:
                source_rev = int(rev_fn(conn, tenant_id))
        except Exception:
            return None
    else:
        sv = getattr(owner, "_store_version", None)
        if isinstance(sv, int):
            source_rev = sv
    if source_rev is None:
        return None
    scope_tag = hashlib.sha256(f"{tenant_id}\0{branch}".encode("utf-8")).hexdigest()[:16]
    return base_dir / f".passage_bm25_{scope_tag}.mnpb", source_rev


def _stem_fn_native_cls(native_cls: Any) -> Any:
    """The native index class only when it takes the Python stemmer and segments like Python.

    A stale native build (installed before ``stem_fn`` or line blocks) would rank with its
    own stems or units and reject the extra argument, so such hosts use the pure index.
    """
    signature = getattr(native_cls, "__text_signature__", None) or ""
    current = getattr(native_cls, "LINE_BLOCK_MAX_CHARS", None) == _LINE_BLOCK_MAX_CHARS
    return native_cls if "stem_fn" in signature and current else None


def _sidecar_base_dir(owner: object) -> Path | None:
    """Directory holding ``owner``'s passage sidecars (same rule as ``_owner_sidecar_info``)."""
    root_dir = getattr(owner, "root_dir", None)
    store_path = getattr(owner, "store_path", None)
    if root_dir is not None:
        base_dir = Path(root_dir)
    elif store_path is not None:
        base_dir = Path(store_path).parent
    else:
        return None
    return base_dir if base_dir.is_dir() else None


def passage_sidecar_files(owner: object) -> list[Path]:
    """On-disk passage BM25 caches, crashed ``.tmp`` writes included."""
    base_dir = _sidecar_base_dir(owner)
    return sorted(base_dir.glob(".passage_bm25_*.mnpb*")) if base_dir is not None else []


def purge_passage_sidecars(owner: object) -> int:
    """Remove every passage sidecar. It holds searchable terms and rebuilds on the next query.

    The scope tag is a one-way hash, so the files a revoked tenant or branch fed
    cannot be picked out; they are only caches, so all of them go.
    """
    removed = 0
    for path in passage_sidecar_files(owner):
        try:
            path.unlink()
            removed += 1
        except OSError:
            pass  # erasure is already committed; housekeeping must not fail it
    return removed


def _append_native_passage(index: Any, text: str, session_id: str) -> None:
    normalized = text if text.isascii() else _normalize_for_passage_index(text)
    index.add_text(text, normalized, session_id, _stem_passage_token)


def _load_passage_sidecar(
    sidecar_path: Path,
    expected_rev: int,
    session_ids: Sequence[str],
    texts: Sequence[str],
) -> Any | None:
    native_mod = text_kernels.NATIVE
    native_cls = _stem_fn_native_cls(
        getattr(native_mod, "NativePassageIndex", None)
        if native_mod is not None
        else None
    )
    if native_cls is None:
        return None
    try:
        with sidecar_path.open("rb", buffering=0) as stream:
            magic, version, rev, checksum = _PASSAGE_HEADER.unpack(stream.read(_PASSAGE_HEADER.size))
            if magic != _PASSAGE_SIDECAR_ENVELOPE_MAGIC or version != _PASSAGE_STEMMER_VERSION:
                return None
            payload = stream.read()
        # The native document hashes verify the inputs. Also check the derived postings themselves.
        if zlib.crc32(payload) != checksum:
            return None
        native_idx = native_cls.from_bytes(payload)
        saved = native_idx.len()
        if saved == len(texts):
            return native_idx if native_idx.verify_passages(session_ids, texts) else None
        # A revision change alone does not prove an append. Require the current
        # authorized IDs and text digests to cover the complete stored prefix.
        if (rev > expected_rev or len(session_ids) != len(texts)
                or saved // _PASSAGE_CHECKPOINT != len(texts) // _PASSAGE_CHECKPOINT
                or not native_idx.verify_prefix(session_ids, texts)):
            return None
        for pos in range(saved, len(texts)):
            _append_native_passage(native_idx, texts[pos], session_ids[pos])
        return native_idx
    except Exception:
        return None


def _save_passage_sidecar(
    sidecar_path: Path, source_rev: int, native_idx: Any
) -> None:
    from mnemosyne.storage import _atomic_write_bytes

    try:
        payload = native_idx.to_bytes()
        header = _PASSAGE_HEADER.pack(
            _PASSAGE_SIDECAR_ENVELOPE_MAGIC, _PASSAGE_STEMMER_VERSION, source_rev, zlib.crc32(payload)
        )
        # Remove copies left by killed writers; fresh ones may belong to a concurrent unlocked save.
        for stale in sidecar_path.parent.glob(sidecar_path.name + ".*.tmp"):
            if time.time() - stale.stat().st_mtime > 60:
                stale.unlink(missing_ok=True)
        _atomic_write_bytes(sidecar_path, header, payload)
    except OSError:
        pass


_QueryWeights = tuple[dict[str, float], dict[str, float]]
_ScoreRow = tuple[int, float, float, float, int, float, int]


class PassageIndex:
    """BM25 with positive IDF, scoped to the caller's readable corpus.

    Uses the rayon-parallel Rust ``NativePassageIndex`` when ``mnemosyne_native``
    is available (with automatic pure-Python fallback under ``MNEMOSYNE_PURE=1``
    or when the native symbol is absent). No global text cache: the owning engine
    retains at most its latest scope, and candidates are reauthorized before
    every lookup, including cache and binary sidecar hits.
    """

    def __init__(
        self,
        texts: Sequence[str] | tuple[str, ...],
        session_ids: Sequence[str] | None = None,
        *,
        _native_override: Any = None,
    ):
        self._lock = threading.Lock()
        self._readers = 0
        self._texts: list[str] = list(texts)
        self._texts_tuple: tuple[str, ...] | None = (
            tuple(texts) if isinstance(texts, tuple) else None
        )
        self._session_ids: list[str] = (
            list(session_ids)
            if session_ids is not None
            else [str(i) for i in range(len(self._texts))]
        )
        self._graph: PassageGraph | None = None
        self._doc_subs_cache: dict[int, list[SubPassage]] = {}

        native_mod = text_kernels.NATIVE
        native_cls = _stem_fn_native_cls(
            getattr(native_mod, "NativePassageIndex", None)
            if native_mod is not None
            else None
        )
        if _native_override is not None:
            self._native: Any = _native_override
        elif native_cls is not None:
            norm_texts = [
                t if t.isascii() else _normalize_for_passage_index(t)
                for t in self._texts
            ]
            self._native = native_cls(
                self._texts, norm_texts, self._session_ids, _stem_passage_token
            )
        else:
            self._native = None

        if self._native is not None:
            self._invalidate_py_caches()
            self._sync_native_stats()
            return

        self._py_lengths = []
        self._py_user_lengths = []
        self._py_postings = defaultdict(list)
        self._py_stem_postings = defaultdict(list)
        self._py_user_stem_postings = defaultdict(list)

        # Multi-granularity subpassage structures
        self._py_subpassages = []
        self._py_session_subpassages = []
        self._py_round_postings = defaultdict(list)
        self._py_round_stem_postings = defaultdict(list)
        self._py_turn_postings = defaultdict(list)
        self._py_turn_stem_postings = defaultdict(list)
        self._py_round_lengths = []
        self._py_turn_lengths = []
        self.total_round_length: int = 0
        self.total_rounds: int = 0
        self.total_turn_length: int = 0
        self.total_turns: int = 0

        for index, text in enumerate(self._texts):
            sess_id = (
                self._session_ids[index]
                if index < len(self._session_ids)
                else str(index)
            )
            self._index_single_text(index, text, session_id=sess_id)

        self.total_length = sum(self._py_lengths)
        self.total_user_length = sum(self._py_user_lengths)
        self._update_averages()

    def _sync_native_stats(self) -> None:
        (
            self.total_length,
            self.total_user_length,
            self.total_round_length,
            self.total_rounds,
            self.total_turn_length,
            self.total_turns,
        ) = self._native.stats()
        self._update_averages()

    def _update_averages(self) -> None:
        n = max(len(self._texts), 1)
        self.average_length = self.total_length / n or 1.0
        self.average_user_length = self.total_user_length / n or 1.0
        self.average_round_length = self.total_round_length / max(self.total_rounds, 1) or 1.0
        self.average_turn_length = self.total_turn_length / max(self.total_turns, 1) or 1.0

    def _invalidate_py_caches(self) -> None:
        if self._native is None:
            return
        self._py_lengths = None
        self._py_user_lengths = None
        self._py_postings = None
        self._py_stem_postings = None
        self._py_user_stem_postings = None
        self._py_subpassages = None
        self._py_session_subpassages = None
        self._py_round_postings = None
        self._py_round_stem_postings = None
        self._py_turn_postings = None
        self._py_turn_stem_postings = None
        self._py_round_lengths = None
        self._py_turn_lengths = None

    def _session_subpassages_for(self, doc_idx: int) -> list[SubPassage]:
        if self._py_session_subpassages is not None and doc_idx < len(self._py_session_subpassages):
            return self._py_session_subpassages[doc_idx]
        cached = self._doc_subs_cache.get(doc_idx)
        if cached is None:
            sess_id = (
                self._session_ids[doc_idx]
                if doc_idx < len(self._session_ids)
                else str(doc_idx)
            )
            cached = extract_session_subpassages(sess_id, self._texts[doc_idx])
            self._doc_subs_cache[doc_idx] = cached
        return cached

    @property
    def lengths(self) -> list[int]:
        if self._py_lengths is None and self._native is not None:
            self._py_lengths = list(self._native.lengths())
        return self._py_lengths if self._py_lengths is not None else []

    @property
    def user_lengths(self) -> list[int]:
        if self._py_user_lengths is None and self._native is not None:
            self._py_user_lengths = list(self._native.user_lengths())
        return self._py_user_lengths if self._py_user_lengths is not None else []

    @property
    def round_lengths(self) -> list[list[int]]:
        if self._py_round_lengths is None and self._native is not None:
            self._py_round_lengths = [list(r) for r in self._native.round_lengths()]
        return self._py_round_lengths if self._py_round_lengths is not None else []

    @property
    def turn_lengths(self) -> list[list[int]]:
        if self._py_turn_lengths is None and self._native is not None:
            self._py_turn_lengths = [list(t) for t in self._native.turn_lengths()]
        return self._py_turn_lengths if self._py_turn_lengths is not None else []

    @property
    def postings(self) -> dict[str, list[tuple[int, int]]]:
        if self._py_postings is None and self._native is not None:
            self._py_postings = self._native.export_postings()
        return self._py_postings if self._py_postings is not None else {}

    @property
    def stem_postings(self) -> dict[str, list[tuple[int, int]]]:
        if self._py_stem_postings is None and self._native is not None:
            self._py_stem_postings = self._native.export_stem_postings()
        return self._py_stem_postings if self._py_stem_postings is not None else {}

    @property
    def user_stem_postings(self) -> dict[str, list[tuple[int, int]]]:
        if self._py_user_stem_postings is None and self._native is not None:
            self._py_user_stem_postings = self._native.export_user_stem_postings()
        return self._py_user_stem_postings if self._py_user_stem_postings is not None else {}

    @property
    def round_postings(self) -> dict[str, list[tuple[int, int, int]]]:
        if self._py_round_postings is None and self._native is not None:
            self._py_round_postings = self._native.export_round_postings()
        return self._py_round_postings if self._py_round_postings is not None else {}

    @property
    def round_stem_postings(self) -> dict[str, list[tuple[int, int, int]]]:
        if self._py_round_stem_postings is None and self._native is not None:
            self._py_round_stem_postings = self._native.export_round_stem_postings()
        return self._py_round_stem_postings if self._py_round_stem_postings is not None else {}

    @property
    def turn_postings(self) -> dict[str, list[tuple[int, int, int]]]:
        if self._py_turn_postings is None and self._native is not None:
            self._py_turn_postings = self._native.export_turn_postings()
        return self._py_turn_postings if self._py_turn_postings is not None else {}

    @property
    def turn_stem_postings(self) -> dict[str, list[tuple[int, int, int]]]:
        if self._py_turn_stem_postings is None and self._native is not None:
            self._py_turn_stem_postings = self._native.export_turn_stem_postings()
        return self._py_turn_stem_postings if self._py_turn_stem_postings is not None else {}

    @property
    def session_subpassages(self) -> list[list[SubPassage]]:
        if self._py_session_subpassages is None:
            self._py_session_subpassages = [
                self._session_subpassages_for(i) for i in range(len(self._texts))
            ]
        return self._py_session_subpassages

    @property
    def subpassages(self) -> list[SubPassage]:
        if self._py_subpassages is None:
            flat: list[SubPassage] = []
            for subs in self.session_subpassages:
                flat.extend(subs)
            self._py_subpassages = flat
        return self._py_subpassages

    def _index_single_text(
        self, index: int, text: str, session_id: str | None = None
    ) -> tuple[int, int]:
        if session_id is None:
            session_id = str(index)

        def _count_and_stem(src: str) -> tuple[Counter[str], Counter[str], int]:
            toks = tokenize(src)
            c = Counter(toks)
            sc: Counter[str] = Counter()
            for term, cnt in c.items():
                sc[_stem_passage_token(term)] += cnt
            return c, sc, len(toks)

        assert self._py_lengths is not None
        assert self._py_user_lengths is not None
        assert self._py_postings is not None
        assert self._py_stem_postings is not None
        assert self._py_user_stem_postings is not None
        assert self._py_subpassages is not None
        assert self._py_session_subpassages is not None
        assert self._py_round_postings is not None
        assert self._py_round_stem_postings is not None
        assert self._py_turn_postings is not None
        assert self._py_turn_stem_postings is not None
        assert self._py_round_lengths is not None
        assert self._py_turn_lengths is not None

        counts, stem_counts, t_len = _count_and_stem(text)
        self._py_lengths.append(t_len)
        for term, count in counts.items():
            self._py_postings[term].append((index, count))
        for st, count in stem_counts.items():
            self._py_stem_postings[st].append((index, count))

        user_text = _extract_user_lines(text)
        if user_text is text or user_text == text:
            u_stem_counts = stem_counts
            u_len = t_len or 1
        else:
            _, u_stem_counts, u_raw_len = _count_and_stem(user_text)
            u_len = u_raw_len or 1
        self._py_user_lengths.append(u_len)
        for st, count in u_stem_counts.items():
            self._py_user_stem_postings[st].append((index, count))

        # Index multi-granularity subpassages, reusing token/stem counts when
        # round and turn share identical text (paragraphs, sentence windows, single-turn rounds).
        subs = extract_session_subpassages(session_id, text)
        self._py_subpassages.extend(subs)
        self._py_session_subpassages.append(subs)

        sub_cache = {text: (counts, stem_counts, t_len)}

        def index_parts(grain, lengths, raw, stemmed):
            sizes = []
            for sp in subs:
                if sp.granularity != grain:
                    continue
                entry = sub_cache.get(sp.text)
                if entry is None:
                    entry = sub_cache[sp.text] = _count_and_stem(sp.text)
                part_counts, part_stems, size = entry
                pos = len(sizes)
                sizes.append(size or 1)
                for terms, postings in ((part_counts, raw), (part_stems, stemmed)):
                    for term, count in terms.items():
                        postings[term].append((index, pos, count))
            lengths.append(sizes)
            return sum(sizes), len(sizes)

        length, count = index_parts(
            "round", self._py_round_lengths, self._py_round_postings, self._py_round_stem_postings
        )
        self.total_round_length += length
        self.total_rounds += count
        length, count = index_parts(
            "turn", self._py_turn_lengths, self._py_turn_postings, self._py_turn_stem_postings
        )
        self.total_turn_length += length
        self.total_turns += count
        return t_len, u_len

    @property
    def texts(self) -> tuple[str, ...]:
        if self._texts_tuple is None or len(self._texts_tuple) != len(self._texts):
            self._texts_tuple = tuple(self._texts)
        return self._texts_tuple

    @texts.setter
    def texts(self, val: Sequence[str]) -> None:
        # Replacing only the text would leave postings, receipts and the graph stale.
        ids = self._session_ids[:len(val)]
        ids.extend(str(i) for i in range(len(ids), len(val)))
        replacement = PassageIndex(val, ids)
        self.__dict__.update(vars(replacement))

    def __len__(self) -> int:
        return len(self._texts)

    @property
    def passage_graph(self) -> PassageGraph:
        if self._graph is None:
            self._graph = PassageGraph(lazy_stats=True)
            for idx, txt in enumerate(self._texts):
                self._graph.add_passage(
                    PassageRecord(
                        passage_id=str(idx), text=txt, tenant_id="", branch=""
                    )
                )
        return self._graph

    def add_text(self, text: str, session_id: str | None = None) -> None:
        """Appends a new text in O(L) amortized time without full rebuild."""
        index = len(self._texts)
        if session_id is None:
            session_id = str(index)
        if self._native is not None:
            _append_native_passage(self._native, text, session_id)
            self._invalidate_py_caches()
        else:
            length, user_length = self._index_single_text(index, text, session_id=session_id)
            self.total_length += length
            self.total_user_length += user_length
        self._session_ids.append(session_id)
        self._texts.append(text)
        self._texts_tuple = None
        if self._native is None:
            self._update_averages()
        else:
            self._sync_native_stats()
        if self._graph is not None:
            self._graph.add_passage(
                PassageRecord(passage_id=str(index), text=text, tenant_id="", branch="")
            )

    def matches_passages(
        self, session_ids: Sequence[str], texts: Sequence[str]
    ) -> bool:
        """Compare the authorized IDs and text exactly. List equality checks identity in C."""
        return (len(texts) == len(session_ids) == len(self._texts)
                and self._session_ids == (session_ids if type(session_ids) is list else list(session_ids))
                and self._texts == (texts if type(texts) is list else list(texts)))

    def is_prefix_of_passages(
        self, session_ids: Sequence[str], texts: Sequence[str]
    ) -> bool:
        n = len(self._texts)
        return 0 < n < len(texts) == len(session_ids) and self.matches_passages(session_ids[:n], texts[:n])

    def _prepare_query_weights(self, query: str) -> _QueryWeights:
        from mnemosyne.retrieval import QUERY_SUPPORT_STOPWORDS

        raw_query_counts = Counter(tokenize(query))
        proper_tokens = {
            w.lower()
            for idx_w, w in enumerate(re.findall(r"[A-Za-z0-9]+", query))
            if w
            and w[0].isupper()
            and (idx_w > 0 or w.lower() not in QUERY_SUPPORT_STOPWORDS)
        }
        secondary_modifiers = {
            "order",
            "earliest",
            "latest",
            "chronological",
            "related",
            "average",
            "older",
            "younger",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "worked",
            "work",
            "bought",
            "buy",
            "spent",
            "spend",
            "use",
            "used",
            "participate",
            "participated",
            "participating",
            "visit",
            "visited",
            "mention",
            "mentioned",
            "event",
            "events",
            "activity",
            "activities",
            "money",
            "expense",
            "expenses",
        }
        raw_content = {
            t: (float(c) * 1.45 if t in proper_tokens else float(c))
            for t, c in raw_query_counts.items()
            if t not in QUERY_SUPPORT_STOPWORDS and len(t) > 2 and "-" not in t
        }
        has_primary_topic = any(t not in secondary_modifiers for t in raw_content)
        content_counts = {
            t: (
                w * 0.20
                if (
                    has_primary_topic
                    and t in secondary_modifiers
                    and t not in proper_tokens
                )
                else w
            )
            for t, w in raw_content.items()
        }
        if content_counts:
            query_counts = {
                t: (content_counts[t] if t in content_counts else float(c) * 0.05)
                for t, c in raw_query_counts.items()
            }
        else:
            query_counts = {t: float(c) for t, c in raw_query_counts.items()}

        expanded_counts = dict(query_counts)
        named_kinship = re.search(
            r"\b(?:my|our|your|his|her|their)\s+(relatives\b|relative(?=\s+(?:who|that|was|is|had|has)\b|\s*[?.!,;:]|$))",
            query, re.I,
        )
        if named_kinship:
            weight = query_counts.get(named_kinship[1].lower(), 1.0) * 0.80
            for member in ("cousin", "sibling", "sister", "brother", "aunt", "uncle", "niece", "nephew",
                           "grandmother", "grandfather", "parent", "mother", "father", "daughter", "son"):
                expanded_counts.setdefault(member, weight)
        for term, query_count in list(content_counts.items()):
            for lookup_term in (term, _stem_passage_token(term)):
                syns = TAXONOMIC_EXPANSIONS.get(lookup_term)
                if syns:
                    for syn in syns:
                        for syn_tok in tokenize(syn):
                            if (
                                syn_tok not in expanded_counts
                                and syn_tok not in QUERY_SUPPORT_STOPWORDS
                            ):
                                expanded_counts[syn_tok] = query_count * 0.80
            # Conservative spelling/transposition typo recovery for unseen alphabetic terms
            st_raw = _stem_passage_token(term)
            if self._native is not None:
                if (
                    len(term) >= 6
                    and term.isalpha()
                    and not self._native.has_term(term)
                    and not self._native.has_stem(st_raw)
                ):
                    for vocab_term in self._native.typo_candidates(term):
                        if vocab_term not in expanded_counts:
                            expanded_counts[vocab_term] = query_count * 0.85
            elif (
                len(term) >= 6
                and term.isalpha()
                and term not in self.postings
                and st_raw not in self.stem_postings
            ):
                first_ch = term[0]
                tlen = len(term)
                for vocab_term in self.postings:
                    if (
                        len(vocab_term) >= 6
                        and vocab_term[0] == first_ch
                        and abs(len(vocab_term) - tlen) <= 1
                        and vocab_term.isalpha()
                        and damerau_levenshtein_at_most_one(term, vocab_term)
                    ):
                        if vocab_term not in expanded_counts:
                            expanded_counts[vocab_term] = query_count * 0.85

        stem_expanded: dict[str, float] = defaultdict(float)
        for term, qc in expanded_counts.items():
            st = _stem_passage_token(term)
            stem_expanded[st] = max(stem_expanded[st], qc)

        return expanded_counts, dict(stem_expanded)

    def content_match_indices(self, query: str) -> set[int] | None:
        """Passages matching at least one content term. None disables filtering."""
        return self._content_matches(query, self._prepare_query_weights(query)[0])

    def _content_matches(self, query: str, expanded: dict[str, float]) -> set[int] | None:
        from mnemosyne.retrieval import QUERY_SUPPORT_STOPWORDS
        from mnemosyne.text import _BM25_STOPWORDS

        # Same condition under which _prepare_query_weights gives every token full weight.
        if not any(
            t not in QUERY_SUPPORT_STOPWORDS and len(t) > 2 and "-" not in t
            for t in tokenize(query)
        ):
            return None
        content = {t: w for t, w in expanded.items() if t not in _BM25_STOPWORDS}
        if not content or len(content) == len(expanded):
            return None
        stems: dict[str, float] = defaultdict(float)
        for term, weight in content.items():
            st = _stem_passage_token(term)
            stems[st] = max(stems[st], weight)
        if self._native is not None:
            return set(self._native.score_docs(list(content.items()), list(stems.items())))
        matched: set[int] = set()
        for term in content:
            matched.update(index for index, _count in self.postings.get(term, ()))
        for st in stems:
            matched.update(index for index, _count in self.stem_postings.get(st, ()))
        return matched

    def scores(self, query: str) -> dict[int, float]:
        return self._session_scores(*self._prepare_query_weights(query)) if self._texts else {}

    def _session_scores(self, terms: dict[str, float], stems: dict[str, float]) -> dict[int, float]:
        if self._native is not None:
            return self._native.score_docs(list(terms.items()), list(stems.items()))

        results: dict[int, float] = {}
        n = len(self._texts)

        def add(postings, weight, lengths, average):
            if not postings:
                return
            df = len(postings)
            factor = weight * log(1.0 + (n - df + 0.5) / (df + 0.5))
            for i, count in postings:
                norm = 1.2 * (0.25 + 0.75 * lengths[i] / average)
                results[i] = results.get(i, 0.0) + factor * count * 2.2 / (count + norm)

        for term, count in terms.items():
            add(self.postings.get(term), 0.30 * count, self.lengths, self.average_length)
        for stem, count in stems.items():
            add(self.stem_postings.get(stem), 0.20 * count, self.lengths, self.average_length)
            add(self.user_stem_postings.get(stem), 0.75 * count, self.user_lengths, self.average_user_length)
        return results

    def _score_rows(self, weights: _QueryWeights, alpha: float, beta: float) -> Iterable[_ScoreRow]:
        """Score only matching rows. Defer quote extraction until the caller chooses winners."""
        terms, stems = weights
        if self._native is not None:
            return self._native.score_multi_granularity(
                list(terms.items()), list(stems.items()), float(alpha), float(beta)
            )
        return self._python_rows(terms, stems, alpha, beta)

    def _python_rows(self, terms, stems, alpha, beta) -> Iterable[_ScoreRow]:
        sessions = self._session_scores(terms, stems)
        rounds, turns = defaultdict(dict), defaultdict(dict)
        n = len(self._texts)

        def add(parts, factor, lengths, average, results):
            for i, pos, count in parts:
                norm = 1.2 * (0.25 + 0.75 * lengths[i][pos] / average)
                scores = results[i]
                scores[pos] = scores.get(pos, 0.0) + factor * count * 2.2 / (count + norm)

        # Document frequency is measured across sessions for both kinds of subpassages.
        for weight, query, docs, r_parts, t_parts in (
            (0.35, terms, self.postings, self.round_postings, self.turn_postings),
            (0.65, stems, self.stem_postings, self.round_stem_postings, self.turn_stem_postings),
        ):
            for term, count in query.items():
                df = len(docs.get(term, ()))
                factor = weight * count * log(1.0 + (n - df + 0.5) / (df + 0.5))
                add(r_parts.get(term, ()), factor, self.round_lengths, self.average_round_length, rounds)
                add(t_parts.get(term, ()), factor, self.turn_lengths, self.average_turn_length, turns)

        def best(scores):
            top, pos = 0.0, 0
            for j, score in scores.items():
                if score > top or (score == top and j < pos):
                    top, pos = score, j
            return top, pos

        for i in sorted(sessions.keys() | rounds.keys() | turns.keys()):
            session = sessions.get(i, 0.0)
            r, ri = best(rounds.pop(i, {}))
            t, ti = best(turns.pop(i, {}))
            yield i, session + alpha * r + beta * t, session, r, ri, t, ti

    def _receipt(
        self, i: int, fused: float = 0.0, session: float = 0.0,
        r: float = 0.0, ri: int = 0, t: float = 0.0, ti: int = 0,
    ) -> dict[str, Any]:
        # Offsets index the filtered lists. The actual source IDs can skip assistant-only turns.
        subs = self._session_subpassages_for(i) if r or t else ()
        rounds = [sp for sp in subs if sp.granularity == "round"] if r else ()
        turns = [sp for sp in subs if sp.granularity == "turn"] if t else ()
        return {
            "fused_score": fused,
            "session_score": session,
            "max_round_score": r,
            "max_turn_score": t,
            "best_round_index": ri,
            "best_round_id": rounds[ri].sub_id if ri < len(rounds) else "",
            "best_round_text": rounds[ri].text if ri < len(rounds) else "",
            "best_turn_index": ti,
            "best_turn_id": turns[ti].sub_id if ti < len(turns) else "",
            "best_turn_text": turns[ti].text if ti < len(turns) else "",
        }

    def multi_granularity_scores_nonzero(
        self, query: str, *, alpha: float = 0.5, beta: float = 0.5,
    ) -> dict[int, dict[str, Any]]:
        """Return only documents with positive fused score."""
        rows = self._score_rows(self._prepare_query_weights(query), alpha, beta)
        return {row[0]: self._receipt(*row) for row in rows if row[1] > 0.0}

    def multi_granularity_scores(
        self, query: str, *, alpha: float = 0.5, beta: float = 0.5,
    ) -> dict[int, dict[str, Any]]:
        """Include all sessions with their scores and the best matching round and user turn."""
        rows = self._score_rows(self._prepare_query_weights(query), alpha, beta)
        results = {row[0]: self._receipt(*row) for row in rows}
        for i in range(len(self._texts)):
            if i not in results:
                results[i] = self._receipt(i)
        return results


_CURRENCY_RE = re.compile(
    r"\b(currently|now|latest|today|presently|at present|these days|so far|current|recent|recently|right now|as of now)\b",
    re.IGNORECASE,
)


@dataclass(slots=True)
class _PassageInputs:
    positions: list[int] | None
    texts: list[str]
    session_ids: list[str]
    dates: dict[int, datetime]
    newest: datetime | None
    span: float


def _passage_inputs(
    rows: Sequence[Hit], prior: _PassageInputs | None = None, offset: int = 0,
) -> _PassageInputs:
    """Reuse projected evidence across append-only changes. Keep earlier readers' inputs intact."""
    positions = prior.positions.copy() if prior and prior.positions is not None else None
    texts = prior.texts.copy() if prior else []
    ids = prior.session_ids.copy() if prior else []
    dates = prior.dates.copy() if prior else {}
    for pos, hit in enumerate(rows, offset):
        if not is_passage(hit):
            if positions is None:
                positions = list(range(pos))
            continue
        if positions is not None:
            positions.append(pos)
        ids.append(hit.id)
        texts.append(lexical_index_text_for_hit(hit))
        meta = hit.metadata
        value = (meta.get("mentioned_at") or meta.get("_candidate_created_at")
                 or meta.get("created_at") or meta.get("event_start"))
        if value is not None:
            try:
                dt = value if isinstance(value, datetime) else parse_dt(value)
                if dt is not None:
                    dates[len(ids) - 1] = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
            except (ValueError, TypeError, OverflowError):
                pass
    newest = max(dates.values(), default=None)
    span = (newest - min(dates.values())).total_seconds() if newest else 0.0
    return _PassageInputs(positions, texts, ids, dates, newest, span)


def _boost_topic_updates(
    query: str, passages: Sequence[Hit], scores: dict[int, float], dates: dict[int, datetime], currency: bool,
) -> None:
    """Each newer passage can inherit one boost from an older match on at least two terms."""
    from mnemosyne.retrieval import QUERY_SUPPORT_STOPWORDS

    terms = {_stem_passage_token(t) for t in tokenize(query.lower())
             if t not in QUERY_SUPPORT_STOPWORDS and len(t) > 2}
    if len(terms) < 2:
        return
    floor = max(scores.values()) * (0.42 if currency else 0.72)
    eligible = [i for i, score in scores.items() if score >= floor and i in dates]
    if len(eligible) < 2:
        return
    # A group of older passages covering identical terms can only contribute its best
    # unboosted score. Publish a timestamp together so equal dates never boost each other.
    older: dict[frozenset[str], float] = {}
    for _, group in groupby(sorted(eligible, key=dates.__getitem__), key=dates.__getitem__):
        current = {}
        for i in group:
            coverage = terms.intersection(map(_stem_passage_token, tokenize(passages[i].text.lower())))
            if len(coverage) < 2:
                continue
            key = frozenset(coverage)
            current[key] = max(current.get(key, 0.0), scores[i])
            best = max((score for other, score in older.items()
                        if (currency or len(key) >= len(other)) and len(key & other) >= 2), default=0.0)
            scores[i] = max(scores[i], best * (1.05 if currency else 1.001))
        for key, score in current.items():
            older[key] = max(older.get(key, 0.0), score)


@contextmanager
def _acquire_passages(owner: Any, passages: Sequence[Hit], data: _PassageInputs, epoch: int | None):
    """Pin a matching index during scoring. Never grow an index in use by another scope."""
    texts, ids = data.texts, data.session_ids
    index = getattr(owner, "_passage_bm25_index", None)
    if epoch != getattr(owner, "_passage_epoch", None):
        yield None
        return
    refresh = True
    if index is not None:
        with index._lock:
            if index.matches_passages(ids, texts):
                refresh = False
            elif not index._readers and index.is_prefix_of_passages(ids, texts):
                refresh = len(index) // _PASSAGE_CHECKPOINT != len(texts) // _PASSAGE_CHECKPOINT
                for pos in range(len(index), len(texts)):
                    index.add_text(texts[pos], ids[pos])
            else:
                index = None
            if index is not None:
                index._readers += 1

    try:
        if refresh:
            sidecar = _owner_sidecar_info(owner, passages)
            restored = None
            if index is None:
                restored = _load_passage_sidecar(*sidecar, ids, texts) if sidecar else None
                index = PassageIndex(texts, session_ids=ids, _native_override=restored)
                index._readers = 1
            # An erasure may have committed during cold construction. Serialize only
            # publication with the purge, never candidate reads or scoring.
            with getattr(owner, "_passage_cache_lock", None) or nullcontext():
                if epoch == getattr(owner, "_passage_epoch", None):
                    if sidecar and restored is None and index._native is not None:
                        _save_passage_sidecar(*sidecar, index._native)
                    try:
                        owner._passage_bm25_index = index
                        if not hasattr(type(owner), "_passage_graph"):
                            owner._passage_graph = index.passage_graph
                    except (AttributeError, TypeError):
                        pass
        yield index if epoch == getattr(owner, "_passage_epoch", None) else None
    finally:
        if index is not None:
            with index._lock:
                index._readers -= 1


def rank_passages(
    owner: object,
    query: str,
    candidates: Sequence[Hit] | Callable[[], Sequence[Hit]],
    k: int,
    *,
    alpha: float = 0.5,
    beta: float = 0.5,
    granularity: str = "session",
) -> list[Hit]:
    if k <= 0:
        return []
    # Register before evaluating a storage-backed candidate snapshot.
    if hasattr(type(owner), "_passage_epoch") and not hasattr(owner, "_passage_cache_lock"):
        from mnemosyne.mental_model_sources import register_source_cache_engine

        register_source_cache_engine(owner)
    # An overlapping forget invalidates the snapshot. Retry once from storage
    # for surviving matches. A caller-supplied sequence cannot be reauthorized.
    for _ in range(2 if callable(candidates) else 1):
        epoch = getattr(owner, "_passage_epoch", None)
        rows = candidates() if callable(candidates) else candidates
        data = getattr(rows, "_passage_inputs", None) or _passage_inputs(rows)
        if not data.texts:
            return []
        passages = rows if data.positions is None else [rows[i] for i in data.positions]
        with _acquire_passages(owner, passages, data, epoch) as index:
            if index is None:
                continue
            hits = _score_passages(index, query, passages, data, k, alpha, beta, granularity)
        if epoch == getattr(owner, "_passage_epoch", None):
            return hits
    return []


def _score_passages(
    index: PassageIndex, query: str, passages: Sequence[Hit], data: _PassageInputs, k: int, alpha: float, beta: float,
    granularity: str,
) -> list[Hit]:
    weights = index._prepare_query_weights(query)
    allowed = index._content_matches(query, weights[0])
    # Exclude unmatched subpassages before the cutoff so a reply cannot displace a user turn.
    field = 5 if granularity == "turn" else 3 if granularity == "round" else 1
    rows = {
        row[0]: row for row in index._score_rows(weights, alpha, beta)
        if row[1] > 0 and row[field] > 0 and (allowed is None or row[0] in allowed)
    }
    scores = {i: row[1] for i, row in rows.items()}
    if not scores:
        return []
    dts, max_dt = data.dates, data.newest
    is_currency_kw = bool(_CURRENCY_RE.search(query))
    is_update_intent = bool(
        re.search(
            r"\b(switch|switched|switching|change|changed|changing|update|updated|updating|replace|replaced|replacing|swap|swapped|swapping|transition|transitioned|relocat(e|ed|ion)|became|become|no longer|no more|ended up|turned into|since)\b",
            query,
            re.IGNORECASE,
        )
    )
    is_current_intent = bool(
        re.search(
            r"\b(now|currently|current|present|presently|today|latest|recent|recently|most recent|so far|to date|as of now|right now)\b",
            query,
            re.IGNORECASE,
        )
    )
    is_earliest_intent = (
        bool(
            re.search(
                r"\b(earliest|first|originally|initial|initially|begin|began|at the start|in the beginning)\b",
                query,
                re.IGNORECASE,
            )
        )
        and not is_current_intent
    )
    is_multi_event_comparison = bool(
        re.search(
            r"\b(between\b.+\band|how many (?:days|weeks|months|years|hours)|order of|chronological)\b",
            query,
            re.IGNORECASE,
        )
    )

    if max_dt and not is_earliest_intent and not is_multi_event_comparison:
        currency = is_currency_kw or is_update_intent or is_current_intent
        weight, half_life = (0.45, 30.0) if currency else (0.20, 90.0)
        for i, score in scores.items():
            if i in dts:
                days_ago = max(0.0, (max_dt - dts[i]).total_seconds() / 86400.0)
                decay = 1.0 / (1.0 + days_ago / half_life)
                scores[i] = score * (1.0 + weight * decay)
        if data.span > 3600.0:
            _boost_topic_updates(query, passages, scores, dts, currency)

    # For chronological questions settle equal scores before the top-k cutoff.
    earliest = is_earliest_intent or is_multi_event_comparison
    unknown = datetime.max.replace(tzinfo=timezone.utc)

    def rank_key(i: int) -> tuple:
        return -scores[i], dts.get(i, unknown) if earliest else None, visible_tie_break(passages[i])

    ranked = nsmallest(k, scores, key=rank_key) if k * 8 < len(scores) else sorted(scores, key=rank_key)[:k]
    from mnemosyne.engine import _clone_candidate_hit

    out_hits = []
    for i in ranked:
        hit = _clone_candidate_hit(passages[i])
        hit.score = scores[i]
        hit.channel = "lexical_bm25"
        hit.metadata["multi_granularity"] = index._receipt(*rows[i])
        out_hits.append(hit)
    return out_hits


# --------------------------------------------------------------------------------------------
# HippoRAG 2 passage graph
# --------------------------------------------------------------------------------------------

OPENIE_VERSION = "openie.v1"
OPENIE_PROMPT = """Extract the named entities and the facts (RDF triples) stated in the passage below.

Rules:
- named_entities: every specific person, place, organization, creative work, event, date and number in the passage, written as it appears.
- triples: [subject, predicate, object] facts stated in the passage. Each triple must contain at least one, preferably two, of the named entities. Keep the predicate a short relation phrase.
- The first line of the passage is its title and names the main subject. Resolve pronouns (he, she, it, they, the film...) to the specific name they refer to.
- Only extract what the passage states. Do not add outside knowledge.
- Answer with one compact JSON object and nothing else.

Example passage:
Radio City
Radio City is India's first private FM radio station and was started on 3 July 2001. It plays Hindi, English and regional songs. Radio City recently forayed into New Media in May 2008 with the launch of a music portal - PlanetRadiocity.com that offers music related news, videos, songs, and other music-related features.

Example answer:
{"named_entities": ["Radio City", "India", "3 July 2001", "Hindi", "English", "May 2008", "PlanetRadiocity.com"], "triples": [["Radio City", "located in", "India"], ["Radio City", "is", "private FM radio station"], ["Radio City", "started on", "3 July 2001"], ["Radio City", "plays songs in", "Hindi"], ["Radio City", "plays songs in", "English"], ["Radio City", "forayed into", "New Media"], ["Radio City", "launched", "PlanetRadiocity.com"], ["PlanetRadiocity.com", "launched in", "May 2008"], ["PlanetRadiocity.com", "is", "music portal"], ["PlanetRadiocity.com", "offers", "news"], ["PlanetRadiocity.com", "offers", "videos"], ["PlanetRadiocity.com", "offers", "songs"]]}

Passage:
{passage}
"""

RERANK_PROMPT = """You select the passages a question needs.

Question: {question}

Passages:
{passages}

List the numbers of the passages needed to answer the question, most useful first. Include a passage about an intermediate person, place or thing the question depends on, even when it does not mention the question's words. Answer with one compact JSON object: {"passages": [numbers]}.
"""

SECOND_HOP_PROMPT = """You plan the second step of a memory search.

Question: {question}

Passages found by the first search:
{passages}

Some questions need two steps: first an intermediate person, place or thing (the director of a film), then a fact about it (where that director was born). The passages may name the intermediate without holding that fact.

Write ONE search for what is still missing:
- Name the intermediate exactly as the passages spell it, followed by the fact the question needs, for example "Jane Doe nationality" or "Paul Moreau date of birth".
- When the question compares two things, name every intermediate it needs in the same search, for example "Anna Berg date of death, Paul Moreau date of death".
- Never write an answer, a date or a sentence: only names and what is needed about them.
- If the passages already hold everything the question needs, use an empty string.

Answer with one compact JSON object: {"query": "..."}.
"""

RECOGNITION_PROMPT = """You select facts from a memory that help answer a question.

Question: {question}

Candidate facts, each [subject, predicate, object]:
{facts}

Select every candidate fact that helps answer the question, including facts about an intermediate person, place or thing the question depends on. Copy each selected fact exactly. Answer with one compact JSON object: {"facts": [[subject, predicate, object], ...]}. Use an empty list when no candidate helps.
"""

# Qwen3-Embedding / NV-Embed style query instructions; documents are embedded bare.
PASSAGE_TASK = (
    "Given a question, retrieve relevant documents that best answer the question."
)
FACT_TASK = (
    "Given a question, retrieve relevant triplet facts that matches this question."
)
_MAX_TRIPLES = 64
_MAX_FIELD_CHARS = 200


def text_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def phrase_key(text: str) -> str:
    """Entity phrase identity: lower case, punctuation folded to spaces, single-spaced."""
    return " ".join(re.sub(r"[^\w]+", " ", text.lower()).split())


def fact_text(subject: str, predicate: str, obj: str) -> str:
    return (
        f"{phrase_key(subject)} {' '.join(predicate.lower().split())} {phrase_key(obj)}"
    )


def clean_triples(raw: object) -> list[list[str]]:
    """Well-formed, de-duplicated, length-capped triples from untrusted model output."""
    triples: list[list[str]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in raw if isinstance(raw, list) else []:
        if (
            not isinstance(item, list)
            or len(item) != 3
            or not all(isinstance(part, str) for part in item)
        ):
            continue
        subject, predicate, obj = (
            " ".join(part.split())[:_MAX_FIELD_CHARS] for part in item
        )
        if not phrase_key(subject) or not phrase_key(obj) or not predicate:
            continue
        key = (phrase_key(subject), predicate.lower(), phrase_key(obj))
        if key not in seen:
            seen.add(key)
            triples.append([subject, predicate, obj])
        if len(triples) == _MAX_TRIPLES:
            break
    return triples


def _json_object(content: str) -> dict[str, Any]:
    text = content.strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("model answer holds no JSON object")
    value = json.loads(text[start : end + 1])
    if not isinstance(value, dict):
        raise ValueError("model answer must be a JSON object")
    return value


@dataclass(frozen=True, slots=True)
class ChatModel:
    """An OpenAI-compatible chat-completions endpoint (Ollama, OpenRouter, vLLM, ...)."""

    url: str
    model: str
    api_key: str | None = None
    timeout_seconds: float = 300.0
    reasoning_effort: str | None = None

    def json(self, prompt: str) -> dict[str, Any]:
        from mnemosyne.retrieval import _post_json

        payload: dict[str, object] = {
            "model": self.model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "user", "content": prompt}],
        }
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        response = _post_json(self.url, payload, self.api_key, self.timeout_seconds)
        try:
            content = response["choices"][0]["message"]["content"]  # type: ignore[index]
        except (KeyError, IndexError, TypeError) as exc:
            raise ValueError("chat response has no choices[0].message.content") from exc
        if not isinstance(content, str):
            raise ValueError("chat response content must be text")
        return _json_object(content)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS passages (
  scope TEXT NOT NULL, cid TEXT NOT NULL, sha TEXT NOT NULL,
  PRIMARY KEY (scope, cid));
CREATE INDEX IF NOT EXISTS passages_by_sha ON passages (sha);
CREATE TABLE IF NOT EXISTS openie (
  sha TEXT NOT NULL, model TEXT NOT NULL, triples TEXT NOT NULL,
  PRIMARY KEY (sha, model));
CREATE TABLE IF NOT EXISTS vectors (
  sha TEXT NOT NULL, kind TEXT NOT NULL, model TEXT NOT NULL, vec BLOB NOT NULL,
  PRIMARY KEY (sha, kind, model));
"""
# The first layout keyed openie and passage vectors by (scope, evidence CID): the same text under
# two tenants, or under two source identities, was extracted twice. Its rows are carried over
# keyed by the CID and re-keyed to the text hash the next time the passage is indexed, so nothing
# already extracted is extracted again.
_MIGRATE_V1 = (
    """
BEGIN;
ALTER TABLE openie RENAME TO openie_v1;
ALTER TABLE vectors RENAME TO vectors_v1;
"""
    + _SCHEMA
    + """
INSERT OR IGNORE INTO openie (sha, model, triples) SELECT sha, model, triples FROM openie_v1;
INSERT OR IGNORE INTO vectors (sha, kind, model, vec) SELECT sha, kind, model, vec FROM vectors_v1;
INSERT OR IGNORE INTO passages (scope, cid, sha) SELECT scope, sha, sha FROM openie_v1;
INSERT OR IGNORE INTO passages (scope, cid, sha) SELECT scope, sha, sha FROM vectors_v1 WHERE kind = 'passage';
DROP TABLE openie_v1;
DROP TABLE vectors_v1;
COMMIT;
"""
)


def _chunks(values: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


class PassageIndexStore:
    """SQLite sidecar of what was derived from passage TEXT: OpenIE triples and vectors.

    Triples and vectors are keyed by the sha256 of the text they came from, shared by every
    scope (tenant) that holds the text; ``passages`` records which scope holds which passage,
    by evidence CID, and is what every read goes through, so a scope only ever sees rows for
    passages it registered. Writes of a passage's derivatives therefore happen once per text,
    reads stay per scope, and a purge drops only what no scope still derives.
    """

    def __init__(
        self, path: str | os.PathLike[str], *, read_only: bool = False
    ) -> None:
        self.path = Path(path)
        self.read_only = read_only
        if read_only:
            self._conn = sqlite3.connect(
                f"{self.path.resolve().as_uri()}?mode=ro",
                uri=True,
                check_same_thread=False,
            )
            if "scope" in self._columns("openie"):
                raise ValueError(
                    "the passage index has the old per-tenant layout; open it writable once to migrate it"
                )
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
            if "scope" in self._columns("openie"):
                self._conn.executescript(_MIGRATE_V1)
            else:
                self._conn.executescript(_SCHEMA)
            if os.name == "posix":
                os.chmod(self.path, 0o600)
        self._lock = threading.Lock()

    def _columns(self, table: str) -> set[str]:
        return {row[1] for row in self._conn.execute(f"PRAGMA table_info({table})")}

    def close(self) -> None:
        self._conn.close()

    def _select(
        self, sql: str, params: tuple[Any, ...], keys: Iterable[str]
    ) -> list[tuple[Any, ...]]:
        rows: list[tuple[Any, ...]] = []
        wanted = list(dict.fromkeys(keys))
        with self._lock:
            for chunk in _chunks(wanted, 900):
                marks = ",".join("?" * len(chunk))
                rows.extend(
                    self._conn.execute(
                        sql.format(marks=marks), (*params, *chunk)
                    ).fetchall()
                )
        return rows

    def register(self, scope: str, shas: Mapping[str, str]) -> int:
        """Record that ``scope`` holds these passages (evidence CID -> text sha256).

        A passage carried over from the first layout is still keyed by its CID; it is re-keyed
        to its text hash here, so what was extracted and embedded for it is kept. Returns how
        many registrations are new or changed.
        """
        changed = 0
        with self._lock, self._conn:
            for cid, sha in shas.items():
                known = self._conn.execute(
                    "SELECT sha FROM passages WHERE scope = ? AND cid = ?", (scope, cid)
                ).fetchone()
                if known is None or known[0] != sha:
                    changed += 1
                if (
                    self._conn.execute(
                        "SELECT 1 FROM passages WHERE sha = ? LIMIT 1", (cid,)
                    ).fetchone()
                    is not None
                ):
                    self._conn.execute(
                        "UPDATE OR IGNORE openie SET sha = ? WHERE sha = ?", (sha, cid)
                    )
                    self._conn.execute("DELETE FROM openie WHERE sha = ?", (cid,))
                    self._conn.execute(
                        "UPDATE OR IGNORE vectors SET sha = ? WHERE sha = ? AND kind = 'passage'",
                        (sha, cid),
                    )
                    self._conn.execute(
                        "DELETE FROM vectors WHERE sha = ? AND kind = 'passage'", (cid,)
                    )
                    self._conn.execute(
                        "UPDATE passages SET sha = ? WHERE sha = ?", (sha, cid)
                    )
                self._conn.execute(
                    "INSERT OR REPLACE INTO passages (scope, cid, sha) VALUES (?, ?, ?)",
                    (scope, cid, sha),
                )
        return changed

    def openie(
        self,
        scope: str,
        model: str,
        cids: Iterable[str],
        *,
        expected_text_shas: Mapping[str, str] | None = None,
    ) -> dict[str, list[list[str]]]:
        """Triples by CID, optionally bound to the caller's current readable text."""
        rows = self._select(
            "SELECT p.cid, p.sha, o.triples FROM passages p JOIN openie o ON o.sha = p.sha "
            "WHERE p.scope = ? AND o.model = ? AND p.cid IN ({marks})",
            (scope, model),
            cids,
        )
        return {
            cid: json.loads(triples)
            for cid, sha, triples in rows
            if expected_text_shas is None or expected_text_shas.get(cid) == sha
        }

    def put_openie(self, sha: str, model: str, triples: list[list[str]]) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO openie (sha, model, triples) VALUES (?, ?, ?)",
                (sha, model, json.dumps(triples, ensure_ascii=False)),
            )

    def vectors(
        self,
        scope: str,
        kind: str,
        model: str,
        keys: Iterable[str],
        *,
        expected_text_shas: Mapping[str, str] | None = None,
    ) -> dict[str, bytes]:
        """Passage vectors by evidence CID (through the scope's registrations); fact and entity
        vectors by the sha256 of their text."""
        if kind == "passage":
            rows = self._select(
                "SELECT p.cid, p.sha, v.vec FROM passages p JOIN vectors v ON v.sha = p.sha "
                "WHERE p.scope = ? AND v.kind = 'passage' AND v.model = ? AND p.cid IN ({marks})",
                (scope, model),
                keys,
            )
            return {
                cid: bytes(vec)
                for cid, sha, vec in rows
                if expected_text_shas is None or expected_text_shas.get(cid) == sha
            }
        else:
            rows = self._select(
                "SELECT sha, vec FROM vectors WHERE kind = ? AND model = ? AND sha IN ({marks})",
                (kind, model),
                keys,
            )
        return {key: bytes(vec) for key, vec in rows}

    def put_vectors(
        self, kind: str, model: str, items: Sequence[tuple[str, list[float]]]
    ) -> None:
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO vectors (sha, kind, model, vec) VALUES (?, ?, ?, ?)",
                [
                    (sha, kind, model, array("f", vector).tobytes())
                    for sha, vector in items
                ],
            )

    def purge(self, scope: str, passage_cids: Iterable[str]) -> dict[str, int]:
        """Erasure: forget that the scope holds these passages; drop the triples and vector of
        any text no scope holds any more, then every fact or entity vector no remaining passage
        derives."""
        cids = list(dict.fromkeys(passage_cids))
        with self._lock, self._conn:
            released: set[str] = set()
            for chunk in _chunks(cids, 900):
                marks = ",".join("?" * len(chunk))
                released.update(
                    sha
                    for (sha,) in self._conn.execute(
                        f"SELECT sha FROM passages WHERE scope = ? AND cid IN ({marks})",
                        (scope, *chunk),
                    )
                )
                self._conn.execute(
                    f"DELETE FROM passages WHERE scope = ? AND cid IN ({marks})",
                    (scope, *chunk),
                )
            removed = 0
            for sha in released:
                if (
                    self._conn.execute(
                        "SELECT 1 FROM passages WHERE sha = ? LIMIT 1", (sha,)
                    ).fetchone()
                    is None
                ):
                    removed += self._conn.execute(
                        "DELETE FROM openie WHERE sha = ?", (sha,)
                    ).rowcount
                    self._conn.execute(
                        "DELETE FROM vectors WHERE sha = ? AND kind = 'passage'", (sha,)
                    )
            live: set[str] = set()
            for (triples,) in self._conn.execute("SELECT triples FROM openie"):
                for subject, predicate, obj in json.loads(triples):
                    live.update(
                        (
                            text_sha(fact_text(subject, predicate, obj)),
                            text_sha(phrase_key(subject)),
                            text_sha(phrase_key(obj)),
                        )
                    )
            orphans = [
                (sha, kind)
                for sha, kind in self._conn.execute(
                    "SELECT sha, kind FROM vectors WHERE kind IN ('fact', 'entity')"
                )
                if sha not in live
            ]
            self._conn.executemany(
                "DELETE FROM vectors WHERE sha = ? AND kind = ?", orphans
            )
        return {"passages": removed, "derived_vectors": len(orphans)}


_TRUE = {"1", "true", "yes", "on"}


def build_passage_graph(
    index: str | os.PathLike[str],
    *,
    extractor: str = "",
    chat_url: str | None = None,
    chat_api_key: str | None = None,
    reasoning_effort: str | None = None,
    embedding_url: str | None = None,
    embedding_model: str | None = None,
    embedding_api_key: str | None = None,
    embedding_dims: int = 1024,
    query_task: str | None = None,
    query_timeout_seconds: float | None = None,
    embedding_body: str | None = None,
    recognition_filter: bool = False,
    rerank_top: int = 0,
    rerank_model: str | None = None,
    rerank_reasoning_effort: str | None = None,
    second_hop: bool = False,
    read_only: bool = False,
) -> PassageGraphIndex:
    """The passage graph for one index file and its (OpenAI-compatible) chat and embedding endpoints.

    Without an ``extractor`` the index is embeddings-only: no OpenIE, no graph walk, passages
    ranked by the cosine of their embedding to the question.
    """
    from mnemosyne.retrieval import HttpEmbeddingProvider

    try:
        import numpy  # noqa: F401
    except ImportError as exc:
        raise ValueError(
            "the passage graph needs numpy: install mnemosyne-memory[graph]"
        ) from exc
    chat = (
        ChatModel(
            url=chat_url,
            model=extractor,
            api_key=chat_api_key,
            reasoning_effort=reasoning_effort,
        )
        if chat_url
        else None
    )
    # A separate (larger) local model may rerank and write second-hop searches; OpenIE and the
    # index keep the extractor, so changing it never invalidates the stored triples.
    rerank_chat = (
        ChatModel(
            url=chat_url,
            model=rerank_model,
            api_key=chat_api_key,
            reasoning_effort=rerank_reasoning_effort,
        )
        if chat_url and rerank_model
        else None
    )
    embedder = (
        HttpEmbeddingProvider(
            url=embedding_url,
            model=embedding_model,
            api_key=embedding_api_key,
            dims=int(embedding_dims),
            timeout_seconds=120.0,
            query_prefix="",
            cache_size=0,
            extra_body_json=embedding_body or None,
        )
        if embedding_url
        else None
    )
    tuned: dict[str, Any] = {}
    if query_task:
        tuned["passage_task"] = query_task
    if query_timeout_seconds:
        tuned["query_timeout_seconds"] = float(query_timeout_seconds)
    return PassageGraphIndex(
        store=PassageIndexStore(index, read_only=read_only),
        extractor=extractor,
        chat=chat,
        embedder=embedder,
        recognition_filter=recognition_filter,
        rerank_top=max(0, int(rerank_top)),
        rerank_chat=rerank_chat,
        second_hop=bool(second_hop),
        **tuned,
    )


def passage_graph_from_env(
    environ: Mapping[str, str] | None = None, *, read_only: bool = False
) -> PassageGraphIndex | None:
    """The passage graph MNEMOSYNE_PASSAGE_* configure, or None when no index is set."""
    env = os.environ if environ is None else environ
    index = env.get("MNEMOSYNE_PASSAGE_INDEX")
    if not index:
        return None
    extractor = env.get("MNEMOSYNE_PASSAGE_CHAT_MODEL") or ""
    embedding_url = env.get("MNEMOSYNE_PASSAGE_EMBEDDING_URL")
    if not extractor and not embedding_url:
        raise ValueError(
            "MNEMOSYNE_PASSAGE_INDEX needs MNEMOSYNE_PASSAGE_CHAT_MODEL, the OpenIE model it was built "
            "with, or MNEMOSYNE_PASSAGE_EMBEDDING_URL alone for an embeddings-only index"
        )
    key_env = env.get("MNEMOSYNE_PASSAGE_CHAT_API_KEY_ENV")
    embedding_key_env = env.get("MNEMOSYNE_PASSAGE_EMBEDDING_API_KEY_ENV")
    return build_passage_graph(
        index,
        extractor=extractor,
        chat_url=env.get("MNEMOSYNE_PASSAGE_CHAT_URL"),
        chat_api_key=env.get(key_env) if key_env else None,
        reasoning_effort=env.get("MNEMOSYNE_PASSAGE_CHAT_REASONING_EFFORT"),
        embedding_url=embedding_url,
        embedding_model=env.get("MNEMOSYNE_PASSAGE_EMBEDDING_MODEL"),
        embedding_api_key=env.get(embedding_key_env) if embedding_key_env else None,
        embedding_dims=int(env.get("MNEMOSYNE_PASSAGE_EMBEDDING_DIMS", "1024")),
        query_task=env.get("MNEMOSYNE_PASSAGE_QUERY_TASK") or None,
        query_timeout_seconds=float(env.get("MNEMOSYNE_PASSAGE_QUERY_TIMEOUT") or 0)
        or None,
        embedding_body=env.get("MNEMOSYNE_PASSAGE_EMBEDDING_BODY") or None,
        recognition_filter=env.get("MNEMOSYNE_PASSAGE_RECOGNITION_FILTER", "").lower()
        in _TRUE,
        rerank_top=int(env.get("MNEMOSYNE_PASSAGE_RERANK_TOP", "0")),
        rerank_model=env.get("MNEMOSYNE_PASSAGE_RERANK_MODEL") or None,
        rerank_reasoning_effort=env.get("MNEMOSYNE_PASSAGE_RERANK_REASONING_EFFORT")
        or None,
        second_hop=env.get("MNEMOSYNE_PASSAGE_SECOND_HOP", "").lower() in _TRUE,
        read_only=read_only,
    )


def _embedding_model_key(embedder: Any) -> str:
    return f"{getattr(embedder, 'model', None) or embedder.name}|{int(embedder.dims)}"


def _embed(embedder: Any, texts: Sequence[str]) -> list[list[float]]:
    from mnemosyne.retrieval import _coerce_vector

    embed_many = getattr(embedder, "embed_many", None)
    vectors = (
        list(embed_many(list(texts)))
        if callable(embed_many)
        else [embedder.embed(text) for text in texts]
    )
    if len(vectors) != len(texts):
        raise ValueError("embedding provider must return one vector per text")
    validated = [
        _coerce_vector(vector, field="passage embedding") for vector in vectors
    ]
    if any(len(vector) != int(embedder.dims) for vector in validated):
        raise ValueError("passage embedding dimensions must match the provider")
    return validated


def _require_semantic(embedder: Any) -> None:
    if getattr(embedder, "name", "") == "local-hashing":
        raise ValueError(
            "the passage graph needs a semantic embedding provider (--embedding-provider http)"
        )


@dataclass(slots=True)
class _Graph:
    """The in-memory graph for one exact passage list (numpy arrays)."""

    passage_ids: tuple[str, ...]
    n_passages: int
    fact_entities: list[tuple[int, ...]]
    facts: list[tuple[str, str, str]]
    entity_passages: list[int]
    passage_vectors: Any
    #: Passages with a vector: the rest (withheld above the disclosure ceiling, or not yet
    #: indexed) are still found, by BM25, and merged into the ranking.
    indexed: Any
    fact_vectors: Any
    src: Any
    dst: Any
    transition: Any
    dangling: Any
    size: int
    stats: dict[str, Any]
    #: What a later build of the same scope may reuse instead of reloading and recomputing.
    base_id: tuple[str, str, str]
    passage_rows: dict[tuple[str, str], int]
    entity_rows: dict[str, int]
    entity_vectors: Any
    fact_rows: dict[tuple[str, str, str], int]
    #: Above-threshold neighbours (before ``synonym_top_k``) by entity phrase.
    synonyms: dict[str, dict[str, float]]


def _reusable(np: Any, vectors: Any, rows_of: Mapping[Any, int], keys: Sequence[Any]) -> Any:
    """(rows here, rows in a cached graph) whose vector can be copied: same key, non-zero."""
    pairs = [(row, rows_of[key]) for row, key in enumerate(keys) if key in rows_of]
    if not pairs:
        return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64)
    here, there = (np.asarray(side, dtype=np.int64) for side in zip(*pairs))
    # A zero row was not embedded yet when that graph was built: fetch it again.
    keep = np.any(vectors[there] != 0, axis=1)
    return here[keep], there[keep]


def _matrix(np: Any, blobs: dict[str, bytes], shas: Sequence[str], dims: int) -> Any:
    matrix = np.zeros((len(shas), dims), dtype=np.float32)
    for row, sha in enumerate(shas):
        blob = blobs.get(sha)
        if blob is not None:
            vector = np.frombuffer(blob, dtype=np.float32)
            if vector.shape[0] == dims:
                matrix[row] = vector
    return matrix


@dataclass(slots=True)
class PassageGraphIndex:
    """HippoRAG 2 retrieval over a caller's readable passages (needs numpy).

    Five linked facts, passage-node weight 0.05 and damping 0.5 are HippoRAG 2's. Synonym
    edges at cosine 0.95 (HippoRAG 2: 0.8) and a 0.1 dense mix were chosen on a 2Wiki
    DEVELOPMENT split with qwen3-embedding (0.8 joined ~17 phrases per entity and diluted
    the walk: recall@5 0.854 -> 0.914); never on held-out data.
    """

    store: PassageIndexStore
    #: Names the OpenIE extraction the index holds (the chat model that built it); queries
    #: need it even when no chat endpoint is configured for them. Empty = an embeddings-only
    #: index: nothing is extracted and passages are ranked by cosine alone.
    extractor: str
    chat: ChatModel | None = None
    #: Embedding provider for passages, facts and entities; None = the engine's own (which
    #: must then be semantic). A separate one keeps capture and consolidation unchanged.
    embedder: Any = None
    recognition_filter: bool = False
    link_top_k: int = 5
    passage_node_weight: float = 0.05
    damping: float = 0.5
    synonym_threshold: float = 0.95
    synonym_top_k: int = 100
    #: Weight of the min-max dense passage score added to the min-max PageRank score (0 = pure PPR).
    dense_mix: float = 0.1
    #: Let the chat model reorder the top N passages (0 = off; one call per query).
    rerank_top: int = 0
    #: Model for reranking and second-hop searches (None = ``chat``, the extractor).
    rerank_chat: ChatModel | None = None
    #: Passage text the reranker sees in total: each passage gets an equal share of at most
    #: 600 characters, so a wide head still fits a 4k-token local context.
    rerank_chars: int = 9000
    #: Ask the chat model for a follow-up search (the bridge person, place or thing a two-step
    #: question needs), walk the graph again with it and fuse both rankings (one call per query).
    second_hop: bool = False
    #: Top passages the follow-up search is written from.
    second_hop_top: int = 5
    #: Reciprocal-rank fusion of the two walks: a small constant and half weight for the second
    #: keep the first hop's head on top and lift the second's best few into the top five (a
    #: plateau on the 2Wiki DEVELOPMENT split, k 1-3 and weight 0.3-0.6: recall@5 0.914 ->
    #: 0.928; k 60 at full weight buried the first hop's answers: 0.788).
    second_hop_rrf_k: int = 2
    second_hop_weight: float = 0.5
    max_disclosed_sensitivity: int = 1
    query_template: str = "Instruct: {task}\nQuery: {query}"
    #: Seconds a query may wait for its embedding before search falls back to BM25.
    query_timeout_seconds: float = 30.0
    #: Instruction on the query side of the passage embedding (documents are embedded bare).
    passage_task: str = PASSAGE_TASK
    #: An embeddings-only index scores passages by cosine. A best score at or above this floor
    #: supports an answer that shares no word with the question (chosen on BurnOS's own
    #: development questions with qwen3-embedding-8b; see docs/passage-graph.md).
    support_floor: float = 0.55
    #: Index new memories in a background thread (a long-running server turns this on).
    live_index: bool = False
    live_debounce_seconds: float = 1.0
    #: Small LRU of built graphs (None = empty): several scopes and readers stay warm.
    _cache: OrderedDict[tuple[Any, ...], _Graph] | None = field(default=None, repr=False)
    _cache_size: int = field(default=4, repr=False)
    #: Bumped per scope when indexing wrote something; part of the graph cache key.
    _generations: dict[str, int] = field(default_factory=dict, repr=False)
    _query_vectors: dict[str, Any] = field(default_factory=dict, repr=False)
    _cache_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _erased: set[str] = field(default_factory=set, repr=False)
    _live_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _live_wake: threading.Event = field(default_factory=threading.Event, repr=False)
    _live_jobs: dict[tuple[str, str | None], tuple[Callable[[], Sequence[Hit]], Any]] = field(
        default_factory=dict, repr=False
    )
    _live_worker: threading.Thread | None = field(default=None, repr=False)
    _live_status: dict[str, Any] = field(
        default_factory=lambda: {"running": False, "failures": 0}, repr=False
    )

    @property
    def openie_model(self) -> str:
        return f"{self.extractor}|{OPENIE_VERSION}"

    @property
    def embeddings_only(self) -> bool:
        """No OpenIE and no graph walk: passages are ranked by their dense score alone."""
        return not self.extractor

    def disclosable(self, hit: Hit) -> bool:
        """Only passages at or below the disclosure ceiling are sent to the models."""
        return (
            is_passage(hit)
            and int(hit.sensitivity) <= self.max_disclosed_sensitivity
            and hit.metadata.get("embedding_partition") != "none"
        )

    @property
    def passage_graph(self) -> PassageGraph:
        if not hasattr(self, "_passage_graph_obj") or self._passage_graph_obj is None:
            self._passage_graph_obj = PassageGraph(self)
        return self._passage_graph_obj

    def incremental_add_passage(self, passage: PassageRecord) -> None:
        """Incrementally update or invalidate cache for newly added passage."""
        with self._cache_lock:
            self._cache = None
        if hasattr(self, "_passage_graph_obj") and self._passage_graph_obj is not None:
            self._passage_graph_obj.add_passage(passage)

    def invalidate_for_mutation(self, tenant_id: str, branch: str) -> None:
        """Invalidate cache on retractions/erasures/policy updates."""
        with self._cache_lock:
            self._cache = None
        if hasattr(self, "_passage_graph_obj") and self._passage_graph_obj is not None:
            self._passage_graph_obj.invalidate_for_mutation(tenant_id, branch)

    # -- indexing (write path) --------------------------------------------------------------

    def index(
        self,
        scope: str,
        passages: Sequence[Hit],
        embedder: Any,
        *,
        workers: int = 8,
        batch_size: int = 64,
        progress: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Extract triples for, and embed, every disclosable passage not yet indexed."""
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError("passage indexing batch_size must be a positive integer")
        if self.store.read_only:
            raise ValueError("the passage index is open read-only")
        if self.chat is None and not self.embeddings_only:
            raise ValueError("indexing passages needs a chat model for OpenIE")
        embedder = self.embedder or embedder
        _require_semantic(embedder)
        started = time.perf_counter()
        texts: dict[str, str] = {}
        withheld = 0
        for hit in passages:
            # Keyed by evidence CID: content-addressed, and exactly what erasure names.
            if hit.id in self._erased:
                continue
            if self.disclosable(hit):
                texts.setdefault(hit.id, hit.text)
            else:
                withheld += 1
        model = self.openie_model
        # Derivatives are keyed by the text, so a passage already indexed for another tenant (or
        # under another source identity) is neither extracted nor embedded again.
        shas = {cid: text_sha(text) for cid, text in texts.items()}
        cids_by_sha: dict[str, list[str]] = defaultdict(list)
        for cid, sha in shas.items():
            cids_by_sha[sha].append(cid)
        registered = self.store.register(scope, shas)
        extracted = (
            {} if self.embeddings_only else self.store.openie(scope, model, texts)
        )
        todo = (
            []
            if self.embeddings_only
            else list(
                {
                    shas[cid]: text
                    for cid, text in texts.items()
                    if cid not in extracted
                }.items()
            )
        )
        failures: list[str] = []
        chat = self.chat

        def extract(item: tuple[str, str]) -> tuple[str, list[list[str]]]:
            sha, text = item
            return sha, clean_triples(
                chat.json(OPENIE_PROMPT.replace("{passage}", text)).get("triples")
            )

        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = [pool.submit(extract, item) for item in todo]
            for done, future in enumerate(as_completed(futures), 1):
                try:
                    sha, triples = future.result()
                except Exception as exc:  # noqa: BLE001 - one bad answer must not stop the batch
                    failures.append(f"{type(exc).__name__}: {str(exc)[:160]}")
                    continue
                self.store.put_openie(sha, model, triples)
                for cid in cids_by_sha[sha]:
                    extracted[cid] = triples
                if progress is not None and (done % 100 == 0 or done == len(futures)):
                    progress(
                        f"openie {done}/{len(futures)} ({time.perf_counter() - started:.0f}s)"
                    )
        kinds: dict[str, dict[str, str]] = {
            "passage": {shas[cid]: text for cid, text in texts.items()},
            "fact": {},
            "entity": {},
        }
        for triples in extracted.values():
            for subject, predicate, obj in triples:
                fact = fact_text(subject, predicate, obj)
                kinds["fact"][text_sha(fact)] = fact
                for phrase in (phrase_key(subject), phrase_key(obj)):
                    kinds["entity"][text_sha(phrase)] = phrase
        embed_model = _embedding_model_key(embedder)
        embedded: dict[str, int] = {}
        for kind, items in kinds.items():
            if kind == "passage":
                present = {
                    shas[cid]
                    for cid in self.store.vectors(scope, kind, embed_model, texts)
                }
            else:
                present = set(self.store.vectors(scope, kind, embed_model, items))
            missing = [(sha, text) for sha, text in items.items() if sha not in present]
            chunks = list(_chunks(missing, batch_size))
            # Several batches in flight keep a server's parallel slots busy; map keeps the order.
            with ThreadPoolExecutor(max_workers=max(1, min(workers, 4))) as pool:
                batches = pool.map(
                    lambda chunk: _embed(embedder, [text for _sha, text in chunk]),
                    chunks,
                )
                for number, (chunk, vectors) in enumerate(zip(chunks, batches), 1):
                    self.store.put_vectors(
                        kind,
                        embed_model,
                        [(sha, vec) for (sha, _t), vec in zip(chunk, vectors)],
                    )
                    if progress is not None and number % 20 == 0:
                        progress(f"embed {kind} {number * batch_size}/{len(missing)}")
            embedded[kind] = len(missing)
        raced = self._erased.intersection(texts)
        if raced:
            # Forgotten while this run was extracting it: drop what the run wrote back.
            self.store.purge(scope, raced)
        if registered or len(todo) > len(failures) or any(embedded.values()) or raced:
            # Only a run that changed what the scope's graph reads makes its graphs stale.
            with self._cache_lock:
                self._generations[scope] = self._generations.get(scope, 0) + 1
        return {
            "scope": scope,
            "passages": len(texts),
            "withheld_above_disclosure_ceiling": withheld,
            "openie_new": len(todo) - len(failures),
            "openie_failures": len(failures),
            "failure_samples": failures[:5],
            "embedded": embedded,
            "facts": len(kinds["fact"]),
            "entities": len(kinds["entity"]),
            "openie_model": model,
            "embedding_model": embed_model,
            "seconds": round(time.perf_counter() - started, 3),
        }

    def purge(self, scope: str, passage_cids: Iterable[str]) -> dict[str, int]:
        passage_cids = list(passage_cids)
        self._erased.update(passage_cids)
        with self._cache_lock:
            self._cache = None
        if self.store.read_only:
            return {"passages": 0, "derived_vectors": 0}
        return self.store.purge(scope, passage_cids)

    # -- live indexing (a long-running server) ----------------------------------------------

    def schedule(
        self, scope: str, collect: Callable[[], Sequence[Hit]], embedder: Any,
        owner: str | None = None,
    ) -> bool:
        """Index ``scope`` soon, in a background thread; returns at once.

        ``collect`` returns the passages a reader of the scope may see. Calls within the
        debounce window coalesce into one run, and a run only extracts and embeds what is
        new. A model that is down costs nothing here: the run fails, is recorded in
        :meth:`health`, and the next capture (or ``index-passages``) catches up. Until a
        passage is indexed, search still finds it by BM25.
        """
        if (
            not self.live_index
            or self.store.read_only
            or (self.chat is None and not self.embeddings_only)
        ):
            return False
        with self._live_lock:
            # One job per reader: owners' first-person passages differ within a scope.
            self._live_jobs[(scope, owner)] = (collect, embedder)
            if self._live_worker is None or not self._live_worker.is_alive():
                self._live_worker = threading.Thread(
                    target=self._live_loop, name="passage-index", daemon=True
                )
                self._live_worker.start()
            self._live_wake.set()
        return True

    def _live_loop(self) -> None:
        while True:
            self._live_wake.wait()
            time.sleep(self.live_debounce_seconds)
            with self._live_lock:
                jobs = dict(self._live_jobs)
                self._live_jobs.clear()
                self._live_wake.clear()
                self._live_status["running"] = True
            for (scope, _owner), (collect, embedder) in jobs.items():
                try:
                    report = self.index(scope, collect(), embedder, workers=4)
                    summary = {
                        key: report[key]
                        for key in (
                            "passages",
                            "openie_new",
                            "openie_failures",
                            "embedded",
                            "seconds",
                        )
                    }
                    with self._live_lock:
                        self._live_status.update(
                            last_report=summary,
                            last_error=None,
                            last_indexed_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                        )
                except Exception as exc:  # noqa: BLE001 - a model that is down must not stop the worker
                    with self._live_lock:
                        self._live_status["last_error"] = (
                            f"{type(exc).__name__}: {str(exc)[:200]}"
                        )
                        self._live_status["failures"] += 1
            with self._live_lock:
                self._live_status["running"] = False

    def wait_idle(self, timeout: float = 60.0) -> bool:
        """Block until no live run is pending or running (tests, shutdown); False on timeout."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._live_lock:
                idle = (
                    not self._live_jobs
                    and not self._live_wake.is_set()
                    and not self._live_status["running"]
                )
            if idle:
                return True
            time.sleep(0.05)
        return False

    def health(self) -> dict[str, Any]:
        """What a health check reports: the models it is set up with and how live indexing goes."""
        with self._live_lock:
            status = dict(self._live_status)
            pending = len(self._live_jobs)
        return {
            "configured": True,
            "index": str(self.store.path),
            "extractor": self.extractor,
            "chat_url": getattr(self.chat, "url", None),
            "embedding_model": getattr(self.embedder, "model", None),
            "rerank_top": self.rerank_top,
            "rerank_model": getattr(self.rerank_chat or self.chat, "model", None),
            "second_hop": self.second_hop,
            "live_index": self.live_index,
            "pending_scopes": pending,
            **status,
        }

    # -- graph (read path) ------------------------------------------------------------------

    def _graph(self, scope: str, passages: Sequence[Hit], embedder: Any) -> _Graph:
        import numpy as np

        # A CID survives role-dependent redaction and disclosure-policy changes. Bind
        # cached graphs and persisted derivatives to exactly what this caller may see.
        passage_ids = tuple(hit.id for hit in passages)
        readable = tuple(
            (hit.id, text_sha(hit.text), self.disclosable(hit)) for hit in passages
        )
        with self._cache_lock:
            key = (
                scope,
                self.openie_model,
                _embedding_model_key(embedder),
                self._generations.get(scope, 0),
                readable,
            )
            if self._cache is None:
                self._cache = OrderedDict()
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                return cached
            started = time.perf_counter()
            dims = int(embedder.dims)
            embed_model = _embedding_model_key(embedder)
            shas = [cid if allowed else "" for cid, _sha, allowed in readable]
            expected_text_shas = {cid: sha for cid, sha, allowed in readable if allowed}
            triples_by_sha = self.store.openie(
                scope,
                self.openie_model,
                expected_text_shas,
                expected_text_shas=expected_text_shas,
            )
            entities: dict[str, int] = {}
            facts: dict[tuple[str, str, str], int] = {}
            fact_entities: list[tuple[int, ...]] = []
            entity_passages: list[set[int]] = []
            entity_edges: Counter[tuple[int, int]] = Counter()
            passage_edges: set[tuple[int, int]] = set()
            for row, sha in enumerate(shas):
                for subject, predicate, obj in triples_by_sha.get(sha, ()):
                    ends = []
                    for phrase in (phrase_key(subject), phrase_key(obj)):
                        if phrase not in entities:
                            entities[phrase] = len(entities)
                            entity_passages.append(set())
                        ends.append(entities[phrase])
                    fact = (
                        phrase_key(subject),
                        " ".join(predicate.lower().split()),
                        phrase_key(obj),
                    )
                    if fact not in facts:
                        facts[fact] = len(facts)
                        fact_entities.append(tuple(dict.fromkeys(ends)))
                    for end in ends:
                        entity_passages[end].add(row)
                        passage_edges.add((row, end))
                    if ends[0] != ends[1]:
                        entity_edges[(min(ends), max(ends))] += 1
            n_passages, n_entities = len(passages), len(entities)
            entity_list = list(entities)
            fact_list = list(facts)
            # Reuse vectors (and synonym lists) from the largest cached graph of this scope, so a
            # rebuild after one capture reads and compares only what is new. purge() empties the
            # cache, so nothing erased is reused.
            base_id = (scope, self.openie_model, embed_model)
            base = max(
                (g for g in self._cache.values() if g.base_id == base_id),
                key=lambda g: g.n_passages,
                default=None,
            )
            # Passage rows only on the same (cid, text, readable): the disclosure binding above.
            passage_keys = [(cid, sha) if allowed else None for cid, sha, allowed in readable]
            fact_shas = [text_sha(fact_text(*fact)) for fact in fact_list]
            entity_shas = [text_sha(phrase) for phrase in entity_list]
            empty = np.zeros(0, dtype=np.int64)
            p_here = p_there = e_here = e_there = f_here = f_there = empty
            if base is not None:
                p_here, p_there = _reusable(
                    np, base.passage_vectors, base.passage_rows, passage_keys
                )
                e_here, e_there = _reusable(
                    np, base.entity_vectors, base.entity_rows, entity_list
                )
                f_here, f_there = _reusable(np, base.fact_vectors, base.fact_rows, fact_list)
            skip = set(p_here.tolist())
            passage_vectors = _matrix(
                np,
                self.store.vectors(
                    scope,
                    "passage",
                    embed_model,
                    [
                        cid
                        for row, (cid, _sha, allowed) in enumerate(readable)
                        if allowed and row not in skip
                    ],
                    expected_text_shas=expected_text_shas,
                ),
                shas,
                dims,
            )
            reused_entities = set(e_here.tolist())
            entity_vectors = _matrix(
                np,
                self.store.vectors(
                    scope,
                    "entity",
                    embed_model,
                    [s for row, s in enumerate(entity_shas) if row not in reused_entities],
                ),
                entity_shas,
                dims,
            )
            skip = set(f_here.tolist())
            fact_vectors = _matrix(
                np,
                self.store.vectors(
                    scope,
                    "fact",
                    embed_model,
                    [s for row, s in enumerate(fact_shas) if row not in skip],
                ),
                fact_shas,
                dims,
            )
            if base is not None:
                passage_vectors[p_here] = base.passage_vectors[p_there]
                entity_vectors[e_here] = base.entity_vectors[e_there]
                fact_vectors[f_here] = base.fact_vectors[f_there]
            # Above-threshold neighbours: carried over among reused entities, computed (new x
            # all, in the same blocks as a full build) only for the rest.
            neighbours: dict[int, dict[int, float]] = defaultdict(dict)
            if base is not None:
                for row in reused_entities:
                    for phrase, sim in base.synonyms.get(entity_list[row], {}).items():
                        other = entities.get(phrase)
                        if other is not None and other in reused_entities:
                            neighbours[row][other] = sim
            fresh = [row for row in range(n_entities) if row not in reused_entities]
            for start in range(0, len(fresh), 1024):
                block = fresh[start : start + 1024]
                sims = entity_vectors[block] @ entity_vectors.T
                sims[np.arange(len(block)), block] = -1.0
                # Row-max prefilter: nonzero over the few rows with any synonym, not the block.
                hot = np.flatnonzero(sims.max(axis=1) >= self.synonym_threshold)
                hot_rows, cols = np.nonzero(sims[hot] >= self.synonym_threshold)
                for r, c in zip(hot[hot_rows].tolist(), cols.tolist()):
                    sim = float(sims[r, c])
                    neighbours[block[r]][c] = sim
                    if c in reused_entities:
                        neighbours[c][block[r]] = sim
            synonym: set[tuple[int, int]] = set()
            synonym_weight: dict[tuple[int, int], float] = {}
            for r in sorted(neighbours):
                near = neighbours[r]
                cols_of_row = sorted(near)
                if len(cols_of_row) > self.synonym_top_k:
                    cols_of_row = sorted(cols_of_row, key=lambda c: -near[c])[
                        : self.synonym_top_k
                    ]
                for c in cols_of_row:
                    pair = (min(r, c), max(r, c))
                    if pair not in synonym:
                        synonym.add(pair)
                        synonym_weight[pair] = near[c]
            src: list[int] = []
            dst: list[int] = []
            weight: list[float] = []

            def link(a: int, b: int, w: float) -> None:
                src.extend((a, b))
                dst.extend((b, a))
                weight.extend((w, w))

            for row, end in passage_edges:
                link(row, n_passages + end, 1.0)
            for (a, b), count in entity_edges.items():
                link(n_passages + a, n_passages + b, float(count))
            for pair in synonym:
                link(n_passages + pair[0], n_passages + pair[1], synonym_weight[pair])

            # Temporal-proximity and causal/supersession edges strictly among
            # already-authorized disclosable passages (never touching denied rows).
            row_by_cid: dict[str, int] = {}
            timed_rows: list[tuple[float, int, str | None]] = []
            for row, (hit, (_cid, _sha, allowed)) in enumerate(
                zip(passages, readable, strict=True)
            ):
                if not allowed:
                    continue
                if hit.id:
                    row_by_cid[hit.id] = row
                meta = hit.metadata if isinstance(hit.metadata, dict) else {}
                raw_ts = (
                    meta.get("mentioned_at")
                    or meta.get("_candidate_created_at")
                    or meta.get("created_at")
                    or meta.get("event_start")
                )
                dt_val = None
                if raw_ts is not None:
                    try:
                        dt_val = raw_ts if isinstance(raw_ts, datetime) else parse_dt(raw_ts)
                    except (ValueError, TypeError, OverflowError):
                        dt_val = None
                if dt_val is not None:
                    if dt_val.tzinfo is None:
                        dt_val = dt_val.replace(tzinfo=timezone.utc)
                    sess_val = meta.get("session_id")
                    timed_rows.append(
                        (
                            dt_val.timestamp(),
                            row,
                            str(sess_val) if sess_val else None,
                        )
                    )

            temporal_pairs: set[tuple[int, int]] = set()
            if len(timed_rows) >= 2:
                timed_rows.sort(key=lambda item: (item[0], item[1]))
                last_row_by_session: dict[str, int] = {}
                for pos, (ts_a, row_a, sess_a) in enumerate(timed_rows):
                    if sess_a is not None:
                        prev_sess_row = last_row_by_session.get(sess_a)
                        if prev_sess_row is not None and prev_sess_row != row_a:
                            pair = (
                                min(prev_sess_row, row_a),
                                max(prev_sess_row, row_a),
                            )
                            if pair not in temporal_pairs:
                                temporal_pairs.add(pair)
                                link(pair[0], pair[1], 0.40)
                        last_row_by_session[sess_a] = row_a
                    for nxt in range(pos + 1, min(pos + 4, len(timed_rows))):
                        ts_b, row_b, _ = timed_rows[nxt]
                        dt_hours = (ts_b - ts_a) / 3600.0
                        if dt_hours > 24.0:
                            break
                        if row_a == row_b:
                            continue
                        pair = (min(row_a, row_b), max(row_a, row_b))
                        if pair not in temporal_pairs:
                            temporal_pairs.add(pair)
                            w_temp = 0.35 / (1.0 + max(0.0, dt_hours) / 4.0)
                            link(pair[0], pair[1], w_temp)

            causal_pairs: set[tuple[int, int]] = set()
            _CAUSAL_META_KEYS = (
                "supersedes",
                "superseded_by",
                "derived_from",
                "parent_cid",
                "caused_by",
                "follows_cid",
                "reply_to",
                "source_evidence_cids",
            )
            for row, (hit, (_cid, _sha, allowed)) in enumerate(
                zip(passages, readable, strict=True)
            ):
                if not allowed:
                    continue
                meta = hit.metadata if isinstance(hit.metadata, dict) else {}
                ref_cids: list[str] = []
                for mkey in _CAUSAL_META_KEYS:
                    val = meta.get(mkey)
                    if isinstance(val, str) and val:
                        ref_cids.append(val)
                    elif isinstance(val, (list, tuple)):
                        ref_cids.extend(str(v) for v in val if v)
                for target_cid in ref_cids:
                    other = row_by_cid.get(target_cid)
                    if other is not None and other != row:
                        pair = (min(row, other), max(row, other))
                        if pair not in causal_pairs:
                            causal_pairs.add(pair)
                            link(pair[0], pair[1], 0.85)

            _CAUSAL_PREDICATE_MARKERS = (
                "switch",
                "migrat",
                "move",
                "replac",
                "updat",
                "chang",
                "caus",
                "led to",
                "result",
                "because",
                "fix",
                "resolv",
                "supersed",
            )
            causal_entity_rows: dict[int, list[int]] = defaultdict(list)
            for row, sha in enumerate(shas):
                if not sha:
                    continue
                for subject, predicate, obj in triples_by_sha.get(sha, ()):
                    pred_l = predicate.lower()
                    if any(marker in pred_l for marker in _CAUSAL_PREDICATE_MARKERS):
                        for phrase in (phrase_key(subject), phrase_key(obj)):
                            ent_id = entities.get(phrase)
                            if ent_id is not None:
                                causal_entity_rows[ent_id].append(row)
            row_ts_map = {r: ts for ts, r, _ in timed_rows}
            for ent_rows in causal_entity_rows.values():
                unique_rows = sorted(
                    set(ent_rows), key=lambda r: (row_ts_map.get(r, float(r)), r)
                )
                for idx_r in range(len(unique_rows) - 1):
                    r_a = unique_rows[idx_r]
                    for r_b in unique_rows[idx_r + 1 : min(idx_r + 4, len(unique_rows))]:
                        pair = (min(r_a, r_b), max(r_a, r_b))
                        if pair not in causal_pairs:
                            causal_pairs.add(pair)
                            link(pair[0], pair[1], 0.60)

            size = n_passages + n_entities
            src_a = np.asarray(src, dtype=np.int64)
            dst_a = np.asarray(dst, dtype=np.int64)
            weight_a = np.asarray(weight, dtype=np.float64)
            out = (
                np.bincount(src_a, weights=weight_a, minlength=size)
                if size
                else np.zeros(0)
            )
            transition = weight_a / out[src_a] if len(src_a) else weight_a
            graph = _Graph(
                passage_ids=passage_ids,
                n_passages=n_passages,
                fact_entities=fact_entities,
                facts=fact_list,
                entity_passages=[len(rows_of) for rows_of in entity_passages],
                passage_vectors=passage_vectors,
                indexed=np.any(passage_vectors != 0, axis=1),
                fact_vectors=fact_vectors,
                src=src_a,
                dst=dst_a,
                transition=transition,
                dangling=out == 0,
                size=size,
                stats={
                    "passages": n_passages,
                    "indexed_passages": sum(1 for sha in shas if sha in triples_by_sha),
                    "entities": n_entities,
                    "facts": len(fact_list),
                    "synonym_edges": len(synonym),
                    "temporal_edges": len(temporal_pairs),
                    "causal_edges": len(causal_pairs),
                    "reused_vectors": len(p_here) + len(e_here) + len(f_here),
                    "fresh_entities": len(fresh),
                    "build_seconds": round(time.perf_counter() - started, 3),
                },
                base_id=base_id,
                passage_rows={
                    (cid, sha): row
                    for row, (cid, sha, allowed) in enumerate(readable)
                    if allowed
                },
                entity_rows=entities,
                entity_vectors=entity_vectors,
                fact_rows=facts,
                synonyms={
                    entity_list[r]: {entity_list[c]: sim for c, sim in near.items()}
                    for r, near in neighbours.items()
                },
            )
            # An older generation of this scope can never be hit again; it only stays as a reuse
            # base while it is larger than this graph (else up to 4 full graphs would sit in RAM).
            for old_key in [
                k
                for k, g in self._cache.items()
                if k[0] == scope and k[3] < key[3] and g.n_passages <= n_passages
            ]:
                del self._cache[old_key]
            self._cache[key] = graph
            while len(self._cache) > max(1, self._cache_size):
                self._cache.popitem(last=False)
            return graph

    def _ppr(self, graph: _Graph, reset: Any) -> Any:
        import numpy as np

        x = reset
        for _ in range(100):
            moved = np.bincount(
                graph.dst, weights=x[graph.src] * graph.transition, minlength=graph.size
            )
            moved += x[graph.dangling].sum() * reset
            nxt = (1.0 - self.damping) * reset + self.damping * moved
            if np.abs(nxt - x).sum() < 1e-10:
                return nxt
            x = nxt
        return x

    def _rerank(self, question: str, head: Sequence[Hit]) -> list[int]:
        """Positions in ``head`` the chat model picked, most useful first; [] on any failure."""
        chat = self.rerank_chat or self.chat
        share = max(160, min(600, int(self.rerank_chars) // max(len(head), 1)))
        listed = "\n".join(
            f"[{n}] {' '.join(hit.text.split())[:share]}"
            for n, hit in enumerate(head, 1)
        )
        prompt = RERANK_PROMPT.replace("{question}", question).replace(
            "{passages}", listed
        )
        try:
            picked = chat.json(prompt).get("passages") if chat else None
        except (ValueError, OSError):
            return []
        chosen: list[int] = []
        for value in picked if isinstance(picked, list) else []:
            if (
                isinstance(value, int)
                and not isinstance(value, bool)
                and 1 <= value <= len(head)
            ):
                if value - 1 not in chosen:
                    chosen.append(value - 1)
        return chosen

    def _recognize(
        self, question: str, graph: _Graph, ranked_facts: list[int]
    ) -> list[int]:
        if self.chat is None or not ranked_facts:
            return ranked_facts
        listed = [list(graph.facts[index]) for index in ranked_facts]
        prompt = RECOGNITION_PROMPT.replace("{question}", question).replace(
            "{facts}",
            "\n".join(json.dumps(fact, ensure_ascii=False) for fact in listed),
        )
        try:
            chosen = clean_triples(self.chat.json(prompt).get("facts"))
        except (ValueError, OSError):
            return ranked_facts
        keys = {
            (phrase_key(s), " ".join(p.lower().split()), phrase_key(o))
            for s, p, o in chosen
        }
        return [index for index in ranked_facts if graph.facts[index] in keys]

    def prepare(
        self, queries: Sequence[str], embedder: Any, *, batch_size: int = 64
    ) -> None:
        """Embed a batch of queries up front (in memory, this process only).

        A batch evaluation that also calls the chat model per query would otherwise make a
        small GPU swap the embedding and chat models on every question.
        """
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError("query preparation batch_size must be a positive integer")
        embedder = self.embedder or embedder
        texts = [
            text
            for text in dict.fromkeys(
                self.query_template.format(task=task, query=query)
                for query in queries
                for task in (
                    (self.passage_task,)
                    if self.embeddings_only
                    else (FACT_TASK, self.passage_task)
                )
            )
            if text not in self._query_vectors
        ]
        for chunk in _chunks(texts, batch_size):
            for text, vector in zip(chunk, _embed(embedder, list(chunk))):
                self._query_vectors[text] = vector

    def _query_vector(self, task: str, query: str, embedder: Any) -> Any:
        text = self.query_template.format(task=task, query=query)
        vector = self._query_vectors.get(text)
        if vector is not None:
            return vector
        if hasattr(embedder, "timeout_seconds") and hasattr(
            embedder, "__dataclass_fields__"
        ):
            embedder = replace(
                embedder,
                timeout_seconds=min(
                    float(embedder.timeout_seconds), self.query_timeout_seconds
                ),
            )
        return _embed(embedder, [text])[0]

    def _walk(
        self, graph: _Graph, query: str, embedder: Any
    ) -> tuple[Any, dict[str, Any]]:
        """HippoRAG 2 scores of every graph passage for one query: fact-seeded PPR, else dense."""
        import numpy as np

        # An index without facts has nothing to link: one query embedding, not two.
        query_fact = (
            np.asarray(self._query_vector(FACT_TASK, query, embedder), dtype=np.float32)
            if len(graph.facts)
            else None
        )
        query_passage = np.asarray(
            self._query_vector(self.passage_task, query, embedder), dtype=np.float32
        )
        dense = graph.passage_vectors @ query_passage
        if graph.indexed.any():
            dense = np.where(graph.indexed, dense, float(dense[graph.indexed].min()))
        explain: dict[str, Any] = {}
        scores = dense.astype(np.float64)
        linked: list[int] = []
        if len(graph.facts):
            fact_scores = graph.fact_vectors @ query_fact
            ranked_facts = [int(i) for i in np.argsort(-fact_scores)[: self.link_top_k]]
            linked = (
                self._recognize(query, graph, ranked_facts)
                if self.recognition_filter
                else ranked_facts
            )
            explain["candidate_facts"] = [list(graph.facts[i]) for i in ranked_facts]
            explain["linked_facts"] = [list(graph.facts[i]) for i in linked]
            if linked:
                low, high = float(fact_scores.min()), float(fact_scores.max())
                spread = (high - low) or 1.0
                entity_weight = np.zeros(graph.size - graph.n_passages)
                occurrences = np.zeros(graph.size - graph.n_passages)
                for index in linked:
                    normalized = (float(fact_scores[index]) - low) / spread
                    for entity in graph.fact_entities[index]:
                        entity_weight[entity] += normalized / max(
                            graph.entity_passages[entity], 1
                        )
                        occurrences[entity] += 1
                seen = occurrences > 0
                entity_weight[seen] /= occurrences[seen]
                d_low, d_high = float(dense.min()), float(dense.max())
                passage_weight = (
                    (dense - d_low)
                    / ((d_high - d_low) or 1.0)
                    * self.passage_node_weight
                )
                reset = np.concatenate(
                    [passage_weight.astype(np.float64), entity_weight]
                )
                if reset.sum() > 0:
                    reset /= reset.sum()
                    scores = self._ppr(graph, reset)[: graph.n_passages]
                    if self.dense_mix > 0:
                        p_low, p_high = float(scores.min()), float(scores.max())
                        scores = (scores - p_low) / (
                            (p_high - p_low) or 1.0
                        ) + self.dense_mix * (
                            (dense - d_low) / ((d_high - d_low) or 1.0)
                        )
        explain["route"] = "ppr" if linked else "dense"
        return scores, explain

    @staticmethod
    def _order(graph: _Graph, scores: Any) -> list[int]:
        import numpy as np

        return [
            i for i in np.argsort(-scores, kind="stable").tolist() if graph.indexed[i]
        ]

    def _follow_up(self, question: str, head: Sequence[Hit]) -> str | None:
        """The chat model's search for the missing step of a two-step question; None if none."""
        chat = self.rerank_chat or self.chat
        if chat is None or not head:
            return None
        listed = "\n".join(
            f"[{n}] {' '.join(hit.text.split())[:500]}" for n, hit in enumerate(head, 1)
        )
        prompt = SECOND_HOP_PROMPT.replace("{question}", question).replace(
            "{passages}", listed
        )
        try:
            value = chat.json(prompt).get("query")
        except (ValueError, OSError):
            return None
        if not isinstance(value, str):
            return None
        return " ".join(value.split())[:300] or None

    def _second_hop(
        self,
        query: str,
        graph: _Graph,
        passages: Sequence[Hit],
        ranked: list[int],
        embedder: Any,
    ) -> tuple[list[int], dict[int, float] | None, dict[str, Any]]:
        """The first-hop order fused (reciprocal rank) with a walk from the follow-up search."""
        follow = self._follow_up(
            query, [passages[i] for i in ranked[: self.second_hop_top]]
        )
        explain: dict[str, Any] = {"query": follow, "applied": False}
        if not follow or follow.casefold() == query.casefold():
            return ranked, None, explain
        try:
            scores, walked = self._walk(graph, follow, embedder)
        except (ValueError, OSError) as exc:
            explain["error"] = f"{type(exc).__name__}: {exc}"[:200]
            return ranked, None, explain
        explain.update(
            applied=True,
            route=walked["route"],
            linked_facts=walked.get("linked_facts", []),
        )
        fused: dict[int, float] = {}
        for order, weight in (
            (ranked, 1.0),
            (self._order(graph, scores), self.second_hop_weight),
        ):
            for position, i in enumerate(order, 1):
                fused[i] = fused.get(i, 0.0) + weight / (
                    self.second_hop_rrf_k + position
                )
        return sorted(fused, key=lambda i: -fused[i]), fused, explain

    def rank(
        self, query: str, passages: Sequence[Hit], embedder: Any, k: int
    ) -> tuple[list[Hit], dict[str, Any]]:
        """The caller's passages in HippoRAG 2 order, best first, at most ``k``."""
        import numpy as np

        embedder = self.embedder or embedder
        _require_semantic(embedder)
        if not passages:
            return [], {"applied": False, "reason": "no_passages"}
        started = time.perf_counter()
        graph = self._graph(passages[0].tenant_id, passages, embedder)
        explain: dict[str, Any] = {"applied": True, "graph": graph.stats}
        scores, walked = self._walk(graph, query, embedder)
        explain.update(walked)
        ranked = self._order(graph, scores)
        final = {i: float(scores[i]) for i in ranked}
        # An embeddings-only index hands back cosines: one scale for every question, so a
        # caller can tell a strong match from the best of a bad lot.
        cosine = self.embeddings_only and bool(ranked)
        transformed_scale: str | None = None
        if cosine:
            explain["score_scale"] = "cosine"
            explain["top_score"] = round(final[ranked[0]], 4)
        reranker = self.rerank_chat or self.chat
        if self.second_hop and reranker is not None and ranked:
            ranked, fused, explain["second_hop"] = self._second_hop(
                query, graph, passages, ranked, embedder
            )
            if fused is not None:
                final = fused
                cosine = False
                transformed_scale = "rrf"
        if self.rerank_top > 0 and reranker is not None and ranked:
            head = ranked[: self.rerank_top]
            chosen = self._rerank(query, [passages[i] for i in head])
            if chosen:
                first = [head[j] for j in chosen]
                taken = set(first)
                ranked = first + [i for i in ranked if i not in taken]
                final = {i: 1.0 / (1 + position) for position, i in enumerate(ranked)}
                cosine = False
                transformed_scale = "reciprocal_rank"
            explain["reranked"] = len(chosen)
        unindexed = np.flatnonzero(~graph.indexed).tolist()
        if unindexed:
            # Reciprocal-rank merge with BM25 over the passages the graph cannot see.
            lexical = PassageIndex(tuple(passages[i].text for i in unindexed)).scores(
                query
            )
            others = [unindexed[j] for j in sorted(lexical, key=lambda j: -lexical[j])]
            fused = {i: 1.0 / (60 + rank) for rank, i in enumerate(ranked, 1)}
            for rank, i in enumerate(others, 1):
                fused[i] = 1.0 / (60 + rank)
            if cosine:
                # Stay on the cosine scale: a passage not embedded yet takes the score of the
                # embedded passage it shares a rank with.
                for rank, i in enumerate(others, 1):
                    final[i] = final[ranked[min(rank, len(ranked)) - 1]]
            else:
                final = fused
                transformed_scale = "rrf"
            ranked = sorted(fused, key=lambda i: -fused[i])
            explain["unindexed_passages"] = len(unindexed)
        if transformed_scale is not None:
            # Rank scores are not semantic confidence. Keep the first-pass cosine
            # diagnostic separate so the pipeline cannot certify a new winner
            # using the original winner's score.
            if "top_score" in explain:
                explain["first_pass_cosine_top_score"] = explain.pop("top_score")
            explain["score_scale"] = transformed_scale
        explain["seconds"] = round(time.perf_counter() - started, 4)
        hits = [
            replace(
                passages[i],
                score=final[i],
                channel="passage_graph",
                metadata=dict(passages[i].metadata),
            )
            for i in ranked[: max(k, 0)]
        ]
        return hits, explain


def retrieve_passages(
    ops: Any,
    query: str,
    candidates: Sequence[Hit],
    k: int,
    *,
    alpha: float = 0.5,
    beta: float = 0.5,
    granularity: str = "session",
    reference_date: datetime | str | None = None,
) -> list[Hit]:
    """Retrieve and rank passages using multi-granularity score fusion,
    recency decay, and structured calendar delta indexing.
    """
    from mnemosyne.retrieval import retrieve_passages as _retrieve_passages

    return _retrieve_passages(
        ops,
        query,
        candidates,
        k,
        alpha=alpha,
        beta=beta,
        granularity=granularity,
        reference_date=reference_date,
    )
