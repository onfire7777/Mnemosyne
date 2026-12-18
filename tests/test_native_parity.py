"""Bit-equality between mnemosyne_native kernels and the pure-Python path.

Every comparison is on struct.pack('<d') bytes — parity means BITS, not ==.
(Python float == would conflate NaN and blur ±0.0; byte comparison does not.)

Covers Phase-1 Tasks 2–5: hashing_embedding, tokenize, lexical_score /
lexical_scan, cosine / dense_scan, mmr_select_indices, plus the single
documented transcendental exception: the `ln` inside lexical_score must match
CPython's math.log bit-for-bit (proven by the tf=1..10_000 loop below via the
test-only native._ln helper).
"""
from __future__ import annotations

import math
import array
import struct

import pytest
from hypothesis import example, given, settings, strategies as st

native = pytest.importorskip("mnemosyne_native")

# The _*_pure functions are THE oracles: parity is native-vs-PURE by
# construction, never native-vs-native, regardless of which path the
# dispatching public functions take in this process (Task 6).
from mnemosyne.text import (  # noqa: E402
    _cosine_pure as cosine,
    _hashing_embedding_pure,
    _lexical_score_pure as lexical_score,
    _tokenize_pure as tokenize,
)
# Raw native.tokenize omits hyphen parts by design; the dispatcher adds them, so it is what must match.
from mnemosyne.text import tokenize as dispatched_tokenize  # noqa: E402


def bits(xs: list[float]) -> bytes:
    return b"".join(struct.pack("<d", x) for x in xs)


# ASCII only: the native tokenizer is ASCII-only and mnemosyne.text routes
# non-ASCII text to the pure path, so raw native-vs-pure parity is an ASCII contract.
texts = st.text(alphabet=st.characters(codec="ascii"), max_size=400)


# --- Task 2: hashing_embedding -------------------------------------------


@given(texts, st.sampled_from([1, 2, 16, 127, 256, 1024]))
@example(("HighPriority-A/long_word " * 80) + " ".join(f"k{i}" for i in range(800)), 127)
@example(("A aba abaABA xyz_123/ab aaaaAAAAaaaaAAAA longertoken123456 " * 100), 2)
@settings(max_examples=200, deadline=None)
def test_hashing_embedding_bit_identical(text, dims):
    # _hashing_embedding_pure = the raw uncached pure compute (the lru_cache
    # now wraps the DISPATCHING compute, whose __wrapped__ would be
    # native-vs-native in native mode; parity target is the raw pure compute).
    pure = _hashing_embedding_pure(text, dims)
    assert bits(native.hashing_embedding(text, dims)) == bits(list(pure))
    if hasattr(native, "hashing_nonzero"):
        sparse = native.hashing_nonzero(text, dims)
        assert list(sparse) == [i for i, value in enumerate(pure) if value]
        assert bits(list(sparse.values())) == bits([value for value in pure if value])


def test_hashing_embedding_golden_zero_norm():
    # No tokens => zero vector, returned UNNORMALIZED (norm==0.0 branch)
    assert native.hashing_embedding("!!! ???", 8) == [0.0] * 8


def test_hashing_embedding_golden_examples_bit_identical():
    cases = [
        ("alpha beta", 8),
        ("alpha alpha alpha", 16),  # repeated token accumulation order
        ("v1.2.3 data-only token-with/slash instructions.", 16),
        ("see /srv/app/worker/queue_consumer.py https://github.com/acme/widget/pull/4182 localhost:8443", 64),
        ("The THE the", 256),  # lower() folding into one bucket
    ]
    for text, dims in cases:
        pure = _hashing_embedding_pure(text, dims)
        assert bits(native.hashing_embedding(text, dims)) == bits(list(pure))


# --- Task 3: tokenize ------------------------------------------------------


@given(texts)
@settings(max_examples=200, deadline=None)
def test_tokenize_identical(text):
    assert dispatched_tokenize(text) == tokenize(text)


@pytest.mark.skipif(not hasattr(native, "snapshot_metadata"), reason="older native wheel")
def test_metadata_snapshot_isolates_each_result_and_defers_rich_values():
    from collections import UserDict

    from mnemosyne.models import snapshot_value

    event = {"privacy": {"redacted": False}, "scores": [None, -0.0, 1 << 100, "東京"]}
    original = {"matches": [event, event]}
    result = native.snapshot_metadata(original)
    assert result == original
    first, second = result["matches"]
    assert bits(first["scores"][1:2]) == bits([-0.0])
    first["privacy"]["redacted"] = True
    first["scores"].clear()
    assert second == event and not event["privacy"]["redacted"] and len(event["scores"]) == 4

    rich = {"matches": UserDict(event)}
    assert native.snapshot_metadata(rich) is None
    assert native.snapshot_metadata({("tuple",): []}) is None
    clone = snapshot_value(rich, export=False)
    assert isinstance(clone["matches"], UserDict)
    clone["matches"]["scores"].clear()
    assert len(event["scores"]) == 4
    cycle = {}
    cycle["loop"] = cycle
    assert native.snapshot_metadata(cycle) is None


