import { test, expect, type Page } from '@playwright/test';
import { mind, open, sourceText } from './mock-mind';

// GOLDEN E — editing keeps its place.
//
// Invariant: Source and the live preview are one CodeMirror, reconfigured (lib/editor/codemirror/
// source-editor.ts, setSource). Its DOM is never rebuilt, so the caret, the selection and the focus
// survive the switch; the choice is kept for the next edit. The editor opens at the passage being
// read, the cursor on it, and reading comes back to the passage being edited (content/doc-position.ts,
// over the data-line of the rendered blocks).

// A fetch made by the service worker skips page.route: no worker, so the doc comes from the mock.
test.use({ serviceWorkers: 'block' });

test('E — Source keeps the editor, its caret, selection and focus, and is kept for the next edit', async ({ page }) => {
  await mind(page, { 'docs/e.md': '# Editing keeps its place\n\nbody **bold**\n' });
  await open(page, 'docs/e.md');
  await page.keyboard.press('e');

  const source = page.locator('.md-toolbar [data-source]');
  const boldLine = page.locator('#md-editor .cm-line').nth(2);

  await expect(boldLine).toHaveText('body bold');
  await page.evaluate(() => {
    (window as unknown as { __cm: Element | null }).__cm = document.querySelector('#md-editor .cm-editor');
  });
  await page.keyboard.press('Control+Home');
  for (let i = 0; i < 3; i++) await page.keyboard.press('Shift+ArrowRight');

  await source.click();
  await expect(source).toHaveAttribute('aria-pressed', 'true');
  await expect(boldLine).toHaveText('body **bold**');
  const state = await page.evaluate(() => ({
    sameEditor: (window as unknown as { __cm: Element | null }).__cm === document.querySelector('#md-editor .cm-editor'),
    focused: !!document.activeElement?.closest('#md-editor'),
  }));

  expect(state.sameEditor).toBe(true);
  expect(state.focused).toBe(true);
  await page.keyboard.type('Z'); // replaces the selection made before the switch, "# E"
  await expect.poll(() => sourceText(page)).toBe('Zditing keeps its place\n\nbody **bold**\n');

  await page.locator('#btn-cancel').click();
  await page.locator('#confirm-ok').click(); // discard the Z
  await expect(page.locator('#md-editor')).toHaveCount(0);
  await page.keyboard.press('e');
  await expect(page.locator('.md-toolbar [data-source]')).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('#md-editor .cm-line').nth(2)).toHaveText('body **bold**');
});

const LONG = '---\ntags: [x]\n---\n# Long\n\n' + Array.from({ length: 40 }, (_, i) => `## Part ${i}\n\n${'text '.repeat(80)}\n`).join('\n');

// Scrolls the page until the block ending with `text` sits 10 px under `bars`; returns that gap.
async function bringUnder(page: Page, blocks: string, text: string, bars: string): Promise<number> {
  return page.evaluate(async ([blocks, text, bars]) => {
    const main = document.querySelector('main')!;
    const gap = () => {
      const el = [...document.querySelectorAll(blocks)].find((e) => e.textContent!.trim().endsWith(text));

      return el ? el.getBoundingClientRect().top - document.querySelector(bars)!.getBoundingClientRect().bottom : null;
    };

    for (let i = 0; i < 40; i++) {
      const g = gap();

      if (g !== null && Math.abs(g - 10) < 2) return g;
      main.scrollTop += g === null ? 500 : g - 10;
      await new Promise((r) => requestAnimationFrame(() => setTimeout(r, 30)));
    }

    return gap() ?? NaN;
  }, [blocks, text, bars]);
}

const gapUnder = (page: Page, blocks: string, text: string, bars: string) =>
  page.evaluate(([blocks, text, bars]) => {
    const el = [...document.querySelectorAll(blocks)].find((e) => e.textContent!.trim().endsWith(text))!;

    return el.getBoundingClientRect().top - document.querySelector(bars)!.getBoundingClientRect().bottom;
  }, [blocks, text, bars]);

test('E2 — the editor opens at the passage being read, and reading comes back to the one edited', async ({ page }) => {
  await mind(page, { 'docs/long.md': LONG });
  await open(page, 'docs/long.md');
  expect(await bringUnder(page, '#content h2', 'Part 20', '#breadcrumb')).toBeCloseTo(10, 0);

  await page.keyboard.press('e');
  await page.locator('#md-editor .cm-content').waitFor();
  await expect.poll(() => gapUnder(page, '#md-editor .cm-line', 'Part 20', '#breadcrumb')).toBeGreaterThan(-15);
  expect(Math.abs((await gapUnder(page, '#md-editor .cm-line', 'Part 20', '#breadcrumb')) - 10)).toBeLessThan(25);
  await page.keyboard.type('X'); // the cursor is on the heading read
  await expect.poll(() => sourceText(page)).toContain('\nX## Part 20\n');
  await page.keyboard.press('Backspace');

  expect(Math.abs((await bringUnder(page, '#md-editor .cm-line', 'Part 30', '#breadcrumb')) - 10)).toBeLessThan(2);
  await page.locator('#btn-cancel').click();
  await expect(page.locator('#md-editor')).toHaveCount(0);
  await expect.poll(() => gapUnder(page, '#content h2', 'Part 30', '#breadcrumb')).toBeGreaterThan(-15);
  expect(Math.abs((await gapUnder(page, '#content h2', 'Part 30', '#breadcrumb')) - 10)).toBeLessThan(25);
});
