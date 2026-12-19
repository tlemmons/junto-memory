"""Open-conflict marking for contradicted learning pairs (SOMem proposal A,
Tom 2026-12-19, msg_a9ec9a2eb8e3).

When the claim gate labels a prior CONTRADICTS, both the new learning and the
prior get a FLAG, never a status change:

    conflict_open  = True
    conflicts_with = "<id>,<id>"   (CSV — Chroma metadata is scalar-only)

Why a flag and not the dormant "conflicted" DOC_STATUS: memory_query filters
status == "active" by default (query.py), so a status change would HIDE both
notes, and the judge's false positives would hide good knowledge. A flag keeps
both notes in default queries, carrying a warning, until someone resolves it.

Resolution (memory_change_status, any status or relation on either doc) drops
that doc's pair links on BOTH sides; a doc whose list empties gets
conflict_open = False. Open conflicts are listed with list_open_conflicts()
(single-key Chroma where — multi-key filters misbehave, learning_f6176730ad211d8d).

Everything here is best-effort: failures are logged and never fail the write.
"""

from __future__ import annotations

import logging
from typing import Dict, Iterable, List, Optional

log = logging.getLogger(__name__)

CONFLICT_OPEN = "conflict_open"
CONFLICTS_WITH = "conflicts_with"


def parse_ids(value) -> List[str]:
    if not value:
        return []
    return [p.strip() for p in str(value).split(",") if p.strip()]


def _join(ids: Iterable[str]) -> str:
    return ",".join(dict.fromkeys(i for i in ids if i))


def conflict_ids(meta: Optional[Dict]) -> List[str]:
    """Open-conflict partner ids for a doc's metadata ([] when none)."""
    if not meta or not meta.get(CONFLICT_OPEN):
        return []
    return parse_ids(meta.get(CONFLICTS_WITH))


def format_conflict_warning(meta: Optional[Dict]) -> str:
    ids = conflict_ids(meta)
    if not ids:
        return ""
    return (
        f"\n⚠️ OPEN CONFLICT: the claim classifier found this contradicts "
        f"{', '.join(ids)}. One of them is wrong or context-dependent — read "
        f"both before relying on either. Resolve with memory_change_status "
        f"(superseded_by / rejected_by / coexists_with).\n"
    )


def _with_links(meta: Dict, add: Iterable[str] = (), drop: Iterable[str] = ()) -> Dict:
    drop = set(drop)
    ids = [i for i in parse_ids(meta.get(CONFLICTS_WITH)) if i not in drop]
    ids += [i for i in add if i not in ids and i not in drop]
    meta = dict(meta)
    meta[CONFLICTS_WITH] = _join(ids)
    meta[CONFLICT_OPEN] = bool(ids)
    return meta


async def mark_conflicts(collection, new_id: str, prior_ids: List[str], now: str) -> List[str]:
    """Flag new_id and each prior as an open conflict pair. Returns the ids
    actually written (empty on any failure)."""
    prior_ids = [p for p in prior_ids if p and p != new_id]
    if not prior_ids:
        return []
    try:
        ids = [new_id] + prior_ids
        got = await collection.get(ids=ids, include=["metadatas"])
        metas = dict(zip(got.get("ids") or [], got.get("metadatas") or []))
        if new_id not in metas:
            return []
        live_priors = [p for p in prior_ids if p in metas]
        if not live_priors:
            return []
        upd_ids, upd_metas = [], []
        for doc_id in [new_id] + live_priors:
            partners = live_priors if doc_id == new_id else [new_id]
            m = _with_links(metas[doc_id] or {}, add=partners)
            m["conflict_marked_at"] = now
            upd_ids.append(doc_id)
            upd_metas.append(m)
        await collection.update(ids=upd_ids, metadatas=upd_metas)
        return upd_ids
    except Exception as e:  # noqa: BLE001 - advisory
        log.warning("conflicts: mark failed for %s: %s", new_id, e)
        return []


async def resolve_conflicts(collection, doc_id: str, meta: Dict,
                            only: Optional[List[str]] = None) -> tuple[Dict, List[str]]:
    """Close doc_id's open conflicts (all, or just those in `only`).

    Returns (doc_id's updated meta — the caller writes it, partner ids
    closed). Partners in the same collection are updated here; a partner
    that cannot be fetched is skipped (its link stays — the listing shows it
    as dangling and the next resolve clears it)."""
    current = parse_ids(meta.get(CONFLICTS_WITH))
    closing = [i for i in current if only is None or i in only]
    if not closing:
        return meta, []
    new_meta = _with_links(meta, drop=closing)
    try:
        got = await collection.get(ids=closing, include=["metadatas"])
        ids = got.get("ids") or []
        metas = got.get("metadatas") or []
        if ids:
            await collection.update(
                ids=list(ids),
                metadatas=[_with_links(m or {}, drop=[doc_id]) for m in metas],
            )
    except Exception as e:  # noqa: BLE001 - advisory
        log.warning("conflicts: partner resolve failed for %s: %s", doc_id, e)
    return new_meta, closing


async def list_open_conflicts(collection, limit: int = 200) -> List[Dict]:
    """Open conflict pairs in one collection, each pair once:
    [{"a": id, "a_title", "b": id, "b_title", "marked_at"}]."""
    got = await collection.get(where={CONFLICT_OPEN: True}, include=["metadatas"], limit=limit)
    ids = got.get("ids") or []
    metas = dict(zip(ids, got.get("metadatas") or []))
    pairs, seen = [], set()
    for doc_id in ids:
        m = metas[doc_id] or {}
        for other in parse_ids(m.get(CONFLICTS_WITH)):
            key = tuple(sorted((doc_id, other)))
            if key in seen:
                continue
            seen.add(key)
            om = metas.get(other) or {}
            pairs.append({
                "a": key[0],
                "a_title": (metas.get(key[0]) or {}).get("title"),
                "b": key[1],
                "b_title": (metas.get(key[1]) or {}).get("title"),
                "marked_at": m.get("conflict_marked_at") or om.get("conflict_marked_at"),
            })
    return pairs
