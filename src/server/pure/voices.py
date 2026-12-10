"""Whose words each part of a doc is: the ouï-dire. What an AI reads of the mind (read_doc,
brief, search_docs) comes with the voice of each section: a person's words, or an AI's, and
then whether a person reviewed that text since, by confirming the doc from their view
(confirm_doc with the view token: an AI cannot pass for them) or by editing the section after
the AI. An AI's draft no person reviewed reaches the next AI as hearsay, not as the user's word.

A line's author is its blame (whitespace changes ignored, lines moved within the doc followed),
read with the trailer, else .attribution.json. The table is cached per doc version, its blob
at HEAD and the text read: a commit elsewhere in the mind keeps it."""
import collections
import hashlib
import re
import sys
import threading
import time

import server as _s
from server.pure import attestations, attribution
from server.pure.queries import _headings

_LINE_RE = re.compile(r"^([0-9a-f]{40}) \d+ \d+")
_ZERO = "0" * 40  # blame's sha for a line not committed yet
_FORMAT = "%x1e%H%x1f%an%x1f%ct%x1f%(trailers:key=X-Atlas-Author,valueonly,separator=%x2C)"
_SHOW_BATCH = 200  # shas per git show: Windows caps a command line's length
_CACHE_SIZE = 512
_SPLIT_LEVEL = 2  # read_doc gives one voice per h1 or h2 section

_commits = {}  # sha -> (author, committer time, X-Atlas-Author trailer): a commit never changes
_tables = collections.OrderedDict()  # (rel, blob at HEAD, text hash) -> each line's sha
_at_head = {"blobs": (None, {})}
_lock = threading.Lock()


def _blobs() -> dict:
    """{doc path: its blob at HEAD}, listed once per HEAD."""
    head = _s.git("rev-parse", "--verify", "--quiet", "HEAD").stdout.strip()
    seen, blobs = _at_head["blobs"]
    if seen != head:
        listing = _s.git("ls-tree", "-r", "-z", "HEAD", "--", "content").stdout if head else ""
        blobs = {}
        for entry in listing.split("\0"):
            meta, _, path = entry.partition("\t")  # "<mode> blob <sha>\tcontent/<path>"
            if path.startswith("content/"):
                blobs[path[len("content/"):]] = meta.rsplit(" ", 1)[-1]
        _at_head["blobs"] = (head, blobs)
    return blobs


def _learn(shas):
    """Read the author, time and trailer of the commits not met yet."""
    missing = sorted(s for s in shas if s not in _commits and s != _ZERO)
    for i in range(0, len(missing), _SHOW_BATCH):
        shown = _s.git("show", "-s", "--format=" + _FORMAT, *missing[i:i + _SHOW_BATCH])
        for record in shown.stdout.split("\x1e")[1:]:
            sha, author, ct, trailer = (record.strip("\n").split("\x1f") + ["", "", ""])[:4]
            _commits[sha] = (author, int(ct) if ct.isdigit() else 0, trailer.split(",")[0])


def _table(rel: str, text: str, blob):
    """The sha of each line of `rel` as `text` reads, or None for a doc never committed."""
    key = (rel, blob, hashlib.sha1(text.encode("utf-8")).hexdigest())
    with _lock:
        if key in _tables:
            _tables.move_to_end(key)
            return _tables[key]
    shas = None
    if blob:
        blame = _s.git("blame", "--porcelain", "-w", "-M", "--", "content/" + rel)
        if blame.returncode == 0:
            shas = [sys.intern(m.group(1)) for m in map(_LINE_RE.match, blame.stdout.split("\n")) if m]
            _learn(set(shas))
    with _lock:
        _tables[key] = shas
        while len(_tables) > _CACHE_SIZE:
            _tables.popitem(last=False)
    return shas


def warm(corpus):
    """Blame the notes ahead of the first read: after a write, only the docs it changed."""
    blobs = _blobs()
    for rel, _, text in [d for d in corpus if d[0].endswith(".md")][:_CACHE_SIZE]:
        _table(rel, text, blobs.get(rel))


def _day(t: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(t))


def _voice(author: str, family):
    """("ai", family) or ("person", name). The server's own name on a save without a trailer
    is a person's, in the viewer of a mind without accounts: their name is not known."""
    if family:
        return "ai", family
    return "person", "" if author == _s.CONFIG.git_author_name else author


def _who(voice) -> str:
    kind, name = voice
    if kind == "ai":
        return "an AI" if name == "unknown" else f"AI {name}"
    if kind == "person":
        return name or "a person"
    return "uncommitted text"


def _review(newest: dict, confirmed, covers):
    """How a person reviewed the AI text of a span since: (kind, phrase), kind None without any."""
    ai_t = max((t for v, t in newest.items() if v[0] == "ai"), default=None)
    if ai_t is None:
        return None, ""
    if confirmed and covers > ai_t:  # AI text of the same second came after: a person reads first
        return "confirmed", f"confirmed by a person on {_day(confirmed)}"
    edits = [(t, v) for v, t in newest.items() if v[0] == "person" and t > ai_t]
    if edits:
        t, voice = max(edits)
        return "edited", f"edited since by {_who(voice)} on {_day(t)}"
    return "never", "never reviewed by a person"


