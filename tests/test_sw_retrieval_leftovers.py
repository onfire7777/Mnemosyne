"""Regression tests for the retrieval-leftovers sweep (time words, windows, bridge, cutoff, workspace)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mnemosyne._temporal_anchors import extract_write_time_temporal_anchors
from mnemosyne.retrieval import query_time_window

_NOW = datetime(2026, 12, 4, 15, tzinfo=UTC)


@pytest.mark.parametrize(
    ("question", "day"),
    [
        ("¿Qué hice ayer?", "2026-12-03"),
        ("Was habe ich gestern gemacht?", "2026-12-03"),
        ("Qu'est-ce que j'ai fait hier ?", "2026-12-03"),
        ("O que eu fiz ontem?", "2026-12-03"),
        ("Cosa ho fatto ieri?", "2026-12-03"),
        ("Что я делал вчера?", "2026-12-03"),
        ("我昨天做了什么？", "2026-12-03"),
        ("我前天做了什么？", "2026-12-02"),
        ("昨日は何をしましたか？", "2026-12-03"),
        ("我11月20日做了什么？", "2026-11-20"),
        ("我12月25日做了什么？", "2025-12-25"),  # a yearless day after today is last year's
    ],
)
def test_non_english_yesterday_words_and_yearless_cjk_days_name_a_span(question, day) -> None:
    window = query_time_window(question, _NOW, query_timezone="UTC")
    assert window is not None and window.start.date().isoformat() == day


@pytest.mark.parametrize(
    "question",
    ["Ich bin hier, was habe ich gemacht?", "¿Qué haré mañana?", "我明天做什么？", "Was mache ich morgen?"],
)
def test_colliding_and_future_foreign_words_name_no_span(question) -> None:
    assert query_time_window(question, _NOW, query_timezone="UTC") is None


@pytest.mark.parametrize(
    ("content", "anchors"),
    [
        ("Ayer arreglé el error.", ["2026-12-03"]),
        ("Gestern habe ich den Fehler behoben.", ["2026-12-03"]),
        ("Hier, j'ai corrigé le bug.", ["2026-12-03"]),
        ("我昨天修好了这个错误。", ["2026-12-03"]),
        ("Le déploiement est demain, j'ai vérifié.", ["2026-12-05"]),
        ("我明天去北京。", ["2026-12-05"]),
        ("11月20日に会議がありました。", ["2026-11-20"]),
        ("会议在1月5日。", ["2027-01-05"]),  # same year rule as "on January 5" said in December
        ("Ich bin hier.", []),
        ("après-demain on part", []),
        ("明日は休みです。", []),
        ("The player swapped the layer.", []),
    ],
)
def test_write_side_reads_the_same_closed_table(content, anchors) -> None:
    assert extract_write_time_temporal_anchors(content, created_at=_NOW, tz="UTC") == anchors
