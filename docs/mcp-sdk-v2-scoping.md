# MCP Python SDK 1.30 → 2.4: scoping (2026-12-21)

Status: **scoping only**. Nothing is ported. `requirements.txt` still pins `mcp[cli]>=1.0.0,<2`.

## Why move at all
- **1.x is in maintenance mode.** The v2.0.0 release notes say 1.x "will only receive security fixes from now on". The migration guide says it "keeps receiving critical bug fixes and security patches". The last 1.x release was 1.30.0 on 2026-09-07. 2.x has shipped 2.3.0 (10-02) and 2.4.0 (12-18) since then.
- We are on 1.30.0, the newest 1.x, so we are not behind on 1.x. The gap is only the 2.x line.

## What happens with 2.4 installed today
Scratch venv (`/tmp/v2venv`, py3.12): the test suite can't even collect. `mcp.server.fastmcp` is now a stub that raises `ModuleNotFoundError` ("FastMCP was renamed to MCPServer"). That is the same failure as the 2026-08-07 boot-loop (learning_264457e22db85dd0).

## Work items, easiest first

| # | Area | Our code | v2 | Size |
|---|---|---|---|---|
| 1 | Import rename | 22 files `from mcp.server.fastmcp import Context`, `app.py` `FastMCP(...)` | `from mcp.server.mcpserver import MCPServer, Context`; host/stateless move off the constructor to `streamable_http_app(...)` | S, mechanical |
| 2 | Tool-call wrapper chain | `app.py` replaces `mcp._mcp_server.request_handlers[CallToolRequest]` and `[ListToolsRequest]` (timing, error_flag, session_alias, project_scope, readonly_gate, idle_park, intent, tool profiles) | The handler dict is gone. Use `MCPServer(middleware=[...])` with `async (ctx, call_next)`: refuse by raising `MCPError`, rewrite args via `dataclasses.replace(ctx, params=...)`. **The middleware API is marked provisional.** | M; each wrapper becomes a middleware and needs its tests ported |
| 3 | Error shape | Wrappers return `CallToolResult(isError=True)`; `error_flag` sets isError on "ERROR:" text | `MCPError` from a tool becomes a JSON-RPC error. Lowlevel exceptions no longer become `isError` results. Unhandled exceptions return -32603 | M; this is a wire change agents can see. **Needs Tom's OK** (CLAUDE.md rule 4) |
| 4 | Inbox subscriptions | `@mcp._mcp_server.subscribe_resource()` / `unsubscribe_resource()`, a capability patch forcing `resources.subscribe=True`, `send_resource_updated` | No subscribe decorators on lowlevel `Server`; use `add_request_handler("resources/subscribe", ...)`. **`resources/subscribe` is removed from the 2026-07-28 protocol** (SEP-2575). 2025-era clients still work. 2026-era clients use `subscriptions/listen` + `ctx.notify_resource_updated` | M–L; this is the junto-inbox / Apron push path |
| 5 | Custom notifications | `notifications/junto/announce`, `/task`, `/settings`, keepalive: raw `JSONRPCNotification` via `session.send_message(SessionMessage(...))` | `ServerSession` has **no `send_message`**. `send_notification` accepts only the typed union. The documented route is the Extension API (`mcp.server.extension`, SEP-3371, v2.4) | M–L; same push path, interface owners: Apron (interface:junto-task-boundary-v0, apron-junto-settings-v0) |
| 6 | Host/Origin checks | Clients arrive via LAN IP, `junto.lemmons.net` (Cloudflare), Tailscale names on the work box | `streamable_http_app()` turns DNS-rebinding protection on, allowing localhost only. Any other Host gets **421**. Configure `TransportSecuritySettings(allowed_hosts=..., allowed_origins=...)` | S, but outage-grade if missed. Needs per-install config (sage, spg) |
| 7 | HTTP session idle reaping | Long-lived subscribed sessions; our own 6h idle expiry | `streamable_http_app(session_idle_timeout=1800)` by default | S; set explicitly. Our SSE keepalive probably covers it, but this is unverified |
| 8 | Output text | Tools return dict/str | Non-string results are serialized as **compact JSON** (no indent) | S; consumers that regex the pretty text could break. Unverified whether any do |
| 9 | Clients/scripts | `contrib/*` (7 files), `/tmp/archbump/mcpc.py`, smoke tests use `streamablehttp_client` | Renamed `streamable_http_client`; it returns a 2-tuple | S |
| 10 | Deps | python:3.11-slim | 3.11+ required (OK). New deps: `opentelemetry-api`, `httpx2`; pydantic>=2.12 | S; rebuild + import smoke |

## Open questions (to answer before porting)
1. ~~Which protocol version do our clients negotiate?~~ **Answered 2026-12-21:**

   | Client | Version | Knows 2026-07-28? |
   |---|---|---|
   | Server (mcp 1.30.0) | supports 2024-11-05 … **2025-11-25** | no |
   | Claude Code 2.1.281 | binary carries both eras (`"2026-07-28"` = "modern", `server/discover`) | **yes** |
   | grok 1.0.106 | binary carries 2026-07-28 strings | **yes** (likely) |
   | Apron (TS SDK 1.32.2) | LATEST_PROTOCOL_VERSION 2025-11-25 | no |
   | junto-inbox plugin 0.0.31 (TS SDK 1.29.0) | 2025-11-25 | no |

   Live: a 90s sniff of localhost:8080 saw only `mcp-protocol-version: 2025-11-25` (62 requests), so today every client lands on 2025-11-25.
   **Consequence for item 4:** the push subscribers (Apron, junto-inbox) are 2025-era, so a v2 server must keep `resources/subscribe` via `add_request_handler`. `subscriptions/listen` is only needed if a 2026-capable client (Claude Code, grok) subscribes to inbox resources directly. That is unverified. Check it before porting; it is not a blocker. A v2 server would negotiate Claude Code and grok UP to 2026-07-28, which also changes their tool-call error/result handling (items 3, 8).
2. Can the Extension API emit our three custom notification methods on both 2025-era and 2026-era sessions?
3. Does every wrapper in the chain map onto middleware? In particular, `intent` pops `__intent_id` before argument validation, and `session_alias` renames args.

## Estimate
Several focused sessions, not one. Items 1, 6, 7, 9 and 10 are about a session. Items 2 and 3 are one to two sessions. Items 4 and 5 are the real risk: they are the push path every live agent depends on, and they need contract notes to Apron/inbox first (guideline 14). Rollout: feat/ branch → home box (one restart, keep the 1.30 image for rollback) → soak → work box via juntoTom's sync PR.

## Recommendation
Upgrade, but not rushed. 1.x still gets security fixes. Answer open question 1 first; it decides whether item 4 is "port" or "port + new protocol path".
