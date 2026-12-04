"""Regression tests for the wave-3 native-text batch."""
from __future__ import annotations

import struct

import pytest

from mnemosyne import passages, text as text_mod


def test_passage_stemmer_golden_stems():
    # Persisted native passage sidecars hold these stems. If this fails because
    # the stemmer changed on purpose, bump passages._PASSAGE_STEMMER_VERSION.
    golden = {
        "status": "status", "class": "class", "process": "process",
        "access": "access", "running": "run", "embedding": "embed",
        "pinned": "pin", "moved": "mov", "stopped": "stop", "shipping": "ship",
        "jogging": "jog", "baking": "bak", "ran": "run", "cities": "city",
        "stories": "story", "owned": "own",
    }
    assert {w: passages._stem_passage_token(w) for w in golden} == golden


def test_passage_sidecar_rejects_envelope_without_stemmer_version(tmp_path):
    if text_mod.NATIVE is None:
        pytest.skip("native passage index not available")
    texts = ["user: we stopped shipping the old widget"]
    idx = passages.PassageIndex(texts, ["s1"])
    path = tmp_path / "x.mnpb"
    passages._save_passage_sidecar(path, 7, idx._native)
    assert passages._load_passage_sidecar(path, 7, ["s1"], texts) is not None
    # Pre-stemmer-version envelope layout: MAGIC + rev + payload.
    path.write_bytes(
        passages._PASSAGE_SIDECAR_ENVELOPE_MAGIC
        + struct.pack("<q", 7)
        + idx._native.to_bytes()
    )
    assert passages._load_passage_sidecar(path, 7, ["s1"], texts) is None
