"""memory_need: the agents' side of the needs list (interface:needs-list-v0).

Logic and authority rules live in needs.py. Nothing here can write a
by_kind="human" entry: human answers come only through needs_ui.py.
"""

import json
from typing import Any, Dict, List, Optional

from shared_memory import needs
from shared_memory.app import mcp
from shared_memory.auth import project_allowed, scoped_projects
from shared_memory.clients import get_mongo
from shared_memory.helpers import normalize_project, require_session
from shared_memory.state import active_sessions

ACTIONS = ("add", "join", "list", "get", "counts", "events_since", "update", "resubmit", "close",
           "withdraw", "fallback_taken", "record_answer", "use_approval")


@mcp.tool()
async def memory_need(
    session_id: str,
    action: str,
    id: Optional[str] = None,
    project: Optional[str] = None,
    kind: Optional[str] = None,
    title: Optional[str] = None,
    steps: Optional[str] = None,
    why: Optional[str] = None,
    options: Optional[List[Any]] = None,
    recommendation: Optional[str] = None,
    fallback: Optional[Dict[str, Any]] = None,
    deadline: Optional[str] = None,
    after: Optional[Dict[str, Any]] = None,
    group: Optional[str] = None,
    links: Optional[List[str]] = None,
    dedup_key: Optional[str] = None,
    stops_work: Optional[bool] = None,
    words: Optional[str] = None,
    option: Optional[str] = None,
    text_version: Optional[int] = None,
    state: Optional[str] = None,
    mine: bool = False,
    projects: Optional[List[str]] = None,
    cursor: Optional[str] = None,
    limit: int = 100,
) -> str:
    """
    The needs list: what agents need from the human, one list per project.
    Off by default per project. Answers reach you as a message (need_answers).

    File only what you may not or cannot do yourself, one thing per item. Make
    reversible choices yourself. No secrets: items are readable on the LAN.

    Actions:
      add            kind, title + any fields below. Same dedup_key as an open item
                     joins it. Returns `similar`: check it before filing twice.
      join           id. Become a requester too (not on approve items).
      list           project, state (open|all|waiting|held|with_agent|closed), mine
      get            id. The full item with history.
      update         id + changed fields ("" or [] or {} clears one). Cancels an unused approval.
      resubmit       id, steps. Back to the human with the next step.
      close          id. You acted on the answer.
      withdraw       id, words (why). You no longer need it.
      fallback_taken id. Once fallback.date has passed. Never for approve.
      record_answer  id, words, option. The human answered in chat. Never for approve.
      use_approval   id, text_version. Right BEFORE the irreversible step. Works once,
                     only for you, from 60 s to 72 h after the approval. `conditions` in
                     the reply bind you. If it errors, do NOT take the step.
      counts         projects (default yours). Open count and work-stopping items.
      events_since   project, cursor. Change log for hosts.

    Args:
        session_id: Your session ID
        action: See above
        id: Item id (need_...)
        project: The item's project (default: yours)
        kind: decide (pick an option) | approve (one irreversible step) | do (hands-on)
            | tell (information you lack)
        title: One plain line
        steps: What the human does: steps, link, device
        why: Why, and what it holds up
        options: For decide: [{label, detail?}]
        recommendation: What you would pick
        fallback: {text, date}: what you do if there is no answer by date
        deadline: Outside hard date (ISO)
        after: {ids?, text?}: hide the item until these items close / this is true
        group: Shared heading for related items
        links: http(s) links or Junto ids
        dedup_key: Stable key so two agents don't file the same thing
        stops_work: True only if your work is stopped until this is answered
        words: Reason, or the human's words (record_answer)
        option: The option chosen (record_answer)
        text_version: The version that was approved (use_approval)
        state: For list
        mine: For list: only items you requested
        projects: For counts
        cursor: For events_since: next_cursor from the previous call
        limit: For list and events_since
    """
    error = require_session(session_id)
    if error:
        return error
    db = get_mongo()
    if db is None:
        return json.dumps({"error": "MongoDB unavailable"})
    info = active_sessions[session_id]
    # Key order matters: this dict is compared with stored subdocuments.
    me = {"agent": info["claude_instance"], "project": normalize_project(info.get("project", ""))}
    target = normalize_project(project) if project else me["project"]
    given = {"title": title, "steps": steps, "why": why, "options": options,
             "recommendation": recommendation, "fallback": fallback, "deadline": deadline,
             "after": after, "group": group, "links": links, "stops_work": stops_work}
    raw = {k: v for k, v in given.items() if v is not None}

    try:
        if action not in ACTIONS:
            raise needs.NeedError(f"unknown action {action!r}; one of {', '.join(ACTIONS)}")
        # The MCP wrapper checks project arguments too; this also covers the default.
        for p in [target, *(projects or [])]:
            if not project_allowed(info, p):
                raise needs.NeedError(f"no access to project '{p}'")

        if action == "list":
            scope = [target] if project or not mine else scoped_projects(info)
            if scope is not None:
                scope = [normalize_project(p) for p in scope]
            out = needs.list_items(db, scope, state, me if mine else None, limit)
        elif action == "counts":
            out = {"projects": needs.counts(db, [normalize_project(p) for p in projects or [target]])}
        elif action == "events_since":
            out = needs.events_since(db, target, cursor, limit)
        elif action == "add":
            if info.get("is_principal") or me["agent"] == "unknown":
                raise needs.NeedError("this session can't receive messages, so it can't file items")
            out = needs.add(db, me, target, kind, raw, dedup_key, session_id)
        else:
            doc = needs.load(db, id)
            if doc is None or not project_allowed(info, doc["project"]):
                raise needs.NeedError(f"not found: {id}")
            if action == "get":
                out = {"item": needs.view(db, doc)}
            elif action == "join":
                if info.get("is_principal") or me["agent"] == "unknown":
                    raise needs.NeedError("this session can't receive messages, so it can't join items")
                out = {"item": needs.view(db, needs.join(db, me, id))}
            elif action == "update":
                out = needs.update(db, me, id, raw, session_id)
            elif action == "resubmit":
                out = needs.resubmit(db, me, id, raw, session_id)
            elif action == "close":
                out = needs.close(db, me, id, words, session_id)
            elif action == "withdraw":
                out = needs.withdraw(db, me, id, words, session_id)
            elif action == "fallback_taken":
                out = needs.fallback_taken(db, me, id, words, session_id)
            elif action == "record_answer":
                out = needs.record_answer(db, me, id, words, option, session_id)
            else:
                out = needs.use_approval(db, me, id, text_version)
    except needs.NeedError as e:
        return json.dumps({"error": str(e), **e.extra})
    return json.dumps(out)
