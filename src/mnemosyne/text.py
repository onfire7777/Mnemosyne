"""Deterministic retrieval primitives with an optional native implementation.

Set ``MNEMOSYNE_PURE=1`` before importing to use Python throughout. Native text
kernels receive ASCII only. Case folding and Latin accent removal can yield
ASCII even for Unicode input, while other scripts keep Python's word boundaries.
"""

from __future__ import annotations

import logging
import math
import os
import re
import unicodedata
from collections import Counter
from collections.abc import Container, Sequence
from functools import lru_cache
from hashlib import blake2b
from operator import mul
from typing import Callable, Iterable, Mapping

from mnemosyne._measurements import finite_vector

try:
    if os.environ.get("MNEMOSYNE_PURE") == "1":
        NATIVE = None
    else:
        import mnemosyne_native as NATIVE  # type: ignore[no-redef]
except ImportError:  # pragma: no cover - environment-dependent
    NATIVE = None

logging.getLogger("mnemosyne.native").info(
    "kernel path: %s",
    "native (mnemosyne_native)" if NATIVE is not None else "pure-python",
)

TOKEN_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_:+./-]*")
# shortcut: kana/han/hangul are one token per character, and Thai/Indic/vocalised-Arabic words
# split at combining signs; upgrade to bigrams or a segmenter if precision matters.
_CJK = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff"
CJK_RUN_RE = re.compile(f"[{_CJK}]+")
# (?=\w) keeps punctuation inside the kana block ("\u30fb") from becoming a token
_UNICODE_TOKEN_RE = re.compile(rf"(?=\w)[{_CJK}]|[^\W{_CJK}](?:[^\W{_CJK}]|[:+./-])*")
_ACCENT_RE = re.compile("(?<=[a-z])[\u0300-\u036f]+")  # Latin only: Cyrillic й is not и


_SUB_TERM_SPLIT_RE = re.compile(r"[-/:]")


_ROLES = {
    **dict.fromkeys(("assistant", "agent", "bot", "ai", "model"), "assistant"),
    **dict.fromkeys(("observer", "observation", "sensor", "monitor"), "observation"),
    "human": "user", "user": "user", "tool": "tool", "system": "system", "developer": "developer",
    "external": "external",
}
_LABEL = r"[^\S\r\n]*(" + "|".join(_ROLES) + r")[^\S\r\n]*:[^\S\r\n]*"
_TURN_LABEL = re.compile(rf"^{_LABEL}(?:{_LABEL})?", re.I | re.M)


def _turn_role(match):
    # Never give an ambiguous nested label ("User: Assistant: …") user authority.
    return "unknown" if match[2] else match[1].lower()


def _role(raw):
    value = str(raw or "user").strip().lower()
    return _ROLES.get(value, value)


def _word_in(word: str, *groups: Container[str]) -> bool:
    """Check vocabularies in order without allocating their union per token."""
    for group in groups:
        if word in group:
            return True
    return False


def _underscore_parts(term: str) -> list[str]:
    """'_' parts of an identifier with a letter: ``api_port`` -> ``api``, ``port``."""
    if "_" not in term or not any("a" <= c <= "z" for c in term):
        return []
    return [c for c in (part.strip("./:+-") for part in term.split("_")) if c]


def _sub_terms(token: str) -> list[str]:
    """Hyphen parts, plus '/' and ':' parts of tokens with a letter (paths, URLs, host:port),
    each followed by its own '_' parts (identifiers), or the token's '_' parts when unsplit.

    Mirrored by Rust ``tokenize::for_each_sub_term``. Letterless tokens ("10:30",
    "12/04/2026", "10_000") and '.' ("v1.2.3", "main.py") never split; neither do camelCase
    humps, which the FTS5 and tsvector candidate indexes cannot split (they must stay a
    superset of the rows BM25 scores). Stored hashing vectors of path/URL/identifier rows
    drift until re-embedded; lexical/BM25 still reach them.
    """
    if ("/" in token or ":" in token) and any("a" <= c <= "z" for c in token):
        parts = _SUB_TERM_SPLIT_RE.split(token)
    elif "-" in token:
        parts = token.split("-")
    else:
        return _underscore_parts(token)
    terms: list[str] = []
    for c in (part.strip("./:+-") for part in parts):
        if c and c != token:
            terms.append(c)
            terms.extend(_underscore_parts(c))
    return terms


