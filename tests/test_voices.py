"""The ouï-dire: what an AI reads of the mind comes with whose words it is, per section. A
person's, or an AI's and then whether a person reviewed it since: confirmed the doc from their
view, or edited the section after the AI. Commits are dated so the labels are exact.
"""
import json
import sys
import time
import unittest
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from harness import AtlasServer  # noqa: E402
from test_cloud_filestore import (  # noqa: E402
    ADMIN_EMAIL, ADMIN_PASSWORD, VIEWER_EMAIL, VIEWER_PASSWORD, auth_headers, cloud_env, file_store_of,
    seed_default_users, session_cookie)
from test_mcp_agentic import _raw  # noqa: E402
from test_mcp_tools import _call  # noqa: E402
from test_mcp_sessions import _token  # noqa: E402

VIEW = "app.anakior.atlas-mind/view"
PLAN = "# Plan\n\n## Contexte\n\nLe client veut une refonte du tunnel.\n\n## Décision\n\nOn garde le paiement en une page.\n"
AI_TEXT = PLAN.replace("On garde le paiement en une page.", "On passe le paiement en trois étapes.")
PERSON = "- lines 1-6 (Plan, Contexte): written by Atlas Tests"
NEVER = "- lines 7-9 (Décision): written by AI claude 77% (2025-06-01), Atlas Tests 23%; the AI part never reviewed by a person"


class _Plan(unittest.TestCase):
    """A note whose Décision an AI rewrote, committed under its trailer."""

    def setUp(self):
        self.srv = AtlasServer(extra_env=cloud_env(), mind={"notes/plan.md": PLAN},
                               seed_date="2025-01-15T12:00:00")
        self.srv.start()
        self.token = _token(self.srv, "claude@api.local", ADMIN_EMAIL)
        self.commit(AI_TEXT, "2025-06-01T12:00:00", "--trailer", "X-Atlas-Author: ai/claude")

    def tearDown(self):
        self.srv.stop()

    def commit(self, text, date=None, *args, **env):
        self.srv.path("notes/plan.md").write_text(text, encoding="utf-8")
        dated = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date} if date else {}
        self.srv.git("commit", "-qam", "docs: plan", *args, check=True, env={**dated, **env})

    def call(self, tool, **args):
        return _call(self.srv, self.token, tool, args)

    def voices(self):
        """read_doc's per-section block, as lines."""
        blocks = [c["text"] for c in _raw(self.srv, self.token, "read_doc", {"path": "notes/plan.md"})["content"]]
        self.assertTrue(blocks[-1].startswith("[notes/plan.md"))  # the footer stays last
        return blocks[1].split("\n")


class TestVoices(_Plan):
    def test_each_section_has_its_voice(self):
        self.assertEqual(self.voices(), ["Voices:", PERSON, NEVER])
        _, found = self.call("search_docs", q="tunnel")
        self.assertEqual(found["hits"][0]["voice"], "written by Atlas Tests")
        self.assertNotIn("last_editor", found["hits"][0])
        _, found = self.call("search_docs", q="étapes")
        self.assertEqual(found["hits"][0]["voice"], NEVER.split(": ", 1)[1])
        _, packed = self.call("brief", topic="étapes")
        self.assertEqual(packed["sources"][0]["voice"], NEVER.split(": ", 1)[1])
        # One voice for what was read: it goes in the footer.
        footer = _raw(self.srv, self.token, "read_doc", {"path": "notes/plan.md", "section": "Contexte"})["content"]
        self.assertIn(" · written by Atlas Tests · ", footer[-1]["text"])

    def test_a_person_editing_the_section_after_the_ai(self):
        self.commit(AI_TEXT + "Validé en réunion.\n", "2025-07-01T12:00:00", GIT_AUTHOR_NAME="Ludovic")
        self.assertEqual(self.voices()[2], "- lines 7-10 (Décision): written by AI claude 56% (2025-06-01), "
                                           "Ludovic 27%, Atlas Tests 17%; the AI part edited since by Ludovic on 2025-07-01")

    def test_a_confirmation_by_the_person_outlives_an_ai_verdict(self):
        view = _raw(self.srv, self.token, "open_doc", {"path": "notes/plan.md"})["_meta"][VIEW]
        self.assertFalse(self.call("confirm_doc", path="notes/plan.md", verdict="holds", view=view)[0])
        today = time.strftime("%Y-%m-%d", time.gmtime())
        confirmed = NEVER.replace("never reviewed by a person", f"confirmed by a person on {today}")
        self.assertEqual(self.voices(), ["Voices:", PERSON, confirmed])
        self.assertFalse(self.call("confirm_doc", path="notes/plan.md", verdict="holds", ai="claude")[0])
        self.assertEqual(self.voices()[2], confirmed)
        # AI text written after the confirmation: nobody reviewed that one.
        self.commit(AI_TEXT.replace("trois", "quatre"), None, "--trailer", "X-Atlas-Author: ai/claude")
        self.assertRegex(self.voices()[2], r"^- lines 7-9 \(Décision\): written by AI claude 78% \(\d{4}-\d{2}-\d{2}\), "
                                           r"Atlas Tests 22%; the AI part never reviewed by a person$")

    def test_a_save_under_the_server_name_is_a_person(self):
        # A viewer save on a mind without accounts: the server's name (the repo's own once it
        # runs), no trailer.
        self.commit(AI_TEXT.replace("une refonte du tunnel", "un tunnel plus court"), "2025-08-01T12:00:00",
                    GIT_AUTHOR_NAME="Atlas Bot")
        self.assertEqual(self.voices()[1:3], ["- lines 1-2 (Plan): written by Atlas Tests",
                                              "- lines 3-6 (Contexte): written by a person 77%, Atlas Tests 23%"])


