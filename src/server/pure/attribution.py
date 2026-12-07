"""Commits an AI wrote without saying so: an agent committing straight in git, before the
X-Atlas-Author trailer or on a clone without the hook that adds it. Read as a person's, their
text would pass for the owner's own words. A git-tracked JSON at ROOT/.attribution.json lists
them, so every copy of the mind reads the same history. It only ever adds an AI mark, never
takes one off: whoever can push can already commit without a trailer, a forged file buys nothing."""
import json

import server as _s

_cache = {"stamp": None, "commits": {}}


def _file():
    return _s.CONFIG.root / ".attribution.json"


def _known() -> dict:
    """{full sha: AI family} (empty on a missing or unreadable file), re-read when it changes."""
    try:
        st = _file().stat()
    except OSError:
        return {}
    stamp = (st.st_mtime_ns, st.st_size)
    if _cache["stamp"] != stamp:
        try:
            data = json.loads(_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        commits = data.get("ai_commits") if isinstance(data, dict) else None
        pairs = commits.items() if isinstance(commits, dict) else ()
        _cache.update(stamp=stamp, commits={sha: family.strip() for sha, family in pairs
                                            if isinstance(family, str) and family.strip()})
    return _cache["commits"]


def reader():
    """(sha, X-Atlas-Author trailer value) -> AI family, or None for a person's commit: the
    trailer first, else this list. Taken once per git log, the file is not stat'ed per commit."""
    known = _known()
    return lambda sha, trailer: _s.parse_ai_trailer(trailer) or known.get(sha)
