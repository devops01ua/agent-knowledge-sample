"""acme-kb over MCP: the same functions as the CLI, as four read tools and two write tools.

    kb_search         ranked search, typed terms and filters, optional ranking by meaning
    kb_get            one record's working fields or one page's sections
    kb_list           records by type, status, repo or system
    kb_related        supersede chain, links, cited by, other open records on the same systems
    kb_propose        one new record from fields: a branch and a draft pull request (propose.py)
    kb_propose_batch  several new records and status fixes on one branch, for an audit agent

The write tools answer only a client that holds the write token (ACME_KB_MCP_WRITE_TOKEN over
HTTP; ACME_KB_MCP_WRITES=1 over stdio). The agent sends fields, never a path or a file; the
server forces author, agent, `confidence: assumed` and `status: open`, checks the schema and
caps the proposals per day (ACME_KB_PROPOSE_MAX_PER_DAY, default 10). A human merges every one.

Answers are plain `key: value` lines in the CLI format, not JSON: in our measurements indented
JSON cost a third more tool output for the same answers.

Every call writes one JSON line to stderr (stdout carries the protocol in --stdio mode) (tool, caller, parameters, paths returned, bytes,
latency), never page text. Ship it to your log store; a metric and a trace per call are a few
lines more with prometheus_client and OpenTelemetry.

Run:
    python mcp/server.py --stdio                        # one agent on this laptop
    ACME_KB_MCP_TOKEN=... python mcp/server.py --http   # a shared server, bearer token, port 8080
    ACME_KB_MCP_TOKEN=... ACME_KB_MCP_WRITE_TOKEN=... ACME_KB_GIT_TOKEN=... python mcp/server.py --http
                                                        # the same, and the write tools for the write token
The repo is the current directory or ACME_KNOWLEDGE_HOME; keep it fresh with a `git pull` loop.
Writes need a clone with an `origin` the server can push to.
"""
import argparse
import hmac
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
from acme_kb import kb, propose, read, related, search  # noqa: E402
from mcp.server.fastmcp import Context, FastMCP  # noqa: E402

ROOT = Path(os.environ.get("ACME_KNOWLEDGE_HOME") or Path.cwd()).resolve()
Kind = Literal["finding", "decision", "incident", "wiki"]
Status = Literal["open", "fixed", "accepted", "accepted-risk", "superseded", "closed"]
mcp = FastMCP("acme-kb", stateless_http=True, json_response=True)
MAX_PER_DAY = int(os.environ.get("ACME_KB_PROPOSE_MAX_PER_DAY", "10"))
MAX_BATCH = int(os.environ.get("ACME_KB_PROPOSE_MAX_BATCH", "40"))
_lock = threading.Lock()  # one proposal at a time: the git checkout and the daily count are shared
_count = {"day": "", "n": 0}


def caller(ctx):
    try:
        return ctx.request_context.request.headers.get("x-acme-kb-client", "unknown")
    except Exception:
        return "stdio"


def observed(tool, params, ctx, fn):
    t = time.monotonic()
    try:
        text, paths = fn()
        out = {"tool": tool, "caller": caller(ctx), **{k: v for k, v in params.items() if v not in (None, [], "")},
               "paths": paths[:5], "bytes": len(text.encode()), "ms": round((time.monotonic() - t) * 1000)}
        print(json.dumps(out, ensure_ascii=False), file=sys.stderr, flush=True)
        return text
    except Exception as e:
        print(json.dumps({"tool": tool, "error": f"{type(e).__name__}: {e}"[:200]}), file=sys.stderr, flush=True)
        raise


@mcp.tool()
def kb_search(terms: list[str], kind: Kind | None = None,
              status: Status | None = None, repo: str | None = None, meaning: bool = True,
              limit: int = 5, ctx: Context | None = None) -> str:
    """Search the team's knowledge repo: findings, decisions, incidents and system pages.

    terms: the words, one per item, e.g. ["gitops", "token"].
    kind / status / repo: filters. limit: 1-20 results (default 5).
    Lines after "-- not every term matched --" hold only some words. Read a result with kb_get."""
    words = [w for t in terms for w in str(t).split()]

    def run():
        note = []

        def by_meaning(text):
            try:
                return kb.retrieve(text)
            except kb.Unavailable as e:
                note.append(f"(keywords only: {e})")
                return []
        full, partial = search.ranked(ROOT, words, type=kind, status=status, in_repo=repo,
                                      meaning=by_meaning if meaning else None)
        text = search.format_ranked(full, partial, max(1, min(limit, 20)))
        return "\n".join(note + [text]), [d["rel"] for d in full + partial]
    return observed("kb_search", {"terms": words, "kind": kind, "status": status, "repo": repo}, ctx, run)


@mcp.tool()
def kb_get(ref: str, fields: list[str] | None = None, sections: list[str] | None = None,
           ctx: Context | None = None) -> str:
    """Read one record or page in part. ref: an id (F-2026-09-20-001), a path or a system name.
    fields: for a record, the fields to return (working ones by default; `body` for the text).
    sections: for a page, the headings to return; without them a page answers with its outline."""
    def run():
        try:
            d = read.get(ROOT, ref, fields=fields, sections=sections)
        except read.NotFound as e:
            return f"not found: {e}", []
        return read.format(d), [d["path"]]
    return observed("kb_get", {"ref": ref, "fields": fields, "sections": sections}, ctx, run)