_NON_ASCII_WORD = re.compile(r"[^\W\x00-\x7f]")
_NON_ASCII = re.compile(r"[^\x00-\x7f]+")
_TOKEN_MARK = re.compile(r"[\w:+./-]")
_ASCII_PREFIX = re.compile(r"[\x00-\x7F]*")


def _fold(text: str) -> str:
    # Fold case and Latin accents. NFC recomposes everything else.
    return unicodedata.normalize("NFC", _ACCENT_RE.sub("", unicodedata.normalize("NFD", text.casefold())))


def _tokenize_pure(text: str) -> list[str]:
    return _tokens(text, TOKEN_RE) if text.isascii() else _tokens(_fold(text), _UNICODE_TOKEN_RE)


def _tokens(text: str, token_re: re.Pattern[str]) -> list[str]:
    tokens: list[str] = []
    for matched in token_re.findall(text):
        token = matched.lower().strip("./:+-")
        if token:
            tokens.append(token)
            if not token.isalnum():
                tokens.extend(_sub_terms(token))
    return tokens


@lru_cache(maxsize=2048)
def _plain_separator(ch: str) -> bool:
    # Combining marks can interact with an adjacent letter even if the mark
    # by itself produces no token.
    return not ch.isalnum() and not unicodedata.category(ch).startswith("M") and not _TOKEN_MARK.search(_fold(ch))


def _ascii_or_unicode(text: str) -> str:
    """Return equivalent ASCII when possible, otherwise folded Unicode."""
    if text.isascii():
        return text
    # Common punctuation can be replaced in one pass without decomposing
    # and recomposing the whole document.
    if len(text) >= 512 and (project := getattr(NATIVE, "project_separators", None)):
        # Avoid retaining a second, UTF-8 copy on large Unicode strings.
        plain = project(text.encode("utf-8", "surrogatepass"), _plain_separator)
        if plain is not None:
            return plain
    else:
        plain = text
        for _ in range(8):
            ch = plain[_ASCII_PREFIX.match(plain).end()]
            if not _plain_separator(ch):
                break
            plain = plain.replace(ch, " ")
            if plain.isascii():
                return plain
    folded = _fold(text)
    if folded.isascii() or _NON_ASCII_WORD.search(folded):
        return folded
    return _NON_ASCII.sub(" ", folded)


def _project_ascii_separators(text: str) -> str | None:
    value = _ascii_or_unicode(text)
    return value if value.isascii() else None


def tokenize(text: str) -> list[str]:
    if NATIVE is None:
        return _tokenize_pure(text)
    projected = text
    if not text.isascii():
        projected = _ascii_or_unicode(text)
        if not projected.isascii():
            return _tokens(projected, _UNICODE_TOKEN_RE)
    if hasattr(NATIVE, "tokenize_terms"):
        return NATIVE.tokenize_terms(projected)
    # Older wheels expose only raw tokens.
    tokens: list[str] = []
    for token in NATIVE.tokenize(projected):
        tokens.append(token)
        if not token.isalnum():
            tokens.extend(_sub_terms(token))
    return tokens


def facet_tokens(text: str, initials: bytes) -> Iterable[str]:
    if (select := getattr(NATIVE, "facet_terms", None)) and (ascii_text := _project_ascii_separators(text)) is not None:
        return select(ascii_text, initials)
    return (t for t in tokenize(text) if len(t) > 2)


def term_counts(text: str) -> Counter[str]:
    return Counter(tokenize(text))


def plain_float_snapshot(values: list[float]) -> list[float] | None:
    """Copy a vector only if every element of the snapshot is an immutable built-in float."""
    snapshot = values.copy()
    plain = getattr(NATIVE, "plain_floats", None)
    if plain(snapshot) if plain else all(type(v) is float for v in snapshot):
        return snapshot
    return None


def with_query_prefix(text: str, prefix: str) -> str:
    if not prefix:
        return text
    marker = prefix.rstrip()
    if text.startswith(prefix) or (marker and text.startswith(marker)):
        return text
    return f"{prefix}{text}"


