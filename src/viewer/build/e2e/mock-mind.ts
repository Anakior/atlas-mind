import type { Page } from '@playwright/test';

// A mind of mocked docs for the goldens that set the one they need (page.route), and the source
// editor driven as a person would: its text typed in, read back from its view.

export function file(path: string, mtime = 1781890000) {
  return { name: path.split('/').pop(), type: 'file', path, ext: '.' + path.split('.').pop(), mtime, words: 10, tags: [] };
}

export function treeOf(...files: ReturnType<typeof file>[]) {
  const dirs = new Map<string, ReturnType<typeof file>[]>();

  for (const f of files) {
    const dir = f.path.split('/')[0];

    dirs.set(dir, [...(dirs.get(dir) || []), f]);
  }

  return { name: 'root', type: 'dir', children: [...dirs].map(([name, children]) => ({ name, type: 'dir', children })) };
}

// Serve `docs` (path → markdown) and a tree of them; returns a setter to change the tree later.
export async function mind(page: Page, docs: Record<string, string>, mtimes: Record<string, number> = {}) {
  let tree = treeOf(...Object.keys(docs).map((p) => file(p, mtimes[p])));

  await page.route('**/api/tree', (route) => route.fulfill({ json: tree }));
  for (const path of Object.keys(docs)) {
    await page.route(new RegExp('/' + path.replace(/[.*+?^${}()|[\]\\/]/g, '\\$&') + '(\\?|$)'), (route) =>
      route.request().method() === 'GET' ? route.fulfill({ body: docs[path], contentType: 'text/markdown' }) : route.fallback());
  }

  return (next: ReturnType<typeof treeOf>) => {
    tree = next;
  };
}

export async function open(page: Page, path: string) {
  await page.goto('/#' + encodeURIComponent(path), { waitUntil: 'domcontentloaded' });
  await page.waitForSelector('#content h1');
}

// Replace the editor's text, line by line (Enter between lines: no list in the text, nothing continues).
export async function typeSource(page: Page, text: string) {
  await page.locator('#md-editor .cm-content').click();
  await page.keyboard.press('Control+A');
  await page.keyboard.press('Delete');
  for (const [i, line] of text.split('\n').entries()) {
    if (i) await page.keyboard.press('Enter');
    if (line) await page.keyboard.type(line);
  }
}

// The doc as the editor holds it (the lines on screen are the live preview), read where CodeMirror's
// own EditorView.findFromDOM finds its view: an internal path, fine for a test.
export async function sourceText(page: Page): Promise<string> {
  return page.locator('#md-editor .cm-content').evaluate((el) => (el as any).cmTile.root.view.state.doc.toString());
}
