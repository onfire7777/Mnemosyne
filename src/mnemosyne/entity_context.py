"""Evidence-backed entity identity and discourse focus, reconstructed as of a source.

No name cache is authoritative. Every resolution rechecks owner, branch, source
spans, current privacy and the source-time boundary; a later turn cannot rewrite
an earlier turn during replay.
"""
from __future__ import annotations

import re
from itertools import batched

from mnemosyne.access_policy import evidence_expiry_deadline, valid_citations
from mnemosyne.models import parse_dt
from mnemosyne.retrieval import _citation_page, _dialogue_row, _evidence_sources_readable, classify_scoped_evidence


_SCOPE_KEYS = ("entity_scope", "project_id", "workspace_id", "workspace", "project_root")
_NEUTRAL = re.compile(r"^(?:please\s+)?(?:continue|go on|carry on|proceed|keep going|okay|ok|thanks|thank you)[.!\s]*$", re.I)


def source_entity_scope(source) -> dict:
    """Use recorded scope, never current process settings or a transcript path."""
    metadata = source.metadata if hasattr(source, "metadata") else source.get("metadata", {})
    for key in _SCOPE_KEYS:
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return {key: value.strip()}
    return {}


def focus_turn(rows, source, scope, *, newest_first=False):
    """A neutral local turn blocks a switch to another session, even on its own."""
    best, selected = (), None
    for row in rows:
        local = row.get("session_id") == source.session_id
        if (not local and not scope or row.get("cid") == source.cid or row.get("user_id") != source.user_id
                or row.get("tenant_id", source.tenant_id) != source.tenant_id
                or row.get("actor") != "user" or row.get("branch", "main") != source.branch
                or source_entity_scope(row) != scope):
            continue
        at = parse_dt(row.get("created_at"))
        if at is None or at >= source.created_at:
            continue
        substantive = not _NEUTRAL.fullmatch(row.get("content", "").strip())
        if newest_first and substantive:  # One session, or no local turn in the selected scope.
            return row
        key = local, substantive, at, row["cid"]
        if key > best:
            best, selected = key, row
    return selected


def _identity_candidates(engine, source, rows, read_context):
    """Require a citation for every quoted span, and a span for every citation."""
    for row in rows:
        meta = row.get("calibration", {})
        # Rows naming no entity add nothing below; skip them before their evidence reads.
        if row.get("predicate") != "entity_alias" and not meta.get("entity_mentions"):
            continue
        if (row.get("user_id") != source.user_id
                or row.get("status") not in {"active", "superseded"}
                or meta.get("epistemic_class") != "direct_user"
                or meta.get("reprojection_pending") or meta.get("temporal_context") == "historical"):
            continue
        end = parse_dt(row.get("valid_to"))
        if end is not None and end <= source.created_at:
            continue
        cids = row.get("source_evidence_cids", [])
        if not cids or not valid_citations(cids) or len(cids) > 32 or source.cid in cids:
            continue
        items = meta.get("source_spans")
        if (not isinstance(items, (list, tuple))
                or not all(isinstance(span, dict) and isinstance(span.get("cid"), str) for span in items)
                or {item["cid"] for item in items} != set(cids)):
            continue
        if classify_scoped_evidence(row, tenant_id=source.tenant_id, branch=source.branch, filt=read_context,
                                    policy=engine.policy, allow_redacted=False)[0]:
            yield row


def _readable_identities(engine, source, rows, read_context):
    candidates = _identity_candidates(engine, source, rows, read_context)
    for group in batched(candidates, 64):
        page = _citation_page(engine, source.tenant_id, source.branch,
                              (row["source_evidence_cids"] for row in group), dialogue=True)
        for row in group:
            # Validate the same versions used below, even for a mutable custom reader.
            sources = {cid: _dialogue_row(page, source.tenant_id, cid, source.branch)
                       for cid in row["source_evidence_cids"]}
            if all(sources.values()) and _evidence_sources_readable(
                page, [(cid, item, False) for cid, item in sources.items()],
                tenant_id=source.tenant_id, branch=source.branch, filt=read_context, policy=engine.policy,
            ):
                yield row, sources


