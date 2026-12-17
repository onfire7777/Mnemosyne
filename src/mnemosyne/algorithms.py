# src/mnemosyne/algorithms.py
"""Engine-agnostic retrieval algorithms (blueprint §22, spec §4.0).

Single source of truth for algorithms previously duplicated across
LocalMemoryEngine and PostgresEngine. Pure functions only: no engine
state, no I/O, no policy object — tunables are parameters, though
fit_budget binds approx_tokens as its token-cost model.
Phase-1 native kernels (mnemosyne._native) mirror these signatures.
"""
from __future__ import annotations

from array import array
from collections import deque
from heapq import nlargest
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from itertools import chain
from operator import attrgetter, itemgetter, mul
import math

from mnemosyne import text
from mnemosyne.models import Hit, snapshot_value
from mnemosyne.text import approx_tokens, cosine

_MMR_NORMALIZED_MODE: ContextVar[bool] = ContextVar("_MMR_NORMALIZED_MODE", default=False)


def mmr_uses_query() -> bool:
    """Provider scores already supply relevance in normalized mode."""
    return not _MMR_NORMALIZED_MODE.get()


@contextmanager
def normalized_mmr_context(enabled: bool = True):
    """Enable normalized hit-score MMR with Jaccard fallback within the current call scope."""
    token = _MMR_NORMALIZED_MODE.set(bool(enabled))
    try:
        yield
    finally:
        _MMR_NORMALIZED_MODE.reset(token)


hit_identity = attrgetter("tenant_id", "branch", "kind", "id")


def interleave_hits(groups, k, *, tail=()):
    """Take one per active group per round, skipping repeats without losing later rows."""
    active = deque(map(iter, groups))
    seen, result = set(), []
    while active and len(result) < k:
        group = active.popleft()
        if (hit := next(group, None)) is not None:
            active.append(group)
            if (key := hit_identity(hit)) not in seen:
                seen.add(key)
                result.append(hit)
    for hit in tail:
        if len(result) >= k:
            break
        if (key := hit_identity(hit)) not in seen:
            seen.add(key)
            result.append(hit)
    return result


def _fused_hits(lists, selected, annotate, *, interleaved=False):
    """Copy the winners only. Keep every contributing channel, even when its score is missing."""
    winners = {hit_identity(h): {} for h, _ in selected}
    ids = {h.id for h, _ in selected}
    for ranked in lists:
        for h in ranked:
            if h.id not in ids or (channels := winners.get(hit_identity(h))) is None:
                continue
            previous = channels.setdefault(h.channel, None)
            if annotate and math.isfinite(h.score) and (previous is None or h.score > previous):
                channels[h.channel] = h.score
    result = []
    for hit, score in selected:
        values = winners[hit_identity(hit)]
        names = sorted(values)
        metadata = snapshot_value(hit.metadata)
        if interleaved:
            metadata["score_scale"] = "reciprocal_rank"
        if annotate:
            metadata["channels"] = names
            metadata["channel_scores"] = {key: values[key] for key in names if values[key] is not None}
        result.append(hit.with_metadata(metadata, score=score, channel="+".join(names)))
    return result


def rrf_fuse(
    ranked_lists: list[list[Hit]],
    k: int,
    *,
    rrf_k: float,
    annotate_channel_scores: bool = False,
    channel_weights: Mapping[str, float] | None = None,
) -> list[Hit]:
    """Sum weighted reciprocal ranks, counting a scoped hit once per input list."""
    if k <= 0 or not ranked_lists:
        return []
    if not math.isfinite(rrf_k) or rrf_k < 0:
        raise ValueError("rrf_k must be finite and nonnegative")
    if channel_weights:
        from mnemosyne.experience.receipts import ROUTE_OF_CHANNEL
        if any(not math.isfinite(w) or w < 0 for w in channel_weights.values()):
            raise ValueError("channel weights must be finite and nonnegative")
        # Learned tables sum to 1. An unseen route gets the mean, not a raw 1.0.
        neutral = sum(channel_weights.values()) / len(channel_weights)
    rows = {}
    for group, ranked in enumerate(ranked_lists):
        for rank, hit in enumerate(ranked, start=1):
            key = hit_identity(hit)
            prior = rows.get(key)
            if prior and prior[2] == group:
                continue
            weight = 1.0
            if channel_weights:
                weight = channel_weights.get(ROUTE_OF_CHANNEL.get(hit.channel, hit.channel), neutral)
            score = (prior[1] if prior else 0.0) + weight / (rrf_k + rank)
            rows[key] = hit, score, group
    # Both selections keep the insertion order of equal scores.
    best = (nlargest(k, rows.values(), key=itemgetter(1)) if k * 8 < len(rows)
            else sorted(rows.values(), key=itemgetter(1), reverse=True)[:k])
    return _fused_hits(ranked_lists, [(h, s) for h, s, _ in best], annotate_channel_scores)


