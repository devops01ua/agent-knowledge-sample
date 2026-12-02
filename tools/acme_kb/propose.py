"""The write path of an agent that has no git: it sends fields, the server writes the record.

A cloud agent (an incident bot, a scheduled audit agent) reaches the repo only through the MCP
server. It never sends a path or a whole file. This module:

1. fetches the base branch and the open `agent/*` branches;
2. adds a throwaway worktree of origin/<base>, so the server's own checkout is never touched;
3. builds each record from its template and forces the fields an agent may not choose:
   `author` and `agent` (who wrote it), `confidence: assumed`, `status: open` (a decision keeps
   `accepted`: merging the pull request is the acceptance);
4. checks the files with the same schema as the gate (`records.check`);
5. commits on `agent/<id>` (or the branch given, e.g. `agent/kb-audit-2026-12-02`) and pushes;
6. opens a draft pull request through the GitHub API when it has a token, otherwise returns the
   compare URL for a human to open one.

A human reviews and merges every one, and only a human raises `confidence` to verified.

It adds records and changes a few fields of existing ones (status, expires, superseded_by)
with a dated audit note. It never deletes a file and writes nothing outside `memory/`.
"""
import base64
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from acme_kb import records

BRANCH_PREFIX = "agent/"
BASE = os.environ.get("ACME_KB_BASE_BRANCH", "main")
NEW_FIELDS = {
    "finding": {"severity", "repos", "systems", "summary", "symptom", "root_cause", "fix", "evidence", "expires", "aliases"},
    "decision": {"repos", "summary", "context", "decision", "rejected", "aliases"},
    "incident": {"severity", "systems", "summary", "impact", "root_cause", "fix", "aliases"},
}
# confidence is not here on purpose: an agent never raises its own record to verified
EDIT_FIELDS = {"status", "expires", "superseded_by"}
GITHUB = re.compile(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$")


class ProposeError(Exception):
    """A proposal that cannot be written; the message goes back to the agent to fix and retry."""


def agent_name():
    return os.environ.get("ACME_KB_AGENT", "mcp-agent")


def git_env():
    """Credentials for fetch and push as git config in the environment, never in argv or a file:
    ACME_KB_GIT_TOKEN is sent as HTTP basic auth (a GitHub fine-grained token with contents:write
    on this repo). Without it git uses whatever the checkout already has (SSH key, helper)."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    token = os.environ.get("ACME_KB_GIT_TOKEN")
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
                   GIT_CONFIG_VALUE_0=f"Authorization: Basic {basic}")
    return env


def _git(cwd, *args, check=True, env=None):
    r = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, env={**git_env(), **(env or {})},
                       timeout=120)
    if check and r.returncode != 0:
        raise ProposeError(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[:300]}")
    return r


def open_branches(repo):
    """The `agent/*` branches on origin: proposals still open (delete the branch on merge)."""
    r = _git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{BRANCH_PREFIX}*", check=False)
    return [line.split("refs/heads/", 1)[1] for line in r.stdout.splitlines() if "refs/heads/" in line]


def _value(key, v):
    if isinstance(v, list):
        for x in v:
            if "," in str(x) or "]" in str(x):
                raise ProposeError(f"{key}: a list item cannot hold ',' or ']': {x!r}")
        return "[" + ", ".join(str(x) for x in v) + "]"
    return '"' + str(v).replace('"', "'") + '"'


def _one_line(text):
    """No line break of any kind and no control character. The frontmatter parser splits with
    str.splitlines(), which also breaks on \\u2028, \\x85, \\x0b and others, so checking for \\n
    and \\r alone would still let a value add a line of its own."""
    return len(text.splitlines()) <= 1 and not any(ord(c) < 32 or 0x7f <= ord(c) <= 0x9f for c in text)


def _single_line(where, fields):
    """A value with a line break would add a line of its own to the frontmatter, and with it a key
    the agent may not set (`confidence: verified`)."""
    for k, v in fields.items():
        for x in (v if isinstance(v, list) else [v]):
            if not isinstance(x, (str, int, float)) or isinstance(x, bool):
                raise ProposeError(f"{where}: {k} must be text or a list of text")
            if not _one_line(str(x)):
                raise ProposeError(f"{where}: {k} must be one line; put longer text in the body")


def _frontmatter(text):
    head, _, body = text[4:].partition("\n---\n")
    return head.splitlines(), body


def _set(lines, key, value):
    """Replace `key: ...` in frontmatter lines, or add it at the end."""
    for i, line in enumerate(lines):
        if line.partition(":")[0].strip() == key:
            lines[i] = f"{key}: {value}"
            return
    lines.append(f"{key}: {value}")


def _next_id(work, kind, day, taken):
    spec = records.KINDS[kind]
    stem = f"{spec['prefix']}-{day}-"
    used = {p.stem for p in (work / spec["dir"]).glob(stem + "*.md")} | taken
    n = max([int(i[-3:]) for i in used if i.startswith(stem)], default=0) + 1
    return f"{stem}{n:03d}"


def new_record(work, kind, fields, body, day, taken):
    if kind not in NEW_FIELDS:
        raise ProposeError(f"kind must be one of {sorted(NEW_FIELDS)}, got {kind!r}")
    unknown = sorted(set(fields) - NEW_FIELDS[kind])
    if unknown:
        raise ProposeError(f"fields not accepted: {unknown}; allowed: {sorted(NEW_FIELDS[kind])}")
    if not str(fields.get("summary", "")).strip():
        raise ProposeError("summary is required: one sentence a colleague can act on")
    if not body.strip():
        raise ProposeError("body is required: a few sentences with [[links]] to the systems involved")
    _single_line(kind, fields)
    rid = _next_id(work, kind, day, taken)
    agent = agent_name()
    text = (work / "templates" / f"{kind}.md").read_text()
    text = (text.replace("{{id}}", rid).replace("{{summary}}", "").replace("{{today}}", day)
            .replace("{{expires}}", (dt.date.fromisoformat(day) + dt.timedelta(days=180)).isoformat())
            .replace("{{author}}", agent))
    lines, _ = _frontmatter(text)
    for k, v in fields.items():
        if v not in (None, "", []):
            _set(lines, k, _value(k, v))
    forced = {"author": agent}
    if kind != "decision":  # a decision is born accepted; the reviewer is the one who accepts it
        forced["status"] = "open"
    if kind == "finding":
        forced.update(agent=agent, confidence="assumed")
    for k, v in forced.items():
        _set(lines, k, v)
    path = work / records.KINDS[kind]["dir"] / f"{rid}.md"
    path.write_text("---\n" + "\n".join(lines) + "\n---\n" + body.strip() + "\n")
    meta = records.parse(path).meta
    for k, v in forced.items():
        if meta.get(k) != v:
            raise ProposeError(f"{path.name}: {k} must be {v}")
    extra = set(meta) - set(records.parse(work / "templates" / f"{kind}.md").meta) - NEW_FIELDS[kind]
    if extra:
        raise ProposeError(f"{path.name}: unexpected fields {sorted(extra)}")
    return path


def _find(work, rid):
    if not records.ID.match(rid):
        raise ProposeError(f"{rid!r} is not a record id (F-YYYY-MM-DD-NNN)")
    for spec in records.KINDS.values():
        p = work / spec["dir"] / f"{rid}.md"
        if spec["prefix"] and p.is_file():
            return p
    raise ProposeError(f"{rid} not found on {BASE}")


def edit_record(work, rid, changes, note, day):
    """A field fix on an existing record: only EDIT_FIELDS, plus a dated note in the body that says
    what showed it. A changed fact is a new record, and the old one gets superseded_by."""
    unknown = sorted(set(changes) - EDIT_FIELDS)
    if unknown:
        raise ProposeError(f"{rid}: fields not editable: {unknown}; allowed: {sorted(EDIT_FIELDS)}; "
                           f"a changed fact is a new record")
    if not changes:
        raise ProposeError(f"{rid}: no change given")
    _single_line(rid, changes)
    if not note.strip() or not _one_line(note):
        raise ProposeError(f"{rid}: note is required, one line: what showed it (file and line, commit, PR)")
    path = _find(work, rid)
    rel = path.relative_to(work).as_posix()
    if _git(work, "cat-file", "-e", f"HEAD:{rel}", check=False).returncode != 0:
        raise ProposeError(f"{rid}: only records already on {BASE} can be edited")
    lines, body = _frontmatter(path.read_text())
    for k, v in changes.items():
        _set(lines, k, v)
    _set(lines, "updated", day)
    body = body.rstrip("\n") + f"\n\nAudit {day} ({agent_name()}): {note.strip()}\n"
    before = records.parse(path).meta
    path.write_text("---\n" + "\n".join(lines) + "\n---\n" + body.lstrip("\n"))
    after = records.parse(path).meta
    changed = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
    if changed - set(changes) - {"updated"}:
        raise ProposeError(f"{rid}: the edit changed more than asked: {sorted(changed - set(changes) - {'updated'})}")
    return path


def _github_pr(origin_url, branch, title, body):
    """A draft pull request through the GitHub REST API, or the compare URL without a token."""
    m = GITHUB.search(origin_url)
    if not m:
        return None
    owner, repo = m.groups()
    compare = f"https://github.com/{owner}/{repo}/compare/{BASE}...{branch}?expand=1"
    token = os.environ.get("ACME_KB_GIT_TOKEN")
    if not token:
        return compare
    api = f"https://api.github.com/repos/{owner}/{repo}"
    hdr = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}

    def call(url, data):
        req = urllib.request.Request(url, json.dumps(data).encode(), hdr, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    try:
        pr = call(f"{api}/pulls", {"title": title, "head": branch, "base": BASE, "body": body, "draft": True})
    except Exception:
        return compare
    try:
        call(f"{api}/issues/{pr['number']}/labels", {"labels": [agent_name()]})
    except Exception:
        pass  # the label is a convenience; the pull request is what matters
    return pr["html_url"]


def propose(repo, items, title, branch=None, day=None, push=True):
    """Write `items` on one new branch and open one pull request.

    Each item is {"kind": ..., "fields": {...}, "body": "..."} for a new record, or
    {"edit": "<id>", "changes": {...}, "note": "..."} for a field fix. `repo` is any clone with an
    `origin`; it is not modified. Returns the branch, the ids, the pull request URL (or None)
    and whether the push went through."""
    repo = Path(repo)
    if not items:
        raise ProposeError("nothing to propose")
    day = day or dt.date.today().isoformat()
    _git(repo, "fetch", "--quiet", "origin", BASE)
    taken = {b[len(BRANCH_PREFIX):] for b in open_branches(repo)}
    tmp = Path(tempfile.mkdtemp(prefix="acme-kb-propose-"))
    work = tmp / "kb"
    _git(repo, "worktree", "add", "--quiet", "--detach", str(work), f"origin/{BASE}")
    try:
        written = []
        for it in sorted(items, key=lambda i: "edit" not in i):  # edits first, on records of the base only
            if "edit" in it:
                written.append(edit_record(work, str(it["edit"]), dict(it.get("changes") or {}),
                                           str(it.get("note", "")), day))
            else:
                p = new_record(work, str(it.get("kind", "")), dict(it.get("fields") or {}),
                               str(it.get("body", "")), day, taken)
                taken.add(p.stem)
                written.append(p)
        rels = {p.relative_to(work).as_posix() for p in written}
        errors, _ = records.check(work)
        mine = [e for e in errors if e.split(":", 1)[0] in rels]
        if mine:
            raise ProposeError("not valid:\n  " + "\n  ".join(mine))
        ids = [p.stem for p in written]
        branch = branch or f"{BRANCH_PREFIX}{ids[0]}"
        if not branch.startswith(BRANCH_PREFIX):
            raise ProposeError(f"branch must start with {BRANCH_PREFIX}")
        if branch in open_branches(repo):
            raise ProposeError(f"{branch} already exists on origin: that proposal is still open")
        name = agent_name()
        email = os.environ.get("ACME_KB_AGENT_EMAIL", f"{name}@users.noreply.github.com")
        _git(work, "checkout", "--quiet", "-b", branch)
        _git(work, "add", "--", *sorted(rels))
        who = {f"GIT_{r}_{f}": v for r in ("AUTHOR", "COMMITTER") for f, v in (("NAME", name), ("EMAIL", email))}
        _git(work, "commit", "--quiet", "-m", title[:255], env=who)
        out = {"branch": branch, "ids": ids, "pr": None, "pushed": False}
        if not push:
            return out
        _git(work, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")
        out["pushed"] = True
        origin = _git(repo, "remote", "get-url", "origin").stdout.strip()
        body = (f"Proposed by {name} through kb_propose. Records: {', '.join(ids)}.\n\n"
                "Review: the summary can be acted on, the evidence is real, no secrets. "
                "Raise confidence to verified only if somebody observed it.")
        out["pr"] = _github_pr(origin, branch, title[:255], body)
        return out
    finally:
        _git(repo, "worktree", "remove", "--force", str(work), check=False)
        shutil.rmtree(tmp, ignore_errors=True)
        _git(repo, "worktree", "prune", check=False)
