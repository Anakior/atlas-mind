"""Three-way merge of a doc, line by line: the text an edit started from (base), the edit
(mine) and what was saved meanwhile (theirs). Changes to different lines of base merge;
changes that overlap or touch come back as a conflict holding both versions, as in git."""
from difflib import SequenceMatcher


def _hunks(base, other, side):
    """The (start, end, lines, side) changes turning base[start:end] into lines."""
    ops = SequenceMatcher(None, base, other, autojunk=False).get_opcodes()
    return [(i1, i2, other[j1:j2], side) for tag, i1, i2, j1, j2 in ops if tag != "equal"]


def _side(base, start, end, hunks):
    """base[start:end] as one side wrote it: its hunks, all inside that range, applied."""
    out, at = [], start
    for i1, i2, lines, _ in hunks:
        out += base[at:i1] + lines
        at = i2
    return "".join(out + base[at:end])


def _add(chunks, text):
    if not text:
        return
    if chunks and "text" in chunks[-1]:
        chunks[-1]["text"] += text
    else:
        chunks.append({"text": text})


def merge(base: str, mine: str, theirs: str) -> list:
    """The merged doc as chunks, in order: {"text"} where the sides agree or one alone
    changed, {"mine", "theirs"} where both changed the same lines differently."""
    b = base.splitlines(keepends=True)
    hunks = sorted(_hunks(b, mine.splitlines(keepends=True), "mine")
                   + _hunks(b, theirs.splitlines(keepends=True), "theirs"),
                   key=lambda hk: (hk[0], hk[1]))
    chunks, at, k = [], 0, 0
    while k < len(hunks):
        start, end = hunks[k][0], hunks[k][1]
        group = [hunks[k]]
        k += 1
        while k < len(hunks) and hunks[k][0] <= end:
            end = max(end, hunks[k][1])
            group.append(hunks[k])
            k += 1
        _add(chunks, "".join(b[at:start]))
        sides = {s: _side(b, start, end, [hk for hk in group if hk[3] == s])
                 for s in {hk[3] for hk in group}}
        if len(set(sides.values())) == 1:
            _add(chunks, next(iter(sides.values())))
        else:
            chunks.append({"mine": sides["mine"], "theirs": sides["theirs"]})
        at = end
    _add(chunks, "".join(b[at:]))
    return chunks


def text(chunks: list):
    """The merged text, or None while a conflict is left."""
    if any("text" not in c for c in chunks):
        return None
    return "".join(c["text"] for c in chunks)
