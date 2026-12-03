import { test, expect, type Page } from '@playwright/test';
import { mind, open, sourceText } from './mock-mind';

// GOLDEN K — the source editor (CodeMirror, loaded on the first edit) helps write Markdown and never
// writes a doc it did not change.
//   - a list goes on with Enter, Ctrl+B wraps, Ctrl+Z takes it back;
//   - `[[` offers the docs, and the one picked is closed; nothing is offered after `|` (an alias);
//   - Ctrl+F opens the editor's own search, in the page's language;
//   - saving with nothing changed sends nothing: the file stays as it was, to the byte.

test.use({ serviceWorkers: 'block' });

async function edit(page: Page, docs: Record<string, string>) {
  await mind(page, docs);
  await open(page, Object.keys(docs)[0]);
  await page.keyboard.press('e');
  await page.locator('#md-editor .cm-content').click();
  await page.keyboard.press('Control+End');
}

test('K1 — a list goes on with Enter, Ctrl+B wraps, Ctrl+Z takes it back', async ({ page }) => {
  await edit(page, { 'docs/k.md': '# K\n\n' });

  await page.keyboard.type('- one');
  await page.keyboard.press('Enter');
  await page.keyboard.type('two');
  await expect.poll(() => sourceText(page)).toBe('# K\n\n- one\n- two');

  await page.keyboard.press('Enter');
  await page.keyboard.press('Enter'); // an empty item ends the list
  await page.keyboard.press('Control+B');
  await page.keyboard.type('bold');
  await expect.poll(() => sourceText(page)).toMatch(/\n\*\*bold\*\*$/);

  await page.keyboard.press('Control+Z');
  await expect.poll(() => sourceText(page)).not.toContain('bold');
});

test('K2 — `[[` offers the docs and closes the link; not after `|`', async ({ page }) => {
  await edit(page, { 'docs/k.md': '# K\n\n', 'notes/projet-alpha.md': '# Alpha\n', 'notes/autre.md': '# Autre\n' });

  await page.keyboard.type('[[proj');
  const options = page.locator('#md-editor .cm-tooltip-autocomplete li');

  await expect(options).toHaveCount(1);
  await expect(options.first()).toContainText('projet-alpha');
  await page.waitForTimeout(150); // CodeMirror ignores Enter for 75 ms after the popup opens
  await page.keyboard.press('Enter');
  await expect.poll(() => sourceText(page)).toBe('# K\n\n[[projet-alpha]]');

  await page.keyboard.press('Enter');
  await page.keyboard.type('[[autre|lab');
  await page.waitForTimeout(300); // past the popup's typing delay
  await expect(page.locator('#md-editor .cm-tooltip-autocomplete')).toHaveCount(0);
});

test('K3 — Ctrl+F opens the editor\'s search, in the page\'s language', async ({ page }) => {
  await edit(page, { 'docs/k.md': '# K\n\nfind me\n' });

  await page.keyboard.press('Control+F');
  const field = page.locator('#md-editor .cm-search input[name="search"]');

  await expect(field).toBeFocused();
  const fr = (await page.evaluate(() => document.documentElement.lang)).startsWith('fr');

  await expect(field).toHaveAttribute('placeholder', fr ? 'Rechercher' : 'Find');
  await page.keyboard.type('find');
  await page.keyboard.press('Enter');
  await expect(page.locator('#md-editor .cm-searchMatch-selected')).toHaveText('find');

  await page.keyboard.press('Escape');
  await expect(page.locator('#md-editor .cm-search')).toHaveCount(0);
  await expect(page.locator('#md-editor .cm-content')).toBeFocused();
});

test('K4 — saving with nothing changed writes nothing', async ({ page }) => {
  const puts: string[] = [];

  await page.route('**/api/file', (route) => {
    if (route.request().method() !== 'PUT') return route.fallback();
    puts.push(route.request().postData()!);

    return route.fulfill({ json: { ok: true, mtime: 1781890100 } });
  });
  // CRLF and a tab: what the editor would normalise if it wrote the doc back.
  await edit(page, { 'docs/k.md': '# K\r\n\r\n\tindented\r\n' });

  await page.keyboard.type('x');
  await page.keyboard.press('Backspace');
  await page.locator('#btn-save').click();

  await expect(page.locator('#md-editor')).toHaveCount(0);
  expect(puts).toEqual([]);
});
