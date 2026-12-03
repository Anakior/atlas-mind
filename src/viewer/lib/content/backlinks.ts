// The open doc's links, for the "On this doc" panel (doc-panel.ts, which draws them): incoming and
// outgoing wikilinks from the backlinks index, plus the docs that share its tags.
//
// loadBacklinksIndex / renderBacklinksFor stay module-level functions over the `let` caches below
// (rather than a class) because boot/bootstrap.ts resets backlinksIndex / backlinksLoading on reload
// via the exported setters, and a class field can't be reassigned from another module (mirrors
// content-tree.ts's loadContent + contentCache). renderBacklinksFor is called by doc-renderer.ts, and
// loadBacklinksIndex is read by graph/mind-graph.ts.

import { IS_OFFLINE_BUILD, EMBED_BACKLINKS } from '../core/data-csrf';
import { currentView, editMode } from '../core/state';
import { fileMap } from '../core/tree';
import { docRenderer } from './doc-renderer';
import { openDocInNewTab } from './doc-links';
import { docPanel } from './doc-panel';

// Value type of backlinksIndex; single-file, so not promoted to interface/.
export interface BacklinkEntry {
  out: string[];
  in: string[];
}

// Lazy caches, reset to null by boot/bootstrap.ts on reload (via the exported setters) — hence module-level `let`s.
export let backlinksIndex: Record<string, BacklinkEntry> | null = null;

export function setBacklinksIndex(v: Record<string, BacklinkEntry> | null): void {
  backlinksIndex = v;
}

export let backlinksLoading: Promise<Record<string, BacklinkEntry>> | null = null;

export function setBacklinksLoading(v: Promise<Record<string, BacklinkEntry>> | null): void {
  backlinksLoading = v;
}

export async function loadBacklinksIndex(): Promise<Record<string, BacklinkEntry>> {
  if (backlinksIndex) return backlinksIndex;

  if (backlinksLoading) return backlinksLoading;
  backlinksLoading = (async () => {
    if (IS_OFFLINE_BUILD) {
      backlinksIndex = EMBED_BACKLINKS || {};
    } else {
      try {
        const res = await fetch('/_backlinks.json', { cache: 'no-cache' });

        backlinksIndex = res.ok ? await res.json() : {};
      } catch (e) {
        backlinksIndex = {};
      }
    }

    return backlinksIndex!;
  })();

  return backlinksLoading;
}

// The open doc's links in the panel: the docs that link to it, those it links to, and those that
// share its tags (most shared first, then the most recent). Beside the editor, one opens in a new tab.
export async function renderBacklinksFor(file: FileNode): Promise<void> {
  const view = currentView();
  const idx = await loadBacklinksIndex();

  if (currentView() !== view) return; // user changed page mid-load
  const entry = idx[file.path] || { out: [], in: [] };
  const resolve = (paths: string[] | undefined): FileNode[] =>
    (paths || []).map((p) => fileMap[p]).filter((f): f is FileNode => !!f);
  const incoming = resolve(entry.in);
  const outgoing = resolve(entry.out);
  const tagSet = new Set(file.tags || []);
  const shared = (f: FileNode): number => (f.tags || []).filter((tg) => tagSet.has(tg)).length;
  const related = tagSet.size
    ? Object.values(fileMap)
        .filter((f) => f.ext === '.md' && f.path !== file.path && shared(f) > 0)
        .sort((a, b) => shared(b) - shared(a) || (b.mtime || 0) - (a.mtime || 0))
        .slice(0, 8)
    : [];

  docPanel.setLinks(incoming.length || outgoing.length || related.length
    ? { incoming, outgoing, related, open: (f) => (editMode ? openDocInNewTab(f) : void docRenderer.open(f)) }
    : null);
}
