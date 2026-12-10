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
        """The AI family the activity feed gives the commit (or None), and a search hit's voice."""
        _, feed = self.call("activity")
        event = next(e for e in feed["events"] if e["sha"] == sha)
        _, found = self.call("search_docs", q="secondes")
        hit = next(h for h in found["hits"] if h["path"] == path)
        return event["ai"], hit["voice"]

    def test_a_listed_commit_reads_as_an_ai(self):
        # The plain commit is the server's name (the repo's own once it runs): a person's save.
        self.assertEqual(self.ai_of(self.sha, "notes/audit.md"), (None, "written by a person 83%, Atlas Tests 17%"))
        self.write_file(json.dumps({"version": 1, "ai_commits": {self.sha: "unknown"}}))
        event, voice = self.ai_of(self.sha, "notes/audit.md")
        self.assertEqual(event, "unknown")
        self.assertRegex(voice, r"^written by an AI 83% \(\d{4}-\d{2}-\d{2}\), Atlas Tests 17%; "
                                r"the AI part never reviewed by a person$")

    def test_a_trailer_wins_over_the_file(self):
        err, _ = self.call("edit_doc", path="notes/audit.md", old_string="quatre secondes.",
                           new_string="quatre secondes.\nTrois sur mobile, en secondes toujours.", ai="claude")
        self.assertFalse(err)
        marked = self.srv.git("rev-parse", "HEAD", check=True).stdout.strip()
        self.write_file(json.dumps({"version": 1, "ai_commits": {marked: "codex"}}))
        event, voice = self.ai_of(marked, "notes/audit.md")
        self.assertEqual(event, "claude")
        self.assertIn("AI claude", voice)
        self.assertNotIn("codex", voice)

    def test_a_broken_file_changes_nothing(self):
        for text in ("{not json", json.dumps({"ai_commits": [self.sha]}),
                     json.dumps({"ai_commits": {self.sha: "  "}})):
            with self.subTest(text=text):
                self.write_file(text)
                self.assertEqual(self.ai_of(self.sha, "notes/audit.md"),
                                 (None, "written by a person 83%, Atlas Tests 17%"))


if __name__ == "__main__":
    unittest.main()
