import { test, expect, type Page } from '@playwright/test';
import { mind, open, sourceText } from './mock-mind';

// GOLDEN K — the source editor (CodeMirror, loaded on the first edit) helps write Markdown and never
// writes a doc it did not change.
//   - a list goes on with Enter, Ctrl+B wraps, Ctrl+Z takes it back;
//   - `[[` offers the docs, and the one picked is closed; nothing is offered after `|` (an alias);
//   - Ctrl+F opens the editor's own search, in the page's language;
//   - saving with nothing changed sends nothing: the file stays as it was, to the byte.
//   - the live preview: the doc reads as it will, the edited line shows its marks, a box ticks with
//     one character, a link opens in a new tab on Ctrl+click and is edited on a plain click; the
//     frontmatter reads as properties and a table as a table, until a click brings their Markdown.
//   - a long list item wraps under its text, not under its bullet.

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

const line = (page: Page, n: number) => page.locator('#md-editor .cm-line').nth(n);

test('K5 — the doc reads as it will, and the line being edited shows its marks', async ({ page }) => {
  await edit(page, { 'docs/k.md': '# Title\n\nSome **bold** and [[notes/autre|other]].\n\nend', 'notes/autre.md': '# Autre\n' });
  const size = (n: number) => line(page, n).evaluate((el) => parseFloat(getComputedStyle(el).fontSize));

  await expect(line(page, 0)).toHaveText('Title');
  await expect(line(page, 0)).toHaveClass(/cm-h1/);
  expect(await size(0)).toBeGreaterThan((await size(2)) * 1.3);
  await expect(line(page, 2)).toHaveText('Some bold and other.');
  await expect(line(page, 2).locator('.cm-wikilink')).toHaveText('other');

  await line(page, 2).click();
  await expect(line(page, 2)).toHaveText('Some **bold** and [[notes/autre|other]].');
  await expect(line(page, 0)).toHaveText('Title');
});

test('K6 — a box ticks with a click, and the save writes that one character', async ({ page }) => {
  const sent: { content: string }[] = [];

  await page.route('**/api/file', (route) => {
    if (route.request().method() !== 'PUT') return route.fallback();
    sent.push(route.request().postDataJSON());

    return route.fulfill({ json: { ok: true, mtime: 1781890100 } });
  });
  await edit(page, { 'docs/k.md': '# K\n\n- [ ] task\n\nend' });

  await page.locator('#md-editor input.cm-task').click();
  await expect.poll(() => sourceText(page)).toBe('# K\n\n- [x] task\n\nend');
  await expect(page.locator('#md-editor input.cm-task')).toBeChecked();
  await page.locator('#btn-save').click();

  await expect(page.locator('#md-editor')).toHaveCount(0);
  expect(sent.map((b) => b.content)).toEqual(['# K\n\n- [x] task\n\nend']);
});

test('K7 — Ctrl+click opens a link in a new tab and the edit stays; a plain click edits it', async ({ page, context }) => {
  await edit(page, { 'docs/k.md': '# K\n\nsee [[notes/autre|other]]\n\nend', 'notes/autre.md': '# Autre\n' });
  const pill = page.locator('#md-editor .cm-wikilink');
  const [tab] = await Promise.all([context.waitForEvent('page'), pill.click({ modifiers: ['ControlOrMeta'] })]);

  await tab.waitForLoadState('domcontentloaded');
  expect(decodeURIComponent(new URL(tab.url()).hash)).toBe('#notes/autre.md');
  await expect(page.locator('#md-editor')).toHaveCount(1);

  await pill.click();
  await expect(line(page, 2)).toHaveText('see [[notes/autre|other]]');
});

test('K8 — the frontmatter reads as properties and a table as a table; a click brings their Markdown', async ({ page }) => {
  await mind(page, { 'docs/k.md': '---\ntags: [plan, v3]\n---\n# K\n\n| Name | Size |\n| --- | --- |\n| **Editor** | L |\n\nend' });
  await open(page, 'docs/k.md');
  await page.keyboard.press('e');
  const table = page.locator('#md-editor .cm-table-block');

  await expect(page.locator('#md-editor .cm-properties .cm-prop-pill')).toHaveText(['plan', 'v3']);
  await expect(table.locator('th')).toHaveText(['Name', 'Size']);
  await expect(table.locator('td strong')).toHaveText('Editor');

  await table.click();
  await expect(table).toHaveCount(0);
  await expect(page.locator('#md-editor .cm-line.cm-table').first()).toHaveText('| Name | Size |');
  await page.locator('#md-editor .cm-properties').click();
  await expect(page.locator('#md-editor .cm-line').nth(1)).toHaveText('tags: [plan, v3]');
  await expect(page.locator('#md-editor .cm-table-block')).toHaveCount(1); // the cursor left the table
});

test('K9 — a long list item wraps under its text, not under its bullet, on the cursor\'s line too', async ({ page }) => {
  const long = 'item '.repeat(60).trim();

  await edit(page, { 'docs/k.md': `# K\n\n- ${long}\n\nend` });
  // The text's first line starts after the bullet; the next ones start at that same place.
  const lefts = () =>
    line(page, 2).evaluate((el) => {
      const text = [...el.childNodes].find((n) => n.nodeType === Node.TEXT_NODE && n.textContent!.includes('item'))!;
      const range = document.createRange();
      const start = text.textContent!.indexOf('item');

      range.setStart(text, start);
      range.setEnd(text, start + 1);
      const first = range.getBoundingClientRect().left;

      range.setStart(text, start);
      range.setEnd(text, text.textContent!.length);
      const lines = [...range.getClientRects()];

      return { first, wrapped: lines.length > 1 ? lines[1].left : null, bullet: el.getBoundingClientRect().left };
    });

  await expect.poll(async () => (await lefts()).wrapped).not.toBeNull();
  let at = await lefts();
  expect(at.first - at.bullet).toBeGreaterThan(8);
  expect(Math.abs(at.wrapped! - at.first)).toBeLessThan(2);

  await line(page, 2).click({ position: { x: 40, y: 5 } }); // its Markdown shows: `- ` instead of the dot
  await expect(line(page, 2)).toContainText('- item');
  await expect.poll(async () => { at = await lefts(); return Math.abs(at.wrapped! - at.first); }).toBeLessThan(2);
});