def build_entity_context(engine, source, snapshot, *, eligible) -> dict:
    from mnemosyne.semantic_memory import SourceSpan, _REFERENCE

    scope = source_entity_scope(source)
    context = {"entities": {}, "aliases": {}, "roles": {}, "dependencies": {}, "policies": {},
               "trust_tiers": {}, "sensitivities": {}, "focus": [], "focus_dependencies": {}, "focus_policies": {},
               "focus_trust_tiers": {}, "focus_sensitivities": {}, "ambiguous_names": [], "scope": scope,
               "kinds": {}}
    read_context = {"tenant_id": source.tenant_id, "user_id": source.user_id, "principal": source.user_id}
    records = []
    for row, sources in _readable_identities(engine, source, snapshot["assertions"], read_context):
        spans, policies = [], [row.get("access_policy", {})]
        for item in row["calibration"]["source_spans"]:
            dependency = sources[item["cid"]]
            if (dependency.user_id != source.user_id or not eligible(dependency)
                    or dependency.created_at >= source.created_at or source_entity_scope(dependency) != scope
                    or type(item.get("start")) is not int or type(item.get("end")) is not int
                    or not 0 <= item["start"] < item["end"] <= len(dependency.content)
                    or dependency.content[item["start"]:item["end"]] != item.get("quote")):
                spans = []
                break
            spans.append(SourceSpan(item["cid"], item["start"], item["end"], item["quote"]))
            policies.append(dependency.access_policy)
            deadline = evidence_expiry_deadline(dependency.access_policy, dependency.metadata)
            if deadline is not None:
                policies.append({"expires_at": deadline.isoformat()})
        if spans:
            records.append((sources[spans[0].cid].created_at, row["id"], row, spans, policies))
    # Prefer explicit introductions to dependent attribute statements. Each
    # name's identity needs its own original evidence, not an ever-growing
    # chain of every intervening attribute.
    records.sort(key=lambda item: (item[0], item[1]))
    alias_rows = []
    for _, _, row, spans, policies in records:
        meta = row["calibration"]
        if row["predicate"] == "entity_alias":
            alias_rows.append((row, spans, policies))
            continue
        for name in meta.get("entity_mentions", []):
            if not isinstance(name, str) or not name or name in {"user", "I", "We"}:
                continue
            introduction = row["subject"] == "user" and row["object"] == name and meta.get("entity_kind")
            animate = meta.get("entity_kind") in {"person", "pet"}
            if (introduction and context["kinds"].get(name) and name not in context["ambiguous_names"]
                    and animate != (context["kinds"][name] in {"person", "pet"})):
                context["ambiguous_names"].append(name)  # A person and a server never share identity.
            # The latest preceding introduction is the identity proof, so one
            # homonym's erasure or custody never reaches another's facts.
            if name not in context["entities"] or introduction:
                context["entities"][name] = spans[0]
                context["dependencies"][name] = spans
                context["policies"][name] = policies
                context["trust_tiers"][name] = row.get("trust_tier", 1)
                context["sensitivities"][name] = row.get("sensitivity", 0)
                context["aliases"][name] = name
            if row["subject"] == "user" and row["object"] == name:
                if meta.get("entity_kind"):
                    context["kinds"][name] = meta["entity_kind"]
                role = (row.get("scope", {}).get("relation") or row.get("scope", {}).get("species")
                        or row["predicate"].removeprefix("has_").replace("_", " "))
                context["roles"].setdefault(role, set()).add(name)
    # Alias evidence is independently retained and checked. A shared spelling
    # never silently unifies two entities.
    for row, spans, policies in alias_rows:
        canonical, alias = row["subject"], row["object"]
        if canonical not in context["entities"]:
            continue
        existing = context["aliases"].get(alias)
        if existing is not None and existing != canonical:
            context["ambiguous_names"].append(alias)
            context["aliases"].pop(alias, None)
            continue
        if alias in context["ambiguous_names"]:
            continue
        context["aliases"][alias] = canonical
        context["entities"][alias] = spans[0]
        context["dependencies"][alias] = list(dict.fromkeys([*context["dependencies"][canonical], *spans]))
        context["policies"][alias] = [*context["policies"][canonical], *policies]
        context["trust_tiers"][alias] = max(context["trust_tiers"][canonical], row.get("trust_tier", 1))
        context["sensitivities"][alias] = max(context["sensitivities"][canonical], row.get("sensitivity", 0))
    context["roles"] = {role: sorted(names) for role, names in context["roles"].items()}

    if not context["entities"]:
        return context
    row = focus_turn(snapshot["evidence"], source, scope)
    if row is None or _NEUTRAL.fullmatch(row.get("content", "").strip()):
        return context
    recent = [(item, spans, policies) for _, _, item, spans, policies in records if spans[0].cid == row["cid"]]
    context["focus"] = sorted({context["aliases"].get(name, name) for assertion, _, _ in recent
                               for name in assertion["calibration"].get("entity_mentions", [])
                               if isinstance(name, str) and name in context["entities"]
                               and name not in context["ambiguous_names"]})
    for assertion, spans, policies in recent:
        meta = assertion["calibration"]
        # A pronoun bridge carries its prior focus proof forward without
        # requiring every intervening attribute statement forever.
        if _REFERENCE.match(meta.get("source_quote", "")):
            proof = [span for span in spans if span.to_dict() in meta.get("antecedent_spans", [])]
            proof = proof or spans
        else:
            proof = spans
        for name in meta.get("entity_mentions", []):
            canonical = context["aliases"].get(name, name)
            if canonical not in context["focus"]:
                continue
            context["focus_dependencies"][canonical] = list(dict.fromkeys([
                *context["dependencies"].get(canonical, []), *proof]))
            context["focus_policies"][canonical] = [*context["policies"].get(canonical, []), *policies]
            context["focus_trust_tiers"][canonical] = assertion.get("trust_tier", 1)
            context["focus_sensitivities"][canonical] = assertion.get("sensitivity", 0)
    return context