@pytest.fixture(scope="module")
def support_lexicon():
    from mnemosyne import retrieval

    # The pure-dispatch CI run still compares the installed Rust kernel with Python.
    if retrieval.NATIVE is None:
        return native.SupportLexicon(retrieval._NUMERAL_WORDS, retrieval.QUERY_SUPPORT_STOPWORDS)
    return retrieval._SUPPORT_WORDS


@pytest.mark.skipif(not hasattr(native, "SupportLexicon"), reason="older native wheel")
@given(texts, texts)
@example("one, two\tthree FOUR. home. Work /b AliCe API_PORT", "two 7.12 Retry_3:4 API_PORT")
@example("one-word:A:B+C.D. two words " * 400, "apiVersion-X_3 3.14 UPPER.cased 4.9B " * 200)
@example("one two home\tWORK\nblue red. a couple four FOUR", "x9:y.z 4.10 abc..d eF v1.2beta")
@settings(max_examples=250, deadline=None)
def test_support_lexicon_preserves_word_boundaries_and_order(support_lexicon, canon, original):
    from mnemosyne import retrieval

    numbers, compounds, identifiers = retrieval._support_words_pure(canon, original)
    got, joined, raw = support_lexicon(canon, original)
    assert got == numbers
    assert list(dict.fromkeys(joined)) == list(dict.fromkeys(compounds))
    assert raw == list(identifiers)


@pytest.mark.skipif(not hasattr(native, "numeric_privacy_hints"), reason="older native wheel")
@given(st.text(alphabet="ABCx_0123456789+.()- \r\n\t\v\x1c\x1f", max_size=400))
@example("(415) 555-0123, 123-45-6789, 192.0.2.6, 12\x1fOak Street")
@example("4111- 1111- 1111- 1111")
@example("1\t3rd Ave")
@settings(max_examples=300, deadline=None)
def test_numeric_privacy_hints_never_skip_a_matching_rule(text):
    from mnemosyne import privacy as p

    identifiers, ip, house = native.numeric_privacy_hints(text)
    if not identifiers:
        assert not any(r.search(text) for r in (p.PHONE_RE, p.SSN_RE, p.PAYMENT_CARD_CANDIDATE_RE))
    assert ip or not p.IPV4_RE.search(text)
    assert house or not p.STREET_ADDRESS_RE.search(text)


@pytest.mark.skipif(not hasattr(native, "numeral_hints"), reason="older native wheel")
@given(st.text(alphabet="0123456789akKpPmM.,:_ $x\r\n\v\t\x1c\x1f", max_size=500))
@example("Cost $1,200.00, leave at 0.002k pm and arrive by 3\x1cP.M.")
@example("1.20k 123,456.70 01:02:03 12 AM 12.00 am")
@example("2k.00")
@example("0.003k:20 pm")
@settings(max_examples=300, deadline=None)
def test_numeral_hints_preserve_amounts_and_times(text):
    from mnemosyne import retrieval

    for money in (False, True):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(retrieval, "_NUMERAL_HINTS", None)
            expected = retrieval._canonical_numerals(text, money=money)
        assert retrieval._canonical_numerals(text, money=money) == expected


@pytest.mark.skipif(not hasattr(native, "support_groups"), reason="older native wheel")
@given(texts)
@example("the wound I wound up my clock my_wound found A-B A-B-C a-b abc a-b99")
@example("API-host/path:8080 jane_doe/report.ODT one/two x-y-z three 3.4 " * 40)
@settings(max_examples=200, deadline=None)
def test_grounding_terms_preserve_width_order_and_word_sense(text):
    from mnemosyne import retrieval

    extra = "1 25 105 pound dollar"
    actual = native.support_groups(text, extra, retrieval._NOUN_WOUND_PREVS)
    expected = retrieval._support_groups_pure(text, extra)
    assert list(map(list, actual)) == list(map(list, expected))


@given(st.one_of(texts, st.text(max_size=280)))
@example("Bob's --bike,, today's ride lasted 4-5 hours, 2026-12-16.")
@example("D’Angelo visited Zürich, then İzmir. Ελένη.")
@settings(max_examples=200, deadline=None)
def test_action_words_preserve_case_and_normalize_apostrophes(text):
    from mnemosyne import retrieval

    words = retrieval._QUERY_WORD_RE.findall(text)
    assert retrieval._action_words(text) == (words, [word.lower().replace("’", "'") for word in words])


