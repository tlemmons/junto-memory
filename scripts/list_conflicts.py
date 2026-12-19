"""Open learning conflicts for the librarian (SOMem A, Tom 2026-12-19; step 4.8
of the nightly librarian prompt). Same data as memory_admin(action="list_conflicts"),
without the admin-tier gate, for headless callers.

Runs INSIDE the mcp-rag-arch container:

    docker exec -i mcp-rag-arch python - < scripts/list_conflicts.py   (cwd: junto-memory)

Read-only. Prints one JSON object: {"open_conflicts": [{a, a_title, b, b_title,
marked_at, collection}], "count": N}, oldest first, capped at 30 pairs.
"""
import asyncio
import json

from shared_memory.clients import get_chroma
from shared_memory.config import PROJECT_PREFIX, SHARED_PREFIX
from shared_memory.conflicts import list_open_conflicts


async def main():
    chroma = await get_chroma()
    out, errors = [], []
    for col in await chroma.list_collections():
        if not (col.name.startswith(PROJECT_PREFIX) or col.name.startswith(SHARED_PREFIX)):
            continue
        try:
            for pair in await list_open_conflicts(col):
                pair["collection"] = col.name
                out.append(pair)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{col.name}: {type(e).__name__}: {str(e)[:120]}")
    out.sort(key=lambda p: p.get("marked_at") or "")
    res = {"open_conflicts": out[:30], "count": len(out)}
    if errors:
        res["scan_errors"] = errors
    print(json.dumps(res, default=str))


asyncio.run(main())
