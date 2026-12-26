"""Archived spec versions (interface:project-scope-enforcement-v0 R8).

memory_define_spec keeps the version it replaces. Those rows used to go to
shared_context with no project, so a key scoped to one project could read
another project's old specs, and same-named specs in two projects shared an
id (learning_b1d703ed7a8b904a).

New rows live in their own collection. Its name has neither the proj_ nor the
shared_ prefix, so every generic reader (query, search, get_by_id, listings)
skips it. Only memory_get_spec(version=) and memory_list_specs
(include_versions=True) read it, always by project.

LEGACY rows are still in shared_context (LEGACY_PREFIX ids, no project key).
Which project they belong to is unknown, so scoped keys never see them.
"""

import logging
from typing import Dict, List, Optional

from shared_memory.auth import project_allowed, scoped_projects
from shared_memory.helpers import normalize_project

log = logging.getLogger(__name__)

HISTORY_COLLECTION = "spec_history"
LEGACY_PREFIX = "spec_history_"


def history_id(project: Optional[str], name: str, version: str) -> str:
    """Row id. A normalized project has no ':' in practice, so projects can't collide."""
    return f"spec_history:{normalize_project(project or '')}:{name}:{version}"


def legacy_id(name: str, version: str) -> str:
    return f"{LEGACY_PREFIX}{name.replace(':', '_')}_{version.replace('.', '_')}"


def legacy_hidden(session_info: Optional[Dict], doc_id: Optional[str]) -> bool:
    """True when doc_id is a legacy history row and the session is project-scoped."""
    return (scoped_projects(session_info) is not None
            and str(doc_id or "").startswith(LEGACY_PREFIX))


async def _collection(chroma):
    return await chroma.get_or_create_collection(name=HISTORY_COLLECTION)


async def _free_id(col, base: str, content: str) -> Optional[str]:
    """`base`, or base#2, #3... when it holds other content. None = already stored.

    A version label can be reused (define_spec accepts any version), and
    Chroma's add() silently ignores a taken id, which would lose the text.
    """
    n, rid = 1, base
    while True:
        got = await col.get(ids=[rid], include=["documents"])
        if not got["ids"]:
            return rid
        if got["documents"][0] == content:
            return None
        n += 1
        rid = f"{base}#{n}"


async def archive_version(chroma, *, project: Optional[str], name: str, version: str,
                          owner: str, content: str, archived_at: str, archived_by: str) -> None:
    """Keep a replaced spec version. Best-effort: never blocks the spec write."""
    try:
        col = await _collection(chroma)
        rid = await _free_id(col, history_id(project, name, version), content)
        if rid is None:
            return
        await col.add(
            ids=[rid],
            documents=[content],
            metadatas=[{
                "title": f"Spec History: {name} v{version}",
                "type": "spec",
                "spec_name": name,
                "spec_version": version,
                "spec_owner": owner,
                "project": normalize_project(project or ""),
                "archived_at": archived_at,
                "archived_by": archived_by,
                "status": "archived",
            }],
        )
    except Exception as e:  # noqa: BLE001
        log.warning("spec history: could not archive %s v%s: %s: %s",
                    name, version, type(e).__name__, e)


async def get_version(chroma, session_info: Optional[Dict], projects: List[str],
                      name: str, version: str) -> Optional[Dict]:
    """First archived {content, meta} for name+version in `projects` ("" = shared), in order."""
    col = await _collection(chroma)
    for project in projects:
        if not project_allowed(session_info, project):
            continue
        got = await col.get(ids=[history_id(project, name, version)],
                            include=["documents", "metadatas"])
        if got["ids"]:
            return {"content": got["documents"][0], "meta": got["metadatas"][0]}
    return None


async def get_legacy_version(shared_context, session_info: Optional[Dict],
                             name: str, version: str) -> Optional[Dict]:
    """The pre-R8 row, for unscoped sessions only."""
    lid = legacy_id(name, version)
    if legacy_hidden(session_info, lid):
        return None
    got = await shared_context.get(ids=[lid], include=["documents", "metadatas"])
    if got["ids"]:
        return {"content": got["documents"][0], "meta": got["metadatas"][0]}
    return None


async def versions_by_spec(chroma, session_info: Optional[Dict]) -> Dict[tuple, List[str]]:
    """{(project, spec_name): [versions]} for the projects this session may touch."""
    out: Dict[tuple, List[str]] = {}
    got = await (await _collection(chroma)).get(include=["metadatas"])
    for m in got.get("metadatas") or []:
        if m and m.get("spec_name") and project_allowed(session_info, m.get("project")):
            out.setdefault((m.get("project") or "", m["spec_name"]), []).append(m.get("spec_version"))
    return out


async def move_history(chroma, from_project: str, to_project: str,
                       from_name: Optional[str] = None, to_name: Optional[str] = None) -> int:
    """Re-key rows after a rename (one spec, or the whole project when from_name is None)."""
    src, dst = normalize_project(from_project), normalize_project(to_project)
    col = await _collection(chroma)
    where = {"project": src}
    if from_name is not None:
        where = {"$and": [{"project": src}, {"spec_name": from_name}]}
    got = await col.get(where=where, include=["documents", "metadatas"])
    moved = 0
    for rid, doc, meta in zip(got.get("ids") or [], got["documents"], got["metadatas"]):
        m = dict(meta)
        m["project"] = dst
        if to_name is not None:
            m["spec_name"] = to_name
            m["title"] = f"Spec History: {to_name} v{m.get('spec_version', '')}"
        base = history_id(dst, m["spec_name"], m.get("spec_version", ""))
        if rid.split("#")[0] == base:
            continue
        # The target may have history of its own under this name: keep both.
        new = await _free_id(col, base, doc)
        if new is not None:
            await col.add(ids=[new], documents=[doc], metadatas=[m])
        await col.delete(ids=[rid])
        moved += 1
    return moved
