#!/usr/bin/env python3
"""Nightly report: facts that did not survive when a learning was replaced.

Superseding a learning hides the whole note from default search, including the
facts that were still right. For each learning superseded in the last --days, a
local model lists its facts and labels each one against the replacement:
CARRIED, RETRACTED or MISSING. The MISSING ones go into a report.

    fact_loss_report.py [--days 3] [--max 30] [--out DIR] [--dry-run]

REPORT ONLY: it reads Chroma and writes nothing but files in --out:
  <date>.md       the report (always written, also when nothing was lost)
  results.jsonl   one row per checked note, so no note is reported twice

A MISSING label is a lead, not a verdict. In the 2026-12-24 check 18 of 24 were
right, and another active learning may still hold the fact.

Environment: JUNTO_OLLAMA_URL (default http://localhost:11434), FACT_LOSS_MODEL
(default qwen3.8:27b), CHROMA_HOST / CHROMA_PORT (default localhost:8001).
"""

import argparse
import json
import os
import sys
import time
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

LABELS = ("CARRIED", "RETRACTED", "MISSING")
MAX_CHARS = 45_000      # both notes together; fits the 16K context
MAX_HOPS = 10

# These two prompts are the ones the error rate above was measured with.
EXTRACT = """List the distinct factual claims in the NOTE that a future reader could act on: behaviours, causes, rules, file paths, commands, values, decisions. One short self-contained sentence each. Merge restatements of the same claim. Skip meta text (who recorded it, ids, dates of recording, related links). At most 12, most important first."""
JUDGE = """An OLD note was replaced by a NEW note. For each numbered FACT from the OLD note, choose one label:
CARRIED: the NEW note states it, or states something that clearly implies it.
RETRACTED: the NEW note or the REASON says this fact is wrong, outdated, resolved or changed, or gives a different value for it.
MISSING: neither the NEW note nor the REASON says anything that carries or retracts it.
Judge only from the text given. Return one label per fact, in order."""


def load_docs():
    """{doc_id: {"text", "meta", "collection"}} for every project and shared doc."""
    import chromadb
    client = chromadb.HttpClient(host=os.environ.get("CHROMA_HOST", "localhost"),
                                 port=int(os.environ.get("CHROMA_PORT", "8001")))
    docs = {}
    for c in client.list_collections():
        if not c.name.startswith(("proj_", "shared_")):
            continue
        off = 0
        while True:
            got = c.get(limit=2000, offset=off, include=["metadatas", "documents"])
            if not got["ids"]:
                break
            for i, meta, text in zip(got["ids"], got["metadatas"], got["documents"]):
                docs[i] = {"text": text or "", "meta": meta or {}, "collection": c.name}
            off += len(got["ids"])
    return docs


def _ts(value):
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def current_replacement(docs, doc_id):
    """Follow superseded_by to the newest note. None if a link is broken."""
    seen, cur = {doc_id}, doc_id
    for _ in range(MAX_HOPS):
        nxt = docs[cur]["meta"].get("superseded_by")
        if docs[cur]["meta"].get("status") != "superseded" or not nxt:
            return cur if cur != doc_id else None
        if nxt not in docs or nxt in seen:
            return None
        seen.add(nxt)
        cur = nxt
    return None


def select(docs, done, now, days, limit):
    """(pairs to check oldest first, ids with no usable replacement, ids left for next run)."""
    since, pairs, broken = now - timedelta(days=days), [], []
    for i, d in docs.items():
        m = d["meta"]
        if not i.startswith("learning_") or m.get("status") != "superseded" or i in done:
            continue
        t = _ts(m.get("updated"))
        if not t or t < since or not m.get("superseded_by"):
            continue
        new = current_replacement(docs, i)
        if new:
            pairs.append((t, i, new))
        else:
            broken.append(i)
    pairs = [(i, new) for _, i, new in sorted(pairs)]
    return pairs[:limit], sorted(broken), [i for i, _ in pairs[limit:]]