class TestReviewButton(_Plan):
    """The viewer's « Relu »: the person who read a note confirms it in one click."""

    def setUp(self):
        super().setUp()
        self.fs = file_store_of(self.srv)
        seed_default_users(self.fs)
        self.admin = session_cookie(self.srv, ADMIN_EMAIL, ADMIN_PASSWORD)

    def state(self, cookie, path="notes/plan.md"):
        return self.srv.get("/api/review?path=" + path, headers={"Cookie": cookie})

    def confirm(self, cookie, path="notes/plan.md"):
        return self.srv.post("/api/review", headers=auth_headers(self.srv, cookie), json_body={"path": path})

    def attestations(self):
        return json.loads((self.srv.root / ".attestations.json").read_text(encoding="utf-8"))["attestations"]

    def test_a_click_reviews_the_ai_text(self):
        # "On passe le paiement en trois étapes.": 37 of the note's 102 characters.
        self.assertEqual(self.state(self.admin).json(), {"reviewed_at": None, "unreviewed": 0.36, "can_review": True})
        resp = self.confirm(self.admin)
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json()["unreviewed"], 0)
        self.assertAlmostEqual(resp.json()["reviewed_at"], time.time(), delta=60)
        self.assertEqual(self.state(self.admin).json(), resp.json())
        # The person's own click: their name, no AI; the AIs now read that text as reviewed.
        self.assertEqual(self.srv.git("log", "-1", "--format=%ae|%s|%(trailers:key=X-Atlas-Author,valueonly)")
                         .stdout.strip(), ADMIN_EMAIL + "|confirmed: plan|")
        self.assertRegex(self.voices()[2], r"the AI part confirmed by a person on \d{4}-\d{2}-\d{2}$")
        # The confirmation holds for the text it was given on.
        self.commit(AI_TEXT.replace("trois", "quatre"), None, "--trailer", "X-Atlas-Author: ai/claude")
        self.assertIsNone(self.state(self.admin).json()["reviewed_at"])

    def test_only_who_may_edit_the_note(self):
        self.fs.set_owner("notes/plan.md", "user:" + ADMIN_EMAIL)
        viewer = session_cookie(self.srv, VIEWER_EMAIL, VIEWER_PASSWORD)
        self.assertEqual(self.state(viewer).status, 404)  # no existence oracle
        self.fs.grant("notes/plan.md", "user:" + VIEWER_EMAIL, "view")
        self.assertFalse(self.state(viewer).json()["can_review"])
        self.assertEqual(self.confirm(viewer).status, 403)
        self.assertFalse((self.srv.root / ".attestations.json").exists())
        self.assertEqual(self.state(self.admin, "notes/plan.pdf").status, 400)

    def test_a_record_stays_one(self):
        self.srv.path("archives/bilan-2024.md").parent.mkdir(parents=True)
        self.srv.path("archives/bilan-2024.md").write_text("# Bilan 2024\n\nFini.\n", encoding="utf-8")
        self.srv.git("add", "-A", check=True)
        self.srv.git("commit", "-qm", "docs: bilan", check=True)
        self.assertEqual(self.confirm(self.admin, "archives/bilan-2024.md").status, 200)
        self.assertEqual([(e["path"], e["verdict"], e["by"]) for e in self.attestations()],
                         [("archives/bilan-2024.md", "record", "human")])


if __name__ == "__main__":
    unittest.main()
