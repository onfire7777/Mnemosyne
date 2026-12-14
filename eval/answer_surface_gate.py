#!/usr/bin/env python3
"""Seeded, provider-free check of what Mnemosyne delivers to an agent.

Retrieval metrics score whether the right memory was ranked. This scores what
an agent actually receives:

* Scorer A, injected digest: ``MemoryTools.prepare_context`` rendered by
  ``CodexAdapter._context_text`` (the prompt-hook text), against the same
  store's ``MemoryTools.search`` hits, so retrieval misses are separated from
  delivery loss.
* Scorer B, reflect: ``MemoryTools.reflect`` with an oracle fixture reader
  that can only quote what the evidence it is shown contains, at growing
  store sizes.
* Scorer C, temporal labels for a non-UTC evening event (report-only).

All vocabulary is invented here from seeded syllables; nothing is taken from
any benchmark item. Usage:

    python -m eval.answer_surface_gate --seed 20261203 --backend local --json OUT
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

_REPO = Path(__file__).resolve().parent.parent
for _path in (_REPO, _REPO / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from mnemosyne.hosts.codex import CodexAdapter  # noqa: E402
from mnemosyne.mcp_tools import MemoryTools  # noqa: E402
from mnemosyne.policy import OperatingPolicy  # noqa: E402
from mnemosyne.providers.extractive_decomposer import ExtractiveQueryDecomposer  # noqa: E402
from mnemosyne.security import SessionIdentity  # noqa: E402

DEV_SEED = 20261203
RELEASE_SEED = 20270419
REFLECT_SIZES = (3, 20, 60, 600)
DIGEST_STORE_SIZE = 20
ASKED_AT = "2026-06-01T12:00:00+00:00"
USER = "asg-user"
SYLLABLES = ("va", "lor", "quen", "mir", "tas", "dro", "bel", "nix", "sor", "kal", "pem", "zu", "ri", "ont",
             "fa", "gel", "hu", "brin", "osk", "ta")

ATTRIBUTES = (
    ("My favourite tea is {v}.", "What is my favourite tea?"),
    ("My piano teacher is called {v}.", "Who is my piano teacher?"),
    ("We named our boat {v}.", "What is our boat called?"),
    ("The new project at work is codenamed {v}.", "What is the codename of the new work project?"),
    ("Our tortoise is called {v}.", "What is our tortoise called?"),
    ("My favourite hiking trail is the {v} loop.", "Which hiking trail do I like best?"),
    ("The home wifi network is named {v}.", "What is the home wifi network called?"),
    ("I ride a {v} road bike.", "What brand is my road bike?"),
    ("My yoga studio is {v} on the high street.", "Which yoga studio do I go to?"),
)
UPDATES = (
    ("My piano teacher is called {old}.", "These days {new} gives me piano lessons.", "Who is my piano teacher?"),
    ("My favourite tea is {old}.", "I've gone off my old tea; {new} is what I drink now.", "What is my favourite tea?"),
    ("We keep the canoe at {old} marina.", "The canoe has moved to the {new} boatyard.", "Where do we keep the canoe?"),
)
CONTROLS = (
    ("Our tortoise is called {v}.", "How old is our tortoise?"),
    ("My piano teacher is called {v}.", "How much does my piano teacher charge?"),
    ("We named our boat {v}.", "Where is our boat moored?"),
)
FILLER = (
    "The {w} committee met again to talk about {x} logistics.",
    "I spent the afternoon sorting {w} receipts into folders.",
    "Someone left a {w} leaflet about {x} on the kitchen table.",
    "We argued for a while about whether {w} or {x} makes better soup.",
    "The radio played a long programme about {w} gardens.",
    "I need to remember to return the {w} drill to the neighbours.",
    "The {w} newsletter mentioned a {x} fair next month.",
    "My calendar has a reminder about the {w} renewal form.",
)


def _word(rng: random.Random, used: set[str]) -> str:
    while True:
        word = "".join(rng.choice(SYLLABLES) for _ in range(3)).capitalize()
        if word not in used:
            used.add(word)
            return word


def _filler_sentence(rng: random.Random) -> str:
    # Lower-case two-syllable words: they may repeat, but never contain a capitalised gold value.
    return rng.choice(FILLER).format(w="".join(rng.choice(SYLLABLES) for _ in range(2)),
                                     x="".join(rng.choice(SYLLABLES) for _ in range(2)))


def _long_turn(rng: random.Random, sentence: str, length: int, offset: str) -> str:
    before: list[str] = []
    after: list[str] = []
    while len(" ".join([*before, sentence, *after])) < length:
        target = after if offset == "start" or (offset == "middle" and len(after) < len(before)) else before
        target.append(_filler_sentence(rng))
    return " ".join([*before, sentence, *after])


def _turn(text: str, at: str) -> dict[str, str]:
    return {"text": text, "at": at}


def generate_cases(seed: int) -> tuple[list[dict[str, Any]], list[str]]:
    """Deterministic cases and a shared filler pool for one seed.

    ``gold`` strings must appear in delivered text; filler never contains one.
    """
    rng = random.Random(seed)
    used: set[str] = set()
    cases: list[dict[str, Any]] = []
    attributes = list(ATTRIBUTES)
    rng.shuffle(attributes)
    variants = [(o, n) for n in (500, 2500, 8000) for o in ("start", "middle", "end")]
    for index, (offset, length) in enumerate(variants):
        template, query = attributes[index % len(attributes)]
        value = _word(rng, used)
        text = _long_turn(rng, template.format(v=value), length, offset)
        cases.append({"id": f"offset-{offset}-{length}", "family": "offset", "query": query,
                      "turns": [_turn(text, "2026-03-02T10:00:00+00:00")], "gold": [value], "stale": []})
    for index, (old_t, new_t, query) in enumerate(UPDATES):
        old, new = _word(rng, used), _word(rng, used)
        cases.append({"id": f"update-{index}", "family": "update", "query": query, "gold": [new], "stale": [old],
                      "turns": [_turn(old_t.format(old=old), "2026-01-10T10:00:00+00:00"),
                                _turn(new_t.format(new=new), "2026-04-10T10:00:00+00:00")]})
    galleries = [_word(rng, used) for _ in range(3)]
    cases.append({"id": "aggregation-0", "family": "aggregation", "query": "Which galleries have I visited?",
                  "gold": galleries, "stale": [],
                  "turns": [_turn(f"Last weekend I visited the {g} gallery.", f"2026-0{i + 2}-14T10:00:00+00:00")
                            for i, g in enumerate(galleries)]})
    for index in range(2):
        person, company, city = _word(rng, used), _word(rng, used), _word(rng, used)
        cases.append({"id": f"two-hop-{index}", "family": "two_hop", "gold": [city], "stale": [],
                      "query": "In which city is my cousin's employer based?" if index == 0
                      else "Where is my cousin's company headquartered?",
                      "turns": [_turn(f"My cousin {person} works at {company}.", "2026-02-03T10:00:00+00:00"),
                                _turn(f"{company} has its head office in {city}.", "2026-02-05T10:00:00+00:00")]})
    for index, (template, query) in enumerate(CONTROLS):
        value = _word(rng, used)
        cases.append({"id": f"control-{index}", "family": "control", "query": query, "gold": [],
                      "distractor": value, "stale": [],
                      "turns": [_turn(template.format(v=value), "2026-02-20T10:00:00+00:00")]})
    venue = _word(rng, used)
    cases.append({"id": "evening-tz-0", "family": "evening_tz", "query": f"When did I have dinner at {venue}?",
                  "gold": [venue], "stale": [], "local_date": "2026-03-10", "utc_date": "2026-03-11",
                  "turns": [_turn(f"Had dinner at the {venue} restaurant this evening.",
                                  "2026-03-10T21:30:00-08:00")]})
    return cases, [_filler_sentence(rng) for _ in range(max(REFLECT_SIZES))]


class OracleReader:
    """Fixture reader: quotes a target only if the evidence it is shown contains it."""

    disclosure = {"query_decomposer": {"model": "extractive"}, "grounded_reader": {"model": "oracle-fixture"}}

    def __init__(self, targets: list[str]):
        self.targets = targets
        self.reads = 0
        self.reached: set[str] = set()

    def decompose(self, payload: dict[str, Any]) -> dict[str, list[str]]:
        return ExtractiveQueryDecomposer().decompose(payload)

    def read(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.reads += 1
        claims = []
        for target in self.targets:
            row = next((r for r in payload["evidence"] if target in r["content"]), None)
            if row is not None:
                self.reached.add(target)
                claims.append({"spans": [{"cid": row["cid"], "quote": target}]})
        return {"claims": claims, "unresolved": not claims}


@contextmanager
def _store(ctx: Any, tenant: str, cases: list[dict[str, Any]], pool: list[str], size: int) -> Iterator[tuple[Any, str]]:
    from eval.run_quality_gate import _ingest_turn

    with ctx.case(tenant, OperatingPolicy()) as (engine, tenant):
        turns = [turn for case in cases for turn in case["turns"]]
        filler = pool[:max(0, size - len(turns))]
        start = datetime.fromisoformat("2026-01-01T09:00:00+00:00")
        for index, text in enumerate(filler):
            _ingest_turn(engine, tenant, USER, "user", text, start + timedelta(hours=index), f"filler-{index}")
        for index, turn in enumerate(turns):
            _ingest_turn(engine, tenant, USER, "user", turn["text"], datetime.fromisoformat(turn["at"]), f"turn-{index}")
        yield engine, tenant


def _share(found: list[str], text: str) -> float | None:
    return round(sum(1 for value in found if value in text) / len(found), 4) if found else None


def _score_digest(case: dict[str, Any], engine: Any, tenant: str) -> dict[str, Any]:
    tools = MemoryTools(engine)
    hits = tools.search(tenant, case["query"], user_id=USER, evaluated_at=ASKED_AT, query_timezone="UTC")["hits"]
    hit_text = "\n".join(hit["text"] for hit in hits)
    prepared = tools.prepare_context(tenant, USER, "asg", case["query"], session_identity=SessionIdentity(
        tenant_id=tenant, user_id=USER, role="agent", source_trust_tier=1, agent_id="codex", session_id="asg"))
    injected = CodexAdapter._context_text(prepared)
    compiled = prepared.get("compiled_context")
    row: dict[str, Any] = {
        "gold_in_injected": _share(case["gold"], injected),
        "gold_in_hits": _share(case["gold"], hit_text),
        "injected_bytes": len(injected.encode("utf-8")),
        "path": "compiled" if isinstance(compiled, dict) and str(compiled.get("text", "")).strip() else "fallback",
    }
    if case["stale"]:
        row["stale_without_current"] = (any(s in injected for s in case["stale"])
                                        and not any(g in injected for g in case["gold"]))
    if case["family"] == "control":
        row["distractor_delivered"] = case["distractor"] in injected
    if case["family"] == "evening_tz":
        row["local_date_shown"] = case["local_date"] in injected
        row["utc_date_shown"] = case["utc_date"] in injected
    return row


def _score_reflect(case: dict[str, Any], engine: Any, tenant: str) -> dict[str, Any]:
    targets = case["gold"] or [case["distractor"]]
    oracle = OracleReader(targets)
    result = MemoryTools(engine, grounded_provider_factory=lambda: oracle).reflect(tenant, case["query"], user_id=USER)
    return {
        "abstained": bool(result["abstained"]),
        "reader_called": oracle.reads > 0,
        "evidence_reach": round(len(oracle.reached) / len(targets), 4),
    }


def _mean(values: list[Any]) -> float | None:
    present = [float(v) for v in values if v is not None]
    return round(sum(present) / len(present), 4) if present else None


def run(seed: int, ctx: Any) -> dict[str, Any]:
    cases, pool = generate_cases(seed)
    rows = []
    for case in cases:
        row: dict[str, Any] = {"id": case["id"], "family": case["family"], "reflect": {}}
        for size in REFLECT_SIZES[:-1]:
            tenant = f"asg_{seed}_{size}_{case['id']}"
            with _store(ctx, tenant, [case], pool, size) as (engine, tenant):
                if size == DIGEST_STORE_SIZE:
                    row["digest"] = _score_digest(case, engine, tenant)
                row["reflect"][str(size)] = _score_reflect(case, engine, tenant)
        rows.append(row)
    # The largest store is shared by every case to bound runtime.
    tenant = f"asg_{seed}_{REFLECT_SIZES[-1]}_shared"
    with _store(ctx, tenant, cases, pool, REFLECT_SIZES[-1]) as (engine, tenant):
        for case, row in zip(cases, rows, strict=True):
            row["reflect"][str(REFLECT_SIZES[-1])] = _score_reflect(case, engine, tenant)

    families: dict[str, Any] = {}
    for family in sorted({row["family"] for row in rows}):
        subset = [row for row in rows if row["family"] == family]
        digest = [row["digest"] for row in subset]
        summary: dict[str, Any] = {
            "n": len(subset),
            "gold_in_injected": _mean([d["gold_in_injected"] for d in digest]),
            "gold_in_hits": _mean([d["gold_in_hits"] for d in digest]),
            "mean_injected_bytes": _mean([d["injected_bytes"] for d in digest]),
            "fallback_rate": _mean([int(d["path"] == "fallback") for d in digest]),
            "reflect": {},
        }
        for key in ("stale_without_current", "distractor_delivered", "local_date_shown", "utc_date_shown"):
            if key in digest[0]:
                summary[key] = _mean([int(d[key]) for d in digest])
        for size in REFLECT_SIZES:
            results = [row["reflect"][str(size)] for row in subset]
            summary["reflect"][str(size)] = {
                "evidence_reach": _mean([r["evidence_reach"] for r in results]),
                # On controls an answer is a false answer: the oracle quotes the near-miss value.
                "answer_rate": _mean([int(not r["abstained"]) for r in results]),
                "abstained_without_read": _mean([int(r["abstained"] and not r["reader_called"]) for r in results]),
            }
        families[family] = summary
    policy = OperatingPolicy()
    return {
        "schema_version": "1.0.0",
        "seed": seed,
        "backend": ctx.backend,
        "policy": {"top_k": policy.top_k, "token_budget": policy.token_budget},
        "reflect_store_sizes": list(REFLECT_SIZES),
        "note": "Report-only. Temporal label checks (evening_tz) stay diagnostic until the product defines "
                "the user's timezone. Injected bytes include relative-age labels computed from today's date.",
        "families": families,
        "cases": rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, default=DEV_SEED)
    parser.add_argument("--backend", choices=["local", "sqlite", "postgres"], default="local")
    parser.add_argument("--postgres-dsn", default=None)
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args(argv)
    from eval.run_quality_gate import QualityGateEngineContext

    with QualityGateEngineContext(args.backend, args.postgres_dsn, args.seed) as ctx:
        report = run(args.seed, ctx)
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.json is not None:
        args.json.write_text(text, encoding="utf-8")
    print(json.dumps({"seed": args.seed, "families": report["families"]}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
