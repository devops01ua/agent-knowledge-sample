import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools"))

from acme_kb import propose, records  # noqa: E402


def git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, text=True, capture_output=True, check=True).stdout


FINDING = {"kind": "finding", "fields": {
    "summary": "The nightly batch backs up the statement queue for hours",
    "symptom": "queue depth alert on the broker", "root_cause": "one slow consumer",
    "fix": "scale the consumer to three replicas", "evidence": ["broker dashboard 2026-12-01"],
    "systems": ["gitops-server"], "repos": ["platform"], "severity": "medium"},
    "body": "Seen on 2026-12-01. See [[wiki/systems/gitops-server]]."}


class ProposeTest(unittest.TestCase):
    """A copy of this repo pushed to a bare origin, and a second clone that plays the server."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        src = self.tmp / "src"
        shutil.copytree(REPO, src, symlinks=True,
                        ignore=shutil.ignore_patterns(".git", "__pycache__", "index.md", "index-full.md", ".queries", "runs"))
        git(src, "init", "-q", "-b", "main")
        git(src, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
        git(src, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")
        self.origin = self.tmp / "origin.git"
        git(self.tmp, "clone", "-q", "--bare", str(src), str(self.origin))
        self.repo = self.tmp / "server"
        git(self.tmp, "clone", "-q", str(self.origin), str(self.repo))

    def test_new_record_on_its_own_branch_with_forced_fields(self):
        out = propose.propose(self.repo, [FINDING], "KB: nightly batch", day="2026-12-02")
        self.assertTrue(out["pushed"])
        self.assertEqual(out["ids"], ["F-2026-12-02-001"])
        self.assertEqual(out["branch"], "agent/F-2026-12-02-001")
        self.assertIsNone(out["pr"])  # a local origin, not GitHub
        text = git(self.origin, "show", f"{out['branch']}:memory/findings/F-2026-12-02-001.md")
        path = self.tmp / "r.md"
        path.write_text(text)
        meta = records.parse(path).meta
        self.assertEqual((meta["author"], meta["agent"], meta["confidence"], meta["status"]),
                         ("mcp-agent", "mcp-agent", "assumed", "open"))
        self.assertEqual(meta["evidence"], ["broker dashboard 2026-12-01"])
        self.assertEqual(git(self.origin, "log", "-1", "--format=%an", out["branch"]).strip(), "mcp-agent")

    def test_the_server_checkout_is_left_untouched(self):
        before = git(self.repo, "rev-parse", "HEAD")
        propose.propose(self.repo, [FINDING], "KB: x", day="2026-12-02")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), before)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(len(git(self.repo, "worktree", "list").splitlines()), 1)

    def test_agent_cannot_choose_confidence_author_or_a_path(self):
        for bad in ({"confidence": "verified"}, {"path": "AGENTS.md"}, {"author": "alice"}):
            it = {**FINDING, "fields": {**FINDING["fields"], **bad}}
            with self.assertRaisesRegex(propose.ProposeError, "fields not accepted"):
                propose.propose(self.repo, [it], "x", day="2026-12-02", push=False)

    def test_a_line_break_cannot_add_a_field(self):
        for bad in ({"summary": "x\nconfidence: verified"}, {"evidence": ["a", "b\rconfidence: verified"]}):
            it = {**FINDING, "fields": {**FINDING["fields"], **bad}}
            with self.assertRaisesRegex(propose.ProposeError, "must be one line"):
                propose.propose(self.repo, [it], "x", day="2026-12-02", push=False)

    def test_no_unicode_line_break_or_control_character_either(self):
        for ch in ("\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1e", "\x00"):
            it = {**FINDING, "fields": {**FINDING["fields"], "summary": f"x{ch}confidence: verified"}}
            with self.assertRaisesRegex(propose.ProposeError, "must be one line"):
                propose.propose(self.repo, [it], "x", day="2026-12-02", push=False)
        rid = sorted(p.stem for p in (self.repo / "memory" / "findings").glob("F-*.md"))[0]
        with self.assertRaisesRegex(propose.ProposeError, "must be one line"):
            propose.propose(self.repo, [{"edit": rid, "changes": {"status": "fixed\u2028confidence: verified"},
                                         "note": "n"}], "x", push=False)

    def test_edit_id_must_be_a_record_id(self):
        for bad in ("../../AGENTS", "F-2026-09-16-001/../x", "wiki/systems/gitops-server"):
            with self.assertRaisesRegex(propose.ProposeError, "is not a record id"):
                propose.propose(self.repo, [{"edit": bad, "changes": {"status": "fixed"}, "note": "n"}], "x", push=False)

    def test_invalid_record_comes_back_with_the_errors_and_nothing_is_pushed(self):
        it = {**FINDING, "fields": {**FINDING["fields"], "severity": "huge"}, "body": "See [[wiki/systems/nope]]."}
        with self.assertRaises(propose.ProposeError) as e:
            propose.propose(self.repo, [it], "x", day="2026-12-02")
        self.assertIn("severity must be one of", str(e.exception))
        self.assertIn("dead link [[wiki/systems/nope]]", str(e.exception))
        self.assertEqual(propose.open_branches(self.repo), [])

    def test_next_proposal_takes_the_next_free_id_from_open_branches(self):
        first = propose.propose(self.repo, [FINDING], "KB: one", day="2026-12-02")
        second = propose.propose(self.repo, [FINDING], "KB: two", day="2026-12-02")
        self.assertEqual((first["ids"], second["ids"]), (["F-2026-12-02-001"], ["F-2026-12-02-002"]))

    def test_batch_edits_a_status_with_a_note_and_adds_a_record(self):
        rid = sorted(p.stem for p in (self.repo / "memory" / "findings").glob("F-*.md"))[0]
        items = [FINDING, {"edit": rid, "changes": {"status": "fixed"}, "note": "fix landed in PR 42 (deploy.yaml:12)"}]
        out = propose.propose(self.repo, items, "KB audit: 2 items", branch="agent/kb-audit-2026-12-02", day="2026-12-02")
        self.assertEqual(out["ids"][0], rid)
        text = git(self.origin, "show", f"agent/kb-audit-2026-12-02:memory/findings/{rid}.md")
        self.assertIn("status: fixed", text)
        self.assertIn("updated: 2026-12-02", text)
        self.assertIn("Audit 2026-12-02 (mcp-agent): fix landed in PR 42", text)

    def test_edit_takes_only_status_fields_and_records_of_the_base(self):
        with self.assertRaisesRegex(propose.ProposeError, "not editable"):
            propose.propose(self.repo, [{"edit": "F-2026-09-16-001", "changes": {"confidence": "verified"}, "note": "n"}],
                            "x", push=False)
        with self.assertRaisesRegex(propose.ProposeError, "not found"):
            propose.propose(self.repo, [{"edit": "F-2026-09-16-999", "changes": {"status": "fixed"}, "note": "n"}],
                            "x", push=False)

    def test_branch_must_be_an_agent_branch_and_not_open_yet(self):
        with self.assertRaisesRegex(propose.ProposeError, "must start with agent/"):
            propose.propose(self.repo, [FINDING], "x", branch="main", day="2026-12-02", push=False)
        propose.propose(self.repo, [FINDING], "x", branch="agent/kb-audit-2026-12-02", day="2026-12-02")
        with self.assertRaisesRegex(propose.ProposeError, "still open"):
            propose.propose(self.repo, [FINDING], "x", branch="agent/kb-audit-2026-12-02", day="2026-12-02")

    def test_github_origin_without_token_gives_the_compare_url(self):
        url = propose._github_pr("git@github.com:acme/kb.git", "agent/F-1", "t", "b")
        self.assertEqual(url, "https://github.com/acme/kb/compare/main...agent/F-1?expand=1")


if __name__ == "__main__":
    unittest.main()
