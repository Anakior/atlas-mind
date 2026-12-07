"""The attribution file: commits an AI made straight in git without the trailer (a clone
without the hook), listed in the git-tracked ROOT/.attribution.json, read as an AI's wherever
the trailer is read. It only adds the mark: a commit's own trailer always wins.
"""
import json
import sys
import unittest
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from harness import AtlasServer  # noqa: E402
from test_cloud_filestore import cloud_env, ADMIN_EMAIL  # noqa: E402
from test_mcp_tools import _call  # noqa: E402
from test_mcp_sessions import _token  # noqa: E402

MIND = {
    "accueil.md": "# Accueil\n",
    "notes/audit.md": "# Audit\n\nLe site charge en deux secondes.\n",
}


class TestAttributionFile(unittest.TestCase):
    def setUp(self):
        self.srv = AtlasServer(extra_env=cloud_env(), mind=MIND)
        self.srv.start()
        self.token = _token(self.srv, "claude@api.local", ADMIN_EMAIL)
        # An agent on a clone without the hook: a plain commit, no trailer.
        self.srv.path("notes/audit.md").write_text("# Audit\n\nLe site charge en quatre secondes.\n",
                                                   encoding="utf-8")
        self.srv.git("commit", "-qam", "docs: audit du site", check=True)
        self.sha = self.srv.git("rev-parse", "HEAD", check=True).stdout.strip()

    def tearDown(self):
        self.srv.stop()

    def call(self, tool, **args):
        return _call(self.srv, self.token, tool, args)

    def write_file(self, text):
        (self.srv.root / ".attribution.json").write_text(text, encoding="utf-8")
        self.srv.git("add", ".attribution.json", check=True)
        self.srv.git("commit", "-qm", "chore: attribution", check=True)

    def ai_of(self, sha, path):
        """The AI family the activity feed and a search hit give the commit, or None."""
        _, feed = self.call("activity")
        event = next(e for e in feed["events"] if e["sha"] == sha)
        _, found = self.call("search_docs", q="secondes")
        hit = next(h for h in found["hits"] if h["path"] == path)
        return event["ai"], hit.get("ai")

    def test_a_listed_commit_reads_as_an_ai(self):
        self.assertEqual(self.ai_of(self.sha, "notes/audit.md"), (None, None))
        self.write_file(json.dumps({"version": 1, "ai_commits": {self.sha: "unknown"}}))
        self.assertEqual(self.ai_of(self.sha, "notes/audit.md"), ("unknown", "unknown"))

    def test_a_trailer_wins_over_the_file(self):
        err, _ = self.call("edit_doc", path="notes/audit.md", old_string="quatre", new_string="trois",
                           ai="claude")
        self.assertFalse(err)
        marked = self.srv.git("rev-parse", "HEAD", check=True).stdout.strip()
        self.write_file(json.dumps({"version": 1, "ai_commits": {marked: "codex"}}))
        self.assertEqual(self.ai_of(marked, "notes/audit.md"), ("claude", "claude"))

    def test_a_broken_file_changes_nothing(self):
        for text in ("{not json", json.dumps({"ai_commits": [self.sha]}),
                     json.dumps({"ai_commits": {self.sha: "  "}})):
            with self.subTest(text=text):
                self.write_file(text)
                self.assertEqual(self.ai_of(self.sha, "notes/audit.md"), (None, None))


if __name__ == "__main__":
    unittest.main()
