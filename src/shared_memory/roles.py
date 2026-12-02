"""Agent roles + tech scoping (design:agent-roles-v0).

An agent is identified by project (where) + instance (who). Roles add the
KIND of work (coder, qa, marketing, ...) and tech adds the technology
(csharp, go, ...). Both are declared at memory_start_session like projects:
an open set, made real by use. They select:

    guidelines  scope "role:<name>"           (role layer; tech has none in v0)
    skills      scope.role / scope.tech
    learnings   scope "role:<name>" | "tech:<name>"  → the shared_scoped
                collection, metadata scope_key, visible only to callers
                holding that role/tech, never synced to peers (v0)

Pure helpers only (no I/O) except leak_terms(), which reads the projects row.
"""

import re
from typing import Dict, Iterable, List, Optional, Tuple

# Chroma shared bucket for role/tech-scoped records (SHARED_PREFIX + this).
SCOPED_BUCKET = "scoped"
SCOPED_COLLECTION = "shared_scoped"

SCOPE_KINDS = ("role", "tech")

# Built-in aliases. A registry-managed alias table is P2; these stop the most
# common splinters (tester/qa, c#/csharp) on day one.
ROLE_ALIASES: Dict[str, str] = {
    "tester": "qa", "test": "qa", "testing": "qa", "quality": "qa",
    "dev": "coder", "developer": "coder", "engineer": "coder",
    "programmer": "coder", "coding": "coder",
    "review": "reviewer", "arch": "architect", "architecture": "architect",
    "devops": "ops", "sre": "ops", "infra": "ops",
}
TECH_ALIASES: Dict[str, str] = {
    "c#": "csharp", "cs": "csharp", "c-sharp": "csharp",
    "golang": "go", "js": "javascript", "ts": "typescript", "py": "python",
    "node": "nodejs", "node.js": "nodejs", ".net": "dotnet",
    "mongo": "mongodb", "postgres": "postgresql",
}

# Roles that do NOT inherit the project's tech stack. Everything else does,
# including unknown roles and the no-role case (most likely a coder) — a
# missing tech layer is worse than a C# gotcha reaching a reviewer.
NON_TECHNICAL_ROLES = frozenset({
    "marketing", "support", "sales", "writer", "content", "design",
    "pm", "product", "finance", "bookkeeping", "legal",
})

_SLUG_RE = re.compile(r"[^a-z0-9.+#-]+")


def _slug(raw: str) -> str:
    s = _SLUG_RE.sub("-", (raw or "").strip().lower())
    return s.strip("-")


def normalize_names(raw: Optional[Iterable[str]], aliases: Dict[str, str]
                    ) -> Tuple[List[str], List[str]]:
    """Lowercase-slug + alias + dedupe a role/tech list (order kept).

    Returns (names, notes). Notes name each alias applied, so start_session
    can show the agent what it was resolved to.
    """
    names: List[str] = []
    notes: List[str] = []
    for item in raw or []:
        if not isinstance(item, str):
            continue
        low = item.strip().lower()
        target = aliases.get(low) or aliases.get(_slug(low)) or _slug(low)
        if not target:
            continue
        if target != _slug(low):
            notes.append(f"{item!r} -> {target!r}")
        if target not in names:
            names.append(target)
    return names, notes


def resolve_scopes(roles_arg: Optional[List[str]], tech_arg: Optional[List[str]],
                   profile: Optional[dict], project_stack: Optional[List[str]]
                   ) -> Tuple[List[str], List[str], List[str]]:
    """Resolve an agent's (roles, tech, warnings) at session start.

    roles: explicit arg > profile.roles > [].
    tech:  explicit arg > profile.tech (when not None) > project stack, the
           last only when some role is technical (or there is no role).
    """
    profile = profile or {}
    warnings: List[str] = []
    src_roles = roles_arg if roles_arg is not None else profile.get("roles")
    roles, notes = normalize_names(src_roles, ROLE_ALIASES)
    warnings += [f"role alias applied: {n}" for n in notes]

    if tech_arg is not None:
        src_tech = tech_arg
    elif profile.get("tech") is not None:
        src_tech = profile.get("tech")
    elif not roles or any(r not in NON_TECHNICAL_ROLES for r in roles):
        src_tech = project_stack or []
    else:
        src_tech = []
    tech, notes = normalize_names(src_tech, TECH_ALIASES)
    warnings += [f"tech alias applied: {n}" for n in notes]
    return roles, tech, warnings


