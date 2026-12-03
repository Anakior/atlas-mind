import { test, expect, type Page } from '@playwright/test';
import { mind, open, sourceText } from './mock-mind';

// GOLDEN L — the "On this doc" panel (lib/content/doc-panel.ts): one state, drawn by the runtime.
//   - the outline comes from the Markdown, its ids from the render (a repeated heading gets -2);
//   - the links come from the backlinks index, and one of them opens its doc;
//   - the notes come from the server, and a row opens the note on its passage;
//   - nothing to show: no panel and no handle; Ctrl+J hides it for this doc, and it stays hidden;
//   - beside the editor too: its outline follows the text and takes the editor to a heading, and a
//     link opens in a new tab, so the edit stays.
//   - the text column keeps clear of the panel: centred while there is room for both, beside it if not.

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

test('L6 — the text column keeps clear of the panel, and is centred again when there is room', async ({ page }) => {
  await mind(page, { 'docs/o.md': OUTLINED });
  const room = () =>
    page.evaluate(() => {
      const text = document.getElementById('content')!;
      const box = text.getBoundingClientRect();
      const main = document.querySelector('main')!.getBoundingClientRect();

      return {
        clear: document.getElementById('toc-panel')!.getBoundingClientRect().left - (box.right - parseFloat(getComputedStyle(text).paddingRight)),
        offCentre: Math.abs(box.left - main.left - (main.right - box.right)),
      };
    });

  await page.setViewportSize({ width: 1200, height: 800 });
  await open(page, 'docs/o.md');
  await expect(panel(page)).toBeVisible();
  expect((await room()).clear).toBeGreaterThanOrEqual(0);

  await page.keyboard.press('e'); // the editor lives in the same column
  await page.locator('#md-editor .cm-content').waitFor();
  expect((await room()).clear).toBeGreaterThanOrEqual(0);
  await page.keyboard.press('Escape');

  await page.setViewportSize({ width: 2200, height: 800 });
  expect((await room()).offCentre).toBeLessThan(2);
});

test('L5 — beside the editor, the outline follows the text and takes the editor there; a link opens in a new tab', async ({ page, context }) => {
  await backlinks(page, { 'docs/o.md': { in: ['docs/b.md'], out: [] } });
  await mind(page, { 'docs/o.md': OUTLINED, 'docs/b.md': '# B\n\nsee [[o]]\n' });
  await open(page, 'docs/o.md');
  await page.keyboard.press('e');
  await page.locator('#md-editor .cm-content').waitFor();
  const entries = page.locator('#toc-list a');

  await expect(panel(page)).toBeVisible();
  await expect(entries).toHaveText(['Start', 'Detail', 'Start']);
  await page.keyboard.press('Control+End');
  await page.keyboard.type('\n## Added');
  await expect(entries).toHaveText(['Start', 'Detail', 'Start', 'Added']);

  await entries.nth(1).click();
  await page.keyboard.type('X');
  await expect.poll(() => sourceText(page)).toContain('\nX### Detail\n');

  const [tab] = await Promise.all([context.waitForEvent('page'), page.locator('#toc-links [data-conn="docs/b.md"]').click()]);

  await tab.waitForLoadState('domcontentloaded');
  expect(decodeURIComponent(new URL(tab.url()).hash)).toBe('#docs/b.md');
  await expect(page.locator('#md-editor')).toHaveCount(1);
});
