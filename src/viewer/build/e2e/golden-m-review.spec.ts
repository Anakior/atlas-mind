import { test, expect, type Page } from '@playwright/test';

// GOLDEN M — « Relu »: a note an AI wrote and nobody reviewed has the button tinted, its share in
// the tooltip; a click confirms it and leaves a check; a reader who may not edit has none, nor has
// the edit bar. The tree, the docs and /api/review are mocked, like golden I.

test.use({ serviceWorkers: 'block' });

const NOTE = '# Plan\n\nOn passe le paiement en trois étapes.\n';

async function mind(page: Page, state: { reviewed_at: number | null; unreviewed: number; can_review: boolean }) {
  const posted: unknown[] = [];

  await page.route('**/api/tree', (route) => route.fulfill({
    json: { name: 'root', type: 'dir', children: [{ name: 'notes', type: 'dir', children: [
      { name: 'plan.md', type: 'file', path: 'notes/plan.md', ext: '.md', mtime: 1781890000, words: 7, tags: [] }] }] },
  }));
  await page.route(/\/notes\/plan\.md(\?|$)/, (route) => route.fulfill({ body: NOTE, contentType: 'text/markdown' }));
  await page.route('**/api/review*', (route) => {
    if (route.request().method() === 'POST') {
      posted.push(route.request().postDataJSON());

      return route.fulfill({ json: { reviewed_at: 1781900000, unreviewed: 0, can_review: true } });
    }

    return route.fulfill({ json: state });
  });

  return posted;
}

async function open(page: Page) {
  await page.goto('/#' + encodeURIComponent('notes/plan.md'), { waitUntil: 'domcontentloaded' });
  await page.waitForSelector('#content h1');
}

test('M1 — tinted while an AI wrote it unreviewed, a check once confirmed', async ({ page }) => {
  const posted = await mind(page, { reviewed_at: null, unreviewed: 0.77, can_review: true });

  await open(page);
  const button = page.locator('#btn-review');

  await expect(button).toBeVisible();
  await expect(button).toHaveClass(/is-due/);
  await expect(button).toHaveAttribute('title', /77/);
  await button.click();
  await expect(button).toHaveClass(/is-done/);
  await expect(button).toBeDisabled();
  expect(posted).toEqual([{ path: 'notes/plan.md' }]);
});

test('M2 — none for a reader who may not edit', async ({ page }) => {
  await mind(page, { reviewed_at: null, unreviewed: 0.77, can_review: false });
  const answered = page.waitForResponse('**/api/review*');

  await open(page);
  await answered;
  await expect(page.locator('#btn-edit')).toBeVisible();
  await expect(page.locator('#btn-review')).toBeHidden();
});

test('M3 — plain on a person’s note, and out of the edit bar', async ({ page }) => {
  await mind(page, { reviewed_at: null, unreviewed: 0, can_review: true });
  await open(page);
  await expect(page.locator('#btn-review')).toBeVisible();
  await expect(page.locator('#btn-review')).not.toHaveClass(/is-due|is-done/);
  await page.locator('#btn-edit').click();
  await expect(page.locator('#btn-save')).toBeVisible();
  await expect(page.locator('#btn-review')).toBeHidden();
});
