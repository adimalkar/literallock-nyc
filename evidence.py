import math

from contracts import SearchHit
from scope import admission


def _group_identity_key(g):
    return (
        g.camis,
        g.inspection_date_key,
        g.inspection_type,
        g.scope_status,
        getattr(g, "boro", None),
        tuple(g.raw_row_ids),
        getattr(g, "grade_values", None),
        getattr(g, "score_values", None),
        getattr(g, "conflicts", None),
        getattr(g, "raw_rows", None),
        g.body,
    )


def fuse(query, lexical, semantic, k=60):
    """Weighted RRF; never mix incomparable raw branch scores."""
    if isinstance(k, bool) or not isinstance(k, (int, float)) or not math.isfinite(k) or k <= 0:
        raise ValueError("RRF constant k must be a finite positive number")
    candidates = {}
    for branch, hits, weight in [("lexical", lexical, query.lexical_weight), ("semantic", semantic, query.semantic_weight)]:
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not math.isfinite(weight) or weight < 0:
            raise ValueError(f"{branch} weight must be a finite non-negative number")
        seen = set()
        for hit in hits:
            hit = SearchHit.model_validate(hit)
            if hit.group_id != hit.group.group_id or hit.rank < 1:
                raise ValueError("Invalid retrieval identity/rank")
            existing = candidates.get(hit.group_id)
            if existing is None:
                row = {"group_id": hit.group_id, "group": hit.group,
                       "fused_score": 0.0, "provenance": "initial"}
                candidates[hit.group_id] = row
            else:
                if _group_identity_key(existing["group"]) != _group_identity_key(hit.group):
                    raise ValueError(f"Conflicting metadata for group_id {hit.group_id}")
                row = existing
            if hit.group_id in seen:
                continue
            seen.add(hit.group_id)
            row[branch + "_rank"] = hit.rank
            row[branch + "_score"] = hit.score
            row["fused_score"] += weight / (k + hit.rank)
    rows = sorted(candidates.values(), key=lambda r: (-r["fused_score"], r["group_id"]))
    for row in rows:
        row["accepted"], row["reason"] = admission(query, row["group"])
    return rows


def select_bundle(candidates, max_groups=4, max_chars=24000):
    if isinstance(max_groups, bool) or not isinstance(max_groups, int) or max_groups < 0:
        raise ValueError("max_groups must be a non-negative integer")
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 0:
        raise ValueError("max_chars must be a non-negative integer")
    bundle, gaps, used = [], [], 0
    eligible = [r for r in candidates if r["accepted"]]
    if len(eligible) > max_groups:
        gaps.append("CONTEXT_EXCERPTED: matching candidate groups exceed the four-group cap")
    for row in eligible[:max_groups]:
        group = row["group"]
        remaining = max_chars - used
        if remaining <= 0:
            gaps.append("CONTEXT_EXCERPTED: text cap reached")
            break
        if len(group.body) > remaining:
            group = group.model_copy(update={"body": group.body[:remaining], "coverage": "excerpted"})
            gaps.append("CONTEXT_EXCERPTED: a source body was truncated")
        bundle.append(group)
        used += len(group.body)
    return bundle, gaps
