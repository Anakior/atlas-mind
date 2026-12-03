import { test, expect, type Page } from '@playwright/test';
import { mind, open } from './mock-mind';

// GOLDEN L — the "On this doc" panel (lib/content/doc-panel.ts): one state, drawn by the runtime.
//   - the outline comes from the Markdown, its ids from the render (a repeated heading gets -2);
//   - the links come from the backlinks index, and one of them opens its doc;
//   - the notes come from the server, and a row opens the note on its passage;
//   - nothing to show: no panel and no handle; Ctrl+J hides it for this doc, and it stays hidden;
//   - never beside the editor, back once the edit is over.

test.use({ serviceWorkers: 'block' });

const OUTLINED = '# Outlined\n\n## Start\n\ntext\n\n### Detail\n\nmore\n\n## Start\n\nagain\n';

async function backlinks(page: Page, index: Record<string, { in: string[]; out: string[] }>) {
  await page.route('**/_backlinks.json', (route) => route.fulfill({ json: index }));
}

const panel = (page: Page) => page.locator('#toc-panel');

test('L1 — the outline comes from the Markdown, and each entry finds its heading', async ({ page }) => {
  await mind(page, { 'docs/o.md': OUTLINED });
  await open(page, 'docs/o.md');

  const entries = page.locator('#toc-list a');

  await expect(panel(page)).toBeVisible();
  await expect(entries).toHaveText(['Start', 'Detail', 'Start']);
  const ids = await entries.evaluateAll((as) => as.map((a) => a.getAttribute('href')!.slice(1)));

  expect(ids).toEqual(['user-content-start', 'user-content-detail', 'user-content-start-2']);
  for (const id of ids) await expect(page.locator('#content [id="' + id + '"]')).toHaveCount(1);
});

test('L2 — the links come from the index, and one opens its doc', async ({ page }) => {
  await backlinks(page, { 'docs/a.md': { in: ['docs/b.md'], out: [] } });
  await mind(page, { 'docs/a.md': '# A\n\ntext\n', 'docs/b.md': '# B\n\nsee [[a]]\n' });
  await open(page, 'docs/a.md');

  await expect(page.locator('#toc-links')).toContainText('b.md');
  await page.locator('#toc-links [data-conn="docs/b.md"]').click();

  await expect(page.locator('#content h1')).toHaveText('B');
  await expect(panel(page)).toBeHidden(); // b has no links, no outline, no notes
  await expect(page.locator('#toc-show')).toBeHidden();
});

test('L3 — the notes come from the server, and a row opens the note on its passage', async ({ page }) => {
  await page.route('**/api/notes?*', (route) =>
    route.request().method() === 'GET'
      ? route.fulfill({
        json: [{ id: 'n1', exact: 'precious words', prefix: 'some ', suffix: ' here', pos: 0, note: 'Keep this.', created: 1781890000 }],
      })
      : route.fallback());
  await mind(page, { 'docs/n.md': '# N\n\nsome precious words here\n' });
  await open(page, 'docs/n.md');

  const row = page.locator('#toc-notes [data-note-id="n1"]');

  await expect(row).toContainText('Keep this.');
  await expect(page.locator('#content mark.kb-annot[data-note-id="n1"]')).toHaveText('precious words');
  await row.click();
  await expect(page.locator('#kb-note-pop')).toContainText('Keep this.');
});

test('L4 — Ctrl+J hides the panel for this doc, and it stays hidden', async ({ page }) => {
  await mind(page, { 'docs/o.md': OUTLINED, 'docs/p.md': OUTLINED.replace('Outlined', 'Other') });
  await open(page, 'docs/o.md');
  await expect(panel(page)).toBeVisible();

  await page.keyboard.press('Control+j'); // lower case, as a real Ctrl+J reports it
  await expect(panel(page)).toBeHidden();
  await expect(page.locator('#toc-show')).toBeVisible();

  await open(page, 'docs/p.md');
  await expect(panel(page)).toBeVisible(); // another doc
  await open(page, 'docs/o.md');
  await expect(panel(page)).toBeHidden(); // kept for this one

  await page.locator('#toc-show').click();
  await expect(panel(page)).toBeVisible();
});

test('L5 — never beside the editor, back once the edit is over', async ({ page }) => {
  await mind(page, { 'docs/o.md': OUTLINED });
  await open(page, 'docs/o.md');
  await expect(panel(page)).toBeVisible();

  await page.keyboard.press('e');
  await page.locator('#md-editor .cm-content').waitFor();
  await expect(panel(page)).toBeHidden();
  await expect(page.locator('#toc-show')).toBeHidden();

  await page.locator('#btn-cancel').click();
  await expect(page.locator('#md-editor')).toHaveCount(0);
  await expect(panel(page)).toBeVisible();
});