def interleave_fusion(
    ranked_lists: Sequence[Sequence[Hit]],
    k: int,
    *,
    annotate_channel_scores: bool = False,
) -> list[Hit]:
    """Balanced round-robin interleaving across channel hit lists.

    Protects channel-exclusive rank-1 hits (such as semantic near-twins)
    from multi-channel sum starvation under RRF.
    """
    if k <= 0 or not ranked_lists:
        return []

    chosen = interleave_hits(ranked_lists, k)
    return _fused_hits(ranked_lists, [(hit, 1.0 / rank) for rank, hit in enumerate(chosen, 1)],
                       annotate_channel_scores, interleaved=True)


def u_curve_order(hits: list[Hit]) -> list[Hit]:
    """U-curve reorder: strongest hits at the ends, weakest in the middle.

    Even-indexed hits fill the front in order; odd-indexed hits are pushed
    to the back in reverse, countering LLM lost-in-the-middle attention.
    """
    front = hits[::2]
    front.extend(reversed(hits[1::2]))
    return front


def fit_budget(hits: list[Hit], budget: int) -> tuple[list[Hit], int]:
    """Greedy token-budget packing preserving hit order.

    Skips (rather than stops at) any hit whose ``approx_tokens`` cost would
    exceed the remaining budget; returns the kept hits and tokens used.
    """
    kept: list[Hit] = []
    used = 0
    for hit in hits:
        cost = approx_tokens(hit.text)
        if used + cost > budget:
            continue
        kept.append(hit)
        used += cost
    return kept, used


def _mmr_dotter(query, finite):
    """Prepare just the query or most recent selection. Preserve dot-product order."""
    if finite and isinstance(query, (list, tuple)) and query.count(0.0) > len(query) * 0.75:
        # Omitting zero products preserves compensated sums for finite vectors.
        # Truncate at the shorter operand just as zip does for the dense case.
        entries = [(i, x) for i, x in enumerate(query) if x]

        def sparse(row):
            n = len(row)
            return sum(x * row[i] for i, x in entries if i < n)

        return sparse
    return lambda row: sum(map(mul, query, row))


def _mmr_order(hits, k, relevance, compare_to, weight, *, include_base):
    """Each new selection contributes at most one new similarity per remaining row."""
    penalties = [None] * len(hits)
    remaining = list(range(len(hits)))
    selected = []
    while remaining and len(selected) < k:
        best, best_score = None, float("-inf")
        compare = compare_to(selected[-1]) if selected else None
        for i in remaining:
            penalty = penalties[i]
            if compare is not None:
                value = compare(i)
                # First value wins ties, even for negative similarities or NaN.
                if value is not None and (penalty is None or value > penalty):
                    penalty = penalties[i] = value
            score = weight * relevance[i] - (1.0 - weight) * (penalty if penalty is not None else 0.0)
            if include_base:
                score += hits[i].score
            if score > best_score:
                best, best_score = i, score
        if best is None:
            break
        selected.append(best)
        remaining.remove(best)
    return [hits[i] for i in selected]