def scope_keys(roles: Iterable[str], tech: Iterable[str]) -> List[str]:
    """The scope_key values a caller may read: role:<r> and tech:<t>."""
    return [f"role:{r}" for r in roles or []] + [f"tech:{t}" for t in tech or []]


def parse_scope(scope: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Parse a write-side scope string.

    None/"" -> (None, None) (legacy behaviour: project if given, else global).
    "project" / "global" -> (kind, None). "role:<x>" / "tech:<x>" -> (kind,
    normalized name). Raises ValueError on anything else.
    """
    if scope is None or not str(scope).strip():
        return None, None
    s = str(scope).strip()
    low = s.lower()
    if low in ("project", "global"):
        return low, None
    kind, sep, name = s.partition(":")
    kind = kind.strip().lower()
    if not sep or kind not in SCOPE_KINDS:
        raise ValueError(
            f"invalid scope {scope!r}: use 'project', 'global', 'role:<name>' "
            "or 'tech:<name>'")
    names, _ = normalize_names([name], ROLE_ALIASES if kind == "role" else TECH_ALIASES)
    if not names:
        raise ValueError(f"invalid scope {scope!r}: empty {kind} name")
    return kind, names[0]


def leak_terms(db, project: Optional[str]) -> List[str]:
    """Identifiers that should not appear in a role/tech-scoped record written
    from `project`: the project name and display name. Best-effort; [] on error.

    Deliberately narrow (agent names like 'memory' or 'coordinator' are common
    words). Customer names / hostnames are the librarian's nightly pass (P2).
    """
    if not project:
        return []
    terms = {project}
    try:
        if db is not None:
            row = db.projects.find_one({"name": project}, {"display_name": 1}) or {}
            if row.get("display_name"):
                terms.add(str(row["display_name"]))
    except Exception:
        pass
    return sorted(t for t in terms if t and len(t) >= 3)


def find_leaks(text: str, terms: Iterable[str]) -> List[str]:
    """Terms found in `text` as whole words (case-insensitive)."""
    hits = []
    for t in terms:
        variants = {t, t.replace("_", "-"), t.replace("_", " ")}
        for v in variants:
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(v)}(?![A-Za-z0-9])", text or "", re.I):
                hits.append(t)
                break
    return hits


# Keys that must never hold a secret value in a stored profile: the profile
# carries a REFERENCE (api_key_ref), never the key (design:agent-roles-v0 §2).
_SECRET_KEYS = frozenset({"api_key", "apikey", "key", "token", "secret", "password",
                          "auth_token", "anthropic_auth_token"})


def clean_profile(profile) -> Tuple[Optional[dict], Optional[str]]:
    """Validate an agent profile for storage. Returns (profile, error).

    Normalizes roles/tech like start_session does. Refuses secret-looking keys
    at any depth and Mongo-unsafe keys. Other fields are stored as given (the
    shape is shared with Apron's per-agent config and will grow).
    """
    if not isinstance(profile, dict):
        return None, "profile must be an object"

    def _walk(node, path):
        if isinstance(node, dict):
            for k, v in node.items():
                if not isinstance(k, str) or not k or "." in k or k.startswith("$"):
                    return f"invalid key {k!r} at {path or 'profile'}"
                if k.lower() in _SECRET_KEYS:
                    return (f"refusing secret-looking field {path + k!r}: store a "
                            "reference in runtime.api_key_ref, never the key")
                err = _walk(v, f"{path}{k}.")
                if err:
                    return err
        elif isinstance(node, list):
            for v in node:
                err = _walk(v, path)
                if err:
                    return err
        return None

    err = _walk(profile, "")
    if err:
        return None, err
    out = dict(profile)
    if "roles" in out:
        out["roles"], _ = normalize_names(out.get("roles") or [], ROLE_ALIASES)
    if out.get("tech") is not None:
        out["tech"], _ = normalize_names(out.get("tech") or [], TECH_ALIASES)
    return out, None
