import { test, expect } from '@playwright/test';
import { mind, open, sourceText } from './mock-mind';

// GOLDEN E — the Source switch changes how the editor draws the doc, never the editor itself.
//
// Invariant: Source and the live preview are one CodeMirror, reconfigured (lib/editor/codemirror/
// source-editor.ts, setSource). Its DOM is never rebuilt, so the caret, the selection and the focus
// survive the switch; the choice is kept for the next edit.

// A fetch made by the service worker skips page.route: no worker, so the doc comes from the mock.
test.use({ serviceWorkers: 'block' });

test('E — Source keeps the editor, its caret, selection and focus, and is kept for the next edit', async ({ page }) => {
  await mind(page, { 'docs/e.md': '# Editing keeps its place\n\nbody **bold**\n' });
  await open(page, 'docs/e.md');
  await page.keyboard.press('e');

  const source = page.locator('.md-edit [data-source]');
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
  await expect(page.locator('.md-edit [data-source]')).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('#md-editor .cm-line').nth(2)).toHaveText('body **bold**');
});
