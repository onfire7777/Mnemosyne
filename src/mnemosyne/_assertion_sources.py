"""Cited evidence within one SQL write or ranking pass, scoped to its tenant and branch."""

from __future__ import annotations

import json
from itertools import chain
from types import SimpleNamespace

from mnemosyne._engine_common import classify_evidence_reality, classify_source, independent_corroboration_report_from_evidence
from mnemosyne._engine_custody import cid_bytes_or_none
from mnemosyne.engine import reality_monitoring_report, strip_erased_citations

_FIELDS = ("cid, actor, source_type, source_identity, content_pointer, metadata, "
           "trust_tier, erased, retired_at, capability_tags")


def pg_source(row, cid):
    """Expose only the fields the common source checks consume, including on graph reads."""
    return SimpleNamespace(
        cid=cid, actor=row.get("actor") or "", source_type=row.get("source_type") or "evidence",
        source_identity=row.get("source_identity"), content_pointer=row.get("content_pointer"),
        metadata=row.get("metadata", {}), trust_tier=row.get("trust_tier") or 0,
        erased=row.get("erased"), retired_at=row.get("retired_at"), capability_tags=row.get("capability_tags") or [],
        sensitivity=row.get("sensitivity"), access_policy=row.get("access_policy"),
    )


class AssertionSources:
    """Read each source once, including negative lookups. Never reuse across transactions."""

    def __init__(self, cursor, tenant, branch, *, postgres=False):
        self.cursor, self.scope, self.postgres = cursor, (tenant, branch), postgres
        self.rows = {}

    def _select(self, ids, fields):
        if self.postgres:
            self.cursor.execute(
                f"SELECT {fields} FROM evidence WHERE tenant_id = %s AND branch = %s AND cid = ANY(%s::bytea[])",
                (*self.scope, [cid_bytes_or_none(cid) for cid in ids]),
            )
            return self.cursor.fetchall()
        return self.cursor.execute(
            f"SELECT {fields} FROM evidence WHERE tenant_id = ? AND branch = ? AND cid IN (SELECT value FROM json_each(?))",
            (*self.scope, json.dumps(ids)),
        )

    def grounded(self, cids):
        """Read only the classification inputs, including for citations older than the budget window."""
        live = set()
        for row in self._select(list(cids), "cid, actor, source_type, trust_tier, metadata, erased"):
            key, actor, kind, tier, metadata, erased = row.values() if isinstance(row, dict) else row
            if not erased and classify_source(actor, kind, tier, metadata if self.postgres else json.loads(metadata)) == "grounded":
                live.add(bytes(key) if self.postgres else key)
        return {cid for cid in cids if cid_bytes_or_none(cid) in live} if self.postgres else live

    def load(self, cids, *, policies=True):
        """Reinforcement may add citations. Derived evidence may require additional parents."""
        missing = [cid for cid in dict.fromkeys(cids) if cid not in self.rows]
        if missing:
            self.rows.update(dict.fromkeys(missing))
            if self.postgres:
                for row in self._select(missing, _FIELDS + (", sensitivity, access_policy" if policies else "")):
                    cid = bytes(row["cid"]).hex()
                    self.rows[cid] = pg_source(row, cid)
            else:
                for row in self._select(missing, _FIELDS):
                    item = SimpleNamespace(**row)
                    item.metadata = json.loads(item.metadata)
                    item.capability_tags = json.loads(item.capability_tags)
                    self.rows[item.cid] = item
        return self.rows

    def guard(self, incoming):
        cids = incoming.source_evidence_cids
        rows = self.load(cids)
        erased = {cid for cid in cids if rows[cid] and rows[cid].erased}
        if not erased:
            return
        # Only a partial erasure can require re-anchoring a quote onto surviving prose.
        remaining = [cid for cid in cids if cid not in erased and rows[cid]]
        live = {}
        if remaining:
            for row in self._select(remaining, "cid, content"):
                live[bytes(row["cid"]).hex() if self.postgres else row["cid"]] = row["content"] or ""
        strip_erased_citations(incoming, erased, live)

    def monitor(self, item):
        ids = sorted({cid for cid in item.source_evidence_cids if cid})
        rows = self.load(ids)
        report = reality_monitoring_report({
            cid: classify_evidence_reality(ev) if (ev := rows[cid]) and not ev.erased else "unknown"
            for cid in ids
        })
        item.calibration = {**item.calibration, "reality_monitoring": report, "reality_class": report["reality_class"]}

    def corroborate(self, cids):
        ids = sorted({cid for cid in cids if cid})
        return _corroboration(self.load(ids), ids)

    def standing_reports(self, groups):
        # Materialize only the source fields, so neither cursor nor transaction
        # needs to stay open while the caller consumes one report per hit.
        rows = self.load(chain.from_iterable(groups), policies=False)
        return (_corroboration(rows, sorted(set(cids))) for cids in groups)


def _corroboration(rows, ids):
    return independent_corroboration_report_from_evidence(
        [rows[cid] for cid in ids if rows[cid]], missing_cids=[cid for cid in ids if not rows[cid]],
    )
