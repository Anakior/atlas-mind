import { test, expect } from '@playwright/test';

// GOLDEN N — an AI's change to a person's words, in the inbox.
//
// The card says which doc it changes and offers Apply where Keep would be: no folder to file it
// under, it lands in that doc. Apply (K too) posts `apply`; when the doc changed on the same lines
// meanwhile (409), the card comes back and says to make the change by hand.

test.use({ serviceWorkers: 'block' });

const activity = {
  events: [{
    author: 'Dev Local', email: 'dev@local', date: new Date().toISOString(),
    type: 'edit', title: 'Welcome', paths: ['welcome.md'], short_sha: 'abc1234',
    subject: 'edited welcome', ai: null,
  }],
};

const ITEM = '# Change to plan\n\nAn AI proposes this change to [[notes/plan.md]].\n';

test('N — Apply stands in for Keep, and a conflict brings the card back', async ({ page }) => {
  const posted: unknown[] = [];
  const inbox = [{
    path: 'inbox/dev/claude/change-to-plan.md', title: 'Change to plan', source: 'claude', type: 'proposal',
    confidence: 0.5, suggest_dest: 'notes', preview: 'An AI proposes this change.', proposes: 'notes/plan.md',
    captured_at: Math.floor(Date.now() / 1000) - 120,
  }];

  await page.route('**/api/activity*', (route) => route.fulfill({ json: activity }));
  await page.route('**/api/inbox*', (route) => route.fulfill({ json: { inbox } }));
  await page.route('**/inbox/dev/claude/change-to-plan.md*', (route) => route.fulfill({ body: ITEM, contentType: 'text/markdown' }));
  await page.route('**/api/inbox/action', (route) => {
    posted.push(route.request().postDataJSON());

    return route.fulfill({ status: 409, json: { error: 'notes/plan.md changed since' } });
  });

  await page.goto('/', { waitUntil: 'domcontentloaded' });
  const card = page.locator('#home-card-inbox');

  await expect(card.locator('.ibx-proposal .doc')).toHaveText('notes/plan.md');
  await expect(card.locator('.ibx-dest')).toHaveCount(0);
  await expect(card.locator('.ibx-btn.keep')).toContainText(/Appliquer|Apply/);

  await card.locator('.ibx-btn.keep').click();
  await expect.poll(() => posted).toEqual([{ action: 'apply', path: 'inbox/dev/claude/change-to-plan.md' }]);
  await expect(page.locator('.atlas-toast')).toContainText(/à la main|by hand/);
  await expect(card.locator('.ibx-title')).toHaveText('Change to plan');
});