@pytest.mark.skipif(not hasattr(native, "comparison_row"), reason="older native wheel")
@given(st.one_of(texts, st.text(max_size=300)))
@example("  Bob'S — Nora's  red-blue--coat,\nnot Ann‘s. Αβ 五 99%")
@example(("Sandy's red truck, A-A's, AA--BB. " * 80) + " ".join(f"a{i}B" for i in range(250)))
@example("...Alice-X--Bob?! Apple's, MONA'S ... end'")
@settings(max_examples=200, deadline=None)
def test_comparison_tokens_gaps_and_capitals(text):
    from mnemosyne.retrieval import _comparison_row_pure

    text = text.replace("’", "'")
    for masked in (False, True):
        assert native.comparison_row(text, masked) == _comparison_row_pure(text, masked)


def test_tokenize_golden_examples():
    cases = [
        "Hello, WORLD... v1.2.3 data-only",
        "http://a.b/c d-e- -f .g. :::",
        "a....b ++c++ -- ../..",  # strip-to-empty and edge punctuation
        "MiXeD_Case:token+one/two.three-",
        "see /Users/dev/acme/tests/test_invoice_rounding.py and https://github.com/acme/widget/pull/4182",
        "localhost:8443 at 10:30 on 12/04/2026 ratio 16:9",
    ]
    for text in cases:
        assert dispatched_tokenize(text) == tokenize(text)


# --- Task 3: lexical_score / lexical_scan ----------------------------------


@given(texts, texts)
@settings(max_examples=200, deadline=None)
def test_lexical_score_bit_identical(query, text):
    assert struct.pack("<d", native.lexical_score(query, text)) == struct.pack(
        "<d", lexical_score(query, text)
    )


def test_lexical_score_duplicate_query_tokens_bit_identical():
    # Accumulation order = FIRST-OCCURRENCE order of query tokens (dict
    # insertion order in the pure path); duplicates must not reorder terms.
    query = "beta alpha beta gamma alpha beta"
    text = "alpha beta beta gamma alpha delta gamma gamma"
    assert struct.pack("<d", native.lexical_score(query, text)) == struct.pack(
        "<d", lexical_score(query, text)
    )


def test_lexical_scan_matches_loop_bitwise():
    docs = ["alpha beta beta", "beta gamma", "", "alpha alpha alpha delta"]
    q = "beta alpha beta"  # duplicate first-occurrence-order stressor
    assert bits(native.lexical_scan(q, docs)) == bits(
        [lexical_score(q, d) for d in docs]
    )


# --- The documented transcendental exception: ln vs math.log ---------------


def test_ln_matches_math_log_bitwise_tf_1_to_10000():
    # lexical_score computes (1.0 + ln(tf)) * q_count; tf is a positive
    # integer term frequency. Prove Rust f64::ln == CPython math.log
    # bit-for-bit across the realistic tf range. native._ln is test-only.
    divergent = [
        (tf, native._ln(float(tf)), math.log(tf))
        for tf in range(1, 10_001)
        if struct.pack("<d", native._ln(float(tf)))
        != struct.pack("<d", math.log(tf))
    ]
    assert divergent == []


@given(st.integers(min_value=1, max_value=2**53))
@settings(max_examples=200, deadline=None)
def test_ln_matches_math_log_bitwise_property(tf):
    assert struct.pack("<d", native._ln(float(tf))) == struct.pack(
        "<d", math.log(tf)
    )


# --- Task 4: cosine / dense_scan --------------------------------------------


floats = st.floats(allow_nan=False, allow_infinity=False, width=64)
vecs = st.lists(floats, min_size=0, max_size=64)


@given(vecs, vecs)
@settings(max_examples=300, deadline=None)
def test_cosine_bit_identical_incl_truncation(a, b):
    assert struct.pack("<d", native.cosine(a, b)) == struct.pack("<d", cosine(a, b))


def test_cosine_golden_truncation():
    # zip(strict=False) semantics: silently truncate to the shorter input.
    assert native.cosine([1.0, 2.0, 3.0], [4.0, 5.0]) == 14.0
    assert native.cosine([], [1.0, 2.0]) == 0.0


@given(vecs, st.lists(st.one_of(st.none(), vecs), min_size=0, max_size=20))
@settings(max_examples=200, deadline=None)
def test_dense_scan_matches_per_row_loop(q, rows):
    expected = [None if r is None else cosine(q, r) for r in rows]
    got = native.dense_scan(q, rows)
    assert len(got) == len(expected)
    for g, e in zip(got, expected, strict=True):
        if e is None:
            assert g is None
        else:
            assert struct.pack("<d", g) == struct.pack("<d", e)