def _label(chars: collections.Counter, newest: dict, review: str):
    total = sum(chars.values())
    if not total:
        return None
    parts = []
    for voice, n in chars.most_common():
        share = f" {max(1, round(100 * n / total))}%" if len(chars) > 1 else ""
        parts.append(_who(voice) + share + (f" ({_day(newest[voice])})" if voice[0] == "ai" else ""))
    label = "written by " + ", ".join(parts)
    if not review:
        return label
    return f"{label}, {review}" if all(v[0] == "ai" for v in chars) else f"{label}; the AI part {review}"


class Voices:
    """The voices of one answer's docs: HEAD, the confirmations and the attribution file read once."""

    def __init__(self):
        self._blobs = _blobs()
        self._ai_of = attribution.reader()
        self._confirmed = attestations.load()

    def _read(self, rel: str, text: str):
        """(each line's sha, the lines, the confirmation) of `rel`, or None for a doc never
        committed. Its BOM left out, as confirm_doc and the search read it."""
        text = text.removeprefix("﻿")
        shas = _table(rel, text, self._blobs.get(rel))
        return (shas, text.split("\n"), self._confirmation(rel, text)) if shas else None

    def _confirmation(self, rel: str, text: str):
        """(when a person last confirmed `rel`, the newest commit time it covers): all of it
        while the doc reads as that person confirmed it, which no clock can skew."""
        entry = self._confirmed.get(rel)
        at = attestations.by_person(entry)
        if at and entry.get("by") == "human" and attestations.current(entry, text):
            return at, float("inf")
        return at, at

    def _tally(self, shas: list, lines: list, first: int, last: int):
        """Characters per voice over lines first..last (1-based), and each voice's newest
        commit time. A voice: ("ai", family), ("person", name), or ("new", "") uncommitted."""
        chars, newest = collections.Counter(), {}
        for i in range(first - 1, min(last, len(shas), len(lines))):
            weight = len(lines[i].strip())
            if not weight:
                continue
            commit = _commits.get(shas[i])
            if commit is None:
                voice, t = ("new", ""), 0
            else:
                author, t, trailer = commit
                voice = _voice(author, self._ai_of(shas[i], trailer))
            chars[voice] += weight
            newest[voice] = max(newest.get(voice, 0), t)
        return chars, newest

    def of(self, rel: str, text: str, first: int, last: int):
        """The voice of lines first..last (1-based) of `rel` as `text` reads, or None."""
        doc = self._read(rel, text)
        if doc is None:
            return None
        shas, lines, confirmation = doc
        chars, newest = self._tally(shas, lines, first, last)
        return _label(chars, newest, _review(newest, *confirmation)[1])

    def _runs(self, doc, first: int, last: int) -> list:
        """One run per h1 or h2 section over lines first..last, a run of sections with the
        same voices and review merged into one."""
        shas, lines, confirmation = doc
        starts = [(i + 1, title) for i, level, title in _headings(lines)
                  if level <= _SPLIT_LEVEL and first <= i + 1 <= last]
        if not starts or starts[0][0] != first:
            starts.insert(0, (first, None))
        runs = []
        for k, (start, title) in enumerate(starts):
            end = starts[k + 1][0] - 1 if k + 1 < len(starts) else last
            chars, newest = self._tally(shas, lines, start, end)
            key = (set(chars), _review(newest, *confirmation)[0])
            run = runs[-1] if runs else None
            if run and (not chars or run["key"] == key):  # a blank stretch, or the same voices
                run["chars"].update(chars)
                for voice, t in newest.items():
                    run["newest"][voice] = max(t, run["newest"].get(voice, 0))
                run["end"] = end
            else:
                run = {"start": start, "end": end, "chars": chars, "newest": newest, "key": key, "heads": []}
                runs.append(run)
            if title is not None:
                run["heads"].append(title)
        return runs

    def sections(self, rel: str, text: str, first: int, last: int) -> list:
        """[(first, last, headings, voice)] over lines first..last of `rel`."""
        doc = self._read(rel, text)
        if doc is None:
            return []
        confirmation = doc[2]
        out = [(r["start"], r["end"], r["heads"],
                _label(r["chars"], r["newest"], _review(r["newest"], *confirmation)[1]))
               for r in self._runs(doc, first, last)]
        return [r for r in out if r[3]]

    def unreviewed(self, rel: str, text: str) -> float:
        """The share of the doc an AI wrote and no person reviewed since, section by section."""
        doc = self._read(rel, text)
        if doc is None:
            return 0.0
        runs = self._runs(doc, 1, len(doc[1]))
        total = sum(sum(r["chars"].values()) for r in runs)
        never = sum(n for r in runs if r["key"][1] == "never"
                    for voice, n in r["chars"].items() if voice[0] == "ai")
        return never / total if total else 0.0