def mmr_from_vectors(
    hits: list[Hit], k: int, query_vec: Sequence[float], vectors: Sequence[Sequence[float] | None],
    mmr_lambda: float, normalized: bool | None = None,
) -> list[Hit]:
    """Choose from already authorized vectors without repeating a provider call."""
    if k <= 0 or not hits:
        return []
    if len(vectors) != len(hits):
        raise ValueError("Expected a vector or None for each hit")
    if normalized is None:
        normalized = _MMR_NORMALIZED_MODE.get()
    if normalized:
        return _mmr_select_normalized(hits, k, vectors, mmr_lambda)
    if text.NATIVE is not None:
        indices = text.NATIVE.mmr_select_indices(
            [hit.score for hit in hits], vectors, query_vec, k, mmr_lambda
        )
        return [hits[i] for i in indices]
    # A dense dot product preserves IEEE behavior for products such as 0 * NaN.
    finite = all(map(math.isfinite, query_vec)) and all(
        all(map(math.isfinite, row)) for row in vectors if row is not None
    )
    dot = _mmr_dotter(query_vec, finite)
    relevance = [dot(row) if row is not None else 0.0 for row in vectors]

    def compare_to(j):
        if vectors[j] is None:
            return None
        similarity = _mmr_dotter(vectors[j], finite)
        return lambda i: similarity(vectors[i]) if vectors[i] is not None else None

    return _mmr_order(hits, k, relevance, compare_to, mmr_lambda, include_base=True)


def _is_finite_vector(vec: Sequence[float] | None) -> bool:
    if not vec:
        return False
    plain = getattr(text.NATIVE, "plain_floats", None)
    if plain and type(vec) is tuple:
        vec = list(vec)
    if plain and type(vec) is list and plain(vec):
        return text.finite_vector(vec)
    try:
        return all(isinstance(v, (int, float)) and math.isfinite(v) for v in vec)
    except OverflowError:
        return False


def _mmr_select_normalized(hits, k, vectors, mmr_lambda):
    """Use normalized relevance and token overlap when vectors are missing or incompatible."""
    relevance = []
    for hit in hits:
        try:
            score = float(hit.score)
        except OverflowError:
            score = 0.0
        relevance.append(score if score > 0 and math.isfinite(score) else 0.0)
    if peak := max(relevance, default=0.0):
        relevance = [score / peak for score in relevance]
    plain_kernel = getattr(text.NATIVE, "mmr_plain_indices", None)
    if plain_kernel and type(vectors) is list:
        chosen = plain_kernel(relevance, vectors, k, mmr_lambda)
        if chosen is not None:
            return [hits[i] for i in chosen]
    valid_vecs = [vec if _is_finite_vector(vec) else None for vec in vectors]
    kernel = getattr(text.NATIVE, "mmr_normalized_indices", None)
    if kernel and (first := valid_vecs[0]) and all(v and len(v) == len(first) for v in valid_vecs):
        return [hits[i] for i in kernel(relevance, valid_vecs, k, mmr_lambda)]
    token_sets: dict[int, set[str]] = {}

    def _tokens_for(idx: int) -> set[str]:
        toks = token_sets.get(idx)
        if toks is None:
            toks = set(text.tokenize(hits[idx].text))
            token_sets[idx] = toks
        return toks

    def compare_to(j):
        vj = valid_vecs[j]

        def similarity(i):
            vi = valid_vecs[i]
            if vi is not None and vj is not None and len(vi) == len(vj):
                return max(0.0, min(1.0, float(cosine(vi, vj))))
            ti, tj = _tokens_for(i), _tokens_for(j)
            shared = len(ti & tj)
            return shared / (len(ti) + len(tj) - shared) if shared else 0.0

        return similarity

    return _mmr_order(hits, k, relevance, compare_to, mmr_lambda, include_base=False)