@mcp.tool()
def kb_list(kind: Kind | None = None, status: Status | None = None, repo: str | None = None,
            system: str | None = None, ctx: Context | None = None) -> str:
    """List records with their summaries, e.g. every open finding about a system. Use it when a
    search finds nothing and you know the system, instead of reading an index file."""
    def run():
        docs, _ = search.ranked(ROOT, [], type=kind, status=status, in_repo=repo)
        if system:
            docs = [d for d in docs if system in search.as_list(d["rec"].meta.get("systems"))]
        return "\n".join(search.line(d) for d in docs) or "nothing matches", [d["rel"] for d in docs]
    return observed("kb_list", {"kind": kind, "status": status, "repo": repo, "system": system}, ctx, run)


@mcp.tool()
def kb_related(ref: str, limit: int = 5, ctx: Context | None = None) -> str:
    """What one record or page connects to, in one call: whether it was superseded and by what,
    what it links to, which records and pages cite it, and the other open records on the same
    systems. Use it for "is this still current", "who refers to this", "what else do we know"."""
    def run():
        try:
            d = related.related(ROOT, ref, limit=max(1, min(limit, 20)))
        except read.NotFound as e:
            return f"not found: {e}", []
        return related.format(d, get_hint='kb_get ref="ID or path"'), [d["page"]["path"]]
    return observed("kb_related", {"ref": ref, "limit": limit}, ctx, run)


def may_write(ctx):
    """The write tools answer the write token only; over stdio, ACME_KB_MCP_WRITES=1."""
    write = os.environ.get("ACME_KB_MCP_WRITE_TOKEN", "")
    try:
        got = ctx.request_context.request.headers.get("authorization", "")
    except Exception:
        return os.environ.get("ACME_KB_MCP_WRITES") == "1"
    return bool(write) and hmac.compare_digest(got.encode(), f"Bearer {write}".encode())


def run_propose(tool, items, title, branch, ctx):
    if not may_write(ctx):
        return "refused: this client may read only; put the record in your answer for a human to capture", []
    if not isinstance(items, list) or not items or len(items) > MAX_BATCH:
        return f"refused: 1 to {MAX_BATCH} items", []
    with _lock:
        today = time.strftime("%Y-%m-%d", time.gmtime())
        if _count["day"] != today:
            _count.update(day=today, n=0)
        if _count["n"] >= MAX_PER_DAY:
            return f"refused: limit of {MAX_PER_DAY} proposals a day reached; put the record in your answer", []
        _count["n"] += 1
        try:
            out = propose.propose(ROOT, items, title, branch=branch)
        except propose.ProposeError as e:
            _count["n"] -= 1  # an invalid proposal does not count: fix it and call again
            return f"invalid, nothing written; fix and call again:\n{e}", []
    lines = [f"branch: {out['branch']}", f"ids: {', '.join(out['ids'])}", f"pull request: {out['pr'] or 'none (no GitHub origin)'}"]
    return "\n".join(lines), out["ids"]


@mcp.tool()
def kb_propose(kind: Literal["finding", "decision", "incident"], fields: dict, body: str, title: str,
               ctx: Context | None = None) -> str:
    """Propose ONE new record for the team's knowledge repo; it opens a draft pull request that a
    human reviews. Search first (kb_search): do not propose what is already there.

    kind: finding (what turned out to be true), decision, incident.
    fields: for a finding summary, symptom, root_cause, fix, evidence (a list), systems (a list),
    repos (a list), severity (low|medium|high); every value one line, no commas inside list items.
    body: a few sentences with [[wiki/systems/<name>]] links. title: the pull request title.
    You cannot set confidence, author or status. "invalid" lists what to fix; call again."""
    return observed("kb_propose", {"kind": kind, "title": title}, ctx,
                    lambda: run_propose("kb_propose", [{"kind": kind, "fields": fields, "body": body}], title, None, ctx))


@mcp.tool()
def kb_propose_batch(items: list[dict], title: str, branch: str | None = None, ctx: Context | None = None) -> str:
    """Several proposals on one branch and one draft pull request, for an audit run.

    items: {"kind", "fields", "body"} for a new record, or {"edit": "<id>", "changes": {...},
    "note": "<what showed it: file and line, commit, PR>"} for a field fix; changes may set only
    status, expires and superseded_by. A changed fact is a new record plus superseded_by on the
    old one. branch: agent/<name>, e.g. agent/kb-audit-2026-12-02."""
    return observed("kb_propose_batch", {"items": len(items) if isinstance(items, list) else 0, "title": title}, ctx,
                    lambda: run_propose("kb_propose_batch", items, title, branch, ctx))


class BearerAuth:
    """Lets in the read token and the write token; the write tools check which one came."""
    def __init__(self, app, *tokens):
        self.app, self.tokens = app, [t.encode() for t in tokens if t]

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            got = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not any(hmac.compare_digest(got, b"Bearer " + t) for t in self.tokens):
                await send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"text/plain")]})
                await send({"type": "http.response.body", "body": b"unauthorized"})
                return
        await self.app(scope, receive, send)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--stdio", action="store_true")
    ap.add_argument("--http", action="store_true")
    ap.add_argument("--port", type=int, default=8080)
    a = ap.parse_args()
    if a.http:
        import uvicorn
        token = os.environ.get("ACME_KB_MCP_TOKEN") or sys.exit("set ACME_KB_MCP_TOKEN")
        uvicorn.run(BearerAuth(mcp.streamable_http_app(), token, os.environ.get("ACME_KB_MCP_WRITE_TOKEN", "")),
                    host="0.0.0.0", port=a.port)
    else:
        mcp.run()
