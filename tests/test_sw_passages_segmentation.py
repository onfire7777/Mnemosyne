"""One segmentation rule with char spans, a line-block fallback for logs, and native parity."""

from __future__ import annotations

import unicodedata

import pytest

from mnemosyne import passages
from mnemosyne import text as text_mod
from mnemosyne.passages import PassageIndex, extract_session_subpassages, segment_text


def _log(lines: int = 120, needle_at: int | None = None) -> str:
    rows = [
        f"  2026-01-01T00:{i // 60:02d}:{i % 60:02d} worker[{i}] GET /api/v1/items/{i} status=200 latency={i * 3}ms"
        for i in range(lines)
    ]
    if needle_at is not None:
        rows[needle_at] = "  2026-01-01T00:01:00 worker[7] kafka consumer rebalance zookeeper quorum lost"
    return "\n".join(rows)


_PROSE = "\n\n".join(
    f"Paragraph {i} talks about the garden and the river. It has two sentences." for i in range(4)
)
_SENTENCES = " ".join(f"Sentence {i} mentions the harbor." for i in range(7))
_DIALOGUE = (
    "  user: my router admin password is on the fridge\n  second line\n"
    "**Assistant**: noted, I will remember the fridge\n\n[Human]: thanks\nassistant: anytime"
)


def test_unpunctuated_log_is_packed_into_line_blocks_with_source_spans():
    log = _log()
    units = segment_text(log)
    assert len(units) > 1
    for unit, start, end in units:
        assert unit == log[start:end] and len(unit) <= passages._LINE_BLOCK_MAX_CHARS
    # every line lands in exactly one block, in order
    assert [ln.strip() for u, _, _ in units for ln in u.splitlines()] == [ln.strip() for ln in log.splitlines()]
    rounds = [sp for sp in extract_session_subpassages("s", log) if sp.granularity == "round"]
    assert [sp.metadata["line_block_index"] for sp in rounds] == list(range(len(units)))
    # short logs keep today's single unit
    assert segment_text("a log line\nanother line") == [("a log line\nanother line", 0, 23)]


def test_spans_cover_paragraphs_windows_and_speaker_rounds():
    for unit, start, end in segment_text(_PROSE):
        assert unit == _PROSE[start:end]
    windows = segment_text(_SENTENCES)
    assert len(windows) == 4 and windows[0][0] == _SENTENCES[windows[0][1] : windows[0][2]]
    rounds = segment_text(_DIALOGUE)
    assert [_DIALOGUE[s:e] for _, s, e in rounds] == [
        "user: my router admin password is on the fridge\n  second line\n"
        "**Assistant**: noted, I will remember the fridge",
        "[Human]: thanks\nassistant: anytime",
    ]
    assert rounds[0][0].startswith("User: my router") and rounds[0][0].endswith("remember the fridge")


def test_log_query_resolves_to_its_line_block():
    log = _log(needle_at=90)
    idx = PassageIndex([log, _PROSE])
    receipt = idx.multi_granularity_scores_nonzero("zookeeper quorum lost")[0]
    assert "zookeeper quorum lost" in receipt["best_round_text"]
    assert len(receipt["best_round_text"]) <= passages._LINE_BLOCK_MAX_CHARS < len(log)


def test_native_segmentation_matches_python(monkeypatch):
    if text_mod.NATIVE is None or passages._stem_fn_native_cls(text_mod.NATIVE.NativePassageIndex) is None:
        pytest.skip("current native build not available")
    unicode_log = _log(80).replace("worker", "wörker-é") + "\n\t\n" + _log(40)
    # Decomposed accents change char counts under index normalization; blocks must not drift.
    folded_log = unicodedata.normalize("NFD", _log(needle_at=100).replace("worker", "café-zoé"))
    docs = [_log(), _log(needle_at=5), unicode_log, folded_log, _PROSE, _SENTENCES, _DIALOGUE, "one line", _log(10)]
    docs += [sep.join(("User: harbor", "Assistant: river", "Human: fridge"))
             for sep in ("\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029")]
    docs += ["Harbor.\u00a0River.\u2003Fridge.\u2028Router.", "Usér: river\nAssistant: harbor",
             "User: harbor\nÂssistant: river"]
    docs += ["Assistant: harbor in the fridge", "harbor river", _DIALOGUE, "harbor, river."]
    native_idx = PassageIndex(docs)
    assert native_idx._native is not None
    saved = type(native_idx._native).from_bytes(native_idx._native.to_bytes())
    loaded = PassageIndex(docs, _native_override=saved)
    with monkeypatch.context() as pure:
        pure.setattr(text_mod, "NATIVE", None)
        reference = PassageIndex(docs)
        assert reference._native is None
        reference.add_text("Harbor.\n\nRiver and fridge.")
    for index in (native_idx, loaded):
        index.add_text("Harbor.\n\nRiver and fridge.")
        for field in ("round_lengths", "turn_lengths", "user_stem_postings", "round_postings",
                      "turn_postings", "round_stem_postings", "turn_stem_postings"):
            assert getattr(index, field) == getattr(reference, field), field
        for query in ("zookeeper quorum lost", "status latency items", "router fridge", "harbor river"):
            got = index.multi_granularity_scores_nonzero(query)
            expected = reference.multi_granularity_scores_nonzero(query)
            assert got.keys() == expected.keys()
            for k, receipt in expected.items():
                assert got[k] == pytest.approx(receipt, rel=1e-12)


@pytest.mark.parametrize("missing", ["stemmer", "line_blocks", "speaker_boundaries"])
def test_stale_passage_index_falls_back_to_python(monkeypatch, missing):
    if text_mod.NATIVE is None:
        pytest.skip("native kernels not available")

    def stale(*args):
        pytest.fail("a stale native index would segment or stem differently")

    # Python's type descriptor hides __text_signature__ on a mock class.
    stale.__text_signature__ = "(raw_texts, norm_texts, session_ids" + (")" if missing == "stemmer" else ", stem_fn)")
    if missing != "line_blocks":
        stale.LINE_BLOCK_MAX_CHARS = passages._LINE_BLOCK_MAX_CHARS
    if missing != "speaker_boundaries":
        stale.SEGMENTATION_VERSION = 2
    monkeypatch.setattr(text_mod.NATIVE, "NativePassageIndex", stale, raising=False)
    idx = PassageIndex([_log(needle_at=3)])
    assert idx._native is None and idx.scores("zookeeper quorum")
