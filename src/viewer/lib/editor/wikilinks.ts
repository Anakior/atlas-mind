// The docs the editor offers after `[[` (the popup itself is CodeMirror's, see ./codemirror): from
// fileMap, matched on name or path, names starting with the query first, then the most recent. The
// target is always resolvable: the name alone when no other doc bears it, the path otherwise.
import { fileMap } from '../core/tree';
import { WL_TARGET_EXTS } from '../content/content-tree';

type Candidate = { path: string; stem: string; mtime: number; name: string; hay: string };

const stemOf = (name: string) => name.replace(/\.[^.]+$/, '');

export class Wikilinks {
  private candidates: Candidate[] | null = null;
  private stemCount = new Map<string, number>();

  // Built again on the next query: catches the docs created since the last session.
  reset(): void {
    this.candidates = null;
  }

  private build(): Candidate[] {
    this.stemCount.clear();
    const out: Candidate[] = [];

    for (const f of Object.values(fileMap)) {
      if (!WL_TARGET_EXTS.includes(f.ext)) continue;
      const stem = stemOf(f.name);
      const name = stem.toLowerCase();

      this.stemCount.set(name, (this.stemCount.get(name) || 0) + 1);
      out.push({ path: f.path, stem, mtime: f.mtime || 0, name, hay: name + ' ' + f.path.toLowerCase() });
    }

    return out;
  }

  find(query: string): { label: string; detail: string; target: string }[] {
    const all = (this.candidates ??= this.build());
    const q = query.trim().toLowerCase();
    const rank = (c: Candidate) => (c.name.startsWith(q) ? 0 : c.name.includes(q) ? 1 : 2);
    const hits = q
      ? all.filter((c) => c.hay.includes(q)).sort((a, b) => rank(a) - rank(b) || b.mtime - a.mtime)
      : all.slice().sort((a, b) => b.mtime - a.mtime);

    return hits.slice(0, 8).map((c) => ({
      label: c.stem,
      detail: c.path,
      target: this.stemCount.get(c.name)! > 1 ? stemOf(c.path) : c.stem,
    }));
  }
}