@st.composite
def _packed_dense_cases(draw):
    # dense_scan_packed's contract is equal-dims rows (the packed layout has
    # no per-row length), so every present row is exactly `dims` long.
    dims = draw(st.integers(min_value=0, max_value=8))
    fixed_vec = st.lists(floats, min_size=dims, max_size=dims)
    q = draw(fixed_vec)
    rows = draw(st.lists(st.one_of(st.none(), fixed_vec), min_size=0, max_size=20))
    return dims, q, rows


@given(_packed_dense_cases())
@example((16, [1.] * 3 + [-0.] * 13, [
    [1e20, 1., -1e20] + [0.] * 13, [1.] * 15 + [math.inf],
    None, [0.] * 16, [1.] * 15 + [math.nan], [1.] * 16,
]))
@example((17, [1.] * 17, [[1e20, float(i), -1e20] + [0.] * 14 for i in range(9)]))
@settings(max_examples=200, deadline=None)
def test_dense_scan_packed_matches_pure_cosine_bitwise(case):
    dims, q, rows = case
    packed = bytearray()
    mask = bytearray()
    placeholder = bytes(8 * dims)  # masked-out rows: bytes never read
    for r in rows:
        if r is None:
            mask.append(0)
            packed += placeholder
        else:
            mask.append(1)
            packed += array.array("d", r).tobytes()
    got = native.dense_scan_packed(
        array.array("d", q).tobytes(), bytes(packed), dims, bytes(mask)
    )
    expected = [None if row is None else cosine(q, row) for row in rows]
    for g, e in zip(got, expected, strict=True):
        if e is None:
            assert g is None
        elif math.isnan(e):
            assert math.isnan(g)
        else:
            assert bits([g]) == bits([e])

    # Compare bounded selection to an exhaustive stable scan. Passage scores
    # must not change the calibration sample or promote a masked parent.
    sample = [i for i, v in enumerate(expected) if v is not None][::-2]
    boosts = [(i, 1.0) for i in range(0, len(rows), 2)]
    top, background = native.dense_rank_packed(bits(q), bytes(packed), bytes(mask), 3, boosts, sample)
    ranked = [(i, max(score, 1.) if i % 2 == 0 else score)
              for i, score in enumerate(expected) if score is not None and score > 0]
    assert top == sorted(ranked, key=lambda item: -item[1])[:3]
    assert bits(background) == bits([expected[i] for i in sample])


def test_packed_ranking_validates_addresses_and_keeps_raw_scores():
    rank = native.dense_rank_packed
    args = bits([1.]), bits([0.1, 0.9, 0.9, 0., 0.4]), bytes([1, 1, 1, 1, 0])
    assert rank(*args, 2, [(0, 0.9), (3, 1.), (4, 1.)], [3, 0]) == ([(0, 0.9), (1, 0.9)], [0., 0.1])
    assert rank(*args, 0, [], [1]) == ([], [0.9])
    for updates, sample in (([(5, 1.)], []), ([], [5]), ([], [4])):
        with pytest.raises(ValueError):
            rank(*args, 1, updates, sample)


def test_segment_maxima_are_positive_first_wins_and_width_checked():
    def packed(*vector):
        return struct.pack(f"<{len(vector)}d", *vector)

    query = [1.0, 1.0, 1.0]
    tiny = packed(1e20, 1., -1e20)
    groups = [[], [packed(-1., 0., 0.), packed(0., 0., 0.)],
              [packed(1e24), tiny, packed(0., 0., 1.)],
              [packed(math.nan, 2., 3.), packed(2., 3., 4.)]]
    assert native.packed_segment_maxima(query, groups) == [None, None, (1, 1.), (1, 9.)]


# --- Task 5: mmr_select_indices ---------------------------------------------


def _reference_mmr(base_scores, vectors, query_vec, k, mmr_lambda):
    """Pure mirror of algorithms.mmr_select over pre-materialized vectors.

    THE oracle for the native kernel — line-for-line faithful to the pure
    code: two-statement objective (`lam * rel - (1.0 - lam) * penalty` THEN
    `+= base`), strict `>` argmax (first-wins on input index), penalty SKIPS
    None vectors of selected items and stays 0.0 when all of them are None.
    """
    selected: list[int] = []
    remaining = list(range(len(base_scores)))
    while remaining and len(selected) < k:
        best = None
        best_score = float("-inf")
        for i in remaining:
            vec = vectors[i]
            relevance = cosine(query_vec, vec) if vec is not None else 0.0
            diversity_penalty = 0.0
            if selected and vec is not None:
                selected_vectors = [v for j in selected if (v := vectors[j]) is not None]
                if selected_vectors:
                    diversity_penalty = max(cosine(vec, sv) for sv in selected_vectors)
            score = mmr_lambda * relevance - (1.0 - mmr_lambda) * diversity_penalty
            score += base_scores[i]
            if score > best_score:
                best = i
                best_score = score
        if best is None:
            break
        selected.append(best)
        remaining.remove(best)
    return selected


