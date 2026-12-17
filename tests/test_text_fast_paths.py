"""The fast retrieval scorers must equal the original pure functions bit for bit."""

from __future__ import annotations

import random
import struct

import pytest

from mnemosyne.text import (
    SparseCosine,
    _cosine_pure,
    _hashing_embedding_pure,
    _lexical_score_pure,
    lexical_scorer,
    tokenize,
)

WORDS = ("film Film FILM directed 1970 the of in a by born died Move (1970 film) actor actress "
         "Paris paris. v1.2 data-only x/y http://a.b/c café naïve Ünïcode _under +plus --dash "
         "award won won won american American director's").split()


def _texts(rng: random.Random, n: int) -> list[str]:
    texts = ["", " ", "...", "a", "the the the"]
    for _ in range(n):
        length = rng.choice([1, 3, 8, 40, 200])
        texts.append(" ".join(rng.choice(WORDS) for _ in range(length)) + rng.choice(["", ".", "!", "\n"]))
    return texts


def _bits(value: float) -> bytes:
    return struct.pack("<d", float(value))


@pytest.mark.parametrize("seed", range(5))
def test_lexical_scorer_equals_the_pure_score_bit_for_bit(seed: int) -> None:
    rng = random.Random(seed)
    texts = _texts(rng, 120)
    for query in _texts(rng, 25):
        score = lexical_scorer(query)
        for text in texts:
            expected = _lexical_score_pure(query, text)
            actual = score(text)
            assert type(actual) is type(expected)
            assert _bits(actual) == _bits(expected), (query, text)


@pytest.mark.parametrize("dims", [16, 256])
@pytest.mark.parametrize("seed", range(5))
def test_sparse_cosine_equals_the_pure_dot_product(seed: int, dims: int) -> None:
    rng = random.Random(seed)
    texts = _texts(rng, 120)
    for query in _texts(rng, 25):
        query_vec = list(_hashing_embedding_pure(query, dims))
        sparse = SparseCosine(query_vec)
        for text in texts:
            expected = _cosine_pure(query_vec, list(_hashing_embedding_pure(text, dims)))
            actual = sparse.hashing(text, dims)
            # Callers only ever ask `score > 0` and then use the score itself.
            assert (actual > 0) == (expected > 0), (query, text)
            if expected > 0:
                assert _bits(actual) == _bits(expected), (query, text)
            else:
                assert actual == expected


def test_multilingual_hashing_folds_once_and_keeps_exact_weights(monkeypatch):
    from types import SimpleNamespace
    from mnemosyne import text

    value = "Résumé API_λογος, e\u0301cole 東京. سؤال Йога " * 25
    exact = list(_hashing_embedding_pure(value, 64))
    fold = text._fold
    seen = []
    monkeypatch.setattr(text, "_fold", lambda word: seen.append(word) or fold(word))
    assert text._hashing_vector(value, 64) == exact
    assert seen.count(value) == 1
    seen.clear()
    row = SimpleNamespace(text=value, metadata={})
    weights, = text.hashing_index_rows([row], 64)
    assert weights == {i: x for i, x in enumerate(exact) if x}
    assert seen.count(value) == 1


def test_tokenize_non_latin_scripts_and_accents() -> None:
    assert tokenize("我住在上海") == ["我", "住", "在", "上", "海"]
    assert tokenize("Pythonが好き・") == ["python", "が", "好", "き"]
    assert tokenize("Санкт-Петербург") == ["санкт-петербург", "санкт", "петербург"]
    assert tokenize("القاهرة") == ["القاهرة"]
    assert tokenize("Zürich naïve wait…what") == ["zurich", "naive", "wait", "what"]
    assert tokenize("Hello, WORLD... v1.2.3 data-only") == ["hello", "world", "v1.2.3", "data-only", "data", "only"]


def test_sparse_scan_does_not_retain_dense_vectors() -> None:
    from mnemosyne.text import _hashing_embedding_cached, hashing_embedding

    dims = 256
    query = SparseCosine(hashing_embedding("sparse scan", dims))
    before = _hashing_embedding_cached.cache_info()
    scores = [query.hashing(f"sparse scan document {index}", dims) for index in range(100)]
    assert max(scores) > 0
    assert _hashing_embedding_cached.cache_info().misses == before.misses


@pytest.mark.parametrize("dims", [0, -1])
def test_invalid_embedding_width_fails_before_hashing(dims):
    from mnemosyne.text import hashing_embedding

    with pytest.raises(ValueError, match="positive"):
        hashing_embedding("width", dims)
    with pytest.raises(ValueError, match="positive"):
        SparseCosine([1.0]).hashing("width", dims)


def test_single_edit_match_is_exact_for_substitutions_gaps_and_transpositions():
    from itertools import product
    from mnemosyne.text import damerau_levenshtein_at_most_one

    alphabet = "aß猫"
    words = ["".join(chars) for n in range(4) for chars in product(alphabet, repeat=n)]
    for word in words:
        edits = {word}
        for i in range(len(word) + 1):
            left, right = word[:i], word[i:]
            edits.add(left + right[1:])
            edits.add(left + right[:2][::-1] + right[2:])
            for letter in alphabet:
                edits.add(left + letter + right)
                edits.add(left + letter + right[1:])
        assert {other for other in words if damerau_levenshtein_at_most_one(word, other)} == edits.intersection(words)


def test_single_edit_match_stops_once_a_second_edit_is_certain():
    from mnemosyne.text import damerau_levenshtein_at_most_one

    class CountingText(str):
        reads = 0

        def __getitem__(self, pos):
            self.reads += 1
            return super().__getitem__(pos)

    left = CountingText("abb" + "z" * 4096)
    assert not damerau_levenshtein_at_most_one(left, "acc" + "z" * 4096)
    assert left.reads < 12