def finite_float(value: object, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} values must be numeric")
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number):
        raise ValueError(f"{field} values must be finite")
    return number


def coerce_vector(values: Sequence[object], *, field: str) -> list[float]:
    """Validate the entire provider result, including coordinates beyond the requested width."""
    if not values:
        raise ValueError(f"{field} must contain at least one value")
    if type(values) is list and (snapshot := plain_float_snapshot(values)) is not None and finite_vector(snapshot):
        return snapshot
    return [finite_float(value, field=field) for value in values]


def normalize_vector(vector: Sequence[float], dims: int) -> list[float]:
    """Clip a validated embedding, preserve its direction and pad with positive zeros."""
    if dims <= 0:
        raise ValueError("embedding dimensions must be positive")
    values = vector if len(vector) <= dims else vector[:dims]
    kernel = getattr(NATIVE, "unit_vector", None)
    result = kernel(values) if kernel else None
    if result is None:
        norm = math.sqrt(sum(map(mul, values, values)))
        if not 1e-150 <= norm < math.inf:
            # Squaring finite components can overflow or underflow at the extremes.
            scale = max(map(abs, values), default=0.0)
            if not scale or not math.isfinite(scale):
                raise ValueError("embedding response must contain a non-zero vector")
            values = [value / scale for value in values]
            norm = math.sqrt(sum(map(mul, values, values)))
        result = [value / norm for value in values]
    if len(result) < dims:
        result.extend([0.0] * (dims - len(result)))
    return result


def _lexical_score_pure(query: str, text: str) -> float:
    # Counts via _tokenize_pure (not the dispatching tokenize) so this stays a
    # fully pure oracle for the parity suite even when NATIVE is active.
    q = Counter(_tokenize_pure(query))
    if not q:
        return 0.0
    doc = Counter(_tokenize_pure(text))
    score = 0.0
    doc_len = max(sum(doc.values()), 1)
    for term, q_count in q.items():
        tf = doc.get(term, 0)
        if tf:
            score += (1.0 + math.log(tf)) * q_count
    return score / math.sqrt(doc_len)


def lexical_score(query: str, text: str) -> float:
    if NATIVE is not None:
        q_ascii = _project_ascii_separators(query)
        if q_ascii is not None:
            t_ascii = _project_ascii_separators(text)
            if t_ascii is not None:
                return NATIVE.lexical_score(q_ascii, t_ascii)
    return _lexical_score_pure(query, text)


@lru_cache(maxsize=131_072)
def _document_term_stats(text: str) -> tuple[Counter[str], float]:
    """A document's token counts and sqrt(length), computed once per distinct text."""
    doc = Counter(tokenize(text))
    return doc, math.sqrt(max(sum(doc.values()), 1))


def lexical_scorer(query: str) -> Callable[[str], float]:
    """``lexical_scorer(query)(text) == _lexical_score_pure(query, text)``, bit for bit.

    Scoring one query against many candidates used to re-tokenize every candidate text on
    every query. Here the query is tokenized once and each text's counts are cached; the
    same terms are visited in the same order and the same float operations run in the same
    order, so every score is identical (tests/test_text_fast_paths.py).
    """
    q = Counter(tokenize(query))
    if not q:
        return lambda text: 0.0
    terms = list(q.items())

    def score(text: str) -> float:
        doc, root = _document_term_stats(text)
        total = 0.0
        for term, q_count in terms:
            tf = doc.get(term, 0)
            if tf:
                total += (1.0 + math.log(tf)) * q_count
        return total / root

    return score


def lexical_scan(query: str, texts: list[str]) -> list[float]:
    """``NATIVE.lexical_scan`` for ASCII texts, cached token-stat scorer for non-ASCII."""
    if not texts:
        return []
    score = lexical_scorer(query)
    if NATIVE is None:
        return [score(text) for text in texts]
    q_ascii = _project_ascii_separators(query)
    if q_ascii is None:
        return [score(text) for text in texts]
    # Only dispatch pure-ASCII texts to NATIVE.lexical_scan so non-ASCII texts
    # are not scanned twice; non-ASCII texts use cached _document_term_stats
    # (which itself projects separator-only non-ASCII into NATIVE.tokenize once).
    ascii_indices: list[int] = []
    ascii_texts: list[str] = []
    results = [0.0] * len(texts)
    for idx, text in enumerate(texts):
        if text.isascii():
            ascii_indices.append(idx)
            ascii_texts.append(text)
        else:
            results[idx] = score(text)
    if ascii_texts:
        native_scores = NATIVE.lexical_scan(q_ascii, ascii_texts)
        for idx, val in zip(ascii_indices, native_scores, strict=True):
            results[idx] = val
    return results


