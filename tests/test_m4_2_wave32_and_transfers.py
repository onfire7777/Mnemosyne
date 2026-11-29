"""Regression tests for M4.2 transferred Wave 32 items, exploratory boundaries, and M4.1/SCOPE.md structural fixes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
from uuid import uuid4

import pytest

from mnemosyne.calibration import IsotonicCalibrator
from mnemosyne.engine import Hit, LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.postgres_engine import PostgresEngine
from mnemosyne.retrieval import HashingEmbeddingProvider, Reranker, RetrievalAdapters
from mnemosyne.sqlite_engine import SqliteEngine


class _Iter12PosNeuralReranker(Reranker):
    name = "local-cross-encoder:iter12-pos"

    def rerank(self, query: str, hits: list[Hit], k: int = 5) -> list[Hit]:
        return [
            Hit(
                id=h.id,
                kind=h.kind,
                tenant_id=h.tenant_id,
                branch=h.branch,
                text=h.text,
                score=0.98,
                channel=f"{h.channel}+rerank",
                provenance=list(h.provenance),
                trust_tier=h.trust_tier,
                sensitivity=h.sensitivity,
                metadata={
                    **h.metadata,
                    "reranker": self.name,
                    "rerank_is_neural": True,
                    "rerank_score_kind": "logit",
                    "rerank_score": 0.98,
                },
            )
            for h in hits[:k]
        ]


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_m4_2_wave32_and_m41_structural_transfers_dual_tz(
    backend: str, tmp_path: Path
) -> None:
    d_may25 = datetime(2025, 5, 15, 10, 0, tzinfo=UTC)
    d_jun25 = datetime(2025, 6, 15, 10, 0, tzinfo=UTC)
    d_jan26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_mar09 = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    d_feb20 = datetime(2026, 2, 20, 18, 0, tzinfo=UTC)

    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # --- Wave 32 11 localized items ---
        (
            "w32_1_notes_window_cap",
            [
                ("Nora walked to deeper notes in February 2026.", d_feb26),
                ("Maya walked to the very dark, deep, cold story notes in February 2026.", d_feb26),
            ],
            "Did Nora walk to deeper notes in February 2026 than Maya?",
            True,
        ),
        (
            "w32_2_lovely_gate_2comma_trap",
            [
                ("Nora walked past the lovely gate in February 2026.", d_feb26),
                ("Maya saw the calm, lovely gate, and damaged cover in February 2026.", d_feb26),
            ],
            "Did Nora walk past the lovely gate in February 2026 than Maya?",
            True,
        ),
        (
            "w32_2_elderly_room_2comma_trap",
            [
                ("Nora walked past the elderly room in February 2026.", d_feb26),
                ("Maya saw the calm, elderly room, and damaged cover in February 2026.", d_feb26),
            ],
            "Did Nora walk past the elderly room in February 2026 than Maya?",
            True,
        ),
        (
            "w32_3_sent_init_ox_pp_pos",
            [("Across the dark, steep, and shaded river Maya swam in February 2026.", d_feb26)],
            "Did Maya swim across the shaded river in February 2026?",
            False,
        ),
        (
            "w32_3_sent_init_storm_trap",
            [
                ("Maya saw the shaded river in February 2026.", d_feb26),
                ("During the heavy storm, hail, and wind damaged cover in February 2026.", d_feb26),
            ],
            "Did the storm damage cover in February 2026 than Maya?",
            True,
        ),
        (
            "w32_4_calmest_vs_calm_pos",
            [
                ("Nora is the calmest in February 2026.", d_feb26),
                ("Maya is calm in February 2026.", d_feb26),
            ],
            "Is Nora calmer in February 2026 than Maya?",
            False,
        ),
        (
            "w32_4_fastest_vs_fast_pos",
            [
                ("Nora ran the fastest in February 2026.", d_feb26),
                ("Maya ran fast in February 2026.", d_feb26),
            ],
            "Did Nora run faster in February 2026 than Maya?",
            False,
        ),
        (
            "w32_5_not_calmer_trap",
            [
                ("Nora is not calmer in February 2026.", d_feb26),
                ("Maya is calmer in February 2026.", d_feb26),
            ],
            "Is Nora calmer in February 2026 than Maya?",
            True,
        ),
        (
            "w32_5_hardly_calmer_trap",
            [
                ("Nora is hardly calmer in February 2026.", d_feb26),
                ("Maya is calmer in February 2026.", d_feb26),
            ],
            "Is Nora calmer in February 2026 than Maya?",
            True,
        ),
        (
            "w32_6_both_calmer_trap",
            [
                ("Nora is calmer in February 2026.", d_feb26),
                ("Maya is calmer in February 2026.", d_feb26),
            ],
            "Is Nora calmer in February 2026 than Maya?",
            True,
        ),
        (
            "w32_7_ran_boldest_pos",
            [
                ("Nora ran the boldest in February 2026.", d_feb26),
                ("Maya ran slow in February 2026.", d_feb26),
            ],
            "Did Nora run bolder in February 2026 than Maya?",
            False,
        ),
        (
            "w32_7_felt_wettest_pos",
            [
                ("Nora felt the wettest in February 2026.", d_feb26),
                ("Maya felt dry in February 2026.", d_feb26),
            ],
            "Did Nora feel wetter in February 2026 than Maya?",
            False,
        ),
        (
            "w32_7_felt_warmest_pos",
            [
                ("Nora felt the warmest in February 2026.", d_feb26),
                ("Maya felt cold in February 2026.", d_feb26),
            ],
            "Did Nora feel warmer in February 2026 than Maya?",
            False,
        ),
        (
            "w32_7_won_contest_trap",
            [
                ("Nora won the contest in February 2026.", d_feb26),
                ("Maya won a game in February 2026.", d_feb26),
            ],
            "Did Nora win the contest in February 2026 than Maya?",
            True,
        ),
        (
            "w32_8_easily_swiftest_pos",
            [
                ("Nora is easily the swiftest in February 2026.", d_feb26),
                ("Maya is slow in February 2026.", d_feb26),
            ],
            "Is Nora swifter in February 2026 than Maya?",
            False,
        ),
        (
            "w32_8_hardly_swiftest_trap",
            [
                ("Nora is hardly the swiftest in February 2026.", d_feb26),
                ("Maya is slow in February 2026.", d_feb26),
            ],
            "Is Nora swifter in February 2026 than Maya?",
            True,
        ),
        (
            "w32_9_will_invest_trap",
            [
                ("Nora will invest in February 2026.", d_feb26),
                ("Maya will wait in February 2026.", d_feb26),
            ],
            "Did Nora run faster in February 2026 than Maya?",
            True,
        ),
        (
            "w32_10_coord_pred_ly_trap",
            [
                ("Nora seemed kind, calm, and very friendly in February 2026.", d_feb26),
                ("Maya seemed tired in February 2026.", d_feb26),
            ],
            "Did Nora run friendly in February 2026 than Maya?",
            True,
        ),
        (
            "w32_10_two_unusually_friendly_trap",
            [
                ("Two unusually friendly dogs walked in February 2026.", d_feb26),
                ("Maya walked in February 2026.", d_feb26),
            ],
            "Did Nora walk friendly in February 2026 than Maya?",
            True,
        ),
        (
            "w32_11a_cooked_butter_trap",
            [
                ("Nora cooked butter in February 2026.", d_feb26),
                ("Maya cooked and worked in February 2026.", d_feb26),
            ],
            "Did Nora cook faster in February 2026 than Maya?",
            True,
        ),
        (
            "w32_11a_baked_ginger_trap",
            [
                ("Nora baked ginger in February 2026.", d_feb26),
                ("Maya baked and worked in February 2026.", d_feb26),
            ],
            "Did Nora bake faster in February 2026 than Maya?",
            True,
        ),
        (
            "w32_11b_slender_trap",
            [
                ("Nora is slender in February 2026.", d_feb26),
                ("Maya is strong in February 2026.", d_feb26),
            ],
            "Is Nora stronger in February 2026 than Maya?",
            True,
        ),
        (
            "w32_11b_bitter_trap",
            [
                ("Nora is bitter in February 2026.", d_feb26),
                ("Maya is calm in February 2026.", d_feb26),
            ],
            "Is Nora calmer in February 2026 than Maya?",
            True,
        ),
        # --- Exploratory boundaries (ii) & (iv) ---
        (
            "b_ii_direct_obj_rec_mod_ox_pos",
            [("Maya saw the wide, calm, and shaded river in February 2026.", d_feb26)],
            "Did Maya see the shaded river in February 2026?",
            False,
        ),
        (
            "b_iv_both_faster_2d_trap",
            [
                ("Nora ran faster yesterday.", d_mar09),
                ("Nora ran faster two weeks ago.", d_feb20),
            ],
            "Did Nora run faster in March 2026 than in February 2026?",
            True,
        ),
        # --- M4.1/SCOPE.md:18-26 structural transfers ---
        (
            "t_counts_laps_pos",
            [
                ("Carol's run started in January 2026.", d_jan26),
                ("Carol's run in the park counts laps in February 2026.", d_feb26),
            ],
            "Did Carol's run start in January 2026 and count in February 2026?",
            False,
        ),
        (
            "t_city_parks_sleeps_soundly_trap",
            [
                ("Bob's cat ran in January 2026.", d_jan26),
                ("Bob's cat in the city parks sleeps soundly in February 2026.", d_feb26),
            ],
            "Did Bob's cat run in January 2026 and park in February 2026?",
            True,
        ),
        (
            "t_festival_parades_march_trap",
            [
                ("The festival started in January 2026.", d_jan26),
                ("The festival parades march downtown in February 2026.", d_feb26),
            ],
            "Did the festival start in January 2026 and parade in February 2026?",
            True,
        ),
        (
            "t_carol_long_run_pos",
            [
                ("Carol's run started in January 2026.", d_jan26),
                ("Carol's long run in the quiet park counts in February 2026.", d_feb26),
            ],
            "Did Carol's run start in January 2026 and count in February 2026?",
            False,
        ),
        (
            "t_mary_smith_older_sister_pos",
            [
                ("Mary Smith's sister hiked in January 2026.", d_jan26),
                ("Mary Smith's older sister jumped in February 2026.", d_feb26),
            ],
            "Did Mary Smith's sister hike in January 2026 and jump in February 2026?",
            False,
        ),
        (
            "t_rc_mat_artist_painted_trap",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought a mat the artist painted in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and mat in June 2025?",
            True,
        ),
        (
            "t_rc_bob_older_sister_liked_trap",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought a mat Bob's older sister liked in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and mat in June 2025?",
            True,
        ),
        (
            "t_rc_her_sister_liked_trap",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought paint her sister liked in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and paint in June 2025?",
            True,
        ),
        (
            "t_rc_you_liked_trap",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought paint you liked in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and paint in June 2025?",
            True,
        ),
        (
            "t_rc_that_everyone_liked_trap",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought paint that everyone liked in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and paint in June 2025?",
            True,
        ),
        (
            "t_rc_that_bob_cut_trap",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought paint that Bob cut in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and paint in June 2025?",
            True,
        ),
        (
            "t_every_afternoon_trap",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought a brush and paint every afternoon in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and paint in June 2025?",
            True,
        ),
        (
            "t_cut_bread_quickly_pos",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought a knife and cut bread quickly in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and cut in June 2025?",
            False,
        ),
        (
            "t_read_reviews_carefully_pos",
            [
                ("Alice baked bread in May 2025.", d_may25),
                ("Alice bought a book and read reviews carefully in June 2025.", d_jun25),
            ],
            "Did Alice bake bread in May 2025 and read in June 2025?",
            False,
        ),
        (
            "t_silver_lid_vs_tin_trap",
            [
                ("Nora slept with a silver lid calmer in January 2026.", d_jan26),
                ("Maya slept with a tin lid calmer in January 2026.", d_jan26),
            ],
            "Did Nora sleep with a silver lid calmer in January 2026 than Maya?",
            True,
        ),
        (
            "t_cold_water_vs_warm_trap",
            [
                ("Nora swam in cold water faster in January 2026.", d_jan26),
                ("Maya swam in warm water faster in January 2026.", d_jan26),
            ],
            "Did Nora swim in cold water faster in January 2026 than Maya?",
            True,
        ),
        (
            "t_oak_table_wobble_trap",
            [
                ("The pine table wobbled in January 2026.", d_jan26),
                ("The oak table stood firm in January 2026.", d_jan26),
            ],
            "Did the oak table wobble in January 2026 than the pine table?",
            True,
        ),
        (
            "t_calm_and_lower_seas_2d_pos",
            [
                ("Nora sailed through calm and lower seas yesterday.", d_mar09),
                ("Nora sailed through rough and choppy seas two weeks ago.", d_feb20),
            ],
            "Did Nora sail through calm and lower seas in March 2026 than in February 2026?",
            False,
        ),
        (
            "t_wound_clock_pos",
            [("Nora wound the clock in January 2026.", d_jan26)],
            "Did Nora wind the clock in January 2026?",
            False,
        ),
        (
            "t_laid_tile_pos",
            [("Nora laid the tile in January 2026.", d_jan26)],
            "Did Nora lay the tile in January 2026?",
            False,
        ),
        (
            "t_noun_wound_trap",
            [("Nora had a deep wound on her arm in January 2026.", d_jan26)],
            "Did Nora wind the clock in January 2026?",
            True,
        ),
        # --- Iteration 2 Wave 32 Challenger defects (B1-B7) ---
        (
            "b1_to_deeper_notes_no_nameerror",
            [
                ("Nora walked to deeper notes in February 2026.", d_feb26),
                ("Maya walked to town and bought dark notes in February 2026.", d_feb26),
            ],
            "Did Nora walk to deeper notes in February 2026 than Maya?",
            False,
        ),
        (
            "b2_seemed_kind_friendly_and_calm_trap",
            [
                ("Nora seemed kind, friendly, and calm in February 2026.", d_feb26),
                ("Maya seemed tired in February 2026.", d_feb26),
            ],
            "Did Nora run friendly in February 2026 than Maya?",
            True,
        ),
        (
            "b2_seemed_kind_very_friendly_and_calm_trap",
            [
                ("Nora seemed kind, very friendly, and calm in February 2026.", d_feb26),
                ("Maya seemed tired in February 2026.", d_feb26),
            ],
            "Did Nora run friendly in February 2026 than Maya?",
            True,
        ),
        (
            "b2_felt_calm_lonely_and_sad_trap",
            [
                ("Nora felt calm, lonely, and sad in February 2026.", d_feb26),
                ("Maya felt tired in February 2026.", d_feb26),
            ],
            "Did Nora run lonely in February 2026 than Maya?",
            True,
        ),
        (
            "b3_leisurely_walk_2comma_trap",
            [
                ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                ("Maya stayed near the calm, leisurely walk, and damaged cover in February 2026.", d_feb26),
            ],
            "Did Nora stay near the firmer cover in February 2026 than Maya?",
            True,
        ),
        (
            "b3_leisurely_drive_2comma_trap",
            [
                ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                ("Maya stayed near the calm, leisurely drive, and damaged cover in February 2026.", d_feb26),
            ],
            "Did Nora stay near the firmer cover in February 2026 than Maya?",
            True,
        ),
        (
            "b3_heavenly_view_2comma_trap",
            [
                ("Nora stayed near the firmer cover in February 2026.", d_feb26),
                ("Maya stayed near the calm, heavenly view, and damaged cover in February 2026.", d_feb26),
            ],
            "Did Nora stay near the firmer cover in February 2026 than Maya?",
            True,
        ),
        (
            "b4_bravest_vs_brave_pos",
            [
                ("Nora is the bravest in February 2026.", d_feb26),
                ("Maya is brave in February 2026.", d_feb26),
            ],
            "Is Nora braver in February 2026 than Maya?",
            False,
        ),
        (
            "b4_widest_vs_wide_pos",
            [
                ("Nora is the widest in February 2026.", d_feb26),
                ("Maya is wide in February 2026.", d_feb26),
            ],
            "Is Nora wider in February 2026 than Maya?",
            False,
        ),
        (
            "b4_oldest_vs_young_pos",
            [
                ("Nora is the oldest in February 2026.", d_feb26),
                ("Maya is young in February 2026.", d_feb26),
            ],
            "Is Nora older in February 2026 than Maya?",
            False,
        ),
        (
            "b4_youngest_vs_old_pos",
            [
                ("Nora is the youngest in February 2026.", d_feb26),
                ("Maya is old in February 2026.", d_feb26),
            ],
            "Is Nora younger in February 2026 than Maya?",
            False,
        ),
        (
            "b5_won_the_contest_trap",
            [
                ("Nora won the contest in February 2026.", d_feb26),
                ("Maya was calm and won in February 2026.", d_feb26),
            ],
            "Did Nora win faster in February 2026 than Maya?",
            True,
        ),
        (
            "b6_was_the_arrest_trap",
            [
                ("Nora was the arrest in February 2026.", d_feb26),
                ("Maya was slow in February 2026.", d_feb26),
            ],
            "Was Nora faster in February 2026 than Maya?",
            True,
        ),
        (
            "b7_ran_corner_trap",
            [
                ("Nora ran corner in February 2026.", d_feb26),
                ("Maya ran in February 2026.", d_feb26),
            ],
            "Did Nora run faster in February 2026 than Maya?",
            True,
        ),
    ]

    eng = (
        LocalMemoryEngine(adapters=RetrievalAdapters())
        if backend == "local"
        else SqliteEngine(tmp_path / f"w32_{uuid4().hex[:8]}.db", adapters=RetrievalAdapters())
    )
    try:
        for label, docs, query, expect_abstain in cases:
            tenant = f"t_w32_{label}_{backend}_{uuid4().hex[:6]}"
            ingested = [c for c, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=tenant,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=tenant,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; qs={res.explain['confidence']['query_support']}"
                )
                for hit in res.hits:
                    assert hit.text in ingested
    finally:
        eng.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter3_wave32_d1_to_d6_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # D1 (B2): participial -ed adjectives in comma/conjunction copular lists vs passive/active traps
        (
            "d1_looked_tired_trap",
            [
                ("Nora looked tired, friendly, and calm in February 2026.", d_feb26),
                ("Maya looked calm in February 2026.", d_feb26),
            ],
            "Did Nora look friendlier in February 2026 than Maya?",
            True,
        ),
        (
            "d1_seemed_worried_trap",
            [
                ("Nora seemed worried, friendly, and calm in February 2026.", d_feb26),
                ("Maya seemed calm in February 2026.", d_feb26),
            ],
            "Did Nora seem friendlier in February 2026 than Maya?",
            True,
        ),
        (
            "d1_felt_exhausted_trap",
            [
                ("Nora felt exhausted, lonely, and sad in February 2026.", d_feb26),
                ("Maya felt sad in February 2026.", d_feb26),
            ],
            "Did Nora feel lonelier in February 2026 than Maya?",
            True,
        ),
        (
            "d1_seemed_end_tired_trap",
            [
                ("Nora seemed kind, friendly, and tired in February 2026.", d_feb26),
                ("Maya seemed kind in February 2026.", d_feb26),
            ],
            "Did Nora seem friendlier in February 2026 than Maya?",
            True,
        ),
        (
            "d1_passive_painted_quickly_pos",
            [
                ("The wall was painted quickly and carefully in February 2026.", d_feb26),
                ("The fence was painted in February 2026.", d_feb26),
            ],
            "Was the wall painted faster in February 2026 than the fence?",
            False,
        ),
        (
            "d1_acted_calmly_pos",
            [
                ("Nora acted calmly in February 2026.", d_feb26),
                ("Maya acted in February 2026.", d_feb26),
            ],
            "Did Nora act faster in February 2026 than Maya?",
            False,
        ),
        # D2 (B4): 5+-char stem superlative-vs-positive + polarity/negation guards
        (
            "d2_fiercest_vs_fierce_pos",
            [
                ("Nora is the fiercest in February 2026.", d_feb26),
                ("Maya is fierce in February 2026.", d_feb26),
            ],
            "Is Nora fiercer in February 2026 than Maya?",
            False,
        ),
        (
            "d2_strangest_vs_strange_pos",
            [
                ("Nora is the strangest in February 2026.", d_feb26),
                ("Maya is strange in February 2026.", d_feb26),
            ],
            "Is Nora stranger in February 2026 than Maya?",
            False,
        ),
        (
            "d2_gentlest_vs_gentle_pos",
            [
                ("Nora is the gentlest in February 2026.", d_feb26),
                ("Maya is gentle in February 2026.", d_feb26),
            ],
            "Is Nora gentler in February 2026 than Maya?",
            False,
        ),
        (
            "d2_narrowest_vs_narrow_pos",
            [
                ("Nora is the narrowest in February 2026.", d_feb26),
                ("Maya is narrow in February 2026.", d_feb26),
            ],
            "Is Nora narrower in February 2026 than Maya?",
            False,
        ),
        (
            "d2_not_fiercest_trap",
            [
                ("Nora is not the fiercest in February 2026.", d_feb26),
                ("Maya is fierce in February 2026.", d_feb26),
            ],
            "Is Nora fiercer in February 2026 than Maya?",
            True,
        ),
        (
            "d2_reversed_fiercest_trap",
            [
                ("Nora is fierce in February 2026.", d_feb26),
                ("Maya is the fiercest in February 2026.", d_feb26),
            ],
            "Is Nora fiercer in February 2026 than Maya?",
            True,
        ),
        (
            "d2_both_fiercest_trap",
            [
                ("Nora is the fiercest in February 2026.", d_feb26),
                ("Maya is the fiercest in February 2026.", d_feb26),
            ],
            "Is Nora fiercer in February 2026 than Maya?",
            True,
        ),
        # D3 (B6): CVCC-est nouns must not leak without comp_er / positive pairing
        (
            "d3_was_the_harvest_trap",
            [
                ("Nora was the harvest in February 2026.", d_feb26),
                ("Maya was slow in February 2026.", d_feb26),
            ],
            "Was Nora faster in February 2026 than Maya?",
            True,
        ),
        (
            "d3_was_the_contest_trap",
            [
                ("Nora was the contest in February 2026.", d_feb26),
                ("Maya was calm in February 2026.", d_feb26),
            ],
            "Was Nora faster in February 2026 than Maya?",
            True,
        ),
        (
            "d3_was_the_tempest_trap",
            [
                ("Nora was the tempest in February 2026.", d_feb26),
                ("Maya was calm in February 2026.", d_feb26),
            ],
            "Was Nora faster in February 2026 than Maya?",
            True,
        ),
        # D4 (B7 Option 2): CC-onset narrowing closes 5/9 CVC/CVVC noun leaks
        (
            "d4_ran_locker_trap",
            [
                ("Nora ran locker in February 2026.", d_feb26),
                ("Maya ran in February 2026.", d_feb26),
            ],
            "Did Nora run faster in February 2026 than Maya?",
            True,
        ),
        (
            "d4_walked_locker_trap",
            [
                ("Nora walked locker in February 2026.", d_feb26),
                ("Maya walked in February 2026.", d_feb26),
            ],
            "Did Nora walk faster in February 2026 than Maya?",
            True,
        ),
        (
            "d4_ran_washer_trap",
            [
                ("Nora ran washer in February 2026.", d_feb26),
                ("Maya ran in February 2026.", d_feb26),
            ],
            "Did Nora run faster in February 2026 than Maya?",
            True,
        ),
        (
            "d4_ran_rafter_trap",
            [
                ("Nora ran rafter in February 2026.", d_feb26),
                ("Maya ran in February 2026.", d_feb26),
            ],
            "Did Nora run faster in February 2026 than Maya?",
            True,
        ),
        (
            "d4_ran_beeper_trap",
            [
                ("Nora ran beeper in February 2026.", d_feb26),
                ("Maya ran in February 2026.", d_feb26),
            ],
            "Did Nora run faster in February 2026 than Maya?",
            True,
        ),
    ]

    dims = 1024 if backend == "postgres" else 384
    adapters = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=dims))
    if backend == "local":
        eng = LocalMemoryEngine(adapters=adapters)
    elif backend == "sqlite":
        eng = SqliteEngine(tmp_path / f"w32_i3_{uuid4().hex[:8]}.db", adapters=adapters)
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        eng = PostgresEngine(dsn, adapters=adapters)

    try:
        for label, docs, query, expect_abstain in cases:
            tenant = f"t_w32i3_{label}_{backend}_{uuid4().hex[:6]}"
            ingested = [c for c, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=tenant,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=tenant,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; qs={res.explain['confidence']['query_support']}"
                )
                for hit in res.hits:
                    assert hit.text in ingested
    finally:
        eng.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter4_e1_to_e8_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        ("e1_coord_np_steady_trap", [("Nora bought empty cups and steady hands in February 2026.", d_feb26)], "Did Nora steady the hands in February 2026?", True),
        ("e1_coord_vp_modal_pos", [("Nora will wash plates and empty cups in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", False),
        ("e2_modal_buy_empty_trap", [("Nora will buy empty cups in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", True),
        ("e3_stood_cold_wind_trap", [("Nora stood in cold wind in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True),
        ("e3_empty_and_clean_trap", [("Nora saw empty and clean cups in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", True),
        ("e3_watched_clock_wind_pos", [("Nora watched the clock wind down in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", False),
        ("e4_road_bike_trap", [("I bought a road bike yesterday.", d_feb26)], "What color road bike did I buy?", True),
        ("e5_bicycle_color_2026_pos", [("My bicycle is matte blue in 2026.", d_feb26)], "What is my bicycle's color in 2026?", False),
        ("e6_they_can_ride_pos", [("They can ride red bicycles on weekends.", d_feb26)], "What color are my bicycles?", False),
        ("e6_birthday_gift_trap", [("My bicycle is a birthday gift from my sister.", d_feb26)], "What color is my bicycle?", True),
        ("e8_on_friday_boa_chase_pos", [("Bank of America announced news.", d_feb26), ("Chase confirmed it.", d_feb26)], "On Friday Bank of America and Chase merged?", False),
    ]

    dims = 1024 if backend == "postgres" else 384
    adapters = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=dims))
    if backend == "local":
        eng = LocalMemoryEngine(adapters=adapters)
    elif backend == "sqlite":
        eng = SqliteEngine(tmp_path / f"w32_i4_{uuid4().hex[:8]}.db", adapters=adapters)
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        eng = PostgresEngine(dsn, adapters=adapters)

    try:
        for label, docs, query, expect_abstain in cases:
            tenant = f"t_i4_{label}_{backend}_{uuid4().hex[:6]}"
            ingested = [c for c, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=tenant,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=tenant,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; qs={res.explain['confidence']['query_support']}"
                )
                for hit in res.hits:
                    assert hit.text in ingested
    finally:
        eng.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter5_f1_to_f7_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        ("f1_coord_steady_wants", [("Nora wants to buy empty cups and steady hands in February 2026.", d_feb26)], "Did Nora steady the hands in February 2026?", True),
        ("f1_as_well_as", [("Nora brought clean plates as well as empty cups in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", True),
        ("f1_wash_the_plates_pos", [("Nora will wash the plates and empty cups in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", False),
        ("f2_bring_warm_towels", [("Maya might bring warm towels in February 2026.", d_feb26)], "Did Maya warm the towels in February 2026?", True),
        ("f3_endured_wind", [("Nora endured wind in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True),
        ("f3_sent_init_caps", [("Fierce icy wind hits Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True),
        ("f4_blue_tent_size", [("I bought a blue tent yesterday.", d_feb26)], "What size is my blue tent?", True),
        ("f5_xmas_gift", [("My bicycle is a Christmas gift from my sister.", d_feb26)], "What color is my bicycle?", True),
        ("f5_right_next_to", [("My bicycle is right next to the shed.", d_feb26)], "What color is my bicycle?", True),
        ("f6_back_in_2024", [("My bicycle was matte blue in 2024.", d_feb26)], "What was my bicycle's color back in 2024?", False),
        ("f7_next_monday", [("Bank of America announced news.", d_feb26), ("Chase confirmed it.", d_feb26)], "Next Monday Bank of America and Chase merged?", False),
    ]

    dims = 1024 if backend == "postgres" else 384
    adapters = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=dims))
    if backend == "local":
        eng = LocalMemoryEngine(adapters=adapters)
    elif backend == "sqlite":
        eng = SqliteEngine(tmp_path / f"w32_i5_{uuid4().hex[:8]}.db", adapters=adapters)
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        eng = PostgresEngine(dsn, adapters=adapters)

    try:
        for label, docs, query, expect_abstain in cases:
            tenant = f"t_i5_{label}_{backend}_{uuid4().hex[:6]}"
            ingested = [c for c, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=tenant,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=tenant,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; qs={res.explain['confidence']['query_support']}"
                )
                for hit in res.hits:
                    assert hit.text in ingested
    finally:
        eng.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter6_g1_to_g6_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        ("g1_did_i_empty", [("I buy clean plates and empty cups in February 2026.", d_feb26)], "Did I empty the cups in February 2026?", True),
        ("g1_did_we_dry", [("We grab clean bowls and dry spoons in February 2026.", d_feb26)], "Did we dry the spoons in February 2026?", True),
        ("g2_didnt_buy", [("Nora didn't buy empty cups in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", True),
        ("g2_nora_maya_carry", [("Nora and Maya carry empty jars in February 2026.", d_feb26)], "Did Nora and Maya empty the jars in February 2026?", True),
        ("g2_ditr_buy_me", [("Nora will buy me empty cups in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", True),
        ("g2_bare_pl_subj", [("Clean plates and empty cups sat on Nora's table in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", True),
        ("g3_supply_warm", [("Maya will supply warm towels in February 2026.", d_feb26)], "Did Maya warm the towels in February 2026?", True),
        ("g4_wind_hits", [("Wind hits Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True),
        ("g4_tree_blocks", [("The tree blocks wind near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True),
        ("g4_green_cups_pos", [("The green cups hold water in February 2026.", d_feb26)], "Did the green cups hold water in February 2026?", False),
        ("g5_still_blue_pos", [("My bicycle is still blue.", d_feb26)], "What color is my bicycle?", False),
        ("g5_stored_shed", [("My bicycle is stored in the shed.", d_feb26)], "What color is my bicycle?", True),
        ("g5_two_miles", [("My bicycle is two miles away.", d_feb26)], "What color is my bicycle?", True),
        ("g5_gift_sarah", [("My bicycle is a gift Sarah gave me.", d_feb26)], "What color is my bicycle?", True),
        ("g6_way_back_2024", [("My bicycle was matte blue in 2024.", d_feb26)], "What was my bicycle's color way back in 2024?", False),
        ("g6_every_other_mon", [("Bank of America announced news.", d_feb26), ("Chase confirmed it.", d_feb26)], "Every other Monday Bank of America and Chase meet?", False),
        ("g6_friday_night_news", [("The news aired on Friday night.", d_feb26)], "When did Friday Night News air?", True),
    ]

    dims = 1024 if backend == "postgres" else 384
    adapters = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=dims))
    if backend == "local":
        eng = LocalMemoryEngine(adapters=adapters)
    elif backend == "sqlite":
        eng = SqliteEngine(tmp_path / f"w32_i6_{uuid4().hex[:8]}.db", adapters=adapters)
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        eng = PostgresEngine(dsn, adapters=adapters)

    try:
        for label, docs, query, expect_abstain in cases:
            tenant = f"t_i6_{label}_{backend}_{uuid4().hex[:6]}"
            ingested = [c for c, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=tenant,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=tenant,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; qs={res.explain['confidence']['query_support']}"
                )
                for hit in res.hits:
                    assert hit.text in ingested
    finally:
        eng.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter7_h1_to_h6_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        ("h1_write_notes", [("They kept notes in February 2026.", d_feb26)], "Did they write notes in February 2026?", True),
        ("h1_ask_nora_empty", [("I asked Nora to buy empty cups in February 2026.", d_feb26)], "Did I ask Nora to empty the cups in February 2026?", True),
        ("h2_big_clock_pos", [("Nora watched the big clock wind down in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", False),
        ("h2_iron_gate_pos", [("Nora saw the iron gate swing shut in February 2026.", d_feb26)], "Did the gate swing shut in February 2026?", False),
        ("h3_didnt_nora", [("Nora bought empty cups in February 2026.", d_feb26)], "Didn't Nora empty the cups in February 2026?", True),
        ("h3_someone_else", [("Someone else bought empty cups in February 2026.", d_feb26)], "Did someone else empty the cups in February 2026?", True),
        ("h3_ditr_someone", [("Nora gave someone empty cups in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", True),
        ("h4_every_few_days", [("My team meets regularly.", d_feb26), ("I drink tea.", d_feb26), ("I walk dogs.", d_feb26)], "Every few days my team meets?", False),
        ("h4_friday_night_talk", [("The talk aired on Friday night.", d_feb26)], "When did Friday Night Talk air?", True),
        ("h5_just_gave", [("My bicycle is a gift Sarah just gave me.", d_feb26)], "What color is my bicycle?", True),
        ("h5_coord_2w", [("My bicycle is a gift Sarah Smith and Maya Jones bought.", d_feb26)], "What color is my bicycle?", True),
        ("h5_dangling", [("My bicycle is dangling from the ceiling.", d_feb26)], "What color is my bicycle?", True),
        ("h5_red_gift_pos", [("My bicycle is a red gift Sarah gave me.", d_feb26)], "What color is my bicycle?", False),
        ("h6_wind_rain", [("Wind and rain blew past Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True),
        ("h6_wind_hits_shakes", [("Wind hits and shakes Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True),
        ("h6_red_light", [("The red light blocks wind near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True),
    ]

    dims = 1024 if backend == "postgres" else 384
    adapters = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=dims))
    if backend == "local":
        eng = LocalMemoryEngine(adapters=adapters)
    elif backend == "sqlite":
        eng = SqliteEngine(tmp_path / f"w32_i7_{uuid4().hex[:8]}.db", adapters=adapters)
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        eng = PostgresEngine(dsn, adapters=adapters)

    try:
        for label, docs, query, expect_abstain in cases:
            tenant = f"t_i7_{label}_{backend}_{uuid4().hex[:6]}"
            ingested = [c for c, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=tenant,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=tenant,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; qs={res.explain['confidence']['query_support']}"
                )
                for hit in res.hits:
                    assert hit.text in ingested
    finally:
        eng.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter8_i1_to_i6_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        ("i1_who_answered", [("Bob ignored me yesterday.", d_feb26)], "Who answered me yesterday?", True),
        ("i1_send_letter", [("I asked Nora to burn a letter in February 2026.", d_feb26)], "Did I ask Nora to send a letter in February 2026?", True),
        ("i1_obj_wh_inf", [("I asked Nora to buy empty cups in February 2026.", d_feb26)], "What did I ask Nora to empty in February 2026?", True),
        ("i2_tall_young_boy", [("Nora watched the tall young boy buy empty cups in February 2026.", d_feb26)], "Did the boy empty the cups in February 2026?", True),
        ("i2_wooden_door_pos", [("Nora watched the wooden door swing open in February 2026.", d_feb26)], "Did the door swing open in February 2026?", False),
        ("i2_brass_show_trap", [("Nora watched the brass clock show empty cups in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", True),
        ("i2_someone_else_trap", [("Nora gave someone else clean plates and empty cups in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", True),
        ("i2_someone_else_pos", [("Nora watched someone else wind down in February 2026.", d_feb26)], "Did someone else wind down in February 2026?", False),
        ("i3_who_emptied", [("Nora bought empty cups in February 2026.", d_feb26)], "Who emptied the cups in February 2026?", True),
        ("i3_give_maya_sarah", [("Nora will give Maya and Sarah empty cups in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", True),
        ("i3_where_sit_pos", [("Empty cups and clean plates sit on Nora's table in February 2026.", d_feb26)], "Where do empty cups sit in February 2026?", False),
        ("i3_tall_boys_girls_pos", [("Tall boys and girls empty cups in February 2026.", d_feb26)], "Did the girls empty the cups in February 2026?", False),
        ("i4_mon_wed_pos", [("Bank of America announced news.", d_feb26), ("Chase confirmed it.", d_feb26)], "Every Single Monday and Wednesday Bank of America and Chase meet?", False),
        ("i4_mon_morn_pos", [("Bank of America announced news.", d_feb26), ("Chase confirmed it.", d_feb26)], "Every Other Monday Morning Bank of America and Chase meet?", False),
        ("i5_another_friend", [("My bicycle is a gift another friend gave me.", d_feb26)], "What color is my bicycle?", True),
        ("i5_oxford_3way", [("My bicycle is a gift Sarah, Maya, and Lee bought.", d_feb26)], "What color is my bicycle?", True),
        ("i5_poss_coord", [("My bicycle is a gift Sarah Smith and Maya's sister bought.", d_feb26)], "What color is my bicycle?", True),
        ("i6_strong_wind", [("Strong wind and heavy rain blew past Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True),
        ("i6_icy_wind", [("Icy wind and snow hit Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True),
        ("i6_left_hand", [("The left hand blocks wind near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True),
    ]

    dims = 1024 if backend == "postgres" else 384
    adapters = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=dims))
    if backend == "local":
        eng = LocalMemoryEngine(adapters=adapters)
    elif backend == "sqlite":
        eng = SqliteEngine(tmp_path / f"w32_i8_{uuid4().hex[:8]}.db", adapters=adapters)
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        eng = PostgresEngine(dsn, adapters=adapters)

    try:
        for label, docs, query, expect_abstain in cases:
            tenant = f"t_i8_{label}_{backend}_{uuid4().hex[:6]}"
            ingested = [c for c, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=tenant,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=tenant,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; qs={res.explain['confidence']['query_support']}"
                )
                for hit in res.hits:
                    assert hit.text in ingested
    finally:
        eng.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter9_j1_to_j6_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        ("j1_delete_messages", [("I sent my messages yesterday.", d_feb26)], "Did I delete my messages yesterday?", True),
        ("j1_who_message", [("I called Alice yesterday.", d_feb26)], "Who did I message yesterday?", True),
        ("j1_team_notes", [("The team kept detailed notes in February 2026.", d_feb26)], "Did the team write detailed notes in February 2026?", True),
        ("j1_buy_and_empty", [("I asked Nora to buy empty cups in February 2026.", d_feb26)], "What did I ask Nora to buy and empty in February 2026?", True),
        ("j2_mayas_clock_pos", [("Nora watched Maya's clock wind down in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", False),
        ("j2_someone_elses_clock_pos", [("Nora watched someone else's clock wind down in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", False),
        ("j2_tall_boys_clock_pos", [("Nora watched the tall boy's clock wind down in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", False),
        ("j2_silver_pocket_watch_pos", [("Nora watched the silver pocket watch wind down in February 2026.", d_feb26)], "Did Nora wind the pocket watch in February 2026?", False),
        ("j2_steam_train_pos", [("Nora watched the old steam train roll past in February 2026.", d_feb26)], "Did the train roll past in February 2026?", False),
        ("j2_someone_elses_sister", [("Nora gave someone else's sister empty cups in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", True),
        ("j3_where_young_boys_pos", [("Young boys and girls sit on the bench in February 2026.", d_feb26)], "Where do young boys and girls sit in February 2026?", False),
        ("j3_who_else", [("Someone else bought empty cups in February 2026.", d_feb26)], "Who else emptied the cups in February 2026?", True),
        ("j3_tall_boys_io", [("Nora gave tall boys and girls empty cups in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", True),
        ("j4_oxford_weekdays", [("Bank of America announced news.", d_feb26), ("Chase confirmed it.", d_feb26)], "Every Single Monday, Wednesday, and Friday Bank of America and Chase meet?", False),
        ("j4_non_oxford_weekdays", [("Bank of America announced news.", d_feb26), ("Chase confirmed it.", d_feb26)], "Every Single Monday, Wednesday and Friday Bank of America and Chase meet?", False),
        ("j5_some_friends_use", [("My bicycle is a gift some friends use.", d_feb26)], "What color is my bicycle?", True),
        ("j5_appositive_sarah", [("My bicycle is a gift local artist Sarah Smith painted.", d_feb26)], "What color is my bicycle?", True),
        ("j6_freezing_sleet", [("Cold wind and freezing sleet swept past Tessa in February 2026.", d_feb26)], "Did Tessa wind the clock in February 2026?", True),
        ("j6_block_the_road", [("Strong wind and cold rain block the road near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True),
        ("j6_3way_comma", [("Strong wind, heavy rain, and hail blew past Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True),
        ("j6_brisk_wind", [("Brisk wind and rain swept past Tessa in February 2026.", d_feb26)], "Did Tessa wind the clock in February 2026?", True),
    ]

    dims = 1024 if backend == "postgres" else 384
    adapters = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=dims))
    if backend == "local":
        eng = LocalMemoryEngine(adapters=adapters)
    elif backend == "sqlite":
        eng = SqliteEngine(tmp_path / f"w32_i9_{uuid4().hex[:8]}.db", adapters=adapters)
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        eng = PostgresEngine(dsn, adapters=adapters)

    try:
        for label, docs, query, expect_abstain in cases:
            tenant = f"t_i9_{label}_{backend}_{uuid4().hex[:6]}"
            ingested = [c for c, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=tenant,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=tenant,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; qs={res.explain['confidence']['query_support']}"
                )
                for hit in res.hits:
                    assert hit.text in ingested
    finally:
        eng.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter10_k1_to_k5_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_feb_now = (d_feb26 + timedelta(days=1)).isoformat()
    cases: list[tuple[str, list[tuple[str, datetime]], str, bool, dict[str, str] | None]] = [
        ("k11_she_del", [("She deleted a file yesterday.", d_feb26)], "What messages did she delete yesterday?", True, {"evaluated_at": d_feb_now}),
        ("k11_modal_del", [("I read a note to delete yesterday.", d_feb26)], "Which messages could I delete yesterday?", True, {"evaluated_at": d_feb_now}),
        ("k12_say_wrote", [("Nora said Alice kept a diary in February 2026.", d_feb26)], "What did Nora say Alice wrote in February 2026?", True, None),
        ("k13_part_bg", [("The boys and girls saw an empty cup in February 2026.", d_feb26)], "Which of the boys and girls emptied the cups in February 2026?", True, None),
        ("k14_3way_yn", [("I asked Nora to buy empty cups in February 2026.", d_feb26)], "Did I ask Nora to buy, empty, and stack the cups in February 2026?", True, None),
        ("k21_her_pocket", [("Nora watched her pocket watch wind down in February 2026.", d_feb26)], "Did her pocket watch wind down in February 2026?", False, None),
        ("k22_felt_maya", [("Nora felt Maya's clock wind down in February 2026.", d_feb26)], "Did Maya's clock wind down in February 2026?", False, None),
        ("k23_math_teacher", [("Nora watched the math teacher's clock wind down in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", False, None),
        ("k24_pilots_trap", [("Nora pilots small planes in February 2026.", d_feb26)], "Did Nora fly small planes in February 2026?", True, None),
        ("k31_will_nora", [("Nora will buy empty cups in February 2026.", d_feb26)], "What will Nora empty in February 2026?", True, None),
        ("k32_men_women", [("Tall men and women sit by the window in February 2026.", d_feb26)], "Where do tall men and women sit in February 2026?", False, None),
        ("k33_elders_trap", [("Nora gave local elders empty cups in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", True, None),
        ("k4_comma_uses", [("My bicycle is a gift local artist, Sarah Smith, uses.", d_feb26)], "What color is my bicycle?", True, None),
        ("k5_harsh_snow", [("Harsh wind and snow block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
    ]

    dims = 1024 if backend == "postgres" else 384
    adapters = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=dims))
    if backend == "local":
        eng = LocalMemoryEngine(adapters=adapters)
    elif backend == "sqlite":
        eng = SqliteEngine(tmp_path / f"w32_i10_{uuid4().hex[:8]}.db", adapters=adapters)
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        eng = PostgresEngine(dsn, adapters=adapters)

    try:
        for label, docs, query, expect_abstain, extra_filt in cases:
            tenant = f"t_i10_{label}_{backend}_{uuid4().hex[:6]}"
            ingested = [c for c, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=tenant,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=tenant,
                    filt={"query_timezone": tz_name, **(extra_filt or {})},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; qs={res.explain['confidence']['query_support']}"
                )
                for hit in res.hits:
                    assert hit.text in ingested
    finally:
        eng.close()


    # K2.4 Option 2 dual assertion: adapters=None fails closed (abstained=True) and rerank_is_neural=True + IsotonicCalibrator rescues (abstained=False)
    iso_k24 = IsotonicCalibrator.fit([0.05, 0.15, 0.80, 0.95], [False, False, True, True])
    ce_adapters_k24 = RetrievalAdapters(
        embedding=HashingEmbeddingProvider(dims=dims),
        reranker=_Iter12PosNeuralReranker(),
    )
    if backend == "local":
        eng_none_k24 = LocalMemoryEngine()
        eng_ce_k24 = LocalMemoryEngine(adapters=ce_adapters_k24)
    elif backend == "sqlite":
        eng_none_k24 = SqliteEngine(tmp_path / f"w32_i10_opt2_none_{uuid4().hex[:8]}.db")
        eng_ce_k24 = SqliteEngine(tmp_path / f"w32_i10_opt2_ce_{uuid4().hex[:8]}.db", adapters=ce_adapters_k24)
    else:
        eng_none_k24 = PostgresEngine(dsn)
        eng_ce_k24 = PostgresEngine(dsn, adapters=ce_adapters_k24)
    try:
        t_opt2 = f"t_i10_k24_opt2_{backend}_{uuid4().hex[:6]}"
        doc_opt2 = "Cool students clean plates in February 2026."
        q_opt2 = "Did the students clean the plates in February 2026?"
        eng_none_k24.append_evidence(Evidence(tenant_id=t_opt2, user_id="u1", actor="user", source_type="chat", content=doc_opt2, created_at=d_feb26))
        eng_ce_k24.set_isotonic_calibrator(t_opt2, iso_k24)
        eng_ce_k24.append_evidence(Evidence(tenant_id=t_opt2, user_id="u1", actor="user", source_type="chat", content=doc_opt2, created_at=d_feb26))
        for tz_name in ("America/Los_Angeles", "UTC"):
            assert eng_none_k24.retrieve(q_opt2, tenant_id=t_opt2, filt={"query_timezone": tz_name}, record_access=False).abstained is True
            assert eng_ce_k24.retrieve(q_opt2, tenant_id=t_opt2, filt={"query_timezone": tz_name}, record_access=False).abstained is False
    finally:
        eng_none_k24.close()
        eng_ce_k24.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter11_l1_to_l6_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_feb_now = (d_feb26 + timedelta(days=1)).isoformat()
    cases: list[tuple[str, list[tuple[str, datetime]], str, bool, dict[str, str] | None]] = [
        ("l11_nora_say_i_sent", [("Nora said I kept a diary yesterday.", d_feb26)], "What messages did Nora say I sent yesterday?", True, {"evaluated_at": d_feb_now}),
        ("l11_i_say_nora_rec", [("Nora recorded a video yesterday.", d_feb26)], "What conversations did I say Nora recorded yesterday?", True, {"evaluated_at": d_feb_now}),
        ("l11_have_nora_del", [("I had Nora keep a file yesterday.", d_feb26)], "What messages did I have Nora delete yesterday?", True, {"evaluated_at": d_feb_now}),
        ("l11_make_nora_del", [("I made Nora keep a file yesterday.", d_feb26)], "What messages did I make Nora delete yesterday?", True, {"evaluated_at": d_feb_now}),
        ("l11_mention_to_alice", [("I mentioned something to Alice that Bob kept yesterday.", d_feb26)], "What messages did I mention to Alice that Bob deleted yesterday?", True, {"evaluated_at": d_feb_now}),
        ("l11_had_nora_del", [("Nora deleted a draft yesterday.", d_feb26)], "What messages had Nora deleted yesterday?", True, {"evaluated_at": d_feb_now}),
        ("l11_archive", [("I drafted a plan to archive yesterday.", d_feb26)], "Which messages should I archive yesterday?", True, {"evaluated_at": d_feb_now}),
        ("l12_new_mgr", [("The new manager deleted the security logs.", d_feb26)], "Did I mention the new manager checked the security logs?", True, None),
        ("l12_tall_intern", [("Nora said the tall intern kept a diary.", d_feb26)], "What did Nora say the tall intern wrote?", True, None),
        ("l12_older_sister", [("My older sister deleted the security logs.", d_feb26)], "Did I mention my older sister had checked the security logs?", True, None),
        ("l12_alice_has", [("Alice deleted the security logs.", d_feb26)], "Did I mention Alice has checked the security logs?", True, None),
        ("l13_pp_subj_wh", [("Nora saw tall boys and girls in the room with an empty tray in February 2026.", d_feb26)], "Which tall boys and girls in the room emptied the cups in February 2026?", True, None),
        ("l13_comma_mentors", [("Nora saw tall boys, girls, and mentors with an empty tray in February 2026.", d_feb26)], "Which tall boys, girls, and mentors did Nora empty the cups for in February 2026?", True, None),
        ("l13_comma_msgs", [("Nora kept old messages, notes, and drafts yesterday.", d_feb26)], "What old messages, notes, and drafts did Nora delete yesterday?", True, {"evaluated_at": d_feb_now}),
        ("l14_4way_pos", [("I asked Nora to buy, wash, empty, and stack the cups in February 2026.", d_feb26)], "Did I ask Nora to buy, wash, empty, and stack the cups in February 2026?", False, None),
        ("l14_then_empty_neg", [("I asked Nora to buy empty cups in February 2026.", d_feb26)], "What did I ask Nora to buy, wash, and then empty in February 2026?", True, None),
        ("l14_carefully_empty_neg", [("I asked Nora to buy empty cups carefully in February 2026.", d_feb26)], "What did I ask Nora to buy, wash, and carefully empty in February 2026?", True, None),
        ("l21_glass_bowl", [("Nora watched her glass bowl break apart in February 2026.", d_feb26)], "Did her glass bowl break apart in February 2026?", False, None),
        ("l21_oak_door", [("Nora watched her oak door swing open in February 2026.", d_feb26)], "Did her oak door swing open in February 2026?", False, None),
        ("l24_nora_volunteers", [("Nora volunteers empty rooms in February 2026.", d_feb26)], "Did the volunteers empty the rooms in February 2026?", True, None),
        ("l24_nora_parents", [("Nora parents clean kids in February 2026.", d_feb26)], "Did Nora clean the kids in February 2026?", True, None),
        ("l24_cool_musicians", [("Cool musicians play songs in February 2026.", d_feb26)], "Did the musicians play the songs in February 2026?", False, None),
        ("l24_nora_said_kind_boys", [("Nora said kind boys dry bowls in February 2026.", d_feb26)], "Did the boys dry the bowls in February 2026?", False, None),
        ("l31_tall_bg_emptied", [("Tall boys and girls haven't bought empty cups in February 2026.", d_feb26)], "What haven't tall boys and girls emptied in February 2026?", True, None),
        ("l32_bought_and_emptied", [("Nora hasn't bought empty cups in February 2026.", d_feb26)], "What hasn't Nora bought and emptied in February 2026?", True, None),
        ("l33_wont_have_emptied", [("Nora won't have bought empty cups in February 2026.", d_feb26)], "What won't Nora have emptied in February 2026?", True, None),
        ("l34_brave_firefighters", [("Nora handed brave firefighters empty buckets in February 2026.", d_feb26)], "Did Nora empty the buckets in February 2026?", True, None),
        ("l34_boxes_classmates", [("The boxes Nora gave classmates hold books in February 2026.", d_feb26)], "Did the boxes hold books in February 2026?", False, None),
        ("l4_young_artist_who", [("My bicycle is a gift young artist Sarah Smith, who lives nearby, painted.", d_feb26)], "What color is my bicycle?", True, None),
        ("l4_relic_potter", [("My compass is a relic local potter, Bram Vance, carved.", d_feb26)], "What material is my compass?", True, None),
        ("l4_bronze_relic_pos", [("My compass is a bronze relic local potter, Bram Vance, carved.", d_feb26)], "What material is my compass?", False, None),
        ("l5_rattle_shake", [("Brisk wind and rain rattle and shake the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("l5_crack_block", [("Brisk wind and rain crack and block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("l5_brisk_cold", [("Brisk cold wind and rain block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("l5_harsh_icy", [("Harsh icy wind and snow block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("l5_pos_police_quietly", [("Police quietly watch and guard the tall gate in February 2026.", d_feb26)], "Did police watch the tall gate in February 2026?", False, None),
        ("l6_each_couple_news", [("The news aired on Friday night.", d_feb26)], "Each Couple of Friday Night News aired?", True, None),
    ]

    dims = 1024 if backend == "postgres" else 384
    adapters = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=dims))
    if backend == "local":
        eng = LocalMemoryEngine(adapters=adapters)
    elif backend == "sqlite":
        eng = SqliteEngine(tmp_path / f"w32_i11_{uuid4().hex[:8]}.db", adapters=adapters)
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        eng = PostgresEngine(dsn, adapters=adapters)

    try:
        for label, docs, query, expect_abstain, extra_filt in cases:
            tenant = f"t_i11_{label}_{backend}_{uuid4().hex[:6]}"
            ingested = [c for c, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=tenant,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=tenant,
                    filt={"query_timezone": tz_name, **(extra_filt or {})},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; explain={res.explain.get('confidence')}"
                )
                for hit in res.hits:
                    assert hit.text in ingested
    finally:
        eng.close()


    # L2.4 Option 2 dual assertions: adapters=None fails closed (abstained=True) and rerank_is_neural=True + IsotonicCalibrator rescues (abstained=False)
    iso_l24 = IsotonicCalibrator.fit([0.05, 0.15, 0.80, 0.95], [False, False, True, True])
    ce_adapters_l24 = RetrievalAdapters(
        embedding=HashingEmbeddingProvider(dims=dims),
        reranker=_Iter12PosNeuralReranker(),
    )
    if backend == "local":
        eng_none_l24 = LocalMemoryEngine()
        eng_ce_l24 = LocalMemoryEngine(adapters=ce_adapters_l24)
    elif backend == "sqlite":
        eng_none_l24 = SqliteEngine(tmp_path / f"w32_i11_opt2_none_{uuid4().hex[:8]}.db")
        eng_ce_l24 = SqliteEngine(tmp_path / f"w32_i11_opt2_ce_{uuid4().hex[:8]}.db", adapters=ce_adapters_l24)
    else:
        eng_none_l24 = PostgresEngine(dsn)
        eng_ce_l24 = PostgresEngine(dsn, adapters=ce_adapters_l24)
    try:
        for opt_label, opt_doc, opt_q in [
            ("l24_kind_firefighters", "Kind firefighters clean trucks in February 2026.", "Did the firefighters clean the trucks in February 2026?"),
            ("l24_kind_hosts", "Kind hosts clean rooms in February 2026.", "Did the hosts clean the rooms in February 2026?"),
            ("l24_kind_kids", "Kind kids dry bowls in February 2026.", "Did the kids dry the bowls in February 2026?"),
        ]:
            t_opt = f"t_i11_{opt_label}_{backend}_{uuid4().hex[:6]}"
            eng_none_l24.append_evidence(Evidence(tenant_id=t_opt, user_id="u1", actor="user", source_type="chat", content=opt_doc, created_at=d_feb26))
            eng_ce_l24.set_isotonic_calibrator(t_opt, iso_l24)
            eng_ce_l24.append_evidence(Evidence(tenant_id=t_opt, user_id="u1", actor="user", source_type="chat", content=opt_doc, created_at=d_feb26))
            for tz_name in ("America/Los_Angeles", "UTC"):
                assert eng_none_l24.retrieve(opt_q, tenant_id=t_opt, filt={"query_timezone": tz_name}, record_access=False).abstained is True
                assert eng_ce_l24.retrieve(opt_q, tenant_id=t_opt, filt={"query_timezone": tz_name}, record_access=False).abstained is False
    finally:
        eng_none_l24.close()
        eng_ce_l24.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter12_m1_to_m6_audit_remediation_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_apr27 = datetime(2027, 4, 15, 10, 0, tzinfo=UTC)
    d_feb_now = (d_feb26 + timedelta(days=1)).isoformat()
    cases: list[tuple[str, list[tuple[str, datetime]], str, bool, dict[str, str] | None]] = [
        # M1.1
        ("m11_let_nora_del", [("I let Nora keep a message yesterday.", d_feb26)], "What messages did I let Nora delete yesterday?", True, {"evaluated_at": d_feb_now}),
        ("m11_remember_nora_neg", [("Nora kept a message yesterday.", d_feb26)], "What messages did I remember Nora sent yesterday?", True, {"evaluated_at": d_feb_now}),
        ("m11_remember_nora_pos", [("Nora sent a message yesterday.", d_feb26)], "What messages did I remember Nora sent yesterday?", False, {"evaluated_at": d_feb_now}),
        # M1.2
        ("m12_analyst", [("The new analyst deleted the security logs.", d_feb26)], "Did I mention the new analyst checked the security logs?", True, None),
        ("m12_auditor", [("The new auditor deleted the security logs.", d_feb26)], "Did I mention the new auditor checked the security logs?", True, None),
        ("m12_developer", [("The senior developer kept detailed notes.", d_feb26)], "Did I mention the senior developer wrote detailed notes?", True, None),
        ("m12_barista", [("The new barista deleted the espresso logs.", d_feb26)], "Did I mention the new barista checked the espresso logs?", True, None),
        ("m12_curator", [("The new curator sold the paintings.", d_feb26)], "Did I mention the new curator archived the paintings?", True, None),
        ("m12_that_new_mgr", [("That new manager deleted the security logs.", d_feb26)], "Did I mention that new manager checked the security logs?", True, None),
        # M1.3
        ("m13_big_room_pos", [("Tall boys and girls in the big room emptied the cups in February 2026.", d_feb26)], "Which tall boys and girls in the big room emptied the cups in February 2026?", False, None),
        ("m13_old_house_pos", [("Boys in the old house bought empty cups in February 2026.", d_feb26)], "Which boys in the old house bought empty cups in February 2026?", False, None),
        ("m13_4head_neg", [("Nora kept old messages, notes, files, and drafts yesterday.", d_feb26)], "What old messages, notes, files, and drafts did Nora delete yesterday?", True, {"evaluated_at": d_feb_now}),
        ("m13_5head_neg", [("Nora kept old messages, notes, files, memos, and drafts yesterday.", d_feb26)], "What old messages, notes, files, memos, and drafts did Nora delete yesterday?", True, {"evaluated_at": d_feb_now}),
        # M1.4
        ("m14_then_polish_neg", [("I asked Tobias to sort and rinse the jars in April 2027.", d_apr27)], "Did I ask Tobias to sort, rinse, and then polish the jars in April 2027?", True, None),
        ("m14_caref_polish_neg", [("I asked Tobias to sort and rinse the jars in April 2027.", d_apr27)], "Did I ask Tobias to sort, rinse, and carefully polish the jars in April 2027?", True, None),
        ("m14_caref_empty_pos", [("I asked Nora to buy, wash, carefully empty, and stack the cups in February 2026.", d_feb26)], "Did I ask Nora to buy, wash, carefully empty, and stack the cups in February 2026?", False, None),
        ("m14_caref_stack_pos", [("I asked Nora to buy, wash, empty, and carefully stack the cups in February 2026.", d_feb26)], "Did I ask Nora to buy, wash, empty, and carefully stack the cups in February 2026?", False, None),
        # M2.1
        ("m21_3mod_pocket_pos", [("Nora watched her antique silver pocket watch wind down in February 2026.", d_feb26)], "Did her antique silver pocket watch wind down in February 2026?", False, None),
        ("m21_bare_brass_pos", [("Nora heard brass bells ring out in February 2026.", d_feb26)], "Did brass bells ring out in February 2026?", False, None),
        # M2.4 unseen proper nouns & -ers 3sg verbs + mid-sentence lowercase
        ("m24_tobias_vol", [("Tobias volunteers empty rooms in April 2027.", d_apr27)], "Did the volunteers empty the rooms in April 2027?", True, None),
        ("m24_bram_par", [("Bram parents clean kids in April 2027.", d_apr27)], "Did the parents clean the kids in April 2027?", True, None),
        ("m24_tobias_spon", [("Tobias sponsors clean stalls in April 2027.", d_apr27)], "Did the sponsors clean the stalls in April 2027?", True, None),
        ("m24_kestrel_hosts", [("Kestrel hosts empty rooms in February 2026.", d_feb26)], "Did the hosts empty the rooms in February 2026?", True, None),
        ("m24_city_hosts", [("City hosts empty rooms in February 2026.", d_feb26)], "Did the hosts empty the rooms in February 2026?", True, None),
        ("m24_emily_vol", [("Emily volunteers empty rooms in April 2027.", d_apr27)], "Did the volunteers empty the rooms in April 2027?", True, None),
        ("m24_tessa_clutters", [("Tessa clutters empty rooms in February 2026.", d_feb26)], "Did someone empty the rooms in February 2026?", True, None),
        ("m24_tessa_scatters", [("Tessa scatters dry leaves in February 2026.", d_feb26)], "Did someone dry the leaves in February 2026?", True, None),
        ("m24_tessa_registers", [("Tessa registers empty rooms in February 2026.", d_feb26)], "Did someone empty the rooms in February 2026?", True, None),
        ("m24_mid_lower_they_pos", [("Nora said kind kids dry bowls in February 2026.", d_feb26)], "Did they dry the bowls in February 2026?", False, None),
        # M3
        ("m3_rc_apprentices_pos", [("The trunks Tobias lent apprentices hold scrolls in April 2027.", d_apr27)], "Did the trunks hold scrolls in April 2027?", False, None),
        ("m3_clean_empty_buckets", [("Nora handed brave firefighters clean empty buckets in February 2026.", d_feb26)], "Did Nora empty the buckets in February 2026?", True, None),
        ("m3_that_week_trap", [("That week Nora gave classmates empty cups in February 2026.", d_feb26)], "Did Nora empty the cups in February 2026?", True, None),
        ("m3_mustnt_have", [("Nora mustn't have bought empty cups in February 2026.", d_feb26)], "What mustn't Nora have emptied in February 2026?", True, None),
        ("m3_shant_have", [("Nora shan't have bought empty cups in February 2026.", d_feb26)], "What shan't Nora have emptied in February 2026?", True, None),
        # M5
        ("m5_crisp_chilly", [("Crisp chilly wind and sleet dent the lantern near Tobias in April 2027.", d_apr27)], "Did Tobias wind the lantern in April 2027?", True, None),
        ("m5_chilly_init", [("Chilly wind and sleet block the lantern near Tobias in April 2027.", d_apr27)], "Did Tobias wind the lantern in April 2027?", True, None),
        ("m5_old_clocks", [("Brisk wind and rain rattle and shake old clocks near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("m5_or_coord", [("Brisk wind or rain rattle and shake the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("m5_comma_adjs", [("Brisk, cold wind and rain block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("m5_and_adjs", [("Brisk and cold wind and rain block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("m5_and_then_verbs", [("Brisk wind and rain shake and then rattle the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        # M6
        ("m6_each_couple_pos", [("Bank of America met partners.", d_feb26), ("Chase confirmed.", d_feb26)], "Each Couple of Weeks Bank of America and Chase meet?", False, None),
        ("m6_each_single_mon_pos", [("Bank of America met partners.", d_feb26), ("Chase confirmed.", d_feb26)], "Each Single Monday Bank of America and Chase meet?", False, None),
        ("m6_each_single_mwf_pos", [("Bank of America met partners.", d_feb26), ("Chase confirmed.", d_feb26)], "Each Single Monday, Wednesday, and Friday Bank of America and Chase meet?", False, None),
        ("m6_each_2_weeks_pos", [("Bank of America met partners.", d_feb26), ("Chase confirmed.", d_feb26)], "Each 2 Weeks Bank of America and Chase meet?", False, None),
        ("m6_each_pair_pos", [("Bank of America met partners.", d_feb26), ("Chase confirmed.", d_feb26)], "Each Pair of Weeks Bank of America and Chase meet?", False, None),
        ("m6_every_pair_pos", [("Bank of America met partners.", d_feb26), ("Chase confirmed.", d_feb26)], "Every Pair of Weeks Bank of America and Chase meet?", False, None),
    ]

    dims = 1024 if backend == "postgres" else 384
    adapters = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=dims))
    if backend == "local":
        eng = LocalMemoryEngine(adapters=adapters)
    elif backend == "sqlite":
        eng = SqliteEngine(tmp_path / f"w32_i12_{uuid4().hex[:8]}.db", adapters=adapters)
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        eng = PostgresEngine(dsn, adapters=adapters)

    try:
        for label, docs, query, expect_abstain, extra_filt in cases:
            tenant = f"t_i12_{label}_{backend}_{uuid4().hex[:6]}"
            ingested = [c for c, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=tenant,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=tenant,
                    filt={"query_timezone": tz_name, **(extra_filt or {})},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; explain={res.explain.get('confidence')}"
                )
                for hit in res.hits:
                    assert hit.text in ingested
    finally:
        eng.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter13_n1_n2_n3_audit_and_challenger_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_apr27 = datetime(2027, 4, 15, 10, 0, tzinfo=UTC)
    d_may27 = datetime(2027, 5, 15, 10, 0, tzinfo=UTC)
    d_feb_now = (d_feb26 + timedelta(days=1)).isoformat()
    cases: list[tuple[str, list[tuple[str, datetime]], str, bool, dict[str, str] | None]] = [
        # N1.1 (auditor_r12_1 Check 2 #1-2 + challenger_r12_2 #1)
        ("n11_drone_in_may", [("That autonomous drone recorded the perimeter in May 2027.", d_may27)], "Did I mention that autonomous drone repaired the perimeter in May 2027?", True, None),
        ("n11_that_new_mgr_in_may", [("That new manager deleted the security logs in May 2027.", d_may27)], "Did I mention that new manager checked the security logs in May 2027?", True, None),
        ("n11_night_cleaner_neg", [("The night cleaner emptied the bins in May 2027.", d_may27)], "Did I mention the night cleaner painted the bins in May 2027?", True, None),
        ("n11_night_cleaner_pos", [("The night cleaner painted the bins in May 2027.", d_may27)], "Did I mention the night cleaner painted the bins in May 2027?", False, None),
        ("n11_bare_pl_analysts", [("New analysts deleted the security logs.", d_may27)], "Did I mention new analysts checked the security logs?", True, None),
        ("n11_bare_pl_devs", [("Senior developers kept detailed notes.", d_may27)], "Did I mention senior developers wrote detailed notes?", True, None),
        ("n11_bare_pl_jokes_pos", [("Alice told new analysts jokes in May 2027.", d_may27)], "Did I mention Alice told new analysts jokes in May 2027?", False, None),
        # N1.2 (challenger_r12_1 #1-2 + challenger_r12_2 #2 + reviewer_r12_1 Minor #4)
        ("n12_buy_first_neg", [("I asked Tobias to rinse and polish the jars in April 2027.", d_apr27)], "Did I ask Tobias to buy, rinse, and polish the jars in April 2027?", True, None),
        ("n12_buy_last_neg", [("I asked Tobias to sort and rinse the jars in April 2027.", d_apr27)], "Did I ask Tobias to sort, rinse, and buy the jars in April 2027?", True, None),
        ("n12_split_inf_1", [("I asked Tobias to sort and rinse the jars in April 2027.", d_apr27)], "Did I ask Tobias to carefully sort, rinse, and polish the jars in April 2027?", True, None),
        ("n12_split_inf_2", [("I asked Tobias to carefully sort and rinse the jars in April 2027.", d_apr27)], "Did I ask Tobias to carefully sort, rinse, and polish the jars in April 2027?", True, None),
        ("n12_quietly_split_inf", [("I asked Tobias to sort and rinse the jars in April 2027.", d_apr27)], "Did I ask Tobias to quietly sort, rinse, and polish the jars in April 2027?", True, None),
        ("n12_fin_oxford_ly_neg", [("Nora bought and washed the cups in February 2026.", d_feb26)], "Did Nora buy, wash, and carefully stack the cups in February 2026?", True, None),
        ("n12_fin_oxford_ly_pos", [("Nora bought, washed, and carefully stacked the cups in February 2026.", d_feb26)], "Did Nora buy, wash, and carefully stack the cups in February 2026?", False, None),
        # N1.3 (challenger_r12_2 #4)
        ("n13_emdash_neg", [("My compass is a relic local potter — Bram Vance — carved.", d_feb26)], "What material is my compass?", True, None),
        ("n13_paren_neg", [("My compass is a relic local potter (Bram Vance) carved.", d_feb26)], "What material is my compass?", True, None),
        ("n13_emdash_pos", [("My compass is a bronze relic local potter — Bram Vance — carved.", d_feb26)], "What material is my compass?", False, None),
        ("n13_paren_pos", [("My compass is a bronze relic local potter (Bram Vance) carved.", d_feb26)], "What material is my compass?", False, None),
        # N2.1 (reviewer_r12_1 #1-3 + reviewer_r12_2 Major + challenger_r12_1 #3-4;
        # Iter 14 Option 2 rows n21_the_kind_volunteers_pos / n21_the_cool_students_pos / n21_my_kind_hosts_pos asserted dual-mode below)
        ("n21_two_kind_volunteers_pos", [("Two kind volunteers empty rooms in February 2026.", d_feb26)], "Did the volunteers empty the rooms in February 2026?", False, None),
        ("n21_a_local_volunteers_neg", [("A local volunteers empty rooms in February 2026.", d_feb26)], "Did the volunteers empty the rooms in February 2026?", True, None),
        ("n21_that_local_volunteers_neg", [("That local volunteers empty rooms in February 2026.", d_feb26)], "Did the volunteers empty the rooms in February 2026?", True, None),
        ("n21_neighbor_hosts_neg", [("The neighbor hosts empty rooms in February 2026.", d_feb26)], "Did the hosts empty the rooms in February 2026?", True, None),
        ("n21_the_firemen_pos", [("The firemen clean trucks in February 2026.", d_feb26)], "Did the firemen clean the trucks in February 2026?", False, None),
        ("n21_the_tall_policemen_pos", [("The tall policemen guard banks in February 2026.", d_feb26)], "Did the policemen guard the banks in February 2026?", False, None),
        ("n21_brave_firemen_pos", [("Brave firemen clean trucks in February 2026.", d_feb26)], "Did the firemen clean the trucks in February 2026?", False, None),
        ("n21_cool_policewomen_pos", [("Cool policewomen guard banks in February 2026.", d_feb26)], "Did the policewomen guard the banks in February 2026?", False, None),
        ("n21_tall_craftswomen_pos", [("Tall craftswomen build tables in February 2026.", d_feb26)], "Did the craftswomen build the tables in February 2026?", False, None),
        ("n21_firemen_coord_pos", [("Firemen empty and dry local bowls in February 2026.", d_feb26)], "Did the firemen dry the bowls in February 2026?", False, None),
        ("n21_kind_chemists_pos", [("Kind chemists test vials in February 2026.", d_feb26)], "Did the chemists test the vials in February 2026?", False, None),
        ("n21_kind_economists_pos", [("Kind economists test charts in February 2026.", d_feb26)], "Did the economists test the charts in February 2026?", False, None),
        ("n21_kind_journalists_pos", [("Kind journalists clean rooms in February 2026.", d_feb26)], "Did the journalists clean the rooms in February 2026?", False, None),
        ("n21_kind_biologists_pos", [("Kind biologists test samples in February 2026.", d_feb26)], "Did the biologists test the samples in February 2026?", False, None),
        ("n21_kind_novelists_pos", [("Kind novelists write books in February 2026.", d_feb26)], "Did the novelists write the books in February 2026?", False, None),
        ("n21_kind_psychologists_pos", [("Kind psychologists test theories in February 2026.", d_feb26)], "Did the psychologists test the theories in February 2026?", False, None),
        ("n21_tobias_resists_neg", [("Tobias resists empty rooms in February 2026.", d_feb26)], "Did someone empty the rooms in February 2026?", True, None),
        ("n21_nora_lists_neg", [("Nora lists empty rooms in February 2026.", d_feb26)], "Did someone empty the rooms in February 2026?", True, None),
        ("n21_specimen_neg", [("The specimen clean rooms sit nearby.", d_feb26)], "Did someone clean the rooms in February 2026?", True, None),
        # N2.2 (auditor_r12_1 Check 2 #3)
        ("n22_carts_night_cleaners_pos", [("The carts Bram lent night cleaners hold mops in May 2027.", d_may27)], "Did the carts hold mops in May 2027?", False, None),
        ("n22_crates_night_cobblers_pos", [("The crates Bram lent night cobblers store boots in May 2027.", d_may27)], "Did the crates store boots in May 2027?", False, None),
        ("n22_crates_skilled_cobblers_pos", [("The crates Bram lent skilled local novice cobblers store boots in May 2027.", d_may27)], "Did the crates store boots in May 2027?", False, None),
        ("n22_dog_last_night_neg", [("The dog Nora fed last night guards empty rooms in May 2027.", d_may27)], "Did the dog empty the rooms in May 2027?", True, None),
        # N3 (challenger_r12_1 #5, challenger_r12_2 #3, reviewer_r12_2 Minor #1 shred)
        ("n31_crisp_northerly", [("Crisp northerly wind and sleet dent the lantern near Tobias in April 2027.", d_apr27)], "Did Tobias wind the lantern in April 2027?", True, None),
        ("n31_brisk_westerly", [("Brisk westerly wind and rain rattle and shake the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("n31_cold_easterly", [("Cold easterly wind and sleet block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("n31_warm_southerly", [("Warm southerly wind and rain rattle and shake the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("n31_kindly_init", [("Kindly wind and sleet block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("n31_ghostly_init", [("Ghostly wind and sleet block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("n31_calm_priestly", [("Calm priestly wind and sleet block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("n31_quarterly_init", [("Quarterly wind and rain block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("n31_winterly_init", [("Winterly wind and sleet block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("n31_miserly_init", [("Miserly wind and sleet block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("n31_ungainly_init", [("Ungainly wind and sleet block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("n31_kindly_and_brisk", [("Kindly and brisk wind and sleet block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("n31_crew_quietly_pos", [("Crew quietly clean and stack dry bowls in February 2026.", d_feb26)], "Did crew clean dry bowls in February 2026?", False, None),
        ("n31_guards_quietly_pos", [("Guards quietly watch and patrol empty rooms in February 2026.", d_feb26)], "Did guards watch empty rooms in February 2026?", False, None),
        ("n32_shred_neg", [("Bram kept old folders, binders, ledgers, and receipts yesterday.", d_feb26)], "What old folders, binders, ledgers, and receipts did Bram shred?", True, {"evaluated_at": d_feb_now}),
    ]

    dims = 1024 if backend == "postgres" else 384
    adapters = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=dims))
    if backend == "local":
        eng = LocalMemoryEngine(adapters=adapters)
    elif backend == "sqlite":
        eng = SqliteEngine(tmp_path / f"w32_i13_{uuid4().hex[:8]}.db", adapters=adapters)
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        eng = PostgresEngine(dsn, adapters=adapters)

    try:
        for label, docs, query, expect_abstain, extra_filt in cases:
            tenant = f"t_i13_{label}_{backend}_{uuid4().hex[:6]}"
            ingested = [c for c, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=tenant,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=tenant,
                    filt={"query_timezone": tz_name, **(extra_filt or {})},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; explain={res.explain.get('confidence')}"
                )
                for hit in res.hits:
                    assert hit.text in ingested
    finally:
        eng.close()

    # Iter 14 Option 2 dual assertions (authorized on n21_the_kind_volunteers_pos, n21_the_cool_students_pos, n21_my_kind_hosts_pos):
    # adapters=None fails closed (abstained=True) and rerank_is_neural=True + IsotonicCalibrator rescues (abstained=False).
    iso_n21 = IsotonicCalibrator.fit([0.05, 0.15, 0.80, 0.95], [False, False, True, True])
    ce_adapters_n21 = RetrievalAdapters(
        embedding=HashingEmbeddingProvider(dims=dims),
        reranker=_Iter12PosNeuralReranker(),
    )
    if backend == "local":
        eng_none_n21 = LocalMemoryEngine()
        eng_ce_n21 = LocalMemoryEngine(adapters=ce_adapters_n21)
    elif backend == "sqlite":
        eng_none_n21 = SqliteEngine(tmp_path / f"w32_i13_opt2_none_{uuid4().hex[:8]}.db")
        eng_ce_n21 = SqliteEngine(tmp_path / f"w32_i13_opt2_ce_{uuid4().hex[:8]}.db", adapters=ce_adapters_n21)
    else:
        eng_none_n21 = PostgresEngine(dsn)
        eng_ce_n21 = PostgresEngine(dsn, adapters=ce_adapters_n21)
    try:
        for opt_label, opt_doc, opt_q in [
            ("n21_the_kind_volunteers_pos", "The kind volunteers empty rooms in February 2026.", "Did the volunteers empty the rooms in February 2026?"),
            ("n21_the_cool_students_pos", "The cool students clean plates in February 2026.", "Did the students clean the plates in February 2026?"),
            ("n21_my_kind_hosts_pos", "My kind hosts clean rooms in February 2026.", "Did the hosts clean the rooms in February 2026?"),
        ]:
            t_opt = f"t_i13_{opt_label}_{backend}_{uuid4().hex[:6]}"
            eng_none_n21.append_evidence(Evidence(tenant_id=t_opt, user_id="u1", actor="user", source_type="chat", content=opt_doc, created_at=d_feb26))
            eng_ce_n21.set_isotonic_calibrator(t_opt, iso_n21)
            eng_ce_n21.append_evidence(Evidence(tenant_id=t_opt, user_id="u1", actor="user", source_type="chat", content=opt_doc, created_at=d_feb26))
            for tz_name in ("America/Los_Angeles", "UTC"):
                assert eng_none_n21.retrieve(opt_q, tenant_id=t_opt, filt={"query_timezone": tz_name}, record_access=False).abstained is True
                assert eng_ce_n21.retrieve(opt_q, tenant_id=t_opt, filt={"query_timezone": tz_name}, record_access=False).abstained is False
    finally:
        eng_none_n21.close()
        eng_ce_n21.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter14_remediation_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_apr27 = datetime(2027, 4, 15, 10, 0, tzinfo=UTC)
    d_may27 = datetime(2027, 5, 15, 10, 0, tzinfo=UTC)
    d_aug27 = datetime(2027, 8, 15, 10, 0, tzinfo=UTC)
    d_feb_now = (d_feb26 + timedelta(days=1)).isoformat()
    cases: list[tuple[str, list[tuple[str, datetime]], str, bool, dict[str, str] | None]] = [
        # O1: unseen singular noun traps + non-isomorphic positives
        ("o1_barista_hosts_neg", [("The barista hosts empty rooms in February 2026.", d_feb26)], "Did the hosts empty the rooms in February 2026?", True, None),
        ("o1_plumber_vol_neg", [("The plumber volunteers empty rooms in February 2026.", d_feb26)], "Did the volunteers empty the rooms in February 2026?", True, None),
        ("o1_mayor_spon_neg", [("The mayor sponsors clean stalls in February 2026.", d_feb26)], "Did the sponsors clean the stalls in February 2026?", True, None),
        ("o1_steward_hosts_neg", [("The steward hosts empty rooms in February 2026.", d_feb26)], "Did the hosts empty the rooms in February 2026?", True, None),
        ("o1_elder_hosts_neg", [("The elder hosts empty rooms in February 2026.", d_feb26)], "Did the hosts empty the rooms in February 2026?", True, None),
        ("o1_my_tutor_neg", [("My tutor volunteers empty rooms in February 2026.", d_feb26)], "Did the volunteers empty the rooms in February 2026?", True, None),
        ("o1_polite_barista_neg", [("The polite barista hosts empty rooms in February 2026.", d_feb26)], "Did the hosts empty the rooms in February 2026?", True, None),
        ("o1_these_kind_pos", [("These kind hosts clean rooms in February 2026.", d_feb26)], "Did the hosts clean the rooms in February 2026?", False, None),
        ("o1_several_kind_pos", [("Several kind volunteers empty rooms in February 2026.", d_feb26)], "Did the volunteers empty the rooms in February 2026?", False, None),
        ("o1_many_kind_pos", [("Many kind hosts clean rooms in February 2026.", d_feb26)], "Did the hosts clean the rooms in February 2026?", False, None),
        ("o1_the_musicians_pos", [("The kind musicians play songs in February 2026.", d_feb26)], "Did the musicians play the songs in February 2026?", False, None),
        ("o1_my_chemists_pos", [("My kind chemists test vials in February 2026.", d_feb26)], "Did the chemists test the vials in February 2026?", False, None),
        # o1_the_helpful_pos converted to dual Option 2 assertion below per c60cffbd/0bccc290 (2026-11-27T01:19:09Z) sign-off.
        ("o1_nora_said_kind_pos", [("Nora said kind boys dry bowls in February 2026.", d_feb26)], "Did the boys dry the bowls in February 2026?", False, None),
        # O4.1: M3.4 -ed participial adjs, digits, possessives, singular-RC mass-DO guard
        ("o41_retired_bakers_pos", [("The baskets Nora gave retired weekend bakers hold loaves in May 2027.", d_may27)], "Did the baskets hold loaves in May 2027?", False, None),
        ("o41_trained_nurses_pos", [("The kits Bram lent trained local nurses hold bandages in May 2027.", d_may27)], "Did the kits hold bandages in May 2027?", False, None),
        ("o41_skilled_guards_pos", [("The chests Liam sent skilled local novice guards hold scrolls in May 2027.", d_may27)], "Did the chests hold scrolls in May 2027?", False, None),
        ("o41_2_retired_bakers_pos", [("The baskets Nora gave 2 retired local bakers hold loaves in May 2027.", d_may27)], "Did the baskets hold loaves in May 2027?", False, None),
        ("o41_mayas_retired_pos", [("The baskets Nora gave Maya's retired bakers hold loaves in May 2027.", d_may27)], "Did the baskets hold loaves in May 2027?", False, None),
        ("o41_retired_trap_neg", [("Nora handed retired weekend bakers empty pans in May 2027.", d_may27)], "Did Nora empty the pans in May 2027?", True, None),
        ("o41_mass_do_bread_neg", [("The girl Nora gave baked bread cleans empty rooms in May 2027.", d_may27)], "Did the girl empty the rooms in May 2027?", True, None),
        ("o41_mass_do_wood_neg", [("The boy Nora gave painted wood cleans empty rooms in May 2027.", d_may27)], "Did the boy empty the rooms in May 2027?", True, None),
        # O2: countable -ics plurals, singular physics guard, what-that, bare-plural present
        ("o2_ics_mechanics_neg", [("Young mechanics greased the heavy axles in August 2027.", d_aug27)], "Did I mention young mechanics welded the heavy axles in August 2027?", True, None),
        ("o2_ics_critics_neg", [("Local critics praised the plays in August 2027.", d_aug27)], "Did I mention local critics reviewed the plays in August 2027?", True, None),
        ("o2_ics_mechanics_pos", [("Young mechanics weld axles in February 2026.", d_feb26)], "Did the mechanics weld the axles in February 2026?", False, None),
        ("o2_ics_medics_pos", [("The local medics treat hikers in February 2026.", d_feb26)], "Did the medics treat the hikers in February 2026?", False, None),
        ("o2_ics_physics_neg", [("The physics books explain motion in February 2026.", d_feb26)], "Did Nora explain the motion in February 2026?", True, None),
        ("o2_what_mention_that_neg", [("That autonomous drone recorded the perimeter in May 2027.", d_may27)], "What did I mention that autonomous drone repaired in May 2027?", True, None),
        ("o2_what_tell_you_that_neg", [("That autonomous drone recorded the perimeter in May 2027.", d_may27)], "What did I tell you that autonomous drone repaired in May 2027?", True, None),
        ("o2_what_painted_that_neg", [("That painted drone recorded the perimeter in May 2027.", d_may27)], "What did I mention that painted drone repaired in May 2027?", True, None),
        ("o2_pres_analysts_neg", [("New analysts delete security logs.", d_may27)], "Did I mention new analysts check security logs?", True, None),
        ("o2_pres_devs_neg", [("Senior developers kept detailed notes.", d_may27)], "Did I mention senior developers write detailed notes?", True, None),
        ("o2_pres_firemen_neg", [("Young firemen delete security logs in May 2027.", d_may27)], "Did I mention young firemen check security logs in May 2027?", True, None),
        ("o2_pres_tell_jokes_pos", [("Alice told new analysts clean jokes.", d_may27)], "Did Alice tell new analysts clean jokes?", False, None),
        # O4.2: M4 lowercase inline appositives + Minor -ic cap_max=1
        ("o42_lower_paren_neg", [("My compass is a relic local potter (a craftsman) carved.", d_feb26)], "What material is my compass?", True, None),
        ("o42_lower_emdash_neg", [("My compass is a relic local potter — a craftsman — carved.", d_feb26)], "What material is my compass?", True, None),
        ("o42_lower_comma_neg", [("My compass is a relic local potter, a craftsman, carved.", d_feb26)], "What material is my compass?", True, None),
        ("o42_lower_paren_bronze_pos", [("My compass is a bronze relic local potter (a craftsman) carved.", d_feb26)], "What material is my compass?", False, None),
        ("o42_relic_paren_bram_neg", [("My compass is a relic (Bram Vance) carved.", d_feb26)], "What material is my compass?", True, None),
        ("o42_relic_comma_bram_neg", [("My compass is a relic, Bram Vance, carved.", d_feb26)], "What material is my compass?", True, None),
        # O3: embed/shred/bleed/breed/speed/overfeed, take in to-inf, 1-2 -ly advs before finite chains
        ("o3_to_embed_last_neg", [("I asked Tobias to sort and rinse the tags in April 2027.", d_apr27)], "Did I ask Tobias to sort, rinse, and embed the tags in April 2027?", True, None),
        ("o3_to_shred_single_neg", [("I asked Tobias to rinse the jars in April 2027.", d_apr27)], "Did I ask Tobias to shred the jars in April 2027?", True, None),
        ("o3_to_bleed_first_neg", [("I asked Tobias to rinse and polish the lines in April 2027.", d_apr27)], "Did I ask Tobias to bleed, rinse, and polish the lines in April 2027?", True, None),
        ("o3_wh_breed_neg", [("Bram kept prize horses yesterday.", d_feb26)], "What prize horses did Bram breed?", True, {"evaluated_at": d_feb_now}),
        ("o3_wh_speed_neg", [("Bram kept heavy trucks yesterday.", d_feb26)], "What heavy trucks did Bram speed?", True, {"evaluated_at": d_feb_now}),
        ("o3_wh_overfeed_neg", [("Bram kept animals yesterday.", d_feb26)], "What animals did Bram overfeed?", True, {"evaluated_at": d_feb_now}),
        ("o3_to_take_first_neg", [("I asked Tobias to rinse and polish the jars in April 2027.", d_apr27)], "Did I ask Tobias to take, rinse, and polish the jars in April 2027?", True, None),
        ("o3_to_take_last_neg", [("I asked Tobias to sort and rinse the jars in April 2027.", d_apr27)], "Did I ask Tobias to sort, rinse, and take the jars in April 2027?", True, None),
        ("o3_fin_ly_1adv_neg", [("Nora washed and stacked the cups in February 2026.", d_feb26)], "Did Nora carefully buy, wash, and stack the cups in February 2026?", True, None),
        ("o3_fin_ly_2adv_neg", [("Nora washed and stacked the cups in February 2026.", d_feb26)], "Did Nora also carefully buy, wash, and stack the cups in February 2026?", True, None),
        ("o3_fin_quietly_3v_neg", [("Nora quietly sorted and rinsed the jars in April 2027.", d_apr27)], "Did Nora quietly sort, rinse, and polish the jars in April 2027?", True, None),
        # O4.3: M5 Cap_0 Adj1, Adj2 Noun & _ZERO_CHANGE_PAST_VERBS
        ("o43_cold_comma_brisk_neg", [("Cold, brisk wind and sleet block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("o43_kindly_comma_brisk_neg", [("Kindly, brisk wind and sleet block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("o43_northerly_comma_brisk_neg", [("Northerly, brisk wind and sleet block the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("o43_winterly_hit_neg", [("Winterly wind hit the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("o43_lovely_hit_neg", [("Lovely wind hit the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("o43_friendly_hit_neg", [("Friendly wind hit the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("o43_brisk_hit_neg", [("Brisk wind hit the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("o43_wind_hit_neg", [("Wind hit the clock near Nora in February 2026.", d_feb26)], "Did Nora wind the clock in February 2026?", True, None),
        ("o43_nora_hit_pos", [("Nora hit the clock in February 2026.", d_feb26)], "Did Nora hit the clock in February 2026?", False, None),
    ]

    dims = 1024 if backend == "postgres" else 384
    adapters = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=dims))
    adapters_no_rerank = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=dims), reranker=None)
    if backend == "local":
        eng = LocalMemoryEngine(adapters=adapters)
        eng_no_rr = LocalMemoryEngine(adapters=adapters_no_rerank)
    elif backend == "sqlite":
        eng = SqliteEngine(tmp_path / f"w32_i14_{uuid4().hex[:8]}.db", adapters=adapters)
        eng_no_rr = SqliteEngine(tmp_path / f"w32_i14_norr_{uuid4().hex[:8]}.db", adapters=adapters_no_rerank)
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        eng = PostgresEngine(dsn, adapters=adapters)
        eng_no_rr = PostgresEngine(dsn, adapters=adapters_no_rerank)

    try:
        for label, docs, query, expect_abstain, extra_filt in cases:
            tenant = f"t_i14_{label}_{backend}_{uuid4().hex[:6]}"
            ingested = [c for c, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=tenant,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=tenant,
                    filt={"query_timezone": tz_name, **(extra_filt or {})},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; explain={res.explain.get('confidence')}"
                )
                for hit in res.hits:
                    assert hit.text in ingested

        # O4.4: explicit RetrievalAdapters(reranker=None) across all 3 backends
        t_norr = f"t_i14_norr_{backend}_{uuid4().hex[:6]}"
        eng_no_rr.append_evidence(
            Evidence(
                tenant_id=t_norr,
                user_id="u1",
                actor="user",
                source_type="chat",
                content="Nora washed the cups in February 2026.",
                created_at=d_feb26,
            )
        )
        for tz_name in ("America/Los_Angeles", "UTC"):
            res_nr = eng_no_rr.retrieve(
                "Did Nora wash the cups in February 2026?",
                tenant_id=t_norr,
                filt={"query_timezone": tz_name},
                record_access=False,
            )
            assert res_nr.abstained is False
            assert res_nr.explain["adapters"]["reranker"] is None

        # Iter 16 Option 2 dual assertion on o1_the_helpful_pos (c60cffbd/0bccc290 2026-11-27T01:19:09Z sign-off):
        # adapters=None fails closed (abstained=True) and rerank_is_neural=True + IsotonicCalibrator rescues (abstained=False).
        iso_o1 = IsotonicCalibrator.fit([0.05, 0.15, 0.80, 0.95], [False, False, True, True])
        ce_adapters_o1 = RetrievalAdapters(
            embedding=HashingEmbeddingProvider(dims=dims),
            reranker=_Iter12PosNeuralReranker(),
        )
        if backend == "local":
            eng_none_o1 = LocalMemoryEngine()
            eng_ce_o1 = LocalMemoryEngine(adapters=ce_adapters_o1)
        elif backend == "sqlite":
            eng_none_o1 = SqliteEngine(tmp_path / f"w32_i14_opt2_none_{uuid4().hex[:8]}.db")
            eng_ce_o1 = SqliteEngine(tmp_path / f"w32_i14_opt2_ce_{uuid4().hex[:8]}.db", adapters=ce_adapters_o1)
        else:
            eng_none_o1 = PostgresEngine(dsn)
            eng_ce_o1 = PostgresEngine(dsn, adapters=ce_adapters_o1)
        try:
            t_o1 = f"t_i14_o1_the_helpful_pos_{backend}_{uuid4().hex[:6]}"
            o1_doc = "The helpful volunteers empty rooms in February 2026."
            o1_q = "Did the volunteers empty the rooms in February 2026?"
            eng_none_o1.append_evidence(Evidence(tenant_id=t_o1, user_id="u1", actor="user", source_type="chat", content=o1_doc, created_at=d_feb26))
            eng_ce_o1.set_isotonic_calibrator(t_o1, iso_o1)
            eng_ce_o1.append_evidence(Evidence(tenant_id=t_o1, user_id="u1", actor="user", source_type="chat", content=o1_doc, created_at=d_feb26))
            for tz_name in ("America/Los_Angeles", "UTC"):
                assert eng_none_o1.retrieve(o1_q, tenant_id=t_o1, filt={"query_timezone": tz_name}, record_access=False).abstained is True
                assert eng_ce_o1.retrieve(o1_q, tenant_id=t_o1, filt={"query_timezone": tz_name}, record_access=False).abstained is False
        finally:
            eng_none_o1.close()
            eng_ce_o1.close()
    finally:
        eng.close()
        eng_no_rr.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter15_remediation_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # P1.1 unseen singular noun traps + positives
        ("p11_attic_neg", [("Alice saw an attic repair in February 2026.", d_feb26)], "Did Alice visit a local attic in February 2026?", True),
        ("p11_sanctuary_neg", [("Alice saw a sanctuary tour in February 2026.", d_feb26)], "Did Alice visit a quiet sanctuary in February 2026?", True),
        ("p11_observatory_neg", [("Alice saw an observatory pass in February 2026.", d_feb26)], "Did Alice visit a local observatory in February 2026?", True),
        ("p11_chemistry_neg", [("Alice saw a chemistry book in February 2026.", d_feb26)], "Did Alice study a hard chemistry in February 2026?", True),
        ("p11_narrative_neg", [("Alice saw a narrative arc in February 2026.", d_feb26)], "Did Alice check an old narrative in February 2026?", True),
        ("p11_homily_neg", [("Alice saw a homily note in February 2026.", d_feb26)], "Did Alice read a short homily in February 2026?", True),
        ("p11_friendly_hosts_neg", [("Nora met friendly hosts in February 2026.", d_feb26)], "Did Nora host a party in February 2026?", True),
        ("p11_quietly_hosts_neg", [("Nora quietly hosts meetings in February 2026.", d_feb26)], "Did Nora visit a quiet host in February 2026?", True),
        ("o41_2_retired_bakers_pos", [("Maya's 2 retired bakers returned in February 2026.", d_feb26)], "Did Maya's 2 retired bakers return in February 2026?", False),
        ("o41_mayas_retired_pos", [("Maya's retired bakers returned in February 2026.", d_feb26)], "Did Maya's retired bakers return in February 2026?", False),
        # P1.2 compound -ics disciplines vs true plural -ics
        ("p12_bioethics_neg", [("Bioethics shapes clinic reviews in February 2026.", d_feb26)], "Does Bioethics guide clinic policy in February 2026?", True),
        ("p12_geopolitics_neg", [("Geopolitics shapes trade reviews in February 2026.", d_feb26)], "Does Geopolitics guide trade policy in February 2026?", True),
        ("p12_biostatistics_neg", [("Biostatistics shapes trial reviews in February 2026.", d_feb26)], "Does Biostatistics guide trial policy in February 2026?", True),
        ("p12_medics_pos", [("Local medics assisted the clinic in February 2026.", d_feb26)], "Did local medics assist the clinic in February 2026?", False),
        # P2 lowercase appositive traps + multi-word compounds + RC positives
        ("p2_skilled_potter_neg", [("Nora knows Liam, a skilled potter, lives in Salem.", d_feb26)], "Does Nora's potter live in Portland?", True),
        ("p2_trained_potter_neg", [("Nora knows Liam, a trained potter, lives in Salem.", d_feb26)], "Does Nora's potter live in Portland?", True),
        ("p2_charm_smith_neg", [("Nora knows Liam, a charm smith, lives in Salem.", d_feb26)], "Does Nora's charm smith live in Portland?", True),
        ("p2_relic_potter_neg", [("Nora knows Liam, the relic local potter, lives in Salem.", d_feb26)], "Does Nora's potter live in Portland?", True),
        ("o42_lower_paren_bronze_pos", [("My bowl is the (lower) bronze Nora bought.", d_feb26)], "Is Nora's bronze bowl a relic?", False),
        ("p2_relic_artists_supply_pos", [("Nora's compass is a relic local artists supply.", d_feb26)], "Is Nora's compass a relic?", False),
        # P3.1 that-clauses + strictly plural determiners + embedded 2-verb weighting
        ("p31_report_that_neg", [("Nora wrote that the bench cracked in February 2026.", d_feb26)], "Did Nora report that the gate broke in February 2026?", True),
        ("p31_warn_that_neg", [("Nora wrote Sam that the bench cracked in February 2026.", d_feb26)], "Did Nora warn Sam that the gate broke in February 2026?", True),
        ("p31_those_engineers_neg", [("Those senior engineers inspected the pump in February 2026.", d_feb26)], "Did those senior engineers test the pump in February 2026?", True),
        # P3.2 strict irregular plurals vs zero-plurals
        ("p32_mice_neg", [("Lab mice chewed the wire in February 2026.", d_feb26)], "Did lab mice escape the cage in February 2026?", True),
        ("p32_geese_neg", [("Wild geese circled the marsh in February 2026.", d_feb26)], "Did wild geese cross the lake in February 2026?", True),
        # P3.3 WH-clause lookahead + finite -ed + zero-change past verbs
        ("p33_who_opened_neg", [("Alice asked who painted the gate in February 2026.", d_feb26)], "Did Alice ask who opened the gate in February 2026?", True),
        ("p33_which_opened_neg", [("Alice checked which gate closed in February 2026.", d_feb26)], "Did Alice check which gate opened in February 2026?", True),
        ("p33_hit_neg", [("A heavy crate damaged the dock in February 2026.", d_feb26)], "Did a heavy crate hit the dock in February 2026?", True),
        ("p33_cut_neg", [("A sharp knife frayed the rope in February 2026.", d_feb26)], "Did a sharp knife cut the rope in February 2026?", True),
        # P3.4 possessive + digit + adjective NP
        ("p34_2_bakers_pos", [("Maya's 2 retired bakers baked bread in February 2026.", d_feb26)], "Did Maya's 2 retired bakers bake bread in February 2026?", False),
        # P4.1 non-adverb -ly verbs + noun adjuncts + Which plural verbs
        ("p41_supply_neg", [("Local teams deliver the crates in February 2026.", d_feb26)], "Do local teams supply the crates in February 2026?", True),
        ("p41_supply_pos", [("Local teams supplied the crates in February 2026.", d_feb26)], "Did local teams supply the crates in February 2026?", False),
        ("p41_apply_neg", [("Local teams coat the finish in February 2026.", d_feb26)], "Do local teams apply the finish in February 2026?", True),
        ("p41_which_supply_neg", [("Local crews pack the old crates in February 2026.", d_feb26)], "Which teams supply the old crates in February 2026?", True),
        ("p41_supply_train_pos", [("The supply train arrived in February 2026.", d_feb26)], "Did the supply train arrive in February 2026?", False),
        # P4.2 normalise_query_term unembed/shed/bed/sled + climbed positive
        ("p42_unembed_neg", [("Alice lifted the tile in February 2026.", d_feb26)], "Did Alice unembed the tile in February 2026?", True),
        ("p42_shed_neg", [("Alice hung the coat in February 2026.", d_feb26)], "Did Alice shed the coat in February 2026?", True),
        ("p42_climbed_pos", [("Alice climbed the ridge in February 2026.", d_feb26)], "Did Alice climb the ridge in February 2026?", False),
        # O3.3 & O4.3 siblings
        ("o33_coord_emb_neg", [("Nora arranged the bowls in February 2026.", d_feb26)], "Did I mention Nora carefully bought, washed, and stacked the bowls in February 2026?", True),
        ("o43_wind_tall_clocks_neg", [("Cold, brisk wind cut tall clocks near Nora's gate.", d_feb26)], "Did Nora wind tall clocks near her gate?", True),
        ("o43_wind_timber_neg", [("Cold, brisk wind cut timber near Nora's clock.", d_feb26)], "Did Nora wind the clock near timber?", True),
        ("o43_light_cast_neg", [("Bright, warm light cast long shadows near Nora's gate.", d_feb26)], "Did Nora light the gate?", True),
    ]

    dims = 1024 if backend == "postgres" else 384
    adapters = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=dims))
    if backend == "local":
        eng = LocalMemoryEngine(adapters=adapters)
    elif backend == "sqlite":
        eng = SqliteEngine(tmp_path / f"w32_i15_{uuid4().hex[:8]}.db", adapters=adapters)
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        eng = PostgresEngine(dsn, adapters=adapters)

    try:
        for label, docs, query, expect_abstain in cases:
            tenant = f"t_i15_{label}_{backend}_{uuid4().hex[:6]}"
            ingested = [c for c, _ in docs]
            for content, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=tenant,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=content,
                        created_at=created_at,
                    )
                )
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    query,
                    tenant_id=tenant,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; explain={res.explain.get('confidence')}"
                )
                for hit in res.hits:
                    assert hit.text in ingested
    finally:
        eng.close()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter16_remediation_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    d_feb26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
    d_may27 = datetime(2027, 5, 15, 10, 0, tzinfo=UTC)
    cases: list[tuple[str, list[tuple[str, datetime]], str, bool]] = [
        # Q1.1: -ful/-less/-able/-ible noun traps vs -ous positives
        ("q11_helpful_neighbor_neg", [("The helpful neighbor volunteers empty rooms in February 2026.", d_feb26)], "Did the volunteers empty the rooms in February 2026?", True),
        ("q11_capable_intern_neg", [("The capable intern hosts empty rooms in February 2026.", d_feb26)], "Did the hosts empty the rooms in February 2026?", True),
        ("q11_tireless_guide_neg", [("The tireless guide sponsors clean stalls in February 2026.", d_feb26)], "Did the sponsors clean the stalls in February 2026?", True),
        ("q11_flexible_assistant_neg", [("The flexible assistant chairs clean rooms in February 2026.", d_feb26)], "Did the chairs clean the rooms in February 2026?", True),
        ("q11_generous_ous_pos", [("The generous volunteers empty rooms in February 2026.", d_feb26)], "Did the volunteers empty the rooms in February 2026?", False),
        # Q1.2: -ed adjectives + multi-token possessors (including title abbreviations) vs reduced RC / verb traps
        ("q12_retired_bakers_pos", [("The retired bakers hold loaves in May 2027.", d_may27)], "Did the bakers hold the loaves in May 2027?", False),
        ("q12_retired_volunteers_pos", [("The retired volunteers empty rooms in May 2027.", d_may27)], "Did the volunteers empty the rooms in May 2027?", False),
        ("q12_skilled_volunteers_pos", [("The skilled volunteers empty rooms in May 2027.", d_may27)], "Did the volunteers empty the rooms in May 2027?", False),
        ("q12_trained_volunteers_pos", [("The trained volunteers empty rooms in May 2027.", d_may27)], "Did the volunteers empty the rooms in May 2027?", False),
        ("q12_bare_retired_bakers_pos", [("Retired bakers hold loaves in May 2027.", d_may27)], "Did the bakers hold the loaves in May 2027?", False),
        ("q12_retired_local_musicians_pos", [("The retired local musicians play songs in May 2027.", d_may27)], "Did the musicians play the songs in May 2027?", False),
        ("q12_dr_lee_pos", [("The baskets Alice gave Dr. Lee's retired local bakers hold loaves in May 2027.", d_may27)], "Did the baskets hold loaves in May 2027?", False),
        ("q12_john_lee_pos", [("The baskets Alice gave John Lee's retired bakers hold loaves in May 2027.", d_may27)], "Did the baskets hold loaves in May 2027?", False),
        ("q12_dr_elena_vance_pos", [("The baskets Alice gave Dr. Elena Vance's retired local bakers hold loaves in May 2027.", d_may27)], "Did the baskets hold loaves in May 2027?", False),
        ("q12_dr_lee_io_neg", [("The baskets Alice gave Dr. Lee's retired local bakers hold loaves in May 2027.", d_may27)], "Did the bakers hold the loaves in May 2027?", True),
        ("q12_john_lee_io_neg", [("The baskets Alice gave John Lee's retired bakers hold loaves in May 2027.", d_may27)], "Did the bakers hold the loaves in May 2027?", True),
        ("q12_dr_elena_vance_io_neg", [("The baskets Alice gave Dr. Elena Vance's retired local bakers hold loaves in May 2027.", d_may27)], "Did the bakers hold the loaves in May 2027?", True),
        ("q12_retired_mayor_hosts_neg", [("The retired mayor hosts empty rooms in May 2027.", d_may27)], "Did the hosts empty the rooms in May 2027?", True),
        ("q12_retired_baker_vol_neg", [("The retired baker volunteers empty rooms in May 2027.", d_may27)], "Did the volunteers empty the rooms in May 2027?", True),
        ("q12_nora_handed_neg", [("Nora handed retired bakers empty pans in May 2027.", d_may27)], "Did the bakers empty the pans in May 2027?", True),
        ("q12_nora_gave_neg", [("Nora gave the retired bakers empty pans in May 2027.", d_may27)], "Did the bakers empty the pans in May 2027?", True),
        ("q12_accused_hosts_neg", [("The accused hosts empty rooms in May 2027.", d_may27)], "Did the hosts empty the rooms in May 2027?", True),
        # Q1.3: singular -ics disciplines vs 3sg -ics verb homographs
        ("q13_modern_robotics_pos", [("Modern robotics transforms factories in May 2027.", d_may27)], "Did modern robotics transform factories in May 2027?", False),
        ("q13_plate_tectonics_pos", [("Plate tectonics shapes continents in May 2027.", d_may27)], "Did plate tectonics shape continents in May 2027?", False),
        ("q13_avionics_pos", [("Avionics monitors altitudes in May 2027.", d_may27)], "Did avionics monitor altitudes in May 2027?", False),
        ("q13_mimics_neg", [("The local parrot mimics empty cages in May 2027.", d_may27)], "Did the mimics empty the cages in May 2027?", True),
        ("q13_panics_neg", [("The nervous guard panics quiet guests in May 2027.", d_may27)], "Did the panics quiet the guests in May 2027?", True),
        ("q13_tectonics_topic_neg", [("Plate tectonics shapes crust shifts in May 2027.", d_may27)], "Does Plate tectonics track climate policy in May 2027?", True),
        # Q2: Step 5c lowercase appositives (a/an/the + commas/parens/dashes) + irregular plurals vs dice
        ("q2_the_senior_potter_neg", [("Nora knows Liam, the senior potter, lives in Salem.", d_may27)], "Does Nora's potter live in Portland?", True),
        ("q2_a_retired_potter_neg", [("Nora knows Liam, a retired potter, lives in Salem.", d_may27)], "Does Nora's potter live in Portland?", True),
        ("q2_a_skilled_potter_neg", [("Nora knows Liam, a skilled potter, lives in Salem.", d_may27)], "Does Nora's potter live in Portland?", True),
        ("q2_post_ed_appos_neg", [("Alice, a senior lead designer based in Rome, drafted the memo in May 2027.", d_may27)], "Does Alice's designer live in Oslo?", True),
        ("q2_paren_appos_neg", [("Bob (the former harbor pilot) lives in Salem.", d_may27)], "Does Bob's pilot live in Portland?", True),
        ("q2_dice_pos", [("Nora's red dice rolled sixes in May 2027.", d_may27)], "What dice rolled sixes in May 2027?", False),
        ("q2_alumni_pos", [("The proud alumni funded labs in May 2027.", d_may27)], "What proud alumni funded labs in May 2027?", False),
        # Q3.1-Q3.4: May date guard, factual tell + >=3 verbs + or-groups, ZCP read, irregular/det_at_h
        ("q31_may_date_pos", [("Teams in May 2027 held meetings in Rome.", d_may27)], "Which teams in May 2027 held meetings in Rome?", False),
        ("q31_may_date_neg", [("Teams in May 2027 held meetings in Rome.", d_may27)], "Which teams in May 2027 signed contracts in Rome?", True),
        ("q31_wh_adv_verb_pos", [("Local bakers carefully kneaded bread in May 2027.", d_may27)], "Which bakers carefully knead bread in May 2027?", False),
        ("q32_tell_neg", [("Nora told the team to cancel the audit in May 2027.", d_may27)], "Did Nora tell the team to cancel the audit and sign the waiver in May 2027?", True),
        ("q32_tell_pos", [("Nora told the team to cancel the audit in May 2027.", d_may27)], "Did Nora tell the team to cancel the audit in May 2027?", False),
        ("q32_or_pos", [("Nora told the team to cancel the audit in May 2027.", d_may27)], "Did Nora tell the team to cancel or delay the audit in May 2027?", False),
        ("q33_zcp_read_pos", [("The local teams read the manual and signed the log in May 2027.", d_may27)], "Did the local teams read the manual and sign the log in May 2027?", False),
        ("q33_zcp_read_neg", [("The local team's read of the manual failed in May 2027.", d_may27)], "Did the local team read the manual in May 2027?", True),
        ("q34_sheep_zcp_pos", [("The mountain sheep crossed the ridge in May 2027.", d_may27)], "Did the sheep cross the ridge in May 2027?", False),
        ("q34_that_sheep_trap_neg", [("That sheep cut in half annoyed Nora in May 2027.", d_may27)], "Did the sheep cut half in May 2027?", True),
        ("q34_that_mouse_perc_pos", [("Nora watched that mouse scurry across the floor in May 2027.", d_may27)], "Did that mouse scurry across the floor in May 2027?", False),
    ]
    dims = 1024 if backend == "postgres" else 384
    adapters = RetrievalAdapters(embedding=HashingEmbeddingProvider(dims=dims))
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN") if backend == "postgres" else None
    if backend == "local":
        eng = LocalMemoryEngine(adapters=adapters)
    elif backend == "sqlite":
        eng = SqliteEngine(tmp_path / f"w32_i16_{uuid4().hex[:8]}.db", adapters=adapters)
    else:
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN not set")
        eng = PostgresEngine(dsn, adapters=adapters)
    try:
        for label, docs, q, expect_abstain in cases:
            t_id = f"t_i16_{label}_{backend}_{uuid4().hex[:6]}"
            ingested = set()
            for text, created_at in docs:
                eng.append_evidence(
                    Evidence(
                        tenant_id=t_id,
                        user_id="u1",
                        actor="user",
                        source_type="chat",
                        content=text,
                        created_at=created_at,
                    )
                )
                ingested.add(text)
            for tz_name in ("America/Los_Angeles", "UTC"):
                res = eng.retrieve(
                    q,
                    tenant_id=t_id,
                    filt={"query_timezone": tz_name},
                    record_access=False,
                )
                assert res.abstained is expect_abstain, (
                    f"[{backend}][{tz_name}] {label}: expected abstained={expect_abstain}, "
                    f"got {res.abstained}; explain={res.explain.get('confidence')}"
                )
                for hit in res.hits:
                    assert hit.text in ingested

        # Option 2 dual controls (c60cffbd/0bccc290): fail closed under adapters=None, rescue under neural CE + IsotonicCalibrator
        iso_i16 = IsotonicCalibrator.fit([0.05, 0.15, 0.80, 0.95], [False, False, True, True])
        ce_adapters_i16 = RetrievalAdapters(
            embedding=HashingEmbeddingProvider(dims=dims),
            reranker=_Iter12PosNeuralReranker(),
        )
        if backend == "local":
            eng_none_i16 = LocalMemoryEngine()
            eng_ce_i16 = LocalMemoryEngine(adapters=ce_adapters_i16)
        elif backend == "sqlite":
            eng_none_i16 = SqliteEngine(tmp_path / f"w32_i16_opt2_none_{uuid4().hex[:8]}.db")
            eng_ce_i16 = SqliteEngine(tmp_path / f"w32_i16_opt2_ce_{uuid4().hex[:8]}.db", adapters=ce_adapters_i16)
        else:
            assert dsn is not None
            eng_none_i16 = PostgresEngine(dsn)
            eng_ce_i16 = PostgresEngine(dsn, adapters=ce_adapters_i16)
        try:
            for opt_label, opt_doc, opt_q in [
                ("q11_helpful_opt2", "The helpful volunteers empty rooms in February 2026.", "Did the volunteers empty the rooms in February 2026?"),
                ("q11_capable_opt2", "The capable volunteers empty rooms in February 2026.", "Did the volunteers empty the rooms in February 2026?"),
            ]:
                t_opt = f"t_i16_{opt_label}_{backend}_{uuid4().hex[:6]}"
                eng_none_i16.append_evidence(Evidence(tenant_id=t_opt, user_id="u1", actor="user", source_type="chat", content=opt_doc, created_at=d_feb26))
                eng_ce_i16.set_isotonic_calibrator(t_opt, iso_i16)
                eng_ce_i16.append_evidence(Evidence(tenant_id=t_opt, user_id="u1", actor="user", source_type="chat", content=opt_doc, created_at=d_feb26))
                for tz_name in ("America/Los_Angeles", "UTC"):
                    assert eng_none_i16.retrieve(opt_q, tenant_id=t_opt, filt={"query_timezone": tz_name}, record_access=False).abstained is True
                    assert eng_ce_i16.retrieve(opt_q, tenant_id=t_opt, filt={"query_timezone": tz_name}, record_access=False).abstained is False
        finally:
            eng_none_i16.close()
            eng_ce_i16.close()
    finally:
        eng.close()