@given(
    st.lists(floats, min_size=0, max_size=12),  # base_scores
    st.data(),
)
@settings(max_examples=200, deadline=None)
def test_mmr_select_indices_matches_reference(base_scores, data):
    n = len(base_scores)
    vectors = data.draw(
        st.lists(
            st.one_of(st.none(), st.lists(floats, min_size=3, max_size=3)),
            min_size=n,
            max_size=n,
        )
    )
    k = data.draw(st.integers(min_value=0, max_value=n + 2))
    lam = data.draw(st.floats(min_value=0.0, max_value=1.0, allow_nan=False))
    q = data.draw(st.lists(floats, min_size=3, max_size=3))
    assert native.mmr_select_indices(base_scores, vectors, q, k, lam) == _reference_mmr(
        base_scores, vectors, q, k, lam
    )


@given(st.lists(st.tuples(st.floats(min_value=0, max_value=1),
                         st.lists(floats, min_size=3, max_size=3)), max_size=12),
       st.floats(min_value=0, max_value=1))
@settings(max_examples=150, deadline=None)
def test_normalized_mmr_matches_greedy_selection(rows, weight):
    # Recompute the full penalty each round independently of the incremental kernel.
    chosen = []
    remaining = list(range(len(rows)))
    while remaining:
        def merit(i):
            penalties = (max(0., min(1., cosine(rows[i][1], rows[j][1]))) for j in chosen)
            return weight * rows[i][0] - (1. - weight) * max(penalties, default=0.)

        winner = max(remaining, key=merit)
        chosen.append(winner)
        remaining.remove(winner)
    scores = [s for s, _ in rows]
    vectors = [tuple(v) if i % 2 else v for i, (_, v) in enumerate(rows)]
    assert native.mmr_normalized_indices(scores, vectors, len(rows), weight) == chosen
    assert native.mmr_plain_indices(scores, vectors, len(rows), weight) == chosen


def test_plain_mmr_leaves_fallback_vectors_to_python():
    # Even a convertible string changes which pairs use token overlap.
    good = (0., 1.)
    for row in (None, [], (1.,), (0., math.nan), (math.inf, 0.), ["0", 1.], (0, 1)):
        assert native.mmr_plain_indices([1., .8], [good, row], 2, .5) is None


def test_mmr_ties_first_wins_on_input_order():
    # identical base scores, no vectors: argmax ties resolve to lowest index
    assert native.mmr_select_indices(
        [5.0, 5.0, 5.0], [None, None, None], [1.0], 2, 0.7
    ) == [0, 1]


def test_mmr_penalty_skips_none_selected_vectors():
    # Selected item 0 has NO vector => later candidates see ZERO diversity
    # penalty (the pure comprehension skips None vectors of selected items;
    # empty => penalty stays 0.0). Ranking is then lam*relevance + base only.
    base = [10.0, 0.0, 0.0]
    vectors = [None, [1.0, 0.0, 0.0], [0.9, 0.0, 0.0]]
    q = [1.0, 0.0, 0.0]
    got = native.mmr_select_indices(base, vectors, q, 3, 0.5)
    assert got == _reference_mmr(base, vectors, q, 3, 0.5)
    assert got == [0, 1, 2]


def test_mmr_k_nonpositive_or_exhaustion():
    # k <= 0 selects nothing (mirrors `len(selected) < k` in the pure loop);
    # k > n exhausts remaining and returns all indices in selection order.
    assert native.mmr_select_indices([1.0], [None], [], 0, 0.5) == []
    assert native.mmr_select_indices([1.0], [None], [], -1, 0.5) == []
    assert native.mmr_select_indices(
        [0.0, 1.0], [None, None], [1.0, 2.0, 3.0], 5, 0.3
    ) == [1, 0]


def test_mmr_rejects_length_mismatch():
    # Kernel contract: vectors are PRE-materialized 1:1 with base_scores
    # (Task 6 owns materialization). A mismatch is a caller bug, not a
    # truncation case.
    with pytest.raises(ValueError):
        native.mmr_select_indices([1.0, 2.0], [None], [1.0], 1, 0.5)


# --- Wave 2: ppr_power_iteration ---------------------------------------------

# THE oracle: the raw pure body (the public ppr_power_iteration dispatches to
# the native kernel when installed — comparing against it would be
# native-vs-native in a native environment).
from mnemosyne.algorithms import _ppr_power_iteration_pure  # noqa: E402