_BM25_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "about", "actually", "all", "also", "an", "and", "are", "as", "at", "be", "been", "being",
        "but", "by", "can", "could", "did", "do", "does", "for", "from", "had", "has", "have", "how",
        "i", "in", "into", "is", "it", "its", "just", "me", "more", "most", "my", "not", "now", "of",
        "on", "or", "our", "please", "really", "should", "some", "still", "than", "that", "the",
        "their", "them", "then", "there", "these", "they", "this", "those", "to", "was", "we", "were",
        "what", "when", "where", "which", "who", "why", "will", "with", "would", "you", "your",
    }
)

_BM25_IRREGULAR_STEMS: dict[str, str] = {
    "bought": "buy",
    "built": "build",
    "drove": "driv",
    "driven": "driv",
    "found": "find",
    "gave": "giv",
    "given": "giv",
    "goes": "go",
    "going": "go",
    "went": "go",
    "made": "mak",
    "paid": "pay",
    "ran": "run",
    "said": "say",
    "saw": "see",
    "seen": "see",
    "sent": "send",
    "sold": "sell",
    "spent": "spend",
    "took": "tak",
    "taken": "tak",
    "told": "tell",
    "written": "writ",
    "wrote": "writ",
}

_BM25_STEM_IRREGULARS: dict[str, tuple[str, ...]] = {}
for _irr_word, _irr_stem in _BM25_IRREGULAR_STEMS.items():
    _BM25_STEM_IRREGULARS[_irr_stem] = _BM25_STEM_IRREGULARS.get(_irr_stem, ()) + (_irr_word,)


def truncate_non_ascii_stem(t: str) -> str:
    # shortcut: 5-char truncation stems non-Latin scripts (McNamee & Mayfield 2004); upgrade to per-language Snowball if precision suffers
    return t[:5] if len(t) > 5 and t.isalpha() and not t.isascii() else t


@lru_cache(maxsize=65_536)
def _bm25_stem(token: str) -> str:
    """Conservative, deterministic ASCII suffix stemmer for corpus-IDF BM25."""
    t = token.lower()
    if t in _BM25_IRREGULAR_STEMS:
        return _BM25_IRREGULAR_STEMS[t]
    if not t.isascii():
        return truncate_non_ascii_stem(t)
    if len(t) < 4 or not (t.isascii() and t.isalpha()):
        return t
    if len(t) >= 5 and t.endswith(("ies", "ied")):
        return t[:-3] + "y"
    if len(t) >= 5 and t.endswith("es") and not t.endswith(("aes", "ees")):
        if t.endswith(("ches", "shes", "sses", "xes", "zes", "oes")):
            t = t[:-2]
        else:
            t = t[:-1]
    elif len(t) >= 4 and t.endswith("s") and not t.endswith(("ss", "us", "is", "as", "os")):
        t = t[:-1]
    if len(t) >= 6 and t.endswith("ing"):
        base = t[:-3]
        if len(base) >= 3 and base[-1] == base[-2] and base[-1] not in "lsz":
            base = base[:-1]
        t = base
    elif len(t) >= 5 and t.endswith("ed") and not t.endswith("eed"):
        base = t[:-2]
        if len(base) >= 3 and base[-1] == base[-2] and base[-1] not in "lsz":
            base = base[:-1]
        t = base
    elif len(t) == 4 and t.endswith("oed"):
        t = t[:-1]
    if len(t) >= 4 and t.endswith("e") and not t.endswith(("ee", "ie", "ye")):
        t = t[:-1]
    return t


