"""Needs list over HTTP: the human's side (interface:needs-list-v0 section 4).

GET  /admin/api/needs?project=&state=   {items (without history), projects: counts}
GET  /admin/api/needs/item?id=          one item with history
POST /admin/api/needs/answer            {id, text_version, action, option?, words?, until?}

The answer route is stricter than the other /admin writes: an owner's LOGIN
COOKIE only. A request with an Authorization header is refused even when a
valid cookie comes with it, because agents hold owner keys and an answer here
is recorded as the human's own.
"""

import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from shared_memory import needs

log = logging.getLogger(__name__)


def human_gate(request) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[int, str]]]:
    """(login, None) for a logged-in owner, else (None, (status, reason))."""
    from shared_memory import auth, ui_auth
    from shared_memory.admin_ui import OWNER_ROLES

    headers = [(k.lower(), v) for k, v in request.headers.raw]
    if auth.detect_tunnel_origin(headers):
        return None, (403, "the needs list is LAN-only")
    if any(k == b"authorization" for k, _ in headers):
        return None, (403, "answers need a human login; requests with an API key are refused")
    s = ui_auth.session_user(request)
    if not s:
        return None, (401, "not logged in")
    if not s["csrf_ok"]:
        return None, (403, "missing X-Junto-UI header")
    if s["role"] not in OWNER_ROLES:
        return None, (403, "owner role required")
    return s, None


def read_scope(request) -> Tuple[Optional[List[str]], Optional[Tuple[int, str]]]:
    """(projects the caller may read or None for all, error). Open on the LAN
    unless JUNTO_REQUIRE_KEY; then a key or login, limited to its projects."""
    from shared_memory import auth, ui_auth

    headers = [(k.lower(), v) for k, v in request.headers.raw]
    if auth.detect_tunnel_origin(headers):
        return None, (403, "the needs list is LAN-only")
    if not auth.REQUIRE_KEY:
        return None, None
    key = auth.parse_bearer_token(headers)
    who = auth.validate_api_key(key) if key else ui_auth.session_user(request)
    if not who:
        return None, (401, "no valid API key or login")
    return (list(who.get("projects") or []) or None), None


def register_needs_routes(mcp, get_mongo) -> None:
    from starlette.responses import JSONResponse

    from shared_memory.auth import check_project_access
    from shared_memory.helpers import normalize_project

    def _err(e):
        return JSONResponse({"error": e[1]}, status_code=e[0])

    def _reader(request):
        """(db, scope, error response)"""
        scope, err = read_scope(request)
        if err:
            return None, None, _err(err)
        db = get_mongo()
        if db is None:
            return None, None, _err((503, "MongoDB unavailable"))
        return db, scope, None

    @mcp.custom_route("/admin/api/needs", methods=["GET"])
    async def needs_list(request):
        db, scope, err = _reader(request)
        if err:
            return err
        project = request.query_params.get("project")
        if project and not check_project_access(scope or [], project):
            return _err((403, f"no access to project '{project}'"))
        wanted = [project] if project else scope
        projects = None if wanted is None else [normalize_project(p) for p in wanted]
        try:
            out = needs.list_items(db, projects, request.query_params.get("state"), limit=500)
            if projects is None:
                projects = sorted({*db.needs.distinct("project"),
                                   *(s for s in db.needs_config.distinct("scope") if s != needs.DEFAULT_SCOPE)})
            out["projects"] = {p: {k: v for k, v in c.items() if k != "stops_work"}
                               for p, c in needs.counts(db, projects).items()}
            return JSONResponse(out)
        except needs.NeedError as e:
            return _err((400, str(e)))

    @mcp.custom_route("/admin/api/needs/item", methods=["GET"])
    async def needs_item(request):
        db, scope, err = _reader(request)
        if err:
            return err
        doc = needs.load(db, request.query_params.get("id"))
        if doc is None or not check_project_access(scope or [], doc["project"]):
            return _err((404, "not found"))
        return JSONResponse({"item": needs.view(db, doc)})

    @mcp.custom_route("/admin/api/needs/answer", methods=["POST"])
    async def needs_answer(request):
        human, err = human_gate(request)
        if err:
            return _err(err)
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return _err((400, "body must be a JSON object"))
        db = get_mongo()
        if db is None:
            return _err((503, "MongoDB unavailable"))
        doc = needs.load(db, body.get("id"))
        if doc is None or not check_project_access(human["projects"], doc["project"]):
            return _err((404, "not found"))
        try:
            out = needs.human_answer(db, human["name"], doc["_id"], body)
        except needs.NeedError as e:
            return _err((e.status, str(e)))
        return JSONResponse(out, status_code=409 if out.get("conflict") else 200)
