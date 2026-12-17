"""Cross-engine grounding and temporal regressions from the M4.1 and M4.2 reviews."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mnemosyne.calibration import IsotonicCalibrator
from mnemosyne.models import Hit
from mnemosyne.retrieval import HashingEmbeddingProvider, Reranker, RetrievalAdapters
from tests.temporal_cases import abstain, answer, check_cases, check_result, make_engine

MAY25 = datetime(2025, 5, 15, 10, 0, tzinfo=UTC)
JUN25 = datetime(2025, 6, 15, 10, 0, tzinfo=UTC)
JAN26 = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
FEB26 = datetime(2026, 2, 15, 10, 0, tzinfo=UTC)
MAR9_26 = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
FEB20_26 = datetime(2026, 2, 20, 18, 0, tzinfo=UTC)
FEB16_26 = (FEB26 + timedelta(days=1)).isoformat()
APR27 = datetime(2027, 4, 15, 10, 0, tzinfo=UTC)
MAY27 = datetime(2027, 5, 15, 10, 0, tzinfo=UTC)
AUG27 = datetime(2027, 8, 15, 10, 0, tzinfo=UTC)


class _Iter12PosNeuralReranker(Reranker):
    name = "local-cross-encoder:iter12-pos"

    def rerank(self, query: str, hits: list[Hit], k: int = 5) -> list[Hit]:
        return [
            replace(h, score=0.98, channel=f"{h.channel}+rerank", provenance=list(h.provenance), metadata={
                **h.metadata, "reranker": self.name, "rerank_is_neural": True,
                "rerank_score_kind": "logit", "rerank_score": 0.98,
            })
            for h in hits[:k]
        ]


def _adapters(backend, **options):
    embedding = HashingEmbeddingProvider(dims=1024 if backend == "postgres" else 384)
    return RetrievalAdapters(embedding=embedding, **options)


def _calibration_controls(backend, tmp_path, group, rows):
    """Compare default abstention and a calibrated reranker on isolated copies of the same inputs."""
    iso = IsotonicCalibrator.fit([0.05, 0.15, 0.80, 0.95], [False, False, True, True])
    adapters = _adapters(backend, reranker=_Iter12PosNeuralReranker())
    with (make_engine(backend, tmp_path, backend_defaults=True) as plain,
          make_engine(backend, tmp_path, adapters) as calibrated):
        for label, text, query in rows:
            dated = (text, FEB26)
            check_result(plain, backend, group, abstain(label, query, dated))
            check_result(calibrated, backend, group, answer(label, query, dated), calibrator=iso)



@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_m4_2_wave32_and_m41_structural_transfers_dual_tz(
    backend: str, tmp_path: Path
) -> None:
    cases = [
        # --- Wave 32 11 localized items ---
        abstain("w32_1_notes_window_cap", "Did Nora walk to deeper notes in February 2026 than Maya?",
            ("Nora walked to deeper notes in February 2026.", FEB26),
            ("Maya walked to the very dark, deep, cold story notes in February 2026.", FEB26)),
        abstain("w32_2_lovely_gate_2comma_trap", "Did Nora walk past the lovely gate in February 2026 than Maya?",
            ("Nora walked past the lovely gate in February 2026.", FEB26),
            ("Maya saw the calm, lovely gate, and damaged cover in February 2026.", FEB26)),
        abstain("w32_2_elderly_room_2comma_trap", "Did Nora walk past the elderly room in February 2026 than Maya?",
            ("Nora walked past the elderly room in February 2026.", FEB26),
            ("Maya saw the calm, elderly room, and damaged cover in February 2026.", FEB26)),
        answer("w32_3_sent_init_ox_pp_pos", "Did Maya swim across the shaded river in February 2026?",
            ("Across the dark, steep, and shaded river Maya swam in February 2026.", FEB26)),
        abstain("w32_3_sent_init_storm_trap", "Did the storm damage cover in February 2026 than Maya?",
            ("Maya saw the shaded river in February 2026.", FEB26),
            ("During the heavy storm, hail, and wind damaged cover in February 2026.", FEB26)),
        answer("w32_4_calmest_vs_calm_pos", "Is Nora calmer in February 2026 than Maya?",
            ("Nora is the calmest in February 2026.", FEB26), ("Maya is calm in February 2026.", FEB26)),
        answer("w32_4_fastest_vs_fast_pos", "Did Nora run faster in February 2026 than Maya?",
            ("Nora ran the fastest in February 2026.", FEB26), ("Maya ran fast in February 2026.", FEB26)),
        abstain("w32_5_not_calmer_trap", "Is Nora calmer in February 2026 than Maya?",
            ("Nora is not calmer in February 2026.", FEB26), ("Maya is calmer in February 2026.", FEB26)),
        abstain("w32_5_hardly_calmer_trap", "Is Nora calmer in February 2026 than Maya?",
            ("Nora is hardly calmer in February 2026.", FEB26), ("Maya is calmer in February 2026.", FEB26)),
        abstain("w32_6_both_calmer_trap", "Is Nora calmer in February 2026 than Maya?",
            ("Nora is calmer in February 2026.", FEB26), ("Maya is calmer in February 2026.", FEB26)),
        answer("w32_7_ran_boldest_pos", "Did Nora run bolder in February 2026 than Maya?",
            ("Nora ran the boldest in February 2026.", FEB26), ("Maya ran slow in February 2026.", FEB26)),
        answer("w32_7_felt_wettest_pos", "Did Nora feel wetter in February 2026 than Maya?",
            ("Nora felt the wettest in February 2026.", FEB26), ("Maya felt dry in February 2026.", FEB26)),
        answer("w32_7_felt_warmest_pos", "Did Nora feel warmer in February 2026 than Maya?",
            ("Nora felt the warmest in February 2026.", FEB26), ("Maya felt cold in February 2026.", FEB26)),
        abstain("w32_7_won_contest_trap", "Did Nora win the contest in February 2026 than Maya?",
            ("Nora won the contest in February 2026.", FEB26), ("Maya won a game in February 2026.", FEB26)),
        answer("w32_8_easily_swiftest_pos", "Is Nora swifter in February 2026 than Maya?",
            ("Nora is easily the swiftest in February 2026.", FEB26), ("Maya is slow in February 2026.", FEB26)),
        abstain("w32_8_hardly_swiftest_trap", "Is Nora swifter in February 2026 than Maya?",
            ("Nora is hardly the swiftest in February 2026.", FEB26), ("Maya is slow in February 2026.", FEB26)),
        abstain("w32_9_will_invest_trap", "Did Nora run faster in February 2026 than Maya?",
            ("Nora will invest in February 2026.", FEB26), ("Maya will wait in February 2026.", FEB26)),
        abstain("w32_10_coord_pred_ly_trap", "Did Nora run friendly in February 2026 than Maya?",
            ("Nora seemed kind, calm, and very friendly in February 2026.", FEB26),
            ("Maya seemed tired in February 2026.", FEB26)),
        abstain("w32_10_two_unusually_friendly_trap", "Did Nora walk friendly in February 2026 than Maya?",
            ("Two unusually friendly dogs walked in February 2026.", FEB26), ("Maya walked in February 2026.", FEB26)),
        abstain("w32_11a_cooked_butter_trap", "Did Nora cook faster in February 2026 than Maya?",
            ("Nora cooked butter in February 2026.", FEB26), ("Maya cooked and worked in February 2026.", FEB26)),
        abstain("w32_11a_baked_ginger_trap", "Did Nora bake faster in February 2026 than Maya?",
            ("Nora baked ginger in February 2026.", FEB26), ("Maya baked and worked in February 2026.", FEB26)),
        abstain("w32_11b_slender_trap", "Is Nora stronger in February 2026 than Maya?",
            ("Nora is slender in February 2026.", FEB26), ("Maya is strong in February 2026.", FEB26)),
        abstain("w32_11b_bitter_trap", "Is Nora calmer in February 2026 than Maya?",
            ("Nora is bitter in February 2026.", FEB26), ("Maya is calm in February 2026.", FEB26)),
        # --- Exploratory boundaries (ii) & (iv) ---
        answer("b_ii_direct_obj_rec_mod_ox_pos", "Did Maya see the shaded river in February 2026?",
            ("Maya saw the wide, calm, and shaded river in February 2026.", FEB26)),
        abstain("b_iv_both_faster_2d_trap", "Did Nora run faster in March 2026 than in February 2026?",
            ("Nora ran faster yesterday.", MAR9_26), ("Nora ran faster two weeks ago.", FEB20_26)),
        # --- M4.1/SCOPE.md:18-26 structural transfers ---
        answer("t_counts_laps_pos", "Did Carol's run start in January 2026 and count in February 2026?",
            ("Carol's run started in January 2026.", JAN26),
            ("Carol's run in the park counts laps in February 2026.", FEB26)),
        abstain("t_city_parks_sleeps_soundly_trap", "Did Bob's cat run in January 2026 and park in February 2026?",
            ("Bob's cat ran in January 2026.", JAN26),
            ("Bob's cat in the city parks sleeps soundly in February 2026.", FEB26)),
        abstain("t_festival_parades_march_trap", "Did the festival start in January 2026 and parade in February 2026?",
            ("The festival started in January 2026.", JAN26),
            ("The festival parades march downtown in February 2026.", FEB26)),
        answer("t_carol_long_run_pos", "Did Carol's run start in January 2026 and count in February 2026?",
            ("Carol's run started in January 2026.", JAN26),
            ("Carol's long run in the quiet park counts in February 2026.", FEB26)),
        answer("t_mary_smith_older_sister_pos", "Did Mary Smith's sister hike in January 2026 and jump in February 2026?",
            ("Mary Smith's sister hiked in January 2026.", JAN26),
            ("Mary Smith's older sister jumped in February 2026.", FEB26)),
        abstain("t_rc_mat_artist_painted_trap", "Did Alice bake bread in May 2025 and mat in June 2025?",
            ("Alice baked bread in May 2025.", MAY25), ("Alice bought a mat the artist painted in June 2025.", JUN25)),
        abstain("t_rc_bob_older_sister_liked_trap", "Did Alice bake bread in May 2025 and mat in June 2025?",
            ("Alice baked bread in May 2025.", MAY25), ("Alice bought a mat Bob's older sister liked in June 2025.", JUN25)),
        abstain("t_rc_her_sister_liked_trap", "Did Alice bake bread in May 2025 and paint in June 2025?",
            ("Alice baked bread in May 2025.", MAY25), ("Alice bought paint her sister liked in June 2025.", JUN25)),
        abstain("t_rc_you_liked_trap", "Did Alice bake bread in May 2025 and paint in June 2025?",
            ("Alice baked bread in May 2025.", MAY25), ("Alice bought paint you liked in June 2025.", JUN25)),
        abstain("t_rc_that_everyone_liked_trap", "Did Alice bake bread in May 2025 and paint in June 2025?",
            ("Alice baked bread in May 2025.", MAY25), ("Alice bought paint that everyone liked in June 2025.", JUN25)),
        abstain("t_rc_that_bob_cut_trap", "Did Alice bake bread in May 2025 and paint in June 2025?",
            ("Alice baked bread in May 2025.", MAY25), ("Alice bought paint that Bob cut in June 2025.", JUN25)),
        abstain("t_every_afternoon_trap", "Did Alice bake bread in May 2025 and paint in June 2025?",
            ("Alice baked bread in May 2025.", MAY25),
            ("Alice bought a brush and paint every afternoon in June 2025.", JUN25)),
        answer("t_cut_bread_quickly_pos", "Did Alice bake bread in May 2025 and cut in June 2025?",
            ("Alice baked bread in May 2025.", MAY25), ("Alice bought a knife and cut bread quickly in June 2025.", JUN25)),
        answer("t_read_reviews_carefully_pos", "Did Alice bake bread in May 2025 and read in June 2025?",
            ("Alice baked bread in May 2025.", MAY25),
            ("Alice bought a book and read reviews carefully in June 2025.", JUN25)),
        abstain("t_silver_lid_vs_tin_trap", "Did Nora sleep with a silver lid calmer in January 2026 than Maya?",
            ("Nora slept with a silver lid calmer in January 2026.", JAN26),
            ("Maya slept with a tin lid calmer in January 2026.", JAN26)),
        abstain("t_cold_water_vs_warm_trap", "Did Nora swim in cold water faster in January 2026 than Maya?",
            ("Nora swam in cold water faster in January 2026.", JAN26),
            ("Maya swam in warm water faster in January 2026.", JAN26)),
        abstain("t_oak_table_wobble_trap", "Did the oak table wobble in January 2026 than the pine table?",
            ("The pine table wobbled in January 2026.", JAN26), ("The oak table stood firm in January 2026.", JAN26)),
        answer("t_calm_and_lower_seas_2d_pos", "Did Nora sail through calm and lower seas in March 2026 than in February 2026?",
            ("Nora sailed through calm and lower seas yesterday.", MAR9_26),
            ("Nora sailed through rough and choppy seas two weeks ago.", FEB20_26)),
        answer("t_wound_clock_pos", "Did Nora wind the clock in January 2026?",
            ("Nora wound the clock in January 2026.", JAN26)),
        answer("t_laid_tile_pos", "Did Nora lay the tile in January 2026?", ("Nora laid the tile in January 2026.", JAN26)),
        abstain("t_noun_wound_trap", "Did Nora wind the clock in January 2026?",
            ("Nora had a deep wound on her arm in January 2026.", JAN26)),
        # --- Iteration 2 Wave 32 Challenger defects (B1-B7) ---
        answer("b1_to_deeper_notes_no_nameerror", "Did Nora walk to deeper notes in February 2026 than Maya?",
            ("Nora walked to deeper notes in February 2026.", FEB26),
            ("Maya walked to town and bought dark notes in February 2026.", FEB26)),
        abstain("b2_seemed_kind_friendly_and_calm_trap", "Did Nora run friendly in February 2026 than Maya?",
            ("Nora seemed kind, friendly, and calm in February 2026.", FEB26),
            ("Maya seemed tired in February 2026.", FEB26)),
        abstain("b2_seemed_kind_very_friendly_and_calm_trap", "Did Nora run friendly in February 2026 than Maya?",
            ("Nora seemed kind, very friendly, and calm in February 2026.", FEB26),
            ("Maya seemed tired in February 2026.", FEB26)),
        abstain("b2_felt_calm_lonely_and_sad_trap", "Did Nora run lonely in February 2026 than Maya?",
            ("Nora felt calm, lonely, and sad in February 2026.", FEB26), ("Maya felt tired in February 2026.", FEB26)),
        abstain("b3_leisurely_walk_2comma_trap", "Did Nora stay near the firmer cover in February 2026 than Maya?",
            ("Nora stayed near the firmer cover in February 2026.", FEB26),
            ("Maya stayed near the calm, leisurely walk, and damaged cover in February 2026.", FEB26)),
        abstain("b3_leisurely_drive_2comma_trap", "Did Nora stay near the firmer cover in February 2026 than Maya?",
            ("Nora stayed near the firmer cover in February 2026.", FEB26),
            ("Maya stayed near the calm, leisurely drive, and damaged cover in February 2026.", FEB26)),
        abstain("b3_heavenly_view_2comma_trap", "Did Nora stay near the firmer cover in February 2026 than Maya?",
            ("Nora stayed near the firmer cover in February 2026.", FEB26),
            ("Maya stayed near the calm, heavenly view, and damaged cover in February 2026.", FEB26)),
        answer("b4_bravest_vs_brave_pos", "Is Nora braver in February 2026 than Maya?",
            ("Nora is the bravest in February 2026.", FEB26), ("Maya is brave in February 2026.", FEB26)),
        answer("b4_widest_vs_wide_pos", "Is Nora wider in February 2026 than Maya?",
            ("Nora is the widest in February 2026.", FEB26), ("Maya is wide in February 2026.", FEB26)),
        answer("b4_oldest_vs_young_pos", "Is Nora older in February 2026 than Maya?",
            ("Nora is the oldest in February 2026.", FEB26), ("Maya is young in February 2026.", FEB26)),
        answer("b4_youngest_vs_old_pos", "Is Nora younger in February 2026 than Maya?",
            ("Nora is the youngest in February 2026.", FEB26), ("Maya is old in February 2026.", FEB26)),
        abstain("b5_won_the_contest_trap", "Did Nora win faster in February 2026 than Maya?",
            ("Nora won the contest in February 2026.", FEB26), ("Maya was calm and won in February 2026.", FEB26)),
        abstain("b6_was_the_arrest_trap", "Was Nora faster in February 2026 than Maya?",
            ("Nora was the arrest in February 2026.", FEB26), ("Maya was slow in February 2026.", FEB26)),
        abstain("b7_ran_corner_trap", "Did Nora run faster in February 2026 than Maya?",
            ("Nora ran corner in February 2026.", FEB26), ("Maya ran in February 2026.", FEB26)),
    ]
    check_cases(backend, tmp_path, "w32", cases, adapters=RetrievalAdapters())


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter3_wave32_d1_to_d6_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    cases = [
        # D1 (B2): participial -ed adjectives in comma/conjunction copular lists vs passive/active traps
        abstain("d1_looked_tired_trap", "Did Nora look friendlier in February 2026 than Maya?",
            ("Nora looked tired, friendly, and calm in February 2026.", FEB26),
            ("Maya looked calm in February 2026.", FEB26)),
        abstain("d1_seemed_worried_trap", "Did Nora seem friendlier in February 2026 than Maya?",
            ("Nora seemed worried, friendly, and calm in February 2026.", FEB26),
            ("Maya seemed calm in February 2026.", FEB26)),
        abstain("d1_felt_exhausted_trap", "Did Nora feel lonelier in February 2026 than Maya?",
            ("Nora felt exhausted, lonely, and sad in February 2026.", FEB26), ("Maya felt sad in February 2026.", FEB26)),
        abstain("d1_seemed_end_tired_trap", "Did Nora seem friendlier in February 2026 than Maya?",
            ("Nora seemed kind, friendly, and tired in February 2026.", FEB26),
            ("Maya seemed kind in February 2026.", FEB26)),
        answer("d1_passive_painted_quickly_pos", "Was the wall painted faster in February 2026 than the fence?",
            ("The wall was painted quickly and carefully in February 2026.", FEB26),
            ("The fence was painted in February 2026.", FEB26)),
        answer("d1_acted_calmly_pos", "Did Nora act faster in February 2026 than Maya?",
            ("Nora acted calmly in February 2026.", FEB26), ("Maya acted in February 2026.", FEB26)),
        # D2 (B4): 5+-char stem superlative-vs-positive + polarity/negation guards
        answer("d2_fiercest_vs_fierce_pos", "Is Nora fiercer in February 2026 than Maya?",
            ("Nora is the fiercest in February 2026.", FEB26), ("Maya is fierce in February 2026.", FEB26)),
        answer("d2_strangest_vs_strange_pos", "Is Nora stranger in February 2026 than Maya?",
            ("Nora is the strangest in February 2026.", FEB26), ("Maya is strange in February 2026.", FEB26)),
        answer("d2_gentlest_vs_gentle_pos", "Is Nora gentler in February 2026 than Maya?",
            ("Nora is the gentlest in February 2026.", FEB26), ("Maya is gentle in February 2026.", FEB26)),
        answer("d2_narrowest_vs_narrow_pos", "Is Nora narrower in February 2026 than Maya?",
            ("Nora is the narrowest in February 2026.", FEB26), ("Maya is narrow in February 2026.", FEB26)),
        abstain("d2_not_fiercest_trap", "Is Nora fiercer in February 2026 than Maya?",
            ("Nora is not the fiercest in February 2026.", FEB26), ("Maya is fierce in February 2026.", FEB26)),
        abstain("d2_reversed_fiercest_trap", "Is Nora fiercer in February 2026 than Maya?",
            ("Nora is fierce in February 2026.", FEB26), ("Maya is the fiercest in February 2026.", FEB26)),
        abstain("d2_both_fiercest_trap", "Is Nora fiercer in February 2026 than Maya?",
            ("Nora is the fiercest in February 2026.", FEB26), ("Maya is the fiercest in February 2026.", FEB26)),
        # D3 (B6): CVCC-est nouns must not leak without comp_er / positive pairing
        abstain("d3_was_the_harvest_trap", "Was Nora faster in February 2026 than Maya?",
            ("Nora was the harvest in February 2026.", FEB26), ("Maya was slow in February 2026.", FEB26)),
        abstain("d3_was_the_contest_trap", "Was Nora faster in February 2026 than Maya?",
            ("Nora was the contest in February 2026.", FEB26), ("Maya was calm in February 2026.", FEB26)),
        abstain("d3_was_the_tempest_trap", "Was Nora faster in February 2026 than Maya?",
            ("Nora was the tempest in February 2026.", FEB26), ("Maya was calm in February 2026.", FEB26)),
        # D4 (B7 Option 2): CC-onset narrowing closes 5/9 CVC/CVVC noun leaks
        abstain("d4_ran_locker_trap", "Did Nora run faster in February 2026 than Maya?",
            ("Nora ran locker in February 2026.", FEB26), ("Maya ran in February 2026.", FEB26)),
        abstain("d4_walked_locker_trap", "Did Nora walk faster in February 2026 than Maya?",
            ("Nora walked locker in February 2026.", FEB26), ("Maya walked in February 2026.", FEB26)),
        abstain("d4_ran_washer_trap", "Did Nora run faster in February 2026 than Maya?",
            ("Nora ran washer in February 2026.", FEB26), ("Maya ran in February 2026.", FEB26)),
        abstain("d4_ran_rafter_trap", "Did Nora run faster in February 2026 than Maya?",
            ("Nora ran rafter in February 2026.", FEB26), ("Maya ran in February 2026.", FEB26)),
        abstain("d4_ran_beeper_trap", "Did Nora run faster in February 2026 than Maya?",
            ("Nora ran beeper in February 2026.", FEB26), ("Maya ran in February 2026.", FEB26)),
    ]
    check_cases(backend, tmp_path, "w32i3", cases, adapters=_adapters(backend))


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter4_e1_to_e8_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    cases = [
        abstain("e1_coord_np_steady_trap", "Did Nora steady the hands in February 2026?",
            ("Nora bought empty cups and steady hands in February 2026.", FEB26)),
        answer("e1_coord_vp_modal_pos", "Did Nora empty the cups in February 2026?",
            ("Nora will wash plates and empty cups in February 2026.", FEB26)),
        abstain("e2_modal_buy_empty_trap", "Did Nora empty the cups in February 2026?",
            ("Nora will buy empty cups in February 2026.", FEB26)),
        abstain("e3_stood_cold_wind_trap", "Did Nora wind the clock in February 2026?",
            ("Nora stood in cold wind in February 2026.", FEB26)),
        abstain("e3_empty_and_clean_trap", "Did Nora empty the cups in February 2026?",
            ("Nora saw empty and clean cups in February 2026.", FEB26)),
        answer("e3_watched_clock_wind_pos", "Did Nora wind the clock in February 2026?",
            ("Nora watched the clock wind down in February 2026.", FEB26)),
        abstain("e4_road_bike_trap", "What color road bike did I buy?", ("I bought a road bike yesterday.", FEB26)),
        answer("e5_bicycle_color_2026_pos", "What is my bicycle's color in 2026?",
            ("My bicycle is matte blue in 2026.", FEB26)),
        answer("e6_they_can_ride_pos", "What color are my bicycles?", ("They can ride red bicycles on weekends.", FEB26)),
        abstain("e6_birthday_gift_trap", "What color is my bicycle?", ("My bicycle is a birthday gift from my sister.", FEB26)),
        answer("e8_on_friday_boa_chase_pos", "On Friday Bank of America and Chase merged?",
            ("Bank of America announced news.", FEB26), ("Chase confirmed it.", FEB26)),
    ]
    check_cases(backend, tmp_path, "i4", cases, adapters=_adapters(backend))


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter5_f1_to_f7_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    cases = [
        abstain("f1_coord_steady_wants", "Did Nora steady the hands in February 2026?",
            ("Nora wants to buy empty cups and steady hands in February 2026.", FEB26)),
        abstain("f1_as_well_as", "Did Nora empty the cups in February 2026?",
            ("Nora brought clean plates as well as empty cups in February 2026.", FEB26)),
        answer("f1_wash_the_plates_pos", "Did Nora empty the cups in February 2026?",
            ("Nora will wash the plates and empty cups in February 2026.", FEB26)),
        abstain("f2_bring_warm_towels", "Did Maya warm the towels in February 2026?",
            ("Maya might bring warm towels in February 2026.", FEB26)),
        abstain("f3_endured_wind", "Did Nora wind the clock in February 2026?", ("Nora endured wind in February 2026.", FEB26)),
        abstain("f3_sent_init_caps", "Did Nora wind the clock in February 2026?",
            ("Fierce icy wind hits Nora in February 2026.", FEB26)),
        abstain("f4_blue_tent_size", "What size is my blue tent?", ("I bought a blue tent yesterday.", FEB26)),
        abstain("f5_xmas_gift", "What color is my bicycle?", ("My bicycle is a Christmas gift from my sister.", FEB26)),
        abstain("f5_right_next_to", "What color is my bicycle?", ("My bicycle is right next to the shed.", FEB26)),
        answer("f6_back_in_2024", "What was my bicycle's color back in 2024?", ("My bicycle was matte blue in 2024.", FEB26)),
        answer("f7_next_monday", "Next Monday Bank of America and Chase merged?",
            ("Bank of America announced news.", FEB26), ("Chase confirmed it.", FEB26)),
    ]
    check_cases(backend, tmp_path, "i5", cases, adapters=_adapters(backend))


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter6_g1_to_g6_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    cases = [
        abstain("g1_did_i_empty", "Did I empty the cups in February 2026?",
            ("I buy clean plates and empty cups in February 2026.", FEB26)),
        abstain("g1_did_we_dry", "Did we dry the spoons in February 2026?",
            ("We grab clean bowls and dry spoons in February 2026.", FEB26)),
        abstain("g2_didnt_buy", "Did Nora empty the cups in February 2026?",
            ("Nora didn't buy empty cups in February 2026.", FEB26)),
        abstain("g2_nora_maya_carry", "Did Nora and Maya empty the jars in February 2026?",
            ("Nora and Maya carry empty jars in February 2026.", FEB26)),
        abstain("g2_ditr_buy_me", "Did Nora empty the cups in February 2026?",
            ("Nora will buy me empty cups in February 2026.", FEB26)),
        abstain("g2_bare_pl_subj", "Did Nora empty the cups in February 2026?",
            ("Clean plates and empty cups sat on Nora's table in February 2026.", FEB26)),
        abstain("g3_supply_warm", "Did Maya warm the towels in February 2026?",
            ("Maya will supply warm towels in February 2026.", FEB26)),
        abstain("g4_wind_hits", "Did Nora wind the clock in February 2026?", ("Wind hits Nora in February 2026.", FEB26)),
        abstain("g4_tree_blocks", "Did Nora wind the clock in February 2026?",
            ("The tree blocks wind near Nora in February 2026.", FEB26)),
        answer("g4_green_cups_pos", "Did the green cups hold water in February 2026?",
            ("The green cups hold water in February 2026.", FEB26)),
        answer("g5_still_blue_pos", "What color is my bicycle?", ("My bicycle is still blue.", FEB26)),
        abstain("g5_stored_shed", "What color is my bicycle?", ("My bicycle is stored in the shed.", FEB26)),
        abstain("g5_two_miles", "What color is my bicycle?", ("My bicycle is two miles away.", FEB26)),
        abstain("g5_gift_sarah", "What color is my bicycle?", ("My bicycle is a gift Sarah gave me.", FEB26)),
        answer("g6_way_back_2024", "What was my bicycle's color way back in 2024?",
            ("My bicycle was matte blue in 2024.", FEB26)),
        answer("g6_every_other_mon", "Every other Monday Bank of America and Chase meet?",
            ("Bank of America announced news.", FEB26), ("Chase confirmed it.", FEB26)),
        abstain("g6_friday_night_news", "When did Friday Night News air?", ("The news aired on Friday night.", FEB26)),
    ]
    check_cases(backend, tmp_path, "i6", cases, adapters=_adapters(backend))


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter7_h1_to_h6_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    cases = [
        abstain("h1_write_notes", "Did they write notes in February 2026?", ("They kept notes in February 2026.", FEB26)),
        abstain("h1_ask_nora_empty", "Did I ask Nora to empty the cups in February 2026?",
            ("I asked Nora to buy empty cups in February 2026.", FEB26)),
        answer("h2_big_clock_pos", "Did Nora wind the clock in February 2026?",
            ("Nora watched the big clock wind down in February 2026.", FEB26)),
        answer("h2_iron_gate_pos", "Did the gate swing shut in February 2026?",
            ("Nora saw the iron gate swing shut in February 2026.", FEB26)),
        abstain("h3_didnt_nora", "Didn't Nora empty the cups in February 2026?",
            ("Nora bought empty cups in February 2026.", FEB26)),
        abstain("h3_someone_else", "Did someone else empty the cups in February 2026?",
            ("Someone else bought empty cups in February 2026.", FEB26)),
        abstain("h3_ditr_someone", "Did Nora empty the cups in February 2026?",
            ("Nora gave someone empty cups in February 2026.", FEB26)),
        answer("h4_every_few_days", "Every few days my team meets?",
            ("My team meets regularly.", FEB26), distractors=(("I drink tea.", FEB26), ("I walk dogs.", FEB26))),
        abstain("h4_friday_night_talk", "When did Friday Night Talk air?", ("The talk aired on Friday night.", FEB26)),
        abstain("h5_just_gave", "What color is my bicycle?", ("My bicycle is a gift Sarah just gave me.", FEB26)),
        abstain("h5_coord_2w", "What color is my bicycle?", ("My bicycle is a gift Sarah Smith and Maya Jones bought.", FEB26)),
        abstain("h5_dangling", "What color is my bicycle?", ("My bicycle is dangling from the ceiling.", FEB26)),
        answer("h5_red_gift_pos", "What color is my bicycle?", ("My bicycle is a red gift Sarah gave me.", FEB26)),
        abstain("h6_wind_rain", "Did Nora wind the clock in February 2026?",
            ("Wind and rain blew past Nora in February 2026.", FEB26)),
        abstain("h6_wind_hits_shakes", "Did Nora wind the clock in February 2026?",
            ("Wind hits and shakes Nora in February 2026.", FEB26)),
        abstain("h6_red_light", "Did Nora wind the clock in February 2026?",
            ("The red light blocks wind near Nora in February 2026.", FEB26)),
    ]
    check_cases(backend, tmp_path, "i7", cases, adapters=_adapters(backend))


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter8_i1_to_i6_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    cases = [
        abstain("i1_who_answered", "Who answered me yesterday?", ("Bob ignored me yesterday.", FEB26)),
        abstain("i1_send_letter", "Did I ask Nora to send a letter in February 2026?",
            ("I asked Nora to burn a letter in February 2026.", FEB26)),
        abstain("i1_obj_wh_inf", "What did I ask Nora to empty in February 2026?",
            ("I asked Nora to buy empty cups in February 2026.", FEB26)),
        abstain("i2_tall_young_boy", "Did the boy empty the cups in February 2026?",
            ("Nora watched the tall young boy buy empty cups in February 2026.", FEB26)),
        answer("i2_wooden_door_pos", "Did the door swing open in February 2026?",
            ("Nora watched the wooden door swing open in February 2026.", FEB26)),
        abstain("i2_brass_show_trap", "Did Nora empty the cups in February 2026?",
            ("Nora watched the brass clock show empty cups in February 2026.", FEB26)),
        abstain("i2_someone_else_trap", "Did Nora empty the cups in February 2026?",
            ("Nora gave someone else clean plates and empty cups in February 2026.", FEB26)),
        answer("i2_someone_else_pos", "Did someone else wind down in February 2026?",
            ("Nora watched someone else wind down in February 2026.", FEB26)),
        abstain("i3_who_emptied", "Who emptied the cups in February 2026?",
            ("Nora bought empty cups in February 2026.", FEB26)),
        abstain("i3_give_maya_sarah", "Did Nora empty the cups in February 2026?",
            ("Nora will give Maya and Sarah empty cups in February 2026.", FEB26)),
        answer("i3_where_sit_pos", "Where do empty cups sit in February 2026?",
            ("Empty cups and clean plates sit on Nora's table in February 2026.", FEB26)),
        answer("i3_tall_boys_girls_pos", "Did the girls empty the cups in February 2026?",
            ("Tall boys and girls empty cups in February 2026.", FEB26)),
        answer("i4_mon_wed_pos", "Every Single Monday and Wednesday Bank of America and Chase meet?",
            ("Bank of America announced news.", FEB26), ("Chase confirmed it.", FEB26)),
        answer("i4_mon_morn_pos", "Every Other Monday Morning Bank of America and Chase meet?",
            ("Bank of America announced news.", FEB26), ("Chase confirmed it.", FEB26)),
        abstain("i5_another_friend", "What color is my bicycle?", ("My bicycle is a gift another friend gave me.", FEB26)),
        abstain("i5_oxford_3way", "What color is my bicycle?", ("My bicycle is a gift Sarah, Maya, and Lee bought.", FEB26)),
        abstain("i5_poss_coord", "What color is my bicycle?",
            ("My bicycle is a gift Sarah Smith and Maya's sister bought.", FEB26)),
        abstain("i6_strong_wind", "Did Nora wind the clock in February 2026?",
            ("Strong wind and heavy rain blew past Nora in February 2026.", FEB26)),
        abstain("i6_icy_wind", "Did Nora wind the clock in February 2026?",
            ("Icy wind and snow hit Nora in February 2026.", FEB26)),
        abstain("i6_left_hand", "Did Nora wind the clock in February 2026?",
            ("The left hand blocks wind near Nora in February 2026.", FEB26)),
    ]
    check_cases(backend, tmp_path, "i8", cases, adapters=_adapters(backend))


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter9_j1_to_j6_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    cases = [
        abstain("j1_delete_messages", "Did I delete my messages yesterday?", ("I sent my messages yesterday.", FEB26)),
        abstain("j1_who_message", "Who did I message yesterday?", ("I called Alice yesterday.", FEB26)),
        abstain("j1_team_notes", "Did the team write detailed notes in February 2026?",
            ("The team kept detailed notes in February 2026.", FEB26)),
        abstain("j1_buy_and_empty", "What did I ask Nora to buy and empty in February 2026?",
            ("I asked Nora to buy empty cups in February 2026.", FEB26)),
        answer("j2_mayas_clock_pos", "Did Nora wind the clock in February 2026?",
            ("Nora watched Maya's clock wind down in February 2026.", FEB26)),
        answer("j2_someone_elses_clock_pos", "Did Nora wind the clock in February 2026?",
            ("Nora watched someone else's clock wind down in February 2026.", FEB26)),
        answer("j2_tall_boys_clock_pos", "Did Nora wind the clock in February 2026?",
            ("Nora watched the tall boy's clock wind down in February 2026.", FEB26)),
        answer("j2_silver_pocket_watch_pos", "Did Nora wind the pocket watch in February 2026?",
            ("Nora watched the silver pocket watch wind down in February 2026.", FEB26)),
        answer("j2_steam_train_pos", "Did the train roll past in February 2026?",
            ("Nora watched the old steam train roll past in February 2026.", FEB26)),
        abstain("j2_someone_elses_sister", "Did Nora empty the cups in February 2026?",
            ("Nora gave someone else's sister empty cups in February 2026.", FEB26)),
        answer("j3_where_young_boys_pos", "Where do young boys and girls sit in February 2026?",
            ("Young boys and girls sit on the bench in February 2026.", FEB26)),
        abstain("j3_who_else", "Who else emptied the cups in February 2026?",
            ("Someone else bought empty cups in February 2026.", FEB26)),
        abstain("j3_tall_boys_io", "Did Nora empty the cups in February 2026?",
            ("Nora gave tall boys and girls empty cups in February 2026.", FEB26)),
        answer("j4_oxford_weekdays", "Every Single Monday, Wednesday, and Friday Bank of America and Chase meet?",
            ("Bank of America announced news.", FEB26), ("Chase confirmed it.", FEB26)),
        answer("j4_non_oxford_weekdays", "Every Single Monday, Wednesday and Friday Bank of America and Chase meet?",
            ("Bank of America announced news.", FEB26), ("Chase confirmed it.", FEB26)),
        abstain("j5_some_friends_use", "What color is my bicycle?", ("My bicycle is a gift some friends use.", FEB26)),
        abstain("j5_appositive_sarah", "What color is my bicycle?",
            ("My bicycle is a gift local artist Sarah Smith painted.", FEB26)),
        abstain("j6_freezing_sleet", "Did Tessa wind the clock in February 2026?",
            ("Cold wind and freezing sleet swept past Tessa in February 2026.", FEB26)),
        abstain("j6_block_the_road", "Did Nora wind the clock in February 2026?",
            ("Strong wind and cold rain block the road near Nora in February 2026.", FEB26)),
        abstain("j6_3way_comma", "Did Nora wind the clock in February 2026?",
            ("Strong wind, heavy rain, and hail blew past Nora in February 2026.", FEB26)),
        abstain("j6_brisk_wind", "Did Tessa wind the clock in February 2026?",
            ("Brisk wind and rain swept past Tessa in February 2026.", FEB26)),
    ]
    check_cases(backend, tmp_path, "i9", cases, adapters=_adapters(backend))


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter10_k1_to_k5_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    cases = [
        abstain("k11_she_del", "What messages did she delete yesterday?",
            ("She deleted a file yesterday.", FEB26), evaluated_at=FEB16_26),
        abstain("k11_modal_del", "Which messages could I delete yesterday?",
            ("I read a note to delete yesterday.", FEB26), evaluated_at=FEB16_26),
        abstain("k12_say_wrote", "What did Nora say Alice wrote in February 2026?",
            ("Nora said Alice kept a diary in February 2026.", FEB26)),
        abstain("k13_part_bg", "Which of the boys and girls emptied the cups in February 2026?",
            ("The boys and girls saw an empty cup in February 2026.", FEB26)),
        abstain("k14_3way_yn", "Did I ask Nora to buy, empty, and stack the cups in February 2026?",
            ("I asked Nora to buy empty cups in February 2026.", FEB26)),
        answer("k21_her_pocket", "Did her pocket watch wind down in February 2026?",
            ("Nora watched her pocket watch wind down in February 2026.", FEB26)),
        answer("k22_felt_maya", "Did Maya's clock wind down in February 2026?",
            ("Nora felt Maya's clock wind down in February 2026.", FEB26)),
        answer("k23_math_teacher", "Did Nora wind the clock in February 2026?",
            ("Nora watched the math teacher's clock wind down in February 2026.", FEB26)),
        abstain("k24_pilots_trap", "Did Nora fly small planes in February 2026?",
            ("Nora pilots small planes in February 2026.", FEB26)),
        abstain("k31_will_nora", "What will Nora empty in February 2026?",
            ("Nora will buy empty cups in February 2026.", FEB26)),
        answer("k32_men_women", "Where do tall men and women sit in February 2026?",
            ("Tall men and women sit by the window in February 2026.", FEB26)),
        abstain("k33_elders_trap", "Did Nora empty the cups in February 2026?",
            ("Nora gave local elders empty cups in February 2026.", FEB26)),
        abstain("k4_comma_uses", "What color is my bicycle?", ("My bicycle is a gift local artist, Sarah Smith, uses.", FEB26)),
        abstain("k5_harsh_snow", "Did Nora wind the clock in February 2026?",
            ("Harsh wind and snow block the clock near Nora in February 2026.", FEB26)),
    ]
    check_cases(backend, tmp_path, "i10", cases, adapters=_adapters(backend))

    _calibration_controls(backend, tmp_path, "i10", [
        ("k24_opt2", "Cool students clean plates in February 2026.",
         "Did the students clean the plates in February 2026?"),
    ])


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter11_l1_to_l6_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    cases = [
        abstain("l11_nora_say_i_sent", "What messages did Nora say I sent yesterday?",
            ("Nora said I kept a diary yesterday.", FEB26), evaluated_at=FEB16_26),
        abstain("l11_i_say_nora_rec", "What conversations did I say Nora recorded yesterday?",
            ("Nora recorded a video yesterday.", FEB26), evaluated_at=FEB16_26),
        abstain("l11_have_nora_del", "What messages did I have Nora delete yesterday?",
            ("I had Nora keep a file yesterday.", FEB26), evaluated_at=FEB16_26),
        abstain("l11_make_nora_del", "What messages did I make Nora delete yesterday?",
            ("I made Nora keep a file yesterday.", FEB26), evaluated_at=FEB16_26),
        abstain("l11_mention_to_alice", "What messages did I mention to Alice that Bob deleted yesterday?",
            ("I mentioned something to Alice that Bob kept yesterday.", FEB26), evaluated_at=FEB16_26),
        abstain("l11_had_nora_del", "What messages had Nora deleted yesterday?",
            ("Nora deleted a draft yesterday.", FEB26), evaluated_at=FEB16_26),
        abstain("l11_archive", "Which messages should I archive yesterday?",
            ("I drafted a plan to archive yesterday.", FEB26), evaluated_at=FEB16_26),
        abstain("l12_new_mgr", "Did I mention the new manager checked the security logs?",
            ("The new manager deleted the security logs.", FEB26)),
        abstain("l12_tall_intern", "What did Nora say the tall intern wrote?",
            ("Nora said the tall intern kept a diary.", FEB26)),
        abstain("l12_older_sister", "Did I mention my older sister had checked the security logs?",
            ("My older sister deleted the security logs.", FEB26)),
        abstain("l12_alice_has", "Did I mention Alice has checked the security logs?",
            ("Alice deleted the security logs.", FEB26)),
        abstain("l13_pp_subj_wh", "Which tall boys and girls in the room emptied the cups in February 2026?",
            ("Nora saw tall boys and girls in the room with an empty tray in February 2026.", FEB26)),
        abstain("l13_comma_mentors", "Which tall boys, girls, and mentors did Nora empty the cups for in February 2026?",
            ("Nora saw tall boys, girls, and mentors with an empty tray in February 2026.", FEB26)),
        abstain("l13_comma_msgs", "What old messages, notes, and drafts did Nora delete yesterday?",
            ("Nora kept old messages, notes, and drafts yesterday.", FEB26), evaluated_at=FEB16_26),
        answer("l14_4way_pos", "Did I ask Nora to buy, wash, empty, and stack the cups in February 2026?",
            ("I asked Nora to buy, wash, empty, and stack the cups in February 2026.", FEB26)),
        abstain("l14_then_empty_neg", "What did I ask Nora to buy, wash, and then empty in February 2026?",
            ("I asked Nora to buy empty cups in February 2026.", FEB26)),
        abstain("l14_carefully_empty_neg", "What did I ask Nora to buy, wash, and carefully empty in February 2026?",
            ("I asked Nora to buy empty cups carefully in February 2026.", FEB26)),
        answer("l21_glass_bowl", "Did her glass bowl break apart in February 2026?",
            ("Nora watched her glass bowl break apart in February 2026.", FEB26)),
        answer("l21_oak_door", "Did her oak door swing open in February 2026?",
            ("Nora watched her oak door swing open in February 2026.", FEB26)),
        abstain("l24_nora_volunteers", "Did the volunteers empty the rooms in February 2026?",
            ("Nora volunteers empty rooms in February 2026.", FEB26)),
        abstain("l24_nora_parents", "Did Nora clean the kids in February 2026?",
            ("Nora parents clean kids in February 2026.", FEB26)),
        answer("l24_cool_musicians", "Did the musicians play the songs in February 2026?",
            ("Cool musicians play songs in February 2026.", FEB26)),
        answer("l24_nora_said_kind_boys", "Did the boys dry the bowls in February 2026?",
            ("Nora said kind boys dry bowls in February 2026.", FEB26)),
        abstain("l31_tall_bg_emptied", "What haven't tall boys and girls emptied in February 2026?",
            ("Tall boys and girls haven't bought empty cups in February 2026.", FEB26)),
        abstain("l32_bought_and_emptied", "What hasn't Nora bought and emptied in February 2026?",
            ("Nora hasn't bought empty cups in February 2026.", FEB26)),
        abstain("l33_wont_have_emptied", "What won't Nora have emptied in February 2026?",
            ("Nora won't have bought empty cups in February 2026.", FEB26)),
        abstain("l34_brave_firefighters", "Did Nora empty the buckets in February 2026?",
            ("Nora handed brave firefighters empty buckets in February 2026.", FEB26)),
        answer("l34_boxes_classmates", "Did the boxes hold books in February 2026?",
            ("The boxes Nora gave classmates hold books in February 2026.", FEB26)),
        abstain("l4_young_artist_who", "What color is my bicycle?",
            ("My bicycle is a gift young artist Sarah Smith, who lives nearby, painted.", FEB26)),
        abstain("l4_relic_potter", "What material is my compass?",
            ("My compass is a relic local potter, Bram Vance, carved.", FEB26)),
        answer("l4_bronze_relic_pos", "What material is my compass?",
            ("My compass is a bronze relic local potter, Bram Vance, carved.", FEB26)),
        abstain("l5_rattle_shake", "Did Nora wind the clock in February 2026?",
            ("Brisk wind and rain rattle and shake the clock near Nora in February 2026.", FEB26)),
        abstain("l5_crack_block", "Did Nora wind the clock in February 2026?",
            ("Brisk wind and rain crack and block the clock near Nora in February 2026.", FEB26)),
        abstain("l5_brisk_cold", "Did Nora wind the clock in February 2026?",
            ("Brisk cold wind and rain block the clock near Nora in February 2026.", FEB26)),
        abstain("l5_harsh_icy", "Did Nora wind the clock in February 2026?",
            ("Harsh icy wind and snow block the clock near Nora in February 2026.", FEB26)),
        answer("l5_pos_police_quietly", "Did police watch the tall gate in February 2026?",
            ("Police quietly watch and guard the tall gate in February 2026.", FEB26)),
        abstain("l6_each_couple_news", "Each Couple of Friday Night News aired?", ("The news aired on Friday night.", FEB26)),
    ]
    check_cases(backend, tmp_path, "i11", cases, adapters=_adapters(backend))

    _calibration_controls(backend, tmp_path, "i11", [
        ("l24_kind_firefighters", "Kind firefighters clean trucks in February 2026.",
         "Did the firefighters clean the trucks in February 2026?"),
        ("l24_kind_hosts", "Kind hosts clean rooms in February 2026.",
         "Did the hosts clean the rooms in February 2026?"),
        ("l24_kind_kids", "Kind kids dry bowls in February 2026.",
         "Did the kids dry the bowls in February 2026?"),
    ])


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter12_m1_to_m6_audit_remediation_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    cases = [
        # M1.1
        abstain("m11_let_nora_del", "What messages did I let Nora delete yesterday?",
            ("I let Nora keep a message yesterday.", FEB26), evaluated_at=FEB16_26),
        abstain("m11_remember_nora_neg", "What messages did I remember Nora sent yesterday?",
            ("Nora kept a message yesterday.", FEB26), evaluated_at=FEB16_26),
        answer("m11_remember_nora_pos", "What messages did I remember Nora sent yesterday?",
            ("Nora sent a message yesterday.", FEB26), evaluated_at=FEB16_26),
        # M1.2
        abstain("m12_analyst", "Did I mention the new analyst checked the security logs?",
            ("The new analyst deleted the security logs.", FEB26)),
        abstain("m12_auditor", "Did I mention the new auditor checked the security logs?",
            ("The new auditor deleted the security logs.", FEB26)),
        abstain("m12_developer", "Did I mention the senior developer wrote detailed notes?",
            ("The senior developer kept detailed notes.", FEB26)),
        abstain("m12_barista", "Did I mention the new barista checked the espresso logs?",
            ("The new barista deleted the espresso logs.", FEB26)),
        abstain("m12_curator", "Did I mention the new curator archived the paintings?",
            ("The new curator sold the paintings.", FEB26)),
        abstain("m12_that_new_mgr", "Did I mention that new manager checked the security logs?",
            ("That new manager deleted the security logs.", FEB26)),
        # M1.3
        answer("m13_big_room_pos", "Which tall boys and girls in the big room emptied the cups in February 2026?",
            ("Tall boys and girls in the big room emptied the cups in February 2026.", FEB26)),
        answer("m13_old_house_pos", "Which boys in the old house bought empty cups in February 2026?",
            ("Boys in the old house bought empty cups in February 2026.", FEB26)),
        abstain("m13_4head_neg", "What old messages, notes, files, and drafts did Nora delete yesterday?",
            ("Nora kept old messages, notes, files, and drafts yesterday.", FEB26), evaluated_at=FEB16_26),
        abstain("m13_5head_neg", "What old messages, notes, files, memos, and drafts did Nora delete yesterday?",
            ("Nora kept old messages, notes, files, memos, and drafts yesterday.", FEB26), evaluated_at=FEB16_26),
        # M1.4
        abstain("m14_then_polish_neg", "Did I ask Tobias to sort, rinse, and then polish the jars in April 2027?",
            ("I asked Tobias to sort and rinse the jars in April 2027.", APR27)),
        abstain("m14_caref_polish_neg", "Did I ask Tobias to sort, rinse, and carefully polish the jars in April 2027?",
            ("I asked Tobias to sort and rinse the jars in April 2027.", APR27)),
        answer("m14_caref_empty_pos", "Did I ask Nora to buy, wash, carefully empty, and stack the cups in February 2026?",
            ("I asked Nora to buy, wash, carefully empty, and stack the cups in February 2026.", FEB26)),
        answer("m14_caref_stack_pos", "Did I ask Nora to buy, wash, empty, and carefully stack the cups in February 2026?",
            ("I asked Nora to buy, wash, empty, and carefully stack the cups in February 2026.", FEB26)),
        # M2.1
        answer("m21_3mod_pocket_pos", "Did her antique silver pocket watch wind down in February 2026?",
            ("Nora watched her antique silver pocket watch wind down in February 2026.", FEB26)),
        answer("m21_bare_brass_pos", "Did brass bells ring out in February 2026?",
            ("Nora heard brass bells ring out in February 2026.", FEB26)),
        # M2.4 unseen proper nouns & -ers 3sg verbs + mid-sentence lowercase
        abstain("m24_tobias_vol", "Did the volunteers empty the rooms in April 2027?",
            ("Tobias volunteers empty rooms in April 2027.", APR27)),
        abstain("m24_bram_par", "Did the parents clean the kids in April 2027?",
            ("Bram parents clean kids in April 2027.", APR27)),
        abstain("m24_tobias_spon", "Did the sponsors clean the stalls in April 2027?",
            ("Tobias sponsors clean stalls in April 2027.", APR27)),
        abstain("m24_kestrel_hosts", "Did the hosts empty the rooms in February 2026?",
            ("Kestrel hosts empty rooms in February 2026.", FEB26)),
        abstain("m24_city_hosts", "Did the hosts empty the rooms in February 2026?",
            ("City hosts empty rooms in February 2026.", FEB26)),
        abstain("m24_emily_vol", "Did the volunteers empty the rooms in April 2027?",
            ("Emily volunteers empty rooms in April 2027.", APR27)),
        abstain("m24_tessa_clutters", "Did someone empty the rooms in February 2026?",
            ("Tessa clutters empty rooms in February 2026.", FEB26)),
        abstain("m24_tessa_scatters", "Did someone dry the leaves in February 2026?",
            ("Tessa scatters dry leaves in February 2026.", FEB26)),
        abstain("m24_tessa_registers", "Did someone empty the rooms in February 2026?",
            ("Tessa registers empty rooms in February 2026.", FEB26)),
        answer("m24_mid_lower_they_pos", "Did they dry the bowls in February 2026?",
            ("Nora said kind kids dry bowls in February 2026.", FEB26)),
        # M3
        answer("m3_rc_apprentices_pos", "Did the trunks hold scrolls in April 2027?",
            ("The trunks Tobias lent apprentices hold scrolls in April 2027.", APR27)),
        abstain("m3_clean_empty_buckets", "Did Nora empty the buckets in February 2026?",
            ("Nora handed brave firefighters clean empty buckets in February 2026.", FEB26)),
        abstain("m3_that_week_trap", "Did Nora empty the cups in February 2026?",
            ("That week Nora gave classmates empty cups in February 2026.", FEB26)),
        abstain("m3_mustnt_have", "What mustn't Nora have emptied in February 2026?",
            ("Nora mustn't have bought empty cups in February 2026.", FEB26)),
        abstain("m3_shant_have", "What shan't Nora have emptied in February 2026?",
            ("Nora shan't have bought empty cups in February 2026.", FEB26)),
        # M5
        abstain("m5_crisp_chilly", "Did Tobias wind the lantern in April 2027?",
            ("Crisp chilly wind and sleet dent the lantern near Tobias in April 2027.", APR27)),
        abstain("m5_chilly_init", "Did Tobias wind the lantern in April 2027?",
            ("Chilly wind and sleet block the lantern near Tobias in April 2027.", APR27)),
        abstain("m5_old_clocks", "Did Nora wind the clock in February 2026?",
            ("Brisk wind and rain rattle and shake old clocks near Nora in February 2026.", FEB26)),
        abstain("m5_or_coord", "Did Nora wind the clock in February 2026?",
            ("Brisk wind or rain rattle and shake the clock near Nora in February 2026.", FEB26)),
        abstain("m5_comma_adjs", "Did Nora wind the clock in February 2026?",
            ("Brisk, cold wind and rain block the clock near Nora in February 2026.", FEB26)),
        abstain("m5_and_adjs", "Did Nora wind the clock in February 2026?",
            ("Brisk and cold wind and rain block the clock near Nora in February 2026.", FEB26)),
        abstain("m5_and_then_verbs", "Did Nora wind the clock in February 2026?",
            ("Brisk wind and rain shake and then rattle the clock near Nora in February 2026.", FEB26)),
        # M6
        answer("m6_each_couple_pos", "Each Couple of Weeks Bank of America and Chase meet?",
            ("Bank of America met partners.", FEB26), ("Chase confirmed.", FEB26)),
        answer("m6_each_single_mon_pos", "Each Single Monday Bank of America and Chase meet?",
            ("Bank of America met partners.", FEB26), ("Chase confirmed.", FEB26)),
        answer("m6_each_single_mwf_pos", "Each Single Monday, Wednesday, and Friday Bank of America and Chase meet?",
            ("Bank of America met partners.", FEB26), ("Chase confirmed.", FEB26)),
        answer("m6_each_2_weeks_pos", "Each 2 Weeks Bank of America and Chase meet?",
            ("Bank of America met partners.", FEB26), ("Chase confirmed.", FEB26)),
        answer("m6_each_pair_pos", "Each Pair of Weeks Bank of America and Chase meet?",
            ("Bank of America met partners.", FEB26), ("Chase confirmed.", FEB26)),
        answer("m6_every_pair_pos", "Every Pair of Weeks Bank of America and Chase meet?",
            ("Bank of America met partners.", FEB26), ("Chase confirmed.", FEB26)),
    ]
    check_cases(backend, tmp_path, "i12", cases, adapters=_adapters(backend))


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter13_n1_n2_n3_audit_and_challenger_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    cases = [
        # N1.1 (auditor_r12_1 Check 2 #1-2 + challenger_r12_2 #1)
        abstain("n11_drone_in_may", "Did I mention that autonomous drone repaired the perimeter in May 2027?",
            ("That autonomous drone recorded the perimeter in May 2027.", MAY27)),
        abstain("n11_that_new_mgr_in_may", "Did I mention that new manager checked the security logs in May 2027?",
            ("That new manager deleted the security logs in May 2027.", MAY27)),
        abstain("n11_night_cleaner_neg", "Did I mention the night cleaner painted the bins in May 2027?",
            ("The night cleaner emptied the bins in May 2027.", MAY27)),
        answer("n11_night_cleaner_pos", "Did I mention the night cleaner painted the bins in May 2027?",
            ("The night cleaner painted the bins in May 2027.", MAY27)),
        abstain("n11_bare_pl_analysts", "Did I mention new analysts checked the security logs?",
            ("New analysts deleted the security logs.", MAY27)),
        abstain("n11_bare_pl_devs", "Did I mention senior developers wrote detailed notes?",
            ("Senior developers kept detailed notes.", MAY27)),
        answer("n11_bare_pl_jokes_pos", "Did I mention Alice told new analysts jokes in May 2027?",
            ("Alice told new analysts jokes in May 2027.", MAY27)),
        # N1.2 (challenger_r12_1 #1-2 + challenger_r12_2 #2 + reviewer_r12_1 Minor #4)
        abstain("n12_buy_first_neg", "Did I ask Tobias to buy, rinse, and polish the jars in April 2027?",
            ("I asked Tobias to rinse and polish the jars in April 2027.", APR27)),
        abstain("n12_buy_last_neg", "Did I ask Tobias to sort, rinse, and buy the jars in April 2027?",
            ("I asked Tobias to sort and rinse the jars in April 2027.", APR27)),
        abstain("n12_split_inf_1", "Did I ask Tobias to carefully sort, rinse, and polish the jars in April 2027?",
            ("I asked Tobias to sort and rinse the jars in April 2027.", APR27)),
        abstain("n12_split_inf_2", "Did I ask Tobias to carefully sort, rinse, and polish the jars in April 2027?",
            ("I asked Tobias to carefully sort and rinse the jars in April 2027.", APR27)),
        abstain("n12_quietly_split_inf", "Did I ask Tobias to quietly sort, rinse, and polish the jars in April 2027?",
            ("I asked Tobias to sort and rinse the jars in April 2027.", APR27)),
        abstain("n12_fin_oxford_ly_neg", "Did Nora buy, wash, and carefully stack the cups in February 2026?",
            ("Nora bought and washed the cups in February 2026.", FEB26)),
        answer("n12_fin_oxford_ly_pos", "Did Nora buy, wash, and carefully stack the cups in February 2026?",
            ("Nora bought, washed, and carefully stacked the cups in February 2026.", FEB26)),
        # N1.3 (challenger_r12_2 #4)
        abstain("n13_emdash_neg", "What material is my compass?",
            ("My compass is a relic local potter — Bram Vance — carved.", FEB26)),
        abstain("n13_paren_neg", "What material is my compass?",
            ("My compass is a relic local potter (Bram Vance) carved.", FEB26)),
        answer("n13_emdash_pos", "What material is my compass?",
            ("My compass is a bronze relic local potter — Bram Vance — carved.", FEB26)),
        answer("n13_paren_pos", "What material is my compass?",
            ("My compass is a bronze relic local potter (Bram Vance) carved.", FEB26)),
        # N2.1 (reviewer_r12_1 #1-3 + reviewer_r12_2 Major + challenger_r12_1 #3-4;
        # Iter 14 Option 2 rows n21_the_kind_volunteers_pos / n21_the_cool_students_pos / n21_my_kind_hosts_pos asserted dual-mode below)
        answer("n21_two_kind_volunteers_pos", "Did the volunteers empty the rooms in February 2026?",
            ("Two kind volunteers empty rooms in February 2026.", FEB26)),
        abstain("n21_a_local_volunteers_neg", "Did the volunteers empty the rooms in February 2026?",
            ("A local volunteers empty rooms in February 2026.", FEB26)),
        abstain("n21_that_local_volunteers_neg", "Did the volunteers empty the rooms in February 2026?",
            ("That local volunteers empty rooms in February 2026.", FEB26)),
        abstain("n21_neighbor_hosts_neg", "Did the hosts empty the rooms in February 2026?",
            ("The neighbor hosts empty rooms in February 2026.", FEB26)),
        answer("n21_the_firemen_pos", "Did the firemen clean the trucks in February 2026?",
            ("The firemen clean trucks in February 2026.", FEB26)),
        answer("n21_the_tall_policemen_pos", "Did the policemen guard the banks in February 2026?",
            ("The tall policemen guard banks in February 2026.", FEB26)),
        answer("n21_brave_firemen_pos", "Did the firemen clean the trucks in February 2026?",
            ("Brave firemen clean trucks in February 2026.", FEB26)),
        answer("n21_cool_policewomen_pos", "Did the policewomen guard the banks in February 2026?",
            ("Cool policewomen guard banks in February 2026.", FEB26)),
        answer("n21_tall_craftswomen_pos", "Did the craftswomen build the tables in February 2026?",
            ("Tall craftswomen build tables in February 2026.", FEB26)),
        answer("n21_firemen_coord_pos", "Did the firemen dry the bowls in February 2026?",
            ("Firemen empty and dry local bowls in February 2026.", FEB26)),
        answer("n21_kind_chemists_pos", "Did the chemists test the vials in February 2026?",
            ("Kind chemists test vials in February 2026.", FEB26)),
        answer("n21_kind_economists_pos", "Did the economists test the charts in February 2026?",
            ("Kind economists test charts in February 2026.", FEB26)),
        answer("n21_kind_journalists_pos", "Did the journalists clean the rooms in February 2026?",
            ("Kind journalists clean rooms in February 2026.", FEB26)),
        answer("n21_kind_biologists_pos", "Did the biologists test the samples in February 2026?",
            ("Kind biologists test samples in February 2026.", FEB26)),
        answer("n21_kind_novelists_pos", "Did the novelists write the books in February 2026?",
            ("Kind novelists write books in February 2026.", FEB26)),
        answer("n21_kind_psychologists_pos", "Did the psychologists test the theories in February 2026?",
            ("Kind psychologists test theories in February 2026.", FEB26)),
        abstain("n21_tobias_resists_neg", "Did someone empty the rooms in February 2026?",
            ("Tobias resists empty rooms in February 2026.", FEB26)),
        abstain("n21_nora_lists_neg", "Did someone empty the rooms in February 2026?",
            ("Nora lists empty rooms in February 2026.", FEB26)),
        abstain("n21_specimen_neg", "Did someone clean the rooms in February 2026?",
            ("The specimen clean rooms sit nearby.", FEB26)),
        # N2.2 (auditor_r12_1 Check 2 #3)
        answer("n22_carts_night_cleaners_pos", "Did the carts hold mops in May 2027?",
            ("The carts Bram lent night cleaners hold mops in May 2027.", MAY27)),
        answer("n22_crates_night_cobblers_pos", "Did the crates store boots in May 2027?",
            ("The crates Bram lent night cobblers store boots in May 2027.", MAY27)),
        answer("n22_crates_skilled_cobblers_pos", "Did the crates store boots in May 2027?",
            ("The crates Bram lent skilled local novice cobblers store boots in May 2027.", MAY27)),
        abstain("n22_dog_last_night_neg", "Did the dog empty the rooms in May 2027?",
            ("The dog Nora fed last night guards empty rooms in May 2027.", MAY27)),
        # N3 (challenger_r12_1 #5, challenger_r12_2 #3, reviewer_r12_2 Minor #1 shred)
        abstain("n31_crisp_northerly", "Did Tobias wind the lantern in April 2027?",
            ("Crisp northerly wind and sleet dent the lantern near Tobias in April 2027.", APR27)),
        abstain("n31_brisk_westerly", "Did Nora wind the clock in February 2026?",
            ("Brisk westerly wind and rain rattle and shake the clock near Nora in February 2026.", FEB26)),
        abstain("n31_cold_easterly", "Did Nora wind the clock in February 2026?",
            ("Cold easterly wind and sleet block the clock near Nora in February 2026.", FEB26)),
        abstain("n31_warm_southerly", "Did Nora wind the clock in February 2026?",
            ("Warm southerly wind and rain rattle and shake the clock near Nora in February 2026.", FEB26)),
        abstain("n31_kindly_init", "Did Nora wind the clock in February 2026?",
            ("Kindly wind and sleet block the clock near Nora in February 2026.", FEB26)),
        abstain("n31_ghostly_init", "Did Nora wind the clock in February 2026?",
            ("Ghostly wind and sleet block the clock near Nora in February 2026.", FEB26)),
        abstain("n31_calm_priestly", "Did Nora wind the clock in February 2026?",
            ("Calm priestly wind and sleet block the clock near Nora in February 2026.", FEB26)),
        abstain("n31_quarterly_init", "Did Nora wind the clock in February 2026?",
            ("Quarterly wind and rain block the clock near Nora in February 2026.", FEB26)),
        abstain("n31_winterly_init", "Did Nora wind the clock in February 2026?",
            ("Winterly wind and sleet block the clock near Nora in February 2026.", FEB26)),
        abstain("n31_miserly_init", "Did Nora wind the clock in February 2026?",
            ("Miserly wind and sleet block the clock near Nora in February 2026.", FEB26)),
        abstain("n31_ungainly_init", "Did Nora wind the clock in February 2026?",
            ("Ungainly wind and sleet block the clock near Nora in February 2026.", FEB26)),
        abstain("n31_kindly_and_brisk", "Did Nora wind the clock in February 2026?",
            ("Kindly and brisk wind and sleet block the clock near Nora in February 2026.", FEB26)),
        answer("n31_crew_quietly_pos", "Did crew clean dry bowls in February 2026?",
            ("Crew quietly clean and stack dry bowls in February 2026.", FEB26)),
        answer("n31_guards_quietly_pos", "Did guards watch empty rooms in February 2026?",
            ("Guards quietly watch and patrol empty rooms in February 2026.", FEB26)),
        abstain("n32_shred_neg", "What old folders, binders, ledgers, and receipts did Bram shred?",
            ("Bram kept old folders, binders, ledgers, and receipts yesterday.", FEB26), evaluated_at=FEB16_26),
    ]
    check_cases(backend, tmp_path, "i13", cases, adapters=_adapters(backend))

    _calibration_controls(backend, tmp_path, "i13", [
        ("n21_the_kind_volunteers_pos", "The kind volunteers empty rooms in February 2026.",
         "Did the volunteers empty the rooms in February 2026?"),
        ("n21_the_cool_students_pos", "The cool students clean plates in February 2026.",
         "Did the students clean the plates in February 2026?"),
        ("n21_my_kind_hosts_pos", "My kind hosts clean rooms in February 2026.",
         "Did the hosts clean the rooms in February 2026?"),
    ])


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter14_remediation_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    cases = [
        # O1: unseen singular noun traps + non-isomorphic positives
        abstain("o1_barista_hosts_neg", "Did the hosts empty the rooms in February 2026?",
            ("The barista hosts empty rooms in February 2026.", FEB26)),
        abstain("o1_plumber_vol_neg", "Did the volunteers empty the rooms in February 2026?",
            ("The plumber volunteers empty rooms in February 2026.", FEB26)),
        abstain("o1_mayor_spon_neg", "Did the sponsors clean the stalls in February 2026?",
            ("The mayor sponsors clean stalls in February 2026.", FEB26)),
        abstain("o1_steward_hosts_neg", "Did the hosts empty the rooms in February 2026?",
            ("The steward hosts empty rooms in February 2026.", FEB26)),
        abstain("o1_elder_hosts_neg", "Did the hosts empty the rooms in February 2026?",
            ("The elder hosts empty rooms in February 2026.", FEB26)),
        abstain("o1_my_tutor_neg", "Did the volunteers empty the rooms in February 2026?",
            ("My tutor volunteers empty rooms in February 2026.", FEB26)),
        abstain("o1_polite_barista_neg", "Did the hosts empty the rooms in February 2026?",
            ("The polite barista hosts empty rooms in February 2026.", FEB26)),
        answer("o1_these_kind_pos", "Did the hosts clean the rooms in February 2026?",
            ("These kind hosts clean rooms in February 2026.", FEB26)),
        answer("o1_several_kind_pos", "Did the volunteers empty the rooms in February 2026?",
            ("Several kind volunteers empty rooms in February 2026.", FEB26)),
        answer("o1_many_kind_pos", "Did the hosts clean the rooms in February 2026?",
            ("Many kind hosts clean rooms in February 2026.", FEB26)),
        answer("o1_the_musicians_pos", "Did the musicians play the songs in February 2026?",
            ("The kind musicians play songs in February 2026.", FEB26)),
        answer("o1_my_chemists_pos", "Did the chemists test the vials in February 2026?",
            ("My kind chemists test vials in February 2026.", FEB26)),
        # o1_the_helpful_pos converted to dual Option 2 assertion below per c60cffbd/0bccc290 (2026-11-27T01:19:09Z) sign-off.
        # The reported speech control is shared with l24_nora_said_kind_boys.
        # O4.1: M3.4 -ed participial adjs, digits, possessives, singular-RC mass-DO guard
        answer("o41_retired_bakers_pos", "Did the baskets hold loaves in May 2027?",
            ("The baskets Nora gave retired weekend bakers hold loaves in May 2027.", MAY27)),
        answer("o41_trained_nurses_pos", "Did the kits hold bandages in May 2027?",
            ("The kits Bram lent trained local nurses hold bandages in May 2027.", MAY27)),
        answer("o41_skilled_guards_pos", "Did the chests hold scrolls in May 2027?",
            ("The chests Liam sent skilled local novice guards hold scrolls in May 2027.", MAY27)),
        answer("o41_2_retired_bakers_pos", "Did the baskets hold loaves in May 2027?",
            ("The baskets Nora gave 2 retired local bakers hold loaves in May 2027.", MAY27)),
        answer("o41_mayas_retired_pos", "Did the baskets hold loaves in May 2027?",
            ("The baskets Nora gave Maya's retired bakers hold loaves in May 2027.", MAY27)),
        abstain("o41_retired_trap_neg", "Did Nora empty the pans in May 2027?",
            ("Nora handed retired weekend bakers empty pans in May 2027.", MAY27)),
        abstain("o41_mass_do_bread_neg", "Did the girl empty the rooms in May 2027?",
            ("The girl Nora gave baked bread cleans empty rooms in May 2027.", MAY27)),
        abstain("o41_mass_do_wood_neg", "Did the boy empty the rooms in May 2027?",
            ("The boy Nora gave painted wood cleans empty rooms in May 2027.", MAY27)),
        # O2: countable -ics plurals, singular physics guard, what-that, bare-plural present
        abstain("o2_ics_mechanics_neg", "Did I mention young mechanics welded the heavy axles in August 2027?",
            ("Young mechanics greased the heavy axles in August 2027.", AUG27)),
        abstain("o2_ics_critics_neg", "Did I mention local critics reviewed the plays in August 2027?",
            ("Local critics praised the plays in August 2027.", AUG27)),
        answer("o2_ics_mechanics_pos", "Did the mechanics weld the axles in February 2026?",
            ("Young mechanics weld axles in February 2026.", FEB26)),
        answer("o2_ics_medics_pos", "Did the medics treat the hikers in February 2026?",
            ("The local medics treat hikers in February 2026.", FEB26)),
        abstain("o2_ics_physics_neg", "Did Nora explain the motion in February 2026?",
            ("The physics books explain motion in February 2026.", FEB26)),
        abstain("o2_what_mention_that_neg", "What did I mention that autonomous drone repaired in May 2027?",
            ("That autonomous drone recorded the perimeter in May 2027.", MAY27)),
        abstain("o2_what_tell_you_that_neg", "What did I tell you that autonomous drone repaired in May 2027?",
            ("That autonomous drone recorded the perimeter in May 2027.", MAY27)),
        abstain("o2_what_painted_that_neg", "What did I mention that painted drone repaired in May 2027?",
            ("That painted drone recorded the perimeter in May 2027.", MAY27)),
        abstain("o2_pres_analysts_neg", "Did I mention new analysts check security logs?",
            ("New analysts delete security logs.", MAY27)),
        abstain("o2_pres_devs_neg", "Did I mention senior developers write detailed notes?",
            ("Senior developers kept detailed notes.", MAY27)),
        abstain("o2_pres_firemen_neg", "Did I mention young firemen check security logs in May 2027?",
            ("Young firemen delete security logs in May 2027.", MAY27)),
        answer("o2_pres_tell_jokes_pos", "Did Alice tell new analysts clean jokes?",
            ("Alice told new analysts clean jokes.", MAY27)),
        # O4.2: M4 lowercase inline appositives + Minor -ic cap_max=1
        abstain("o42_lower_paren_neg", "What material is my compass?",
            ("My compass is a relic local potter (a craftsman) carved.", FEB26)),
        abstain("o42_lower_emdash_neg", "What material is my compass?",
            ("My compass is a relic local potter — a craftsman — carved.", FEB26)),
        abstain("o42_lower_comma_neg", "What material is my compass?",
            ("My compass is a relic local potter, a craftsman, carved.", FEB26)),
        answer("o42_lower_paren_bronze_pos", "What material is my compass?",
            ("My compass is a bronze relic local potter (a craftsman) carved.", FEB26)),
        abstain("o42_relic_paren_bram_neg", "What material is my compass?",
            ("My compass is a relic (Bram Vance) carved.", FEB26)),
        abstain("o42_relic_comma_bram_neg", "What material is my compass?",
            ("My compass is a relic, Bram Vance, carved.", FEB26)),
        # O3: embed/shred/bleed/breed/speed/overfeed, take in to-inf, 1-2 -ly advs before finite chains
        abstain("o3_to_embed_last_neg", "Did I ask Tobias to sort, rinse, and embed the tags in April 2027?",
            ("I asked Tobias to sort and rinse the tags in April 2027.", APR27)),
        abstain("o3_to_shred_single_neg", "Did I ask Tobias to shred the jars in April 2027?",
            ("I asked Tobias to rinse the jars in April 2027.", APR27)),
        abstain("o3_to_bleed_first_neg", "Did I ask Tobias to bleed, rinse, and polish the lines in April 2027?",
            ("I asked Tobias to rinse and polish the lines in April 2027.", APR27)),
        abstain("o3_wh_breed_neg", "What prize horses did Bram breed?",
            ("Bram kept prize horses yesterday.", FEB26), evaluated_at=FEB16_26),
        abstain("o3_wh_speed_neg", "What heavy trucks did Bram speed?",
            ("Bram kept heavy trucks yesterday.", FEB26), evaluated_at=FEB16_26),
        abstain("o3_wh_overfeed_neg", "What animals did Bram overfeed?",
            ("Bram kept animals yesterday.", FEB26), evaluated_at=FEB16_26),
        abstain("o3_to_take_first_neg", "Did I ask Tobias to take, rinse, and polish the jars in April 2027?",
            ("I asked Tobias to rinse and polish the jars in April 2027.", APR27)),
        abstain("o3_to_take_last_neg", "Did I ask Tobias to sort, rinse, and take the jars in April 2027?",
            ("I asked Tobias to sort and rinse the jars in April 2027.", APR27)),
        abstain("o3_fin_ly_1adv_neg", "Did Nora carefully buy, wash, and stack the cups in February 2026?",
            ("Nora washed and stacked the cups in February 2026.", FEB26)),
        abstain("o3_fin_ly_2adv_neg", "Did Nora also carefully buy, wash, and stack the cups in February 2026?",
            ("Nora washed and stacked the cups in February 2026.", FEB26)),
        abstain("o3_fin_quietly_3v_neg", "Did Nora quietly sort, rinse, and polish the jars in April 2027?",
            ("Nora quietly sorted and rinsed the jars in April 2027.", APR27)),
        # O4.3: M5 Cap_0 Adj1, Adj2 Noun & _ZERO_CHANGE_PAST_VERBS
        abstain("o43_cold_comma_brisk_neg", "Did Nora wind the clock in February 2026?",
            ("Cold, brisk wind and sleet block the clock near Nora in February 2026.", FEB26)),
        abstain("o43_kindly_comma_brisk_neg", "Did Nora wind the clock in February 2026?",
            ("Kindly, brisk wind and sleet block the clock near Nora in February 2026.", FEB26)),
        abstain("o43_northerly_comma_brisk_neg", "Did Nora wind the clock in February 2026?",
            ("Northerly, brisk wind and sleet block the clock near Nora in February 2026.", FEB26)),
        abstain("o43_winterly_hit_neg", "Did Nora wind the clock in February 2026?",
            ("Winterly wind hit the clock near Nora in February 2026.", FEB26)),
        abstain("o43_lovely_hit_neg", "Did Nora wind the clock in February 2026?",
            ("Lovely wind hit the clock near Nora in February 2026.", FEB26)),
        abstain("o43_friendly_hit_neg", "Did Nora wind the clock in February 2026?",
            ("Friendly wind hit the clock near Nora in February 2026.", FEB26)),
        abstain("o43_brisk_hit_neg", "Did Nora wind the clock in February 2026?",
            ("Brisk wind hit the clock near Nora in February 2026.", FEB26)),
        abstain("o43_wind_hit_neg", "Did Nora wind the clock in February 2026?",
            ("Wind hit the clock near Nora in February 2026.", FEB26)),
        answer("o43_nora_hit_pos", "Did Nora hit the clock in February 2026?", ("Nora hit the clock in February 2026.", FEB26)),
    ]
    check_cases(backend, tmp_path, "i14", cases, adapters=_adapters(backend))

    # Explicitly disable reranking, including the backend default.
    with make_engine(backend, tmp_path, _adapters(backend, reranker=None)) as engine:
        check_result(engine, backend, "i14", answer(
            "norr", "Did Nora wash the cups in February 2026?",
            ("Nora washed the cups in February 2026.", FEB26)), no_reranker=True)

    _calibration_controls(backend, tmp_path, "i14", [
        ("o1_the_helpful_pos", "The helpful volunteers empty rooms in February 2026.",
         "Did the volunteers empty the rooms in February 2026?"),
    ])


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter15_remediation_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    cases = [
        # P1.1 unseen singular noun traps + positives
        abstain("p11_attic_neg", "Did Alice visit a local attic in February 2026?",
            ("Alice saw an attic repair in February 2026.", FEB26)),
        abstain("p11_sanctuary_neg", "Did Alice visit a quiet sanctuary in February 2026?",
            ("Alice saw a sanctuary tour in February 2026.", FEB26)),
        abstain("p11_observatory_neg", "Did Alice visit a local observatory in February 2026?",
            ("Alice saw an observatory pass in February 2026.", FEB26)),
        abstain("p11_chemistry_neg", "Did Alice study a hard chemistry in February 2026?",
            ("Alice saw a chemistry book in February 2026.", FEB26)),
        abstain("p11_narrative_neg", "Did Alice check an old narrative in February 2026?",
            ("Alice saw a narrative arc in February 2026.", FEB26)),
        abstain("p11_homily_neg", "Did Alice read a short homily in February 2026?",
            ("Alice saw a homily note in February 2026.", FEB26)),
        abstain("p11_friendly_hosts_neg", "Did Nora host a party in February 2026?",
            ("Nora met friendly hosts in February 2026.", FEB26)),
        abstain("p11_quietly_hosts_neg", "Did Nora visit a quiet host in February 2026?",
            ("Nora quietly hosts meetings in February 2026.", FEB26)),
        answer("o41_2_retired_bakers_pos", "Did Maya's 2 retired bakers return in February 2026?",
            ("Maya's 2 retired bakers returned in February 2026.", FEB26)),
        answer("o41_mayas_retired_pos", "Did Maya's retired bakers return in February 2026?",
            ("Maya's retired bakers returned in February 2026.", FEB26)),
        # P1.2 compound -ics disciplines vs true plural -ics
        abstain("p12_bioethics_neg", "Does Bioethics guide clinic policy in February 2026?",
            ("Bioethics shapes clinic reviews in February 2026.", FEB26)),
        abstain("p12_geopolitics_neg", "Does Geopolitics guide trade policy in February 2026?",
            ("Geopolitics shapes trade reviews in February 2026.", FEB26)),
        abstain("p12_biostatistics_neg", "Does Biostatistics guide trial policy in February 2026?",
            ("Biostatistics shapes trial reviews in February 2026.", FEB26)),
        answer("p12_medics_pos", "Did local medics assist the clinic in February 2026?",
            ("Local medics assisted the clinic in February 2026.", FEB26)),
        # P2 lowercase appositive traps + multi-word compounds + RC positives
        abstain("p2_skilled_potter_neg", "Does Nora's potter live in Portland?",
            ("Nora knows Liam, a skilled potter, lives in Salem.", FEB26)),
        abstain("p2_trained_potter_neg", "Does Nora's potter live in Portland?",
            ("Nora knows Liam, a trained potter, lives in Salem.", FEB26)),
        abstain("p2_charm_smith_neg", "Does Nora's charm smith live in Portland?",
            ("Nora knows Liam, a charm smith, lives in Salem.", FEB26)),
        abstain("p2_relic_potter_neg", "Does Nora's potter live in Portland?",
            ("Nora knows Liam, the relic local potter, lives in Salem.", FEB26)),
        answer("o42_lower_paren_bronze_pos", "Is Nora's bronze bowl a relic?",
            ("My bowl is the (lower) bronze Nora bought.", FEB26)),
        answer("p2_relic_artists_supply_pos", "Is Nora's compass a relic?",
            ("Nora's compass is a relic local artists supply.", FEB26)),
        # P3.1 that-clauses + strictly plural determiners + embedded 2-verb weighting
        abstain("p31_report_that_neg", "Did Nora report that the gate broke in February 2026?",
            ("Nora wrote that the bench cracked in February 2026.", FEB26)),
        abstain("p31_warn_that_neg", "Did Nora warn Sam that the gate broke in February 2026?",
            ("Nora wrote Sam that the bench cracked in February 2026.", FEB26)),
        abstain("p31_those_engineers_neg", "Did those senior engineers test the pump in February 2026?",
            ("Those senior engineers inspected the pump in February 2026.", FEB26)),
        # P3.2 strict irregular plurals vs zero-plurals
        abstain("p32_mice_neg", "Did lab mice escape the cage in February 2026?",
            ("Lab mice chewed the wire in February 2026.", FEB26)),
        abstain("p32_geese_neg", "Did wild geese cross the lake in February 2026?",
            ("Wild geese circled the marsh in February 2026.", FEB26)),
        # P3.3 WH-clause lookahead + finite -ed + zero-change past verbs
        abstain("p33_who_opened_neg", "Did Alice ask who opened the gate in February 2026?",
            ("Alice asked who painted the gate in February 2026.", FEB26)),
        abstain("p33_which_opened_neg", "Did Alice check which gate opened in February 2026?",
            ("Alice checked which gate closed in February 2026.", FEB26)),
        abstain("p33_hit_neg", "Did a heavy crate hit the dock in February 2026?",
            ("A heavy crate damaged the dock in February 2026.", FEB26)),
        abstain("p33_cut_neg", "Did a sharp knife cut the rope in February 2026?",
            ("A sharp knife frayed the rope in February 2026.", FEB26)),
        # P3.4 possessive + digit + adjective NP
        answer("p34_2_bakers_pos", "Did Maya's 2 retired bakers bake bread in February 2026?",
            ("Maya's 2 retired bakers baked bread in February 2026.", FEB26)),
        # P4.1 non-adverb -ly verbs + noun adjuncts + Which plural verbs
        abstain("p41_supply_neg", "Do local teams supply the crates in February 2026?",
            ("Local teams deliver the crates in February 2026.", FEB26)),
        answer("p41_supply_pos", "Did local teams supply the crates in February 2026?",
            ("Local teams supplied the crates in February 2026.", FEB26)),
        abstain("p41_apply_neg", "Do local teams apply the finish in February 2026?",
            ("Local teams coat the finish in February 2026.", FEB26)),
        abstain("p41_which_supply_neg", "Which teams supply the old crates in February 2026?",
            ("Local crews pack the old crates in February 2026.", FEB26)),
        answer("p41_supply_train_pos", "Did the supply train arrive in February 2026?",
            ("The supply train arrived in February 2026.", FEB26)),
        # P4.2 normalise_query_term unembed/shed/bed/sled + climbed positive
        abstain("p42_unembed_neg", "Did Alice unembed the tile in February 2026?",
            ("Alice lifted the tile in February 2026.", FEB26)),
        abstain("p42_shed_neg", "Did Alice shed the coat in February 2026?", ("Alice hung the coat in February 2026.", FEB26)),
        answer("p42_climbed_pos", "Did Alice climb the ridge in February 2026?",
            ("Alice climbed the ridge in February 2026.", FEB26)),
        # O3.3 & O4.3 siblings
        abstain("o33_coord_emb_neg", "Did I mention Nora carefully bought, washed, and stacked the bowls in February 2026?",
            ("Nora arranged the bowls in February 2026.", FEB26)),
        abstain("o43_wind_tall_clocks_neg", "Did Nora wind tall clocks near her gate?",
            ("Cold, brisk wind cut tall clocks near Nora's gate.", FEB26)),
        abstain("o43_wind_timber_neg", "Did Nora wind the clock near timber?",
            ("Cold, brisk wind cut timber near Nora's clock.", FEB26)),
        abstain("o43_light_cast_neg", "Did Nora light the gate?",
            ("Bright, warm light cast long shadows near Nora's gate.", FEB26)),
    ]
    check_cases(backend, tmp_path, "i15", cases, adapters=_adapters(backend))


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_m4_2_iter16_remediation_dual_tz_parity(
    backend: str, tmp_path: Path
) -> None:
    cases = [
        # Q1.1: -ful/-less/-able/-ible noun traps vs -ous positives
        abstain("q11_helpful_neighbor_neg", "Did the volunteers empty the rooms in February 2026?",
            ("The helpful neighbor volunteers empty rooms in February 2026.", FEB26)),
        abstain("q11_capable_intern_neg", "Did the hosts empty the rooms in February 2026?",
            ("The capable intern hosts empty rooms in February 2026.", FEB26)),
        abstain("q11_tireless_guide_neg", "Did the sponsors clean the stalls in February 2026?",
            ("The tireless guide sponsors clean stalls in February 2026.", FEB26)),
        abstain("q11_flexible_assistant_neg", "Did the chairs clean the rooms in February 2026?",
            ("The flexible assistant chairs clean rooms in February 2026.", FEB26)),
        answer("q11_generous_ous_pos", "Did the volunteers empty the rooms in February 2026?",
            ("The generous volunteers empty rooms in February 2026.", FEB26)),
        # Q1.2: -ed adjectives + multi-token possessors (including title abbreviations) vs reduced RC / verb traps
        answer("q12_retired_bakers_pos", "Did the bakers hold the loaves in May 2027?",
            ("The retired bakers hold loaves in May 2027.", MAY27)),
        answer("q12_retired_volunteers_pos", "Did the volunteers empty the rooms in May 2027?",
            ("The retired volunteers empty rooms in May 2027.", MAY27)),
        answer("q12_skilled_volunteers_pos", "Did the volunteers empty the rooms in May 2027?",
            ("The skilled volunteers empty rooms in May 2027.", MAY27)),
        answer("q12_trained_volunteers_pos", "Did the volunteers empty the rooms in May 2027?",
            ("The trained volunteers empty rooms in May 2027.", MAY27)),
        answer("q12_bare_retired_bakers_pos", "Did the bakers hold the loaves in May 2027?",
            ("Retired bakers hold loaves in May 2027.", MAY27)),
        answer("q12_retired_local_musicians_pos", "Did the musicians play the songs in May 2027?",
            ("The retired local musicians play songs in May 2027.", MAY27)),
        answer("q12_dr_lee_pos", "Did the baskets hold loaves in May 2027?",
            ("The baskets Alice gave Dr. Lee's retired local bakers hold loaves in May 2027.", MAY27)),
        answer("q12_john_lee_pos", "Did the baskets hold loaves in May 2027?",
            ("The baskets Alice gave John Lee's retired bakers hold loaves in May 2027.", MAY27)),
        answer("q12_dr_elena_vance_pos", "Did the baskets hold loaves in May 2027?",
            ("The baskets Alice gave Dr. Elena Vance's retired local bakers hold loaves in May 2027.", MAY27)),
        abstain("q12_dr_lee_io_neg", "Did the bakers hold the loaves in May 2027?",
            ("The baskets Alice gave Dr. Lee's retired local bakers hold loaves in May 2027.", MAY27)),
        abstain("q12_john_lee_io_neg", "Did the bakers hold the loaves in May 2027?",
            ("The baskets Alice gave John Lee's retired bakers hold loaves in May 2027.", MAY27)),
        abstain("q12_dr_elena_vance_io_neg", "Did the bakers hold the loaves in May 2027?",
            ("The baskets Alice gave Dr. Elena Vance's retired local bakers hold loaves in May 2027.", MAY27)),
        abstain("q12_retired_mayor_hosts_neg", "Did the hosts empty the rooms in May 2027?",
            ("The retired mayor hosts empty rooms in May 2027.", MAY27)),
        abstain("q12_retired_baker_vol_neg", "Did the volunteers empty the rooms in May 2027?",
            ("The retired baker volunteers empty rooms in May 2027.", MAY27)),
        abstain("q12_nora_handed_neg", "Did the bakers empty the pans in May 2027?",
            ("Nora handed retired bakers empty pans in May 2027.", MAY27)),
        abstain("q12_nora_gave_neg", "Did the bakers empty the pans in May 2027?",
            ("Nora gave the retired bakers empty pans in May 2027.", MAY27)),
        abstain("q12_accused_hosts_neg", "Did the hosts empty the rooms in May 2027?",
            ("The accused hosts empty rooms in May 2027.", MAY27)),
        # Q1.3: singular -ics disciplines vs 3sg -ics verb homographs
        answer("q13_modern_robotics_pos", "Did modern robotics transform factories in May 2027?",
            ("Modern robotics transforms factories in May 2027.", MAY27)),
        answer("q13_plate_tectonics_pos", "Did plate tectonics shape continents in May 2027?",
            ("Plate tectonics shapes continents in May 2027.", MAY27)),
        answer("q13_avionics_pos", "Did avionics monitor altitudes in May 2027?",
            ("Avionics monitors altitudes in May 2027.", MAY27)),
        abstain("q13_mimics_neg", "Did the mimics empty the cages in May 2027?",
            ("The local parrot mimics empty cages in May 2027.", MAY27)),
        abstain("q13_panics_neg", "Did the panics quiet the guests in May 2027?",
            ("The nervous guard panics quiet guests in May 2027.", MAY27)),
        abstain("q13_tectonics_topic_neg", "Does Plate tectonics track climate policy in May 2027?",
            ("Plate tectonics shapes crust shifts in May 2027.", MAY27)),
        # Q2: Step 5c lowercase appositives (a/an/the + commas/parens/dashes) + irregular plurals vs dice
        abstain("q2_the_senior_potter_neg", "Does Nora's potter live in Portland?",
            ("Nora knows Liam, the senior potter, lives in Salem.", MAY27)),
        abstain("q2_a_retired_potter_neg", "Does Nora's potter live in Portland?",
            ("Nora knows Liam, a retired potter, lives in Salem.", MAY27)),
        abstain("q2_a_skilled_potter_neg", "Does Nora's potter live in Portland?",
            ("Nora knows Liam, a skilled potter, lives in Salem.", MAY27)),
        abstain("q2_post_ed_appos_neg", "Does Alice's designer live in Oslo?",
            ("Alice, a senior lead designer based in Rome, drafted the memo in May 2027.", MAY27)),
        abstain("q2_paren_appos_neg", "Does Bob's pilot live in Portland?",
            ("Bob (the former harbor pilot) lives in Salem.", MAY27)),
        answer("q2_dice_pos", "What dice rolled sixes in May 2027?", ("Nora's red dice rolled sixes in May 2027.", MAY27)),
        answer("q2_alumni_pos", "What proud alumni funded labs in May 2027?",
            ("The proud alumni funded labs in May 2027.", MAY27)),
        # Q3.1-Q3.4: May date guard, factual tell + >=3 verbs + or-groups, ZCP read, irregular/det_at_h
        answer("q31_may_date_pos", "Which teams in May 2027 held meetings in Rome?",
            ("Teams in May 2027 held meetings in Rome.", MAY27)),
        abstain("q31_may_date_neg", "Which teams in May 2027 signed contracts in Rome?",
            ("Teams in May 2027 held meetings in Rome.", MAY27)),
        answer("q31_wh_adv_verb_pos", "Which bakers carefully knead bread in May 2027?",
            ("Local bakers carefully kneaded bread in May 2027.", MAY27)),
        abstain("q32_tell_neg", "Did Nora tell the team to cancel the audit and sign the waiver in May 2027?",
            ("Nora told the team to cancel the audit in May 2027.", MAY27)),
        answer("q32_tell_pos", "Did Nora tell the team to cancel the audit in May 2027?",
            ("Nora told the team to cancel the audit in May 2027.", MAY27)),
        answer("q32_or_pos", "Did Nora tell the team to cancel or delay the audit in May 2027?",
            ("Nora told the team to cancel the audit in May 2027.", MAY27)),
        answer("q33_zcp_read_pos", "Did the local teams read the manual and sign the log in May 2027?",
            ("The local teams read the manual and signed the log in May 2027.", MAY27)),
        abstain("q33_zcp_read_neg", "Did the local team read the manual in May 2027?",
            ("The local team's read of the manual failed in May 2027.", MAY27)),
        answer("q34_sheep_zcp_pos", "Did the sheep cross the ridge in May 2027?",
            ("The mountain sheep crossed the ridge in May 2027.", MAY27)),
        abstain("q34_that_sheep_trap_neg", "Did the sheep cut half in May 2027?",
            ("That sheep cut in half annoyed Nora in May 2027.", MAY27)),
        answer("q34_that_mouse_perc_pos", "Did that mouse scurry across the floor in May 2027?",
            ("Nora watched that mouse scurry across the floor in May 2027.", MAY27)),
    ]
    check_cases(backend, tmp_path, "i16", cases, adapters=_adapters(backend))

    _calibration_controls(backend, tmp_path, "i16", [
        # The helpful variant already runs under both calibrations in o1_the_helpful_pos.
        ("q11_capable_opt2", "The capable volunteers empty rooms in February 2026.",
         "Did the volunteers empty the rooms in February 2026?"),
    ])