def bm25_fts_match_clauses(query: str) -> list[str]:
    """FTS5 MATCH clauses forming a recall superset of ``bm25_query_terms(query)``."""
    clauses: list[str] = []
    seen: set[str] = set()
    for stem, _ in bm25_query_terms(query):
        if stem.isascii() and stem.isalpha() and len(stem) >= 3:
            prefix = stem[:-1] if (stem.endswith("y") and len(stem) >= 4) else stem
            clause = f'"{prefix}"*'
            if clause not in seen:
                seen.add(clause)
                clauses.append(clause)
        else:
            clause = f'"{stem}"'
            if clause not in seen:
                seen.add(clause)
                clauses.append(clause)
        for irr in _BM25_STEM_IRREGULARS.get(stem, ()):
            irr_clause = f'"{irr}"'
            if irr_clause not in seen:
                seen.add(irr_clause)
                clauses.append(irr_clause)
    return clauses


def bm25_corpus_avg_doc_len(
    texts: Sequence[str],
    *,
    stats_cache: dict[str, tuple[dict[str, int], int]] | None = None,
) -> float:
    """Average tokenized document length across ``texts`` (uses cached doc stats)."""
    if not texts:
        return 1.0
    total = sum(dl for _, dl in _bm25_stats_for(texts, stats_cache))
    return (total / len(texts)) if total > 0 else 1.0


def _bm25_stats_for(
    texts: Sequence[str], stats_cache: dict[str, tuple[dict[str, int], int]] | None
) -> list[tuple[dict[str, int], int]]:
    """Doc stats from the caller's text-keyed cache (no size cliff), else the global LRU."""
    if stats_cache is None:
        return [_bm25_doc_stats(text) for text in texts]
    out = []
    for text in texts:
        stats = stats_cache.get(text)
        if stats is None:
            stats = stats_cache[text] = _bm25_doc_stats.__wrapped__(text)
        out.append(stats)
    return out


@lru_cache(maxsize=131_072)
def _bm25_doc_stats(text: str, *, folded: bool = False) -> tuple[dict[str, int], int]:
    """Cached stemmed term-frequency map and token length for one document."""
    toks = _tokens(text, _UNICODE_TOKEN_RE) if folded else tokenize(text)
    counts: dict[str, int] = {}
    for tok in toks:
        st = _bm25_stem(tok)
        counts[st] = counts.get(st, 0) + 1
    return counts, len(toks)


def bm25_query_tokens(query: str) -> list[str]:
    """Raw (unstemmed) query tokens with conversational stopwords stripped when content remains."""
    raw = tokenize(query)
    filtered = [tok for tok in raw if tok not in _BM25_STOPWORDS]
    return filtered if filtered else raw


def bm25_query_terms(query: str) -> list[tuple[str, int]]:
    """Ordered stemmed query terms with conversational stopwords stripped when content remains."""
    chosen = bm25_query_tokens(query)
    if not chosen:
        return []
    counts: dict[str, int] = {}
    for tok in chosen:
        st = _bm25_stem(tok)
        counts[st] = counts.get(st, 0) + 1
    return list(counts.items())


def bm25_lexical_scan(
    query: str,
    texts: Sequence[str],
    *,
    k1: float = 1.2,
    b: float = 0.75,
    corpus_size: int | None = None,
    avg_doc_len: float | None = None,
    stats_cache: dict[str, tuple[dict[str, int], int]] | None = None,
) -> list[float]:
    """Corpus-IDF Okapi BM25 over stemmed tokens with conversational stopword filtering.

    Deterministic and backend-identical between LocalMemoryEngine and SqliteEngine.
    """
    n_texts = len(texts)
    if n_texts == 0:
        return []
    q_terms = bm25_query_terms(query)
    if not q_terms:
        return [0.0] * n_texts
    doc_stats = _bm25_stats_for(texts, stats_cache)
    n_corpus = max(int(corpus_size) if corpus_size is not None else n_texts, n_texts, 1)
    if avg_doc_len is not None and avg_doc_len > 0.0:
        avgdl = float(avg_doc_len)
    else:
        total_len = sum(dl for _, dl in doc_stats)
        avgdl = (total_len / n_texts) if total_len > 0 else 1.0

    k1_plus_1 = k1 + 1.0
    one_minus_b = 1.0 - b
    term_idfs: list[tuple[str, float]] = []
    for term, q_tf in q_terms:
        df = 0
        for counts, _ in doc_stats:
            if term in counts:
                df += 1
        if df == 0:
            continue
        idf = math.log(1.0 + (n_corpus - df + 0.5) / (df + 0.5))
        term_idfs.append((term, idf * float(q_tf)))
    if not term_idfs:
        return [0.0] * n_texts

    scores = [0.0] * n_texts
    for idx, (counts, dl) in enumerate(doc_stats):
        if dl == 0:
            continue
        norm = k1 * (one_minus_b + b * (dl / avgdl))
        total = 0.0
        for term, weight in term_idfs:
            tf = counts.get(term, 0)
            if tf:
                total += weight * (tf * k1_plus_1) / (tf + norm)
        scores[idx] = total
    return scores