def _native_ppr(adjacency, matches_seed, *, iterations=12, damping=0.85, teleport=0.15):
    """Mirror of the algorithms.ppr_power_iteration native branch's ordered-
    structure building (via the always-correct slow walk, not the dispatch's
    C-level fast pipeline), calling the kernel DIRECTLY so parity stays
    native-vs-pure regardless of which path the dispatcher takes in this
    process (same rationale as _packed_dense_cases building packed buffers)."""
    nodes = list(adjacency)
    index = {node: slot for slot, node in enumerate(nodes)}
    row_lens: list[int] = []
    slots: list[int] = []
    for neighbors in adjacency.values():
        row_lens.append(len(neighbors))
        for neighbor in neighbors:
            slot = index.get(neighbor)
            if slot is None:
                slot = len(nodes)
                index[neighbor] = slot
                nodes.append(neighbor)
            slots.append(slot)
    seeds = [bool(matches_seed(node)) for node in nodes]
    scores = native.ppr_power_iteration(
        seeds,
        array.array("Q", slots).tobytes(),
        array.array("Q", row_lens).tobytes(),
        iterations,
        damping,
        teleport,
    )
    return dict(zip(nodes, scores, strict=True))


def _assert_ppr_bit_identical(adjacency, matches_seed, **kwargs):
    got = _native_ppr(adjacency, matches_seed, **kwargs)
    expected = _ppr_power_iteration_pure(
        adjacency,
        matches_seed,
        iterations=kwargs.get("iterations", 12),
        damping=kwargs.get("damping", 0.85),
        teleport=kwargs.get("teleport", 0.15),
    )
    # Key ORDER is part of parity: the returned dict's insertion order must
    # be the pure pass's (adjacency keys, then externals in first-touch order).
    assert list(got) == list(expected)
    assert bits(list(got.values())) == bits(list(expected.values()))


_ppr_names = st.integers(min_value=0, max_value=15).map(lambda i: f"n{i}")


@st.composite
def _ppr_graphs(draw):
    # Keys are unique (Mapping contract); neighbor lists draw from a WIDER
    # name universe than the keys, so out-of-adjacency neighbors (nodes with
    # no outgoing edges) occur, along with self-loops and DUPLICATE neighbor
    # entries (each occurrence adds `share` again in both implementations).
    keys = draw(st.lists(_ppr_names, unique=True, max_size=10))
    adjacency = {key: draw(st.lists(_ppr_names, max_size=6)) for key in keys}
    seed_nodes = draw(st.frozensets(_ppr_names, max_size=4))
    return adjacency, seed_nodes


@given(_ppr_graphs(), st.integers(min_value=1, max_value=12))
@settings(max_examples=200, deadline=None)
def test_ppr_bit_identical_random_graphs(case, iterations):
    adjacency, seed_nodes = case
    _assert_ppr_bit_identical(adjacency, seed_nodes.__contains__, iterations=iterations)


@given(
    _ppr_graphs(),
    st.floats(min_value=-2.0, max_value=2.0, allow_nan=False),
    st.floats(min_value=-2.0, max_value=2.0, allow_nan=False),
)
@settings(max_examples=100, deadline=None)
def test_ppr_bit_identical_arbitrary_damping_teleport(case, damping, teleport):
    # The kernel replicates the float STATEMENTS, not the constants: parity
    # must hold for any finite damping/teleport, not just the pinned 0.85/0.15.
    adjacency, seed_nodes = case
    _assert_ppr_bit_identical(
        adjacency, seed_nodes.__contains__, damping=damping, teleport=teleport
    )


def test_ppr_golden_edge_shapes_bit_identical():
    cases = [
        ({}, frozenset()),  # empty graph
        ({"a": []}, frozenset("a")),  # single isolated seed node
        ({"a": ["a"]}, frozenset("a")),  # self-loop
        ({"a": ["b"], "b": ["a"], "c": ["d"], "d": ["c"]}, frozenset("a")),  # disconnected
        ({"a": ["b", "b", "a"]}, frozenset("a")),  # duplicate neighbors + self-loop
        ({"a": ["x", "y"], "b": []}, frozenset(["a", "x"])),  # external neighbors, one a seed
        ({"a": ["b"], "b": []}, frozenset()),  # no seeds at all -> all-zero ranks
    ]
    for adjacency, seed_nodes in cases:
        _assert_ppr_bit_identical(adjacency, seed_nodes.__contains__)


def test_ppr_external_neighbor_first_iteration_teleport_gap():
    # iterations=1 isolates the dict-membership nuance: an out-of-adjacency
    # neighbor discovered during the sweep starts from the .get default 0.0
    # (NO teleport term that iteration), even when it is itself a seed.
    adjacency = {"a": ["x"]}
    for iterations in (1, 2, 3):
        _assert_ppr_bit_identical(
            adjacency, frozenset(["a", "x"]).__contains__, iterations=iterations
        )


