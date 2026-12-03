"""PUT /api/file with base_content: a doc that changed since it was opened is never
overwritten silently. The save merges with what came in when the two touch different
lines; otherwise it is refused (409) with the current text and the passages in conflict.
Without base_content (older clients) nothing changes."""
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
for p in (str(TESTS_DIR.parent / "src"), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from harness import AtlasServer  # noqa: E402
from test_admin import (  # noqa: E402
    ADMIN_EMAIL, ADMIN_PASSWORD, cloud_env, csrf_token_for, file_store_of,
    seed_admin_and_viewer, session_cookie)

DOC = "notes/shared.md"


class TestFilePutConflict(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = AtlasServer(extra_env=cloud_env())
        cls.srv.start()
        seed_admin_and_viewer(file_store_of(cls.srv))
        cls.cookie = session_cookie(cls.srv, ADMIN_EMAIL, ADMIN_PASSWORD)
        cls.csrf = csrf_token_for(cls.srv, cls.cookie)

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()

    def _put(self, body):
        return self.srv.request("PUT", "/api/file", json_body=body,
                                headers={"Cookie": self.cookie, "X-CSRF-Token": self.csrf})

    def _on_disk(self):
        return (self.srv.content_root / DOC).read_text(encoding="utf-8")

    def _seed(self, text):
        path = self.srv.content_root / DOC
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))

    def test_both_sides_on_the_same_lines_is_refused_with_the_passages(self):
        self._seed("# Shared\n\nClaude wrote this.\n")
        resp = self._put({"path": DOC, "content": "# Shared\n\nMine.\n",
                          "base_content": "# Shared\n"})
        self.assertEqual(resp.status, 409)
        self.assertEqual(resp.json()["current"], "# Shared\n\nClaude wrote this.\n")
        self.assertEqual(resp.json()["chunks"],
                         [{"text": "# Shared\n"},
                          {"mine": "\nMine.\n", "theirs": "\nClaude wrote this.\n"}])
        self.assertIn("Claude wrote this", self._on_disk())  # untouched

    def test_edits_to_different_lines_are_merged(self):
        base = "# Shared\n\nmine here\n\nclaude here\n"
        self._seed("# Shared\n\nmine here\n\nclaude here, edited by Claude\n")
        resp = self._put({"path": DOC, "content": "# Shared\n\nmine here, edited by me\n\nclaude here\n",
                          "base_content": base})
        self.assertEqual(resp.status, 200)
        merged = "# Shared\n\nmine here, edited by me\n\nclaude here, edited by Claude\n"
        self.assertEqual(resp.json()["merged"], merged)  # the text: what an editor opened before 2.13 reads
        self.assertEqual(resp.json()["written"], merged)
        self.assertEqual(self._on_disk(), merged)

    def test_a_tick_merges_with_an_edit_elsewhere(self):
        base = "# Tasks\n\n- [ ] one\n\nNotes.\n"
        self._seed("# Tasks\n\n- [ ] one\n\nNotes, then a line Claude added.\n")
        resp = self._put({"path": DOC, "content": base.replace("[ ]", "[x]"), "base_content": base,
                          "task": {"text": "one", "checked": True}})
        self.assertEqual(resp.status, 200)
        self.assertEqual(self._on_disk(), "# Tasks\n\n- [x] one\n\nNotes, then a line Claude added.\n")

    def test_a_save_on_an_unchanged_doc_says_nothing_merged(self):
        self._seed("# Shared\n\nv1\n")
        resp = self._put({"path": DOC, "content": "# Shared\n\nv2\n", "base_content": "# Shared\n\nv1\n"})
        self.assertNotIn("merged", resp.json())
        self.assertNotIn("written", resp.json())

    def test_hidden_characters_go_and_the_answer_gives_the_text_written(self):
        # Two zero-width spaces (bits of a hidden message) and a run of tag characters.
        self._seed("# Shared\n\nv1\n")
        resp = self._put({"path": DOC, "content": "# Shared\n\nv2​​ \U000e0049\U000e0047\n",
                          "base_content": "# Shared\n\nv1\n"})
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.json()["hidden_removed"], 4)
        self.assertEqual(resp.json()["written"], "# Shared\n\nv2 \n")
        self.assertNotIn("merged", resp.json())
        self.assertEqual(self._on_disk(), "# Shared\n\nv2 \n")
        self.assertIn("edited: shared (4 hidden characters removed)",
                      self.srv.git("log", "-1", "--format=%s").stdout)

    def test_a_lone_joiner_stays(self):
        # A single ZWJ joins an emoji, a single ZWNJ shapes Persian: neither is hidden text.
        self._seed("# Shared\n\nv1\n")
        text = "# Shared\n\n\U0001f469‍\U0001f4bb می‌خواهم\n"
        resp = self._put({"path": DOC, "content": text, "base_content": "# Shared\n\nv1\n"})
        self.assertNotIn("hidden_removed", resp.json())
        self.assertEqual(self._on_disk(), text)

    def test_matching_base_saves(self):
        self._seed("# Shared\n\nv1\n")
        resp = self._put({"path": DOC, "content": "# Shared\n\nv2\n",
                          "base_content": "# Shared\n\nv1\n"})
        self.assertEqual(resp.status, 200)
        self.assertIn("v2", self._on_disk())

    def test_crlf_base_matches_its_lf_file(self):
        self._seed("# Shared\r\n\r\nwindows\r\n")
        resp = self._put({"path": DOC, "content": "# Shared\n\nsaved\n",
                          "base_content": "# Shared\r\n\r\nwindows\r\n"})
        self.assertEqual(resp.status, 200)

    def test_save_writes_lf(self):
        # A text-mode write turns \n into os.linesep: on Windows every line came back CRLF.
        self._seed("# Shared\n\nv1\n")
        self._put({"path": DOC, "content": "# Shared\n\nv2\n", "base_content": "# Shared\n\nv1\n"})
        self.assertEqual((self.srv.content_root / DOC).read_bytes(), b"# Shared\n\nv2\n")

    def test_a_bom_is_neither_a_change_nor_lost(self):
        # The browser's copy never has it (fetch drops it): nothing merged or rewritten, and the file keeps it.
        self._seed("﻿# Shared\n\nv1\n")
        resp = self._put({"path": DOC, "content": "# Shared\n\nv2\n", "base_content": "# Shared\n\nv1\n"})
        self.assertNotIn("merged", resp.json())
        self.assertNotIn("written", resp.json())
        self.assertEqual((self.srv.content_root / DOC).read_bytes(), "﻿# Shared\n\nv2\n".encode("utf-8"))

    def test_without_base_nothing_changes(self):
        self._seed("# Shared\n\nanything\n")
        resp = self._put({"path": DOC, "content": "# Shared\n\noverwritten\n"})
        self.assertEqual(resp.status, 200)
        self.assertIn("overwritten", self._on_disk())

    def test_base_is_ignored_on_creation(self):
        resp = self._put({"path": "notes/brand-new.md", "content": "# New\n",
                          "base_content": "stale"})
        self.assertEqual(resp.status, 200)


if __name__ == "__main__":
    unittest.main()