def _hashing_buckets(text: str, dims: int, *, folded: bool = False) -> dict[int, float]:
    if dims <= 0:
        raise ValueError("embedding dimensions must be positive")
    counts: dict[int, int] = {}
    tokens = _tokens(text, _UNICODE_TOKEN_RE) if folded else _tokenize_pure(text)
    for token, occurrences in Counter(tokens).items():
        digest = blake2b(token.encode("utf-8"), digest_size=8).digest()
        bucket = int.from_bytes(digest[:4], "big") % dims
        delta = -occurrences if digest[4] & 1 else occurrences
        counts[bucket] = counts.get(bucket, 0) + delta
    norm = math.sqrt(sum(value * value for value in counts.values()))
    return {bucket: value / norm for bucket, value in counts.items() if value}


def _hashing_embedding_pure(text: str, dims: int) -> tuple[float, ...]:
    vec = [0.0] * dims
    for bucket, value in _hashing_buckets(text, dims).items():
        vec[bucket] = value
    return tuple(vec)


def _hash_input(text: str, dims: int) -> str | dict[int, float]:
    """The native tokenizer takes ASCII. Python can reuse the already folded Unicode."""
    projected = _ascii_or_unicode(text)
    if projected.isascii():
        return projected
    return _hashing_buckets(projected, dims, folded=True)


def _nonzero_weights(text: str, dims: int) -> dict[int, float]:
    if NATIVE is None or dims <= 0:
        return _hashing_buckets(text, dims)
    projected = _hash_input(text, dims)
    if isinstance(projected, dict):
        return projected
    if hasattr(NATIVE, "hashing_nonzero"):
        return NATIVE.hashing_nonzero(projected, dims)
    return {i: v for i, v in enumerate(NATIVE.hashing_embedding(projected, dims)) if v}


def _hashing_vector(text: str, dims: int) -> list[float]:
    """Uncached owned vector. Transfer only occupied buckets and share immutable zeroes."""
    weights = _nonzero_weights(text, dims)
    vec = [0.0] * dims
    for bucket, value in weights.items():
        vec[bucket] = value
    return vec


@lru_cache(maxsize=8192)
def _hashing_embedding_cached(text: str, dims: int) -> tuple[float, ...]:
    return tuple(_hashing_vector(text, dims))


def hashing_embedding(text: str, dims: int = 256) -> list[float]:
    return list(_hashing_embedding_cached(text, dims))


def _cosine_pure(a: Iterable[float], b: Iterable[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=False))


_hashing_nonzero = lru_cache(maxsize=131_072)(_nonzero_weights)


def hashing_text(hit) -> str | None:
    return None if hit.metadata.get("embedding_partition") == "none" else hit.text


def hashing_index_rows(hits: Iterable, dims: int) -> Iterable[str | dict[int, float] | None]:
    """Keep denied rows aligned. Only ASCII-equivalent text goes to the Rust tokenizer."""
    for text in map(hashing_text, hits):
        yield None if text is None else _hash_input(text, dims)