def test_ppr_engine_shaped_set_adjacency_bit_identical():
    # Both shipped engines pass dict[str, set[str]] (defaultdict(set)) plus
    # setdefault(seed, []) entries. Set iteration order is process-stable for
    # an unmutated set, and the ordered structures freeze the SAME order the
    # pure loop iterates, so parity holds for set-valued adjacency too.
    adjacency: dict[str, object] = {
        "alpha": {"beta", "gamma", "delta"},
        "beta": {"alpha", "gamma"},
        "gamma": {"alpha", "beta"},
        "delta": {"alpha"},
        "seed-only": [],
    }
    _assert_ppr_bit_identical(adjacency, frozenset(["seed-only", "alpha"]).__contains__)


@given(_ppr_graphs(), st.integers(min_value=1, max_value=12))
@settings(max_examples=100, deadline=None)
def test_ppr_dispatch_fast_build_bit_identical(case, iterations):
    # The DISPATCHING function's native branch builds structures via a
    # C-level map/chain pipeline with a KeyError fallback for graphs with
    # out-of-adjacency neighbors; this proves that build (both branches, the
    # drawn graphs regularly hit each) reproduces the pure oracle bit-for-bit.
    from mnemosyne import text as text_mod
    from mnemosyne.algorithms import ppr_power_iteration

    if text_mod.NATIVE is None:
        pytest.skip("pure mode active (MNEMOSYNE_PURE=1); no native build path")
    adjacency, seed_nodes = case
    got = ppr_power_iteration(adjacency, seed_nodes.__contains__, iterations=iterations)
    expected = _ppr_power_iteration_pure(
        adjacency, seed_nodes.__contains__, iterations=iterations, damping=0.85, teleport=0.15
    )
    assert list(got) == list(expected)
    assert bits(list(got.values())) == bits(list(expected.values()))


def test_ppr_kernel_rejects_malformed_structures():
    # Caller-bug guards, mirroring the MMR length-mismatch contract: more row
    # lengths than seed flags, a neighbor slot outside the universe, row
    # lengths inconsistent with the flat buffer, and a non-8-multiple buffer.
    def pack(*ints):
        return array.array("Q", ints).tobytes()

    with pytest.raises(ValueError):
        native.ppr_power_iteration([True], pack(0, 0), pack(1, 1), 12, 0.85, 0.15)
    with pytest.raises(ValueError):
        native.ppr_power_iteration([True, False], pack(2), pack(1), 12, 0.85, 0.15)
    with pytest.raises(ValueError):
        native.ppr_power_iteration([True, False], pack(1, 0), pack(1), 12, 0.85, 0.15)
    with pytest.raises(ValueError):
        native.ppr_power_iteration([True], pack(0)[:-3], pack(1), 12, 0.85, 0.15)


# --- Passage BM25: native index vs pure PassageIndex ------------------------

_PASSAGE_WORDS = [
    "status", "class", "process", "access", "running", "ran", "run", "moved",
    "move", "pinned", "pin", "embedding", "stopped", "shipping", "jogging",
    "baking", "cities", "stories", "river", "friday", "notifications", "owned",
]


@st.composite
def _passage_corpora(draw):
    word_lists = st.lists(st.sampled_from(_PASSAGE_WORDS), min_size=1, max_size=8)
    docs = []
    for _ in range(draw(st.integers(min_value=1, max_value=6))):
        turns = draw(st.lists(word_lists, min_size=1, max_size=4))
        docs.append(
            "\n".join(
                f"{'user' if i % 2 == 0 else 'assistant'}: {' '.join(words)}"
                for i, words in enumerate(turns)
            )
        )
    return docs, " ".join(draw(word_lists)), " ".join(draw(word_lists))


def _assert_passage_scores_close(got, expected):
    assert set(got) == set(expected)
    for k, v in expected.items():
        assert got[k] == pytest.approx(v, rel=1e-9, abs=1e-12)


@given(_passage_corpora())
@example((["Orchard notes.\n\nPruning apple trees."] * 40,
          "orchard trees", "new orchard\nAssistant: pruning fruit trees"))
@example((["User: moving home\nAssistant: moved abroad", "Running. Biking. Running. Biking."] * 130
          + ["Moved home.\n\nMoved home.\n\nCities changed."], "running moved cities", "moving cities"))
