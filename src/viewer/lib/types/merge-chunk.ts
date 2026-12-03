// One piece of a save that met a doc changed meanwhile (src/server/pure/merge3.py): text both
// sides agree on, or a passage each side changed its own way, mine against the one saved meanwhile.
type MergeChunk = { text: string } | { mine: string; theirs: string };
