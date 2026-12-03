"""The three-way merge behind a save that met a doc changed meanwhile: edits to different
lines both land, edits to the same or touching lines come back as one conflict holding
both versions, and identical edits are not a conflict."""
import sys
import unittest
from pathlib import Path

REPO_SRC = str(Path(__file__).resolve().parent.parent / "src")
if REPO_SRC not in sys.path:
    sys.path.insert(0, REPO_SRC)

from server.pure import merge3  # noqa: E402

BASE = "# Doc\n\nfirst\n\nsecond\n\nthird\n"


class TestMerge3(unittest.TestCase):
    def test_edits_to_different_lines_both_land(self):
        mine = BASE.replace("first", "first, mine")
        theirs = BASE.replace("third", "third, theirs")
        merged = merge3.text(merge3.merge(BASE, mine, theirs))
        self.assertEqual(merged, "# Doc\n\nfirst, mine\n\nsecond\n\nthird, theirs\n")

    def test_one_side_alone_is_taken_as_is(self):
        theirs = BASE + "\nAdded by Claude.\n"
        self.assertEqual(merge3.text(merge3.merge(BASE, BASE, theirs)), theirs)
        self.assertEqual(merge3.text(merge3.merge(BASE, theirs, BASE)), theirs)

    def test_the_same_line_changed_twice_is_a_conflict(self):
        chunks = merge3.merge(BASE, BASE.replace("second", "mine"), BASE.replace("second", "theirs"))
        self.assertIsNone(merge3.text(chunks))
        self.assertEqual(chunks, [{"text": "# Doc\n\nfirst\n\n"},
                                  {"mine": "mine\n", "theirs": "theirs\n"},
                                  {"text": "\nthird\n"}])

    def test_two_additions_at_the_end_conflict(self):
        chunks = merge3.merge(BASE, BASE + "mine\n", BASE + "theirs\n")
        self.assertEqual(chunks, [{"text": BASE}, {"mine": "mine\n", "theirs": "theirs\n"}])

    def test_touching_lines_conflict(self):
        # As in git: no unchanged line between the two edits, no telling how they combine.
        base = "a\nb\nc\n"
        chunks = merge3.merge(base, "a\nB\nc\n", "a\nb\nC\n")
        self.assertEqual(chunks, [{"text": "a\n"}, {"mine": "B\nc\n", "theirs": "b\nC\n"}])

    def test_the_same_edit_on_both_sides_is_no_conflict(self):
        edited = BASE.replace("second", "both")
        self.assertEqual(merge3.text(merge3.merge(BASE, edited, edited)), edited)

    def test_a_deletion_against_an_edit_keeps_both_sides(self):
        chunks = merge3.merge(BASE, BASE.replace("second\n\n", ""), BASE.replace("second", "kept"))
        self.assertEqual(chunks[1], {"mine": "", "theirs": "kept\n\n"})  # mine removed the blank too

    def test_a_last_line_without_newline(self):
        base = "a\n\nb"
        merged = merge3.text(merge3.merge(base, "A\n\nb", "a\n\nb\nc"))
        self.assertEqual(merged, "A\n\nb\nc")

    def test_empty_base(self):
        self.assertEqual(merge3.merge("", "x\n", "y\n"), [{"mine": "x\n", "theirs": "y\n"}])
        self.assertEqual(merge3.text(merge3.merge("", "", "y\n")), "y\n")


if __name__ == "__main__":
    unittest.main()