class SparseCosine:
    """Dot products against one query vector, touching only the query's non-zero entries.

    ``_cosine_pure(query, v)`` sums ``q * v`` over every dimension in order with the builtin
    ``sum``. A term whose query entry is zero is +-0.0, which changes neither the sum nor its
    compensation, so summing only the query's non-zero dimensions, in the same increasing
    order and with the same ``sum``, gives the identical value. Callers compare the result with ``> 0``
    exactly as before; a sum with no non-zero term returns 0 instead of 0.0, which compares
    the same. Only for finite vectors - the engine uses it for local hashing embeddings only.
    """

    __slots__ = ("_nonzero",)

    def __init__(self, query_vec: Sequence[float]) -> None:
        self._nonzero = [(index, value) for index, value in enumerate(query_vec) if value != 0.0]

    def hashing(self, text: str, dims: int) -> float:
        """Equal to ``_cosine_pure(query_vec, hashing_embedding(text, dims))``.

        Uses the builtin ``sum`` like ``_cosine_pure``: since Python 3.12 it sums floats with
        Neumaier compensation, and a +-0.0 term leaves both its running sum and its
        compensation unchanged, so dropping the zero terms keeps the result bit-identical.
        """
        entries = _hashing_nonzero(text, dims)
        return sum(
            value * other
            for index, value in self._nonzero
            if (other := entries.get(index)) is not None
        )


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    # Type nuance on empty inputs: the pure path returns int 0 (builtin sum of
    # an empty stream) while the native kernel returns float 0.0. The two are
    # == equal and bit-equal under struct.pack('<d'); neither side is
    # normalized here — coercing either one would be a behavior change in that
    # mode.
    return NATIVE.cosine(a, b) if NATIVE is not None else _cosine_pure(a, b)


BUDGET_MARKER = "[... truncated for budget ...]"


def approx_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4))


TAXONOMIC_EXPANSIONS: dict[str, tuple[str, ...]] = {
    # Kinship hypernyms -> hyponyms
    "parent": ("mother", "father", "mom", "dad"),
    "parents": ("mother", "father", "mom", "dad"),
    # General creative/performer role hypernyms -> hyponyms
    "artist": ("musician", "singer", "band", "songwriter", "composer", "rapper", "vocalist"),
    "artists": ("musicians", "singers", "bands", "songwriters", "composers", "rappers", "vocalists"),
    # Common lexical synonyms & category hypernyms
    "bike": ("bicycle", "cycling", "biking"),
    "bikes": ("bicycles", "bicycle", "bike"),
    "pet": ("dog", "cat", "puppy", "kitten", "rabbit", "parrot", "hamster", "bird", "turtle"),
    "pets": ("dogs", "cats", "dog", "cat", "puppies", "kittens", "rabbits", "parrots"),
}


def damerau_levenshtein_at_most_one(left: str, right: str) -> bool:
    """Return True iff ``left`` and ``right`` are within optimal string alignment distance <= 1.

    Used for conservative human spelling/transposition typo recovery on alphabetic words.
    """
    if left == right:
        return True
    if len(left) > len(right):
        left, right = right, left
    gap = len(right) - len(left)
    if gap > 1:
        return False
    for i, ch in enumerate(left):
        if ch == right[i]:
            continue
        # The first difference consumes the only edit. Skip an insertion,
        # a swapped pair, or a single substitution, then require exact agreement.
        start = i + 1
        if gap:
            start = i
        elif start < len(left) and ch == right[start] and left[start] == right[i]:
            start += 1
        for j in range(start, len(left)):
            if left[j] != right[j + gap]:
                return False
        break
    return True


def expand_taxonomic_concepts(terms: Iterable[str]) -> list[str]:
    """Expands category hypernyms to concrete hyponyms."""
    expanded: list[str] = []
    seen: set[str] = set()
    for term in terms:
        norm = term.lower()
        if norm not in seen:
            expanded.append(term)
            seen.add(norm)
        hyponyms = TAXONOMIC_EXPANSIONS.get(norm)
        if hyponyms:
            for h in hyponyms:
                if h not in seen:
                    expanded.append(h)
                    seen.add(h)
    return expanded


def dynamic_concept_bridge(
    term: str,
    corpus_cooccurrences: Mapping[str, Iterable[str]] | None = None,
) -> list[str]:
    """Combines taxonomic concept expansion with dynamic corpus co-occurrence bridging."""
    norm = term.lower()
    results = list(TAXONOMIC_EXPANSIONS.get(norm, ()))
    seen = set(results)
    if corpus_cooccurrences:
        for co in corpus_cooccurrences.get(norm, ()):
            if co not in seen:
                results.append(co)
                seen.add(co)
    return results
