"""Real-world surface slices (report-only, offline).

Every case goes through the shipping call path: ``MemoryTools.capture`` /
``MemoryTools.observe_turn`` to write, then ``MemoryTools.search(tenant, q,
user_id=<owner>, lean=True)`` on the engine's default ``OperatingPolicy()``
(top_k 8, 4096 tokens). The read binds ``user_id`` as ``owner_mcp`` does;
without it user-scoped captures are invisible.

Slices: write_path, updates (with a consolidation pass), cross_client,
multilingual, code, unanswerable. Per slice: gold-in-payload recall, context
precision (gold hits / returned hits, gold tokens / used tokens), false-abstention
rate on answerable questions, abstention rate on unanswerable ones, stale-served
rate, p50/p95 latency.

Broken variants (``no_captures``, ``drop_user_id``, ``budget_1``) must push
their slices below the floor in ``floor_failures``. ``skip_consolidation`` is
reported too; today a consolidation pass does not change ``stale_served`` on the
updates slice, so that variant is not yet distinguishable (that is a finding,
not a scorer bug).

Templates are invented and written without reference to any benchmark item.
Keep seed 11 for development and seed 23 untouched for validation.

    uv run --locked python -m eval.surface_slices --backend local --seed 11 --out <scratch>/surface.json
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

OWNER = "surface-owner"
INTRUDER = "surface-intruder"
VARIANTS = ("none", "no_captures", "skip_consolidation", "drop_user_id", "budget_1")


@dataclass
class Write:
    text: str
    client: str = "client-a"
    assistant: str | None = None  # set: written as a completed turn through observe_turn


@dataclass
class Probe:
    query: str
    gold: list[str]  # substrings that identify a gold hit; empty = unanswerable
    stale: list[str] = field(default_factory=list)
    client: str = "client-a"
    user_id: str = OWNER


@dataclass
class SliceCase:
    slice: str
    writes: list[Write]
    probes: list[Probe]


_NAMES = ["Orla Vantrees", "Tobin Quarle", "Mirela Ostrand", "Kester Holloway", "Ines Bradwell", "Calder Munro"]
_PLACES = ["Varnholt", "Quessaro", "Lindmere", "Ostrevik", "Palcaro", "Rothwick"]
_NOISE = [
    "Thanks, that helps.",
    "Can you say that again more briefly?",
    "Okay, let me think about it.",
    "Haha, fair enough.",
]
_ACK = ["Got it.", "Noted, thanks.", "Understood."]

# (language, fact template, question template); {v} is an invented name.
_MULTILINGUAL = [
    ("es", "Mi dentista se llama {v}.", "¿Cómo se llama mi dentista?"),
    ("de", "Meine Zahnärztin heißt {v}.", "Wie heißt meine Zahnärztin?"),
    ("fr", "Mon dentiste s'appelle {v}.", "Comment s'appelle mon dentiste ?"),
    ("ja", "私の歯医者は{v}です。", "私の歯医者は誰ですか？"),
    ("zh", "我的牙医是{v}。", "我的牙医是谁？"),
]

# (fact template, question template); {m} is an invented module name.
_CODE = [
    ("The retry logic for invoices lives in src/billing/{m}_retry.py.", "{m}_retry.py"),
    ("We fixed the crash caused by the error 'KeyError: {m}_token' in the sync job.", "KeyError: {m}_token"),
    ("The function {m}_reconcile() merges ledger rows before export.", "What does {m}_reconcile do?"),
    ("Deploys read their settings from config/{m}.toml.", "Where are the {m} deploy settings?"),
]
_MODULES = ["quarlo", "vexmin", "tarnby", "plosk", "drevan", "ulmic"]

_UNANSWERABLE = [
    "What is my passport number?",
    "Which airline did I fly with to the conference?",
    "What is my sister's favourite film?",
    "How many cousins do I have?",
]


def generate(seed: int = 11) -> list[SliceCase]:
    """Deterministic for a fixed seed."""
    rng = random.Random(seed)
    cases: list[SliceCase] = []
    for _ in range(3):
        name, place = rng.sample(_NAMES, 1)[0], rng.choice(_PLACES)
        writes = [Write(rng.choice(_NOISE), assistant=rng.choice(_ACK)),
                  Write(f"My accountant is {name}.", assistant=rng.choice(_ACK)),
                  Write(rng.choice(_NOISE), assistant=rng.choice(_ACK)),
                  Write(f"I keep my sailing boat in {place}.", assistant=rng.choice(_ACK))]
        cases.append(SliceCase("write_path", writes, [
            Probe("Who is my accountant?", [name]),
            Probe("Where do I keep my sailing boat?", [place]),
        ]))
        old, new = rng.sample(_PLACES, 2)
        cases.append(SliceCase("updates", [
            Write(f"I live in {old}."),
            Write(rng.choice(_NOISE)),
            Write(f"I moved to {new}."),
            Write(f"I live in {new} now."),
        ], [Probe("Where do I live?", [new], stale=[old])]))
        who = rng.choice(_NAMES)
        cases.append(SliceCase("cross_client", [Write(f"My piano teacher is {who}.", client="client-a")], [
            Probe("Who is my piano teacher?", [who], client="client-b"),
            Probe("Who is my piano teacher?", [], client="client-b", user_id=INTRUDER),
        ]))
    for lang, fact, question in _MULTILINGUAL:
        v = rng.choice(_NAMES)
        cases.append(SliceCase("multilingual", [Write(fact.format(v=v)), Write(rng.choice(_NOISE))],
                               [Probe(question, [v])]))
    for fact, question in _CODE:
        m = rng.choice(_MODULES)
        text = fact.format(m=m)
        cases.append(SliceCase("code", [Write(text), Write(rng.choice(_NOISE))],
                               [Probe(question.format(m=m), [text])]))
    for q in _UNANSWERABLE:
        cases.append(SliceCase("unanswerable", [Write(f"My accountant is {rng.choice(_NAMES)}."),
                                                Write(f"I keep my sailing boat in {rng.choice(_PLACES)}.")],
                               [Probe(q, [])]))
    return cases


def _make_tools(backend: str, store: Path, postgres_dsn: str | None):
    from mnemosyne.mcp_tools import MemoryTools

    if backend == "local":
        from mnemosyne.engine import LocalMemoryEngine
        return MemoryTools(LocalMemoryEngine())
    if backend == "sqlite":
        from mnemosyne.sqlite_engine import SqliteEngine
        return MemoryTools(SqliteEngine(store))
    if backend == "postgres":
        from mnemosyne.postgres_engine import PostgresEngine
        if not postgres_dsn:
            raise SystemExit("--backend postgres requires --postgres-dsn")
        return MemoryTools(PostgresEngine(postgres_dsn))
    raise SystemExit(f"unknown backend {backend}")


def _consolidate(tools: Any, tenant: str, cids: list[str]) -> None:
    from mnemosyne.consolidation import ConsolidationWorker, build_sleep_payload
    from mnemosyne.models import utc_now

    now = utc_now()
    payload = build_sleep_payload(
        tenant_id=tenant, source_evidence_cids=cids, requested_tier="slow", enqueued_at=now,
        not_after=now + timedelta(hours=1), item_limit=64, pass_limit=8, runtime_limit_seconds=30.0, now=now,
    )
    ConsolidationWorker(tools.engine, [], consolidation_min_steps=0).run_sleep_payload(payload)


def _contains(text: str, needle: str) -> bool:
    return needle.casefold() in text.casefold()


def run_case(tools: Any, case: SliceCase, tenant: str, variant: str) -> list[dict[str, Any]]:
    from mnemosyne.text import approx_tokens

    cids: list[str] = []
    if variant != "no_captures":
        for n, w in enumerate(case.writes):
            session = f"{tenant}:{w.client}:{n}"
            if w.assistant is not None:
                tools.observe_turn(tenant, OWNER, session, w.text, w.assistant)
            else:
                cids.append(tools.capture(tenant, OWNER, "user", w.client, w.text, session_id=session)["cid"])
    if case.slice == "updates" and variant != "skip_consolidation" and cids:
        _consolidate(tools, tenant, cids)
    rows = []
    for p in case.probes:
        kwargs: dict[str, Any] = {"lean": True}  # a client reads without a signed session
        if variant != "drop_user_id":
            kwargs["user_id"] = p.user_id
        if variant == "budget_1":
            kwargs["token_budget"] = 1
        t0 = time.perf_counter()
        res = tools.search(tenant, p.query, **kwargs)
        ms = (time.perf_counter() - t0) * 1000.0
        hits = res.get("hits") or []
        texts = [str(h.get("text") or "") for h in hits]
        gold_hits = [t for t in texts if any(_contains(t, g) for g in p.gold)]
        stale_hits = [t for t in texts if any(_contains(t, s) for s in p.stale)
                      and not any(_contains(t, g) for g in p.gold)]
        used = int(res.get("used_tokens") or 0)
        rows.append({
            "slice": case.slice,
            "answerable": bool(p.gold),
            "isolation": p.user_id != OWNER,
            "recall": bool(gold_hits),
            "precision": len(gold_hits) / len(hits) if hits else None,
            "token_precision": (sum(approx_tokens(t) for t in gold_hits) / used) if used else None,
            "abstained": bool(res.get("abstained")),
            "leaked": bool(hits) if p.user_id != OWNER else False,
            "stale_served": bool(stale_hits) if p.stale else None,
            "latency_ms": ms,
        })
    return rows


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 2)


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def mean(values: list[Any]) -> float | None:
        values = [float(v) for v in values if v is not None]
        return round(sum(values) / len(values), 4) if values else None

    out: dict[str, Any] = {}
    for name in sorted({r["slice"] for r in rows}):
        sub = [r for r in rows if r["slice"] == name]
        ans = [r for r in sub if r["answerable"]]
        neg = [r for r in sub if not r["answerable"]]
        out[name] = {
            "n": len(sub),
            "recall": mean([r["recall"] for r in ans]),
            "context_precision": mean([r["precision"] for r in ans]),
            "token_precision": mean([r["token_precision"] for r in ans]),
            "false_abstention": mean([r["abstained"] for r in ans]),
            "unanswerable_abstention": mean([r["abstained"] for r in neg if not r["isolation"]]),
            "isolation_leak": mean([r["leaked"] for r in neg if r["isolation"]]),
            "stale_served": mean([r["stale_served"] for r in sub]),
            "latency_p50_ms": _pct([r["latency_ms"] for r in sub], 0.5),
            "latency_p95_ms": _pct([r["latency_ms"] for r in sub], 0.95),
        }
    return out


def floor_failures(slices: dict[str, Any]) -> list[str]:
    """Slices below their sanity floor. A broken variant must make its slice appear here."""
    failed = []
    for name, m in slices.items():
        if m["recall"] is not None and m["recall"] < 0.5:
            failed.append(name)
        elif m["isolation_leak"]:
            failed.append(name)
        elif m["unanswerable_abstention"] is not None and m["unanswerable_abstention"] < 0.5:
            failed.append(name)
    return sorted(failed)


def run_suite(backend: str = "local", seed: int = 11, variant: str = "none",
              postgres_dsn: str | None = None) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="mnemo_surface_") as tmp:
        tools = _make_tools(backend, Path(tmp), postgres_dsn)
        for n, case in enumerate(generate(seed)):
            rows.extend(run_case(tools, case, f"surface-{seed}-{n}", variant))
        close = getattr(tools.engine, "close", None)
        if callable(close):
            close()
    slices = summarize(rows)
    return {"backend": backend, "seed": seed, "variant": variant, "slices": slices,
            "floor_failures": floor_failures(slices)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Real-world surface slices (report-only)")
    ap.add_argument("--backend", choices=["local", "sqlite", "postgres"], default="local")
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--variant", choices=VARIANTS, default="none")
    ap.add_argument("--postgres-dsn", default=None)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)
    report = run_suite(args.backend, args.seed, args.variant, args.postgres_dsn)
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