@settings(max_examples=60, deadline=None)
def test_passage_index_native_matches_pure(case):
    from mnemosyne import text as text_mod
    from mnemosyne.passages import PassageIndex

    if text_mod.NATIVE is None:
        pytest.skip("pure mode active (MNEMOSYNE_PURE=1); no native build path")
    docs, query, extra = case
    native_idx = PassageIndex(docs)
    saved = text_mod.NATIVE
    text_mod.NATIVE = None
    try:
        pure_idx = PassageIndex(docs)
        assert pure_idx._native is None
        assert native_idx._native is not None
        _assert_passage_scores_close(native_idx.scores(query), pure_idx.scores(query))
        got = native_idx.multi_granularity_scores(query)
        expected = pure_idx.multi_granularity_scores(query)
        assert got.keys() == expected.keys() == set(range(len(docs)))
        for k in expected:
            assert got[k] == pytest.approx(expected[k], rel=1e-9)
        pure_idx.add_text(f"user: {extra}")
    finally:
        text_mod.NATIVE = saved
    native_idx.add_text(f"user: {extra}")
    restored = type(native_idx._native).from_bytes(native_idx._native.to_bytes())
    reloaded = PassageIndex(docs + [f"user: {extra}"], _native_override=restored)
    matches = pure_idx.multi_granularity_scores_nonzero(query)
    for idx in (native_idx, reloaded):
        _assert_passage_scores_close(idx.scores(query), pure_idx.scores(query))
        sparse = idx.multi_granularity_scores_nonzero(query)
        assert sparse.keys() == matches.keys()
        for k in sparse:
            assert sparse[k] == pytest.approx(matches[k], rel=1e-9)


@pytest.mark.skipif(not hasattr(native, "NativeHashingIndex"), reason="older native wheel")
@given(st.lists(texts, min_size=1, max_size=32), st.sampled_from([1, 7, 64, 256]), st.integers(0, 36))
@settings(max_examples=120, deadline=None)
def test_sparse_hashing_top_k_matches_full_cosines(rows, dims, k):
    # Include an exact tie, collision-heavy widths, a disabled row and a Unicode fallback.
    rows += ["garden guide", "garden guide", "杭州 garden"]
    query = _hashing_embedding_pure("garden guide " + rows[0], dims)
    vectors = [_hashing_embedding_pure(t, dims) for t in rows]
    scores = [cosine(query, v) for v in vectors]
    expected = sorted((i for i, s in enumerate(scores) if s > 0), key=lambda i: -scores[i])[:k]
    unicode_row = {i: v for i, v in enumerate(vectors[-1]) if v}
    inputs = [*rows[:-1], unicode_row, None]
    index = native.NativeHashingIndex(inputs, dims)
    found = index.top_k(query, k)
    assert [i for i, _ in found] == expected
    assert bits([s for _, s in found]) == bits([scores[i] for i in expected])
    # Inserting ahead of the assertion tail must shift its postings and leave readers intact.
    start = k % len(inputs)
    parent = native.NativeHashingIndex(inputs[:start] + inputs[start + 2:], dims)
    before = parent.top_k(query, k)
    assert parent.inserted(start, inputs[start:start + 2]).top_k(query, k) == found
    assert parent.top_k(query, k) == before


@pytest.mark.skipif(not hasattr(native, "NativeHashingIndex"), reason="older native wheel")
def test_sparse_hashing_rejects_wrong_dimensions():
    with pytest.raises(ValueError):
        native.NativeHashingIndex(["a"], 0)
    with pytest.raises(ValueError):
        native.NativeHashingIndex([{3: 1.0}], 3)
    with pytest.raises(ValueError):
        native.NativeHashingIndex(["a"], 3).top_k([1.0], 1)
    with pytest.raises(ValueError):
        native.NativeHashingIndex(["a"], 3).inserted(2, ["b"])


@pytest.mark.skipif(not hasattr(native, "conformal_score"), reason="older native wheel")
@given(st.lists(st.floats(allow_nan=False, allow_infinity=False), min_size=1, max_size=250),
       st.floats(min_value=0., max_value=1.))
@settings(max_examples=180, deadline=None)
def test_conformal_order_statistic_matches_sorted_scores(scores, coverage):
    index = min(len(scores) - 1, max(0, int((len(scores) + 1) * (1 - coverage)) - 1))
    original = list(scores)
    expected = max(0., min(1., sorted(scores)[index]))
    assert bits([native.conformal_score(scores, index)]) == bits([expected])
    assert bits(scores) == bits(original)
    assert native.conformal_score(scores, len(scores)) is None


@pytest.mark.skipif(not hasattr(native, "conformal_score"), reason="older native wheel")
@pytest.mark.parametrize("invalid", [True, None, "0.8", math.nan, math.inf, -math.inf])
def test_native_conformal_never_discards_an_invalid_tail(invalid):
    assert native.conformal_score([.1, .2, invalid], 0) is None


@pytest.mark.skipif(not hasattr(native, "unit_vector"), reason="older native wheel")
@given(st.lists(st.floats(min_value=-1e140, max_value=1e140), min_size=1, max_size=180))
@settings(max_examples=200, deadline=None)
def test_native_unit_vector_matches_python_including_negative_zero(values):
    original = bits(values)
    norm = math.sqrt(sum(x * x for x in values))
    actual = native.unit_vector(values)
    if norm < 1e-150:
        assert actual is None  # Rescaling belongs to the shared Python fallback.
    else:
        assert bits(actual) == bits([x / norm for x in values])
    assert bits(values) == original