def ask(system, user, schema, max_tokens):
    body = {"model": os.environ.get("FACT_LOSS_MODEL", "qwen3.8:27b"), "stream": False, "think": False,
            "format": schema,
            "options": {"temperature": 0, "num_predict": max_tokens,
                        # Two fixed sizes: any other num_ctx makes Ollama reload the model.
                        "num_ctx": 8192 if len(user) < 20_000 else 16384},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    req = urllib.request.Request(
        os.environ.get("JUNTO_OLLAMA_URL", "http://localhost:11434").rstrip("/") + "/api/chat",
        json.dumps(body).encode(), {"Content-Type": "application/json", "X-Infer-App": "junto"})
    with urllib.request.urlopen(req, timeout=120) as r:
        got = json.loads(r.read())
    if got.get("done_reason") == "length":
        raise ValueError("model output was cut off")
    return json.loads(got["message"]["content"])


def check(old, new, ask=ask):
    """[(fact, label)] for one replaced note."""
    if len(old["text"]) + len(new["text"]) > MAX_CHARS:
        raise ValueError(f"notes too long to compare (over {MAX_CHARS} characters)")
    facts = ask(EXTRACT, "NOTE:\n" + old["text"],
                {"type": "object", "required": ["facts"], "properties": {
                    "facts": {"type": "array", "maxItems": 12, "items": {"type": "string"}}}}, 900)["facts"]
    if not facts:
        return []
    user = ("NEW NOTE:\n" + new["text"] + "\n\nREASON GIVEN FOR REPLACING THE OLD NOTE:\n"
            + (old["meta"].get("status_change_reason") or "(none)") + "\n\nFACTS FROM THE OLD NOTE:\n"
            + "\n".join(f"{n}. {f}" for n, f in enumerate(facts, 1)))
    labels = ask(JUDGE, user, {"type": "object", "required": ["labels"], "properties": {
        "labels": {"type": "array", "minItems": len(facts), "maxItems": len(facts),
                   "items": {"enum": list(LABELS)}}}}, 200)["labels"]
    if len(labels) != len(facts) or not set(labels) <= set(LABELS):
        raise ValueError("model returned the wrong labels")
    return list(zip(facts, labels))


def render(day, rows, errors, broken, waiting):
    count = Counter(label for r in rows for _, label in r["facts"])
    lost = [r for r in rows if any(label == "MISSING" for _, label in r["facts"])]
    out = [f"# Facts lost when learnings were replaced: {day}", "",
           f"Checked {len(rows)} replaced learnings, {sum(count.values())} facts: {count['CARRIED']} carried, "
           f"{count['RETRACTED']} retracted, {count['MISSING']} missing from the replacement.",
           "Labels come from a local model, which was right on about 3 of 4 MISSING labels when checked. "
           "Another active learning may still hold the fact."]
    for r in lost:
        out += ["", f"## {r['old']} -> {r['new']} ({r['collection']})", f"Old title: {r['title']}"]
        out += [f"- {fact}" for fact, label in r["facts"] if label == "MISSING"]
    if errors:
        out += ["", "## Could not check (retried on the next run)"] + [f"- {i}: {e}" for i, e in errors]
    if broken:
        out += ["", "## Replacement not found"] + [f"- {i}" for i in broken]
    if waiting:
        out += ["", f"## Over the limit, left for the next run: {len(waiting)}"]
    return "\n".join(out) + "\n", count["MISSING"]


def main(argv=None, docs=None, ask=ask, now=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=float, default=3, help="look back this far (default 3, so a missed night is caught up)")
    ap.add_argument("--max", type=int, default=30, help="most notes to check in one run")
    ap.add_argument("--out", type=Path, default=Path.home() / "junto-logs" / "fact-loss")
    ap.add_argument("--dry-run", action="store_true", help="list the notes that would be checked")
    a = ap.parse_args(argv)
    from shared_memory.redact import redact_secrets
    now = now or datetime.now(timezone.utc)
    results = a.out / "results.jsonl"
    done = {json.loads(line)["old"] for line in results.read_text().splitlines()} if results.exists() else set()
    docs = load_docs() if docs is None else docs
    pairs, broken, waiting = select(docs, done, now, a.days, a.max)
    if a.dry_run:
        for old, new in pairs:
            print(old, "->", new)
        print(f"{len(pairs)} to check, {len(broken)} without a replacement, {len(waiting)} over the limit")
        return 0

    a.out.mkdir(parents=True, exist_ok=True)
    rows, errors = [], []
    for old, new in pairs:
        start = time.time()
        try:
            facts = [(redact_secrets(f)[0], label) for f, label in check(docs[old], docs[new], ask)]
        except Exception as e:  # one bad note must not lose the rest; it stays undone and is retried
            errors.append((old, f"{type(e).__name__}: {e}"[:200]))
            continue
        row = {"old": old, "new": new, "collection": docs[old]["collection"],
               "title": redact_secrets(str(docs[old]["meta"].get("title") or ""))[0],
               "facts": facts, "checked_at": now.isoformat(), "seconds": round(time.time() - start, 1)}
        rows.append(row)
        with results.open("a") as f:
            f.write(json.dumps(row) + "\n")

    text, missing = render(now.date().isoformat(), rows, errors, broken, waiting)
    report = a.out / f"{now.date().isoformat()}.md"
    if report.exists():     # a second run on one day adds to the report
        text = report.read_text() + "\n" + text
    report.write_text(text)
    failed = bool(errors) and not rows
    print(f"{report}: {len(rows)} checked, {missing} facts missing, {len(errors)} errors")
    print("LEDGER " + json.dumps({"checked": len(rows), "found": missing, "deliverable": str(report),
                                  "note": f"{len(errors)} errors, {len(waiting)} left for next run"}))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
