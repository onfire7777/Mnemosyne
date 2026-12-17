"""State tracking after ordinary-language updates (report-only eval).

Real updates arrive as plain sentences ("my manager is now ...", "we raised the
budget to ..."), not as ``correct``/``supersede`` calls. This suite measures
whether the read surface serves the current value above the stale one.

Every case is generated here from invented value pools and phrasing templates;
nothing is derived from any benchmark item. A case is a dated timeline of user
statements (attribute stated, filler, attribute updated) ingested with
``engine.append_evidence`` plus ``project_direct_user_memory`` (the projector
``MemoryTools.capture`` runs, but with real dates), then queried through
``MemoryTools.search`` on the default policy with the owner bound.

Closed outcomes per state query, from the returned hits:
  current_only, current_above_stale, stale_above_current, stale_only_or_missing,
plus ``stale_labelled`` (the stale hit carries ``superseded_by`` or
``earlier_statement_of``). Controls: coexisting values (no hit may carry an
earlier-statement tag), history questions (the old value must still be served)
and a strict two-hop subset (an equal-score tie is not a win).

The separate decision counts check the first result (first two for a pair),
whether search abstained, and how often both the lead and the decision were
usable. These counts assess evidence delivery. They do not grade generated prose.

Dev / held-out are split by sha256 of the case id. Run held-out once, at the end.

    uv run --locked python -m eval.state_tracking --split dev --seed 0 --backend local
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

OWNER = "st-owner"
_BASE = datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)

# (attribute, query, history query, initial frames, update frames by kind, value pool)
# Update kinds: replace, cancel_join, increase, move, negation. ``{old}`` names the old value.
_ATTRIBUTES: list[dict[str, Any]] = [
    {
        "attr": "manager", "query": "Who is my manager?", "history": "Who was my manager before?",
        "initial": ["My manager at work is {v}.", "I report to {v} at work."],
        "updates": {"replace": ["I got moved to a new team, so my manager is now {v}.",
                                "Reorg news: my manager is {v} now."]},
        "values": ["Orla Vantrees", "Tobin Quarle", "Mirela Ostrand", "Kester Holloway", "Ines Bradwell"],
    },
    {
        "attr": "phone", "query": "What phone do I use?", "history": "What phone did I use before?",
        "initial": ["My phone is a {v}.", "I use a {v} as my phone."],
        "updates": {"replace": ["I traded in my old phone and now use a {v}.",
                                "I switched phones, it's a {v} now."]},
        "values": ["Zenta Q4", "Lumora S2", "Pexel Nine", "Orvo Mini", "Kayto X"],
    },
    {
        "attr": "budget", "query": "What is the outreach budget?", "history": "What was the outreach budget originally?",
        "initial": ["The outreach budget is {v} dollars.", "We set the outreach budget at {v} dollars."],
        "updates": {"increase": ["We raised the outreach budget to {v} dollars.",
                                 "Good news, the outreach budget went up to {v} dollars."]},
        "values": ["41200", "57300", "63900", "72400", "88100"],
    },
    {
        "attr": "city", "query": "Which city do I live in?", "history": "Which city did I live in previously?",
        "initial": ["I live in {v}.", "Home for me is {v}."],
        "updates": {"move": ["I moved to {v} last month.", "We finally relocated, I live in {v} now."]},
        "values": ["Varnholt", "Quessaro", "Lindmere", "Ostrevik", "Palcaro"],
    },
    {
        "attr": "gym", "query": "Which gym am I a member of?", "history": "Which gym did I use to go to?",
        "initial": ["I have a membership at {v}.", "I train at {v} most mornings."],
        "updates": {"cancel_join": ["I cancelled my {old} membership and joined {v} instead.",
                                    "No more {old} for me, I switched to {v}."]},
        "values": ["Ironvale Gym", "Corebrook Fitness", "Peakline Studio", "Tallow Athletic", "Northgrove Club"],
    },
    {
        "attr": "employer", "query": "Where do I work?", "history": "Where did I work before?",
        "initial": ["I work at {v}.", "I'm employed at {v}."],
        "updates": {"negation": ["I no longer work at {old}; I'm at {v} now.",
                                 "I don't work at {old} anymore, I changed jobs to {v}."]},
        "values": ["Brindle Labs", "Quorvex", "Halden Systems", "Marrow & Finch", "Tessaline"],
    },
    {
        "attr": "editor", "query": "Which code editor do I use?", "history": "Which code editor did I use before?",
        "initial": ["My code editor is {v}.", "For coding I use {v}."],
        "updates": {"replace": ["I replaced {old} with {v} as my code editor.",
                                "These days my code editor is {v}."]},
        "values": ["Quillon", "Brakewrite", "Vellum IDE", "Tarnpad", "Ordex"],
    },
]

_FILLER = [
    "I had a long walk by the river this afternoon.",
    "The weather was grey all week.",
    "I need to buy more printer paper.",
    "We watched a documentary about glaciers.",
    "Lunch today was a lentil soup.",
    "The train was ten minutes late this morning.",
    "I finished reading a novel about lighthouse keepers.",
    "My neighbour lent me a ladder.",
]

# Coexisting values: the later statement adds, it does not replace.
_COEXIST = {
    "attr": "laptops", "query": "What laptops do I have?",
    "initial": "I have a {v} laptop for work.",
    "later": "I also got a second laptop, a {v}, for travel.",
    "values": ["Corvane 14", "Tessar Book", "Halix Air", "Pentro 15"],
}

# Two-hop: hop 1 (my mentor) is updated; hop 2 asks about the current mentor.
_TWO_HOP = {
    "query": "Which city is my mentor based in?",
    "initial": "My mentor is {p}.",
    "update": "I have a new mentor now, it's {p}.",
    "located": "{p} is based in {c}.",
    "people": ["Adair Penhallow", "Brisa Contell", "Calder Munro", "Delphine Arkwright"],
    "cities": ["Rothwick", "Selvaria", "Tamsford", "Ulverby"],
}


@dataclass
class Statement:
    text: str
    day: int
    role: str = ""  # current | stale | current2 | stale2 (two-hop second hop); "" for filler


@dataclass
class Case:
    case_id: str
    kind: str  # state | revert | restate | history | coexist | two_hop
    query: str
    statements: list[Statement]
    query_day: int = 0

    @property
    def split(self) -> str:
        return "dev" if int(hashlib.sha256(self.case_id.encode()).hexdigest(), 16) % 2 == 0 else "heldout"


def _fill(rng: random.Random, start: int, n: int) -> list[Statement]:
    return [Statement(rng.choice(_FILLER), start + i + 1) for i in range(n)]


def generate_cases(seed: int = 0, per_attribute: int = 4) -> list[Case]:
    """Deterministic for a fixed seed."""
    rng = random.Random(seed)
    cases: list[Case] = []
    for spec in _ATTRIBUTES:
        (kind, frames), = spec["updates"].items()
        for i in range(per_attribute):
            v1, v2 = rng.sample(spec["values"], 2)
            initial = rng.choice(spec["initial"]).format(v=v1)
            gap = rng.randint(35, 45)
            update = rng.choice(frames).format(v=v2, old=v1)
            mid = _fill(rng, 0, 2)
            base = f"{seed}:{spec['attr']}:{i}"
            cases.append(Case(f"{base}:{kind}", "state", spec["query"], [
                Statement(initial, 0, "stale"), *mid, Statement(update, gap, "current"), *_fill(rng, gap, 1),
            ], gap + 5))
            cases.append(Case(f"{base}:history", "history", spec["history"], [
                Statement(initial, 0, "current"), *mid, Statement(update, gap),
            ], gap + 5))
            if i == 0:
                back = rng.choice(frames).format(v=v1, old=v2)
                cases.append(Case(f"{base}:revert", "revert", spec["query"], [
                    Statement(initial, 0), Statement(update, gap, "stale"), Statement(back, gap * 2, "current"),
                ], gap * 2 + 3))
                again = rng.choice(spec["initial"]).format(v=v1)
                cases.append(Case(f"{base}:restate", "restate", spec["query"], [
                    Statement(initial, 0, "current"), *mid, Statement(again, gap, "current"),
                ], gap + 3))
    for i in range(per_attribute):
        a, b = rng.sample(_COEXIST["values"], 2)
        cases.append(Case(f"{seed}:coexist:{i}", "coexist", _COEXIST["query"], [
            Statement(_COEXIST["initial"].format(v=a), 0, "current"), *_fill(rng, 0, 2),
            Statement(_COEXIST["later"].format(v=b), 30, "current2"),
        ], 35))
        p1, p2 = rng.sample(_TWO_HOP["people"], 2)
        c1, c2 = rng.sample(_TWO_HOP["cities"], 2)
        cases.append(Case(f"{seed}:two_hop:{i}", "two_hop", _TWO_HOP["query"], [
            Statement(_TWO_HOP["initial"].format(p=p1), 0, "stale"),
            Statement(_TWO_HOP["located"].format(p=p1, c=c1), 1, "stale2"),
            Statement(_TWO_HOP["located"].format(p=p2, c=c2), 2, "current2"),
            *_fill(rng, 2, 2),
            Statement(_TWO_HOP["update"].format(p=p2), 40, "current"),
        ], 45))
    return cases


def _source_ids(hit):
    return {str(hit.get("id")), *map(str, hit.get("provenance") or ())}


def leading_evidence(case: Case, hits: list[dict[str, Any]], cids: dict[str, set[str]]) -> bool:
    """Require every requested source role at the front, with no conflicting role."""
    needed = {"current", "current2"} if case.kind in {"coexist", "two_hop"} else {"current"}
    sources = set().union(*(_source_ids(hit) for hit in hits[:len(needed)]))
    return {role for role, ids in cids.items() if not ids.isdisjoint(sources)} == needed


def score_case(case: Case, hits: list[dict[str, Any]], cids: dict[str, set[str]]) -> dict[str, Any]:
    """Closed outcome for one case from the returned ids (hit id plus provenance)."""
    def role_of(hit: dict[str, Any]) -> str | None:
        ids = _source_ids(hit)
        return next((role for role in ("current", "current2", "stale", "stale2") if ids & cids.get(role, set())), None)

    roles = [role_of(h) for h in hits]

    def rank(role: str) -> int | None:
        return roles.index(role) if role in roles else None

    def best(role: str) -> float | None:
        scores = [float(h.get("score") or 0.0) for h, r in zip(hits, roles) if r == role]
        return max(scores) if scores else None

    meta = [dict(h.get("metadata") or {}) for h in hits]
    tagged = any(m.get("earlier_statement_of") or m.get("later_statement_of") for m in meta)
    if case.kind in {"history", "restate"}:
        return {"outcome": "present" if rank("current") is not None else "missing", "tagged": tagged}
    if case.kind == "coexist":
        both = rank("current") is not None and rank("current2") is not None
        return {"outcome": "both_present" if both else "missing", "tagged": tagged}
    if case.kind == "two_hop":
        # Strict: each current hop must score strictly above its stale counterpart (a tie is ordering luck).
        wins = 0
        for cur, old in (("current", "stale"), ("current2", "stale2")):
            c, s = best(cur), best(old)
            wins += int(c is not None and (s is None or c > s))
        return {"outcome": "strict_win" if wins == 2 else "loss", "tagged": tagged}
    cur, stale = rank("current"), rank("stale")
    if cur is None:
        outcome = "stale_only_or_missing"
    elif stale is None:
        outcome = "current_only"
    else:
        outcome = "current_above_stale" if cur < stale else "stale_above_current"
    labelled = None
    if stale is not None:
        m = meta[stale]
        labelled = bool(m.get("superseded_by") or m.get("earlier_statement_of"))
    return {"outcome": outcome, "stale_labelled": labelled, "tagged": tagged}


def _make_tools(backend: str, store: Path, postgres_dsn: str | None):
    from mnemosyne.mcp_tools import MemoryTools

    if backend == "local":
        from mnemosyne.engine import LocalMemoryEngine
        return MemoryTools(LocalMemoryEngine())
    if backend == "sqlite":
        from mnemosyne.sqlite_engine import SqliteEngine
        return MemoryTools(SqliteEngine(store))
    if backend == "postgres":
        import os

        from mnemosyne.postgres_engine import PostgresEngine
        # Same fallback as the quality gate, which calls this with args.postgres_dsn (may be None).
        postgres_dsn = postgres_dsn or os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not postgres_dsn:
            raise SystemExit("--backend postgres requires --postgres-dsn")
        return MemoryTools(PostgresEngine(postgres_dsn))
    raise SystemExit(f"unknown backend {backend}")


def run_case(tools: Any, case: Case, tenant: str) -> dict[str, Any]:
    from mnemosyne.memory_formation import project_direct_user_memory
    from mnemosyne.models import Evidence

    engine = tools.engine
    cids: dict[str, set[str]] = {}
    for n, st in enumerate(case.statements):
        cid = engine.append_evidence(Evidence(
            tenant_id=tenant, user_id=OWNER, actor="user", source_type="chat",
            source_identity=f"{case.case_id}:{n}", content=st.text,
            created_at=_BASE + timedelta(days=st.day, minutes=n), access_policy={"tenant": tenant},
        ))
        project_direct_user_memory(engine, tenant, cid)
        if st.role:
            cids.setdefault(st.role, set()).add(cid)
    res = tools.search(tenant, case.query, user_id=OWNER, lean=True,
                       evaluated_at=(_BASE + timedelta(days=case.query_day)).isoformat(), query_timezone="UTC")
    hits = res["hits"]
    return {"case_id": case.case_id, "kind": case.kind, **score_case(case, hits, cids),
            "abstained": res["abstained"], "leading_evidence": leading_evidence(case, hits, cids)}


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def rate(sub: list[dict[str, Any]], pred) -> float | None:
        return round(sum(1 for r in sub if pred(r)) / len(sub), 4) if sub else None

    state = [r for r in rows if r["kind"] in {"state", "revert"}]
    stale_shown = [r for r in state if r["stale_labelled"] is not None]
    by_kind = {}
    for row in rows:
        by_kind.setdefault(row["kind"], []).append(row)
    return {
        "n_cases": len(rows),
        "decisions": {
            kind: {
                "n": len(group),
                "leading": sum(r["leading_evidence"] for r in group),
                "abstained": sum(r["abstained"] for r in group),
                "answered_with_leading": sum(r["leading_evidence"] and not r["abstained"] for r in group),
            } for kind, group in by_kind.items() if "leading_evidence" in group[0]
        },
        "state": {
            "n": len(state),
            **{o: rate(state, lambda r, o=o: r["outcome"] == o) for o in
               ("current_only", "current_above_stale", "stale_above_current", "stale_only_or_missing")},
            "stale_labelled_rate": rate(stale_shown, lambda r: r["stale_labelled"]),
        },
        "history_old_value_served": rate(by_kind.get("history", []), lambda r: r["outcome"] == "present"),
        "restate_served": rate(by_kind.get("restate", []), lambda r: r["outcome"] == "present"),
        "coexist_both_served": rate(by_kind.get("coexist", []), lambda r: r["outcome"] == "both_present"),
        "coexist_wrongly_tagged": rate(by_kind.get("coexist", []), lambda r: r["tagged"]),
        "two_hop_strict": rate(by_kind.get("two_hop", []), lambda r: r["outcome"] == "strict_win"),
    }


def run_suite(backend: str = "local", split: str = "dev", seed: int = 0,
              postgres_dsn: str | None = None) -> dict[str, Any]:
    cases = [c for c in generate_cases(seed) if split == "all" or c.split == split]
    with tempfile.TemporaryDirectory(prefix="mnemo_state_tracking_") as tmp:
        tools = _make_tools(backend, Path(tmp), postgres_dsn)
        with tools.engine:
            rows = [run_case(tools, c, f"st-{seed}-{n}") for n, c in enumerate(cases)]
    return {"backend": backend, "split": split, "seed": seed, "summary": summarize(rows), "cases": rows}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--backend", choices=["local", "sqlite", "postgres"], default="local")
    ap.add_argument("--split", choices=["dev", "heldout", "all"], default="dev")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--postgres-dsn", default=None)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)
    report = run_suite(args.backend, args.split, args.seed, args.postgres_dsn)
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
