import { test, expect } from '@playwright/test';
import { mind, open } from './mock-mind';

// GOLDEN E — the source editor keeps its caret, selection and focus while the live preview re-renders.
//
// Invariant: the split editor builds two siblings, #md-editor (CodeMirror) and #md-preview. The
// debounced change handler rewrites ONLY the preview (lib/editor/editor.ts, changed()); the editor's
// DOM is never recreated, so focus and selection survive. We corrupt #md-preview with a sentinel the
// re-render then overwrites (proof it ran), select while it is pending, and check that typing after it
// replaces that selection.

// A fetch made by the service worker skips page.route: no worker, so the doc comes from the mock.
test.use({ serviceWorkers: 'block' });

test('E — editor caret/selection survive the preview re-render', async ({ page }) => {
  await mind(page, { 'docs/e.md': '# Editing keeps its place\n\nbody\n' });
  await open(page, 'docs/e.md');
  await page.keyboard.press('e');

  const firstLine = page.locator('#md-editor .cm-line').first();
  await firstLine.waitFor();
  const before = (await firstLine.textContent())!;

  await page.evaluate(() => {
    (window as unknown as { __cm: Element | null }).__cm = document.querySelector('#md-editor .cm-editor');
    document.getElementById('md-preview')!.innerHTML = '__SENTINEL__';
  });
  await page.keyboard.press('Control+Home');
  await page.keyboard.type('X');
  for (let i = 0; i < 3; i++) await page.keyboard.press('Shift+ArrowRight');

  // Past the 150ms debounce, the handler overwrites the sentinel with the rendered doc.
  await page.waitForFunction(
    () => document.getElementById('md-preview')!.innerHTML !== '__SENTINEL__',
    null,
    { timeout: 2_000 },
  );
  const state = await page.evaluate(() => ({
    sameEditor: (window as unknown as { __cm: Element | null }).__cm === document.querySelector('#md-editor .cm-editor'),
    focused: !!document.activeElement?.closest('#md-editor'),
    previewLen: document.getElementById('md-preview')!.innerHTML.length,
  }));

  expect(state.previewLen).toBeGreaterThan(0);
  expect(state.sameEditor).toBe(true);
  expect(state.focused).toBe(true);

  await page.keyboard.type('Z');
  await expect(firstLine).toHaveText('XZ' + before.slice(3));
});
