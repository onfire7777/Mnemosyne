"""Cited evidence within one SQL write or ranking pass, scoped to its tenant and branch."""

from __future__ import annotations

import json
from collections import namedtuple
from itertools import chain

from mnemosyne._engine_common import (
    classify_evidence_reality, corroboration_rejection, independent_corroboration_report_from_evidence,
)
from mnemosyne._engine_custody import cid_bytes_or_none
from mnemosyne.engine import reality_monitoring_report, strip_erased_citations

_FIELDS = ("cid, actor, source_type, source_identity, content_pointer, metadata, "
           "trust_tier, erased, retired_at, capability_tags, sensitivity, access_policy")
_Source = namedtuple("_Source", _FIELDS)
# Do not send and decode an empty JSON policy for every source in a search.
_PG_FIELDS = _FIELDS.removesuffix("access_policy") + "NULLIF(access_policy, '{}'::jsonb) AS access_policy"
# The full Evidence decoder can read these columns with a NULL vector.
# Qualify created_at at the call site when joining another table.
TEXT_EVIDENCE_FIELDS = (_FIELDS + ", tenant_id, branch, user_id, session_id, content, document_segment_id, "
                        "modality, NULL AS embedding, signed_provenance")


def pg_source(row, cid):
    """Expose only the fields the common source checks consume, including on graph reads."""
    return _Source(
        cid, row.get("actor") or "", row.get("source_type") or "evidence", row.get("source_identity"),
        row.get("content_pointer"), row.get("metadata", {}), row.get("trust_tier") or 0, row.get("erased"),
        row.get("retired_at"), row.get("capability_tags") or (), row.get("sensitivity"), row.get("access_policy"),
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
            return self.cursor
        return self.cursor.execute(
            f"SELECT {fields} FROM evidence WHERE tenant_id = ? AND branch = ? AND cid IN (SELECT value FROM json_each(?))",
            (*self.scope, json.dumps(ids)),
        )

    def _read(self, cids):
        for row in self._select(cids, _PG_FIELDS if self.postgres else _FIELDS):
            values = row.values() if isinstance(row, dict) else row
            cid, actor, kind, root, pointer, meta, tier, erased, retired, tags, sensitivity, policy = values
            if self.postgres:
                cid = bytes(cid).hex()
                if policy is None:
                    policy = {}
            else:
                meta = json.loads(meta)
                tags = () if tags == "[]" else json.loads(tags)
                policy = {} if policy == "{}" else json.loads(policy)
            yield _Source(cid, actor, kind, root, pointer, meta, tier, erased, retired, tags, sensitivity, policy)

    def grounded(self, cids):
        """Read one budget page at a time without retaining older citation batches."""
        cids = list(cids)
        live = {ev.cid for ev in self._read(cids) if not corroboration_rejection(ev, classify_evidence_reality(ev))}
        if self.postgres:
            return {cid for cid in cids if (key := cid_bytes_or_none(cid)) and key.hex() in live}
        return live

    def load(self, cids):
        """Reinforcement may add citations. Derived evidence may require additional parents."""
        missing = [cid for cid in dict.fromkeys(cids) if cid not in self.rows]
        if missing:
            self.rows.update(dict.fromkeys(missing))
            self.rows.update((item.cid, item) for item in self._read(missing))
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
        rows = self.load(chain.from_iterable(groups))
        return (_corroboration(rows, sorted(set(cids))) for cids in groups)


def _corroboration(rows, ids):
    return independent_corroboration_report_from_evidence(
        [rows[cid] for cid in ids if rows[cid]], missing_cids=[cid for cid in ids if not rows[cid]],
    )