def mmr_select(
    hits: list[Hit],
    k: int,
    *,
    query_vec: list[float],
    embed_hit: Callable[[Hit], list[float] | None],
    mmr_lambda: float,
    embed_once: bool = False,
    normalized_relevance: bool | None = None,
) -> list[Hit]:
    """Maximal-marginal-relevance selection (spec §4.1 kernel ABI).

    Objective per candidate: ``mmr_lambda * relevance - (1 - mmr_lambda) *
    max_similarity + hit.score``. A missing vector (``embed_hit`` returns
    ``None``) means relevance 0.0 AND no diversity penalty; the strict ``>``
    argmax gives first-wins tie-breaking on input order.

    When ``normalized_relevance=True`` (or active via :func:`normalized_mmr_context`),
    uses normalized ``hit.score`` for relevance and token-Jaccard fallback
    similarity whenever either candidate lacks a stored vector.

    Local and SQLite precompute authorized vectors and batch public misses.
    PostgreSQL defaults to hashing and can opt into stored vectors. The pure
    reference loop supports stateful callbacks and deliberately repeats them.
    The native fast path instead materializes ``embed_hit`` exactly once per
    hit and delegates to the byte-parity-proven ``mmr_select_indices`` kernel.
    """
    if k <= 0 or not hits:
        return []
    normalized = _MMR_NORMALIZED_MODE.get() if normalized_relevance is None else normalized_relevance
    if normalized or embed_once or text.NATIVE is not None:
        return mmr_from_vectors(hits, k, query_vec, [embed_hit(hit) for hit in hits], mmr_lambda, normalized)
    selected: list[Hit] = []
    remaining = list(hits)
    while remaining and len(selected) < k:
        best: Hit | None = None
        best_score = float("-inf")
        for hit in remaining:
            hit_vec = embed_hit(hit)
            relevance = cosine(query_vec, hit_vec) if hit_vec is not None else 0.0
            diversity_penalty = 0.0
            if selected and hit_vec is not None:
                selected_vectors = [
                    selected_vec
                    for item in selected
                    if (selected_vec := embed_hit(item)) is not None
                ]
                if selected_vectors:
                    diversity_penalty = max(cosine(hit_vec, selected_vec) for selected_vec in selected_vectors)
            score = mmr_lambda * relevance - (1.0 - mmr_lambda) * diversity_penalty
            score += hit.score
            if score > best_score:
                best = hit
                best_score = score
        if best is None:
            break
        selected.append(best)
        remaining.remove(best)
    return selected


def _ppr_power_iteration_pure(
    adjacency: Mapping[str, Collection[str]],
    matches_seed: Callable[[str], bool],
    *,
    iterations: int,
    damping: float,
    teleport: float,
) -> dict[str, float]:
    """THE pure oracle for ``ppr_power_iteration`` — the former inline body,
    unchanged, kept directly callable so the parity suite and the pure
    baseline bench never route through dispatch (same convention as the
    ``_*_pure`` bodies in ``mnemosyne.text``)."""
    ranks = {node: (1.0 if matches_seed(node) else 0.0) for node in adjacency}
    for _ in range(iterations):
        next_ranks = {node: teleport * (1.0 if matches_seed(node) else 0.0) for node in ranks}
        for node, neighbors in adjacency.items():
            if not neighbors:
                continue
            share = damping * ranks.get(node, 0.0) / len(neighbors)
            for neighbor in neighbors:
                next_ranks[neighbor] = next_ranks.get(neighbor, 0.0) + share
        ranks = next_ranks
    return ranks


def _ppr_power_iteration_closed(
    adjacency: Mapping[str, Collection[str]],
    matches_seed: Callable[[str], bool],
    *,
    iterations: int,
    damping: float,
    teleport: float,
) -> dict[str, float]:
    """Bit-identical to ``_ppr_power_iteration_pure`` for a CLOSED adjacency.

    Closed: every neighbour is itself a key (both shipped engines add every edge in both
    directions), so the pure loop's dicts always hold exactly the adjacency keys, in
    adjacency order. A node whose rank is 0.0 then adds ``damping * 0.0 / n == 0.0`` to each
    neighbour, and ``x + 0.0 == x`` for every non-negative x the loop produces, so skipping
    it changes no value and no key order. Only ranked nodes are visited, still in adjacency
    order and with each node's own neighbour collection, so every float addition happens in
    the pure sequence. ``matches_seed`` is asked once per node, as the native kernel does.
    """
    nodes = list(adjacency)
    seed_flags = [1.0 if matches_seed(node) else 0.0 for node in nodes]
    if iterations <= 0:
        return dict(zip(nodes, seed_flags))
    order = {node: slot for slot, node in enumerate(nodes)}
    seed_nodes = [node for node, flag in zip(nodes, seed_flags) if flag]
    seed_value = teleport * 1.0
    zero_value = teleport * 0.0
    ranked = dict(zip(seed_nodes, [1.0] * len(seed_nodes)))
    final: dict[str, float] = {}
    for _ in range(iterations):
        final = dict.fromkeys(seed_nodes, seed_value)
        for node in sorted(ranked, key=order.__getitem__):
            neighbors = adjacency[node]
            if not neighbors:
                continue
            share = damping * ranked[node] / len(neighbors)
            for neighbor in neighbors:
                final[neighbor] = final.get(neighbor, zero_value) + share
        ranked = {node: value for node, value in final.items() if value != 0.0}
    return {node: final.get(node, zero_value) for node in nodes}


