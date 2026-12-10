"""The chasse gardée: an AI writes freely over an AI's text, but a person's own words it may only
propose to change. Its change then waits in the person's inbox, where one click applies it.

The item carries the change sealed in a comment the page does not show: the doc's text it
started from and the lines it replaces, so that applying it merges with whatever the doc became
since, as a save from the editor does. Pure: the IO is the caller's."""
import base64
import difflib
import json
import re
import zlib

# The item's last line: the diff above it shows the AI's own text, which may hold a seal too.
_SEAL_RE = re.compile(r"<!-- atlas-proposal ([A-Za-z0-9+/=]+) -->\s*\Z")


def _norm(line: str) -> str:
    return " ".join(line.split())  # a change of spacing alone is no change of words


def touched(protected: set, before: str, after: str) -> list:
    """The lines (1-based) among `protected` (0-based) that `after` rewrites or drops from
    `before`. Lines added beside them touch nothing."""
    a = [_norm(x) for x in before.split("\n")]
    b = [_norm(x) for x in after.split("\n")] if after is not None else []
    ops = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    return [i + 1 for op, i1, i2, _, _ in ops if op in ("replace", "delete") for i in range(i1, i2) if i in protected]


def seal(path: str, before: str, after, ai) -> str:
    """The comment that carries AI `ai`'s change of `path` from `before` to `after` (None: its
    deletion)."""
    a = before.splitlines(keepends=True)
    change = {"path": path, "before": before, "ai": ai}
    if after is None:
        change["delete"] = True
    else:
        b = after.splitlines(keepends=True)
        sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
        change["ops"] = [[i1, i2, b[j1:j2]] for op, i1, i2, j1, j2 in sm.get_opcodes() if op != "equal"]
    packed = base64.b64encode(zlib.compress(json.dumps(change, ensure_ascii=False).encode("utf-8"), 9))
    return f"<!-- atlas-proposal {packed.decode('ascii')} -->"


def unseal(item: str):
    """The change an inbox item carries, {path, before, after, ai} (after None: delete the doc),
    or None for an item that carries none or a damaged one."""
    m = _SEAL_RE.search(item)
    if not m:
        return None
    try:
        change = json.loads(zlib.decompress(base64.b64decode(m.group(1))).decode("utf-8"))
        after = None
        if not change.get("delete"):
            lines, out, at = change["before"].splitlines(keepends=True), [], 0
            for i1, i2, new in change["ops"]:
                out += lines[at:i1] + new
                at = i2
            after = "".join(out + lines[at:])
        return {"path": change["path"], "before": change["before"], "after": after, "ai": change.get("ai")}
    except (ValueError, KeyError, TypeError, zlib.error):
        return None