def ppr_power_iteration(
    adjacency: Mapping[str, Collection[str]],
    matches_seed: Callable[[str], bool],
    *,
    iterations: int = 12,
    damping: float = 0.85,
    teleport: float = 0.15,
    closed: bool = False,
) -> dict[str, float]:
    """Personalized PageRank by power iteration (blueprint §22.2 deep mode).

    Constants 12/0.85/0.15 are load-bearing for parity with both shipped
    engines — do not change defaults without a cross-engine golden update.

    ``teleport`` defaults to the literal ``0.15`` rather than being derived
    as ``1.0 - damping``: in IEEE 754 doubles ``1.0 - 0.85`` is
    ``0.15000000000000002 != 0.15``, and the inline code this replaces used
    the literal — deriving it would break bit-exact parity with both engines.

    The native fast path (Wave 2, byte-parity-proven in
    tests/test_native_parity.py) hands the kernel ORDERED index structures so
    every float accumulation happens in exactly the pure loop's dict
    insertion-order sequence; it calls ``matches_seed`` exactly once per node
    (the pure loop re-asks every iteration — both shipped engines pass a pure
    set-membership predicate), mirroring how the native MMR path materializes
    ``embed_hit`` exactly once per hit.
    """
    if text.NATIVE is not None and iterations > 0:
        # iterations <= 0 stays on the canonical pure path: its result is the
        # seed dict over the adjacency keys ONLY, whereas the kernel's node
        # universe already includes out-of-adjacency neighbors.
        #
        # `nodes` = pure result key order: adjacency keys in mapping order
        # (the sources), then out-of-adjacency neighbors appended in
        # first-touch order of the edge sweep — the order the pure dict pass
        # inserts them. Neighbor slots keep each collection's own iteration
        # order (the same objects the pure loop would iterate), so the
        # kernel's summation order is bit-identical. The edge structure
        # crosses the FFI as packed LE-u64 buffers (flat slots + row lengths,
        # the dense_scan_packed strategy): boxed-int extraction measured as
        # the dominant kernel-call cost at a list-of-lists seam.
        nodes = list(adjacency)
        index = {node: slot for slot, node in enumerate(nodes)}
        values = list(adjacency.values())
        row_lens = list(map(len, values))
        try:
            # One C-level pipeline; each dict lookup reuses the key string's
            # cached hash, so this is the cheapest slot resolution available.
            flat = array("Q", map(index.__getitem__, chain.from_iterable(values)))
        except KeyError:
            # Rare shape: out-of-adjacency neighbor(s) — both shipped engines
            # add every edge in BOTH directions, so their neighbors are always
            # keys. Re-walk from the start (Collection values are re-iterable
            # containers with a stable order — the pure loop already re-walks
            # them once per iteration), appending externals in first-touch
            # order — the pure dict pass's insertion order.
            slots: list[int] = []
            for neighbors in values:
                for neighbor in neighbors:
                    slot = index.get(neighbor)
                    if slot is None:
                        slot = len(nodes)
                        index[neighbor] = slot
                        nodes.append(neighbor)
                    slots.append(slot)
            flat = array("Q", slots)
        # bool(...) preserves the pure truthiness test (`1.0 if matches_seed(
        # node) else 0.0`) for predicates returning non-bool truthy values.
        seeds = [bool(matches_seed(node)) for node in nodes]
        scores = text.NATIVE.ppr_power_iteration(
            seeds,
            flat.tobytes(),
            array("Q", row_lens).tobytes(),
            iterations,
            damping,
            teleport,
        )
        return dict(zip(nodes, scores, strict=True))
    if closed:
        # The caller guarantees every neighbour is a key (see _ppr_power_iteration_closed).
        return _ppr_power_iteration_closed(
            adjacency, matches_seed, iterations=iterations, damping=damping, teleport=teleport
        )
    return _ppr_power_iteration_pure(
        adjacency, matches_seed, iterations=iterations, damping=damping, teleport=teleport
    )
