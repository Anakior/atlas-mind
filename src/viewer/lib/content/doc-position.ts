// Where the reader is in the open doc, as a line of it: the passage at the top of the page, under the
// header. The rendered blocks carry the line they start on (data-line, Markdown.renderDoc), so the
// editor opens where the reading was, and reading comes back where the editing was.

import { byId, contentEl } from '../core/dom-refs';

// A line of the doc (from 0; a fraction for a place inside it), and how far below the page's top it is.
export type DocSpot = { line: number; offset: number };

const scroller = () => document.querySelector('main')!;

// The page's visible top, under the sticky header.
export const visibleTop = () => byId('breadcrumb').getBoundingClientRect().bottom;

function blocks(): { el: HTMLElement; line: number }[] {
  return [...contentEl.querySelectorAll<HTMLElement>('[data-line]')].map((el) => ({ el, line: Number(el.dataset.line) }));
}

// The line at the top of the page, and how far below it its block starts; a line inside a block that
// starts above, in proportion. Null at the very top: there, the doc is read from its start.
export function readingSpot(): DocSpot | null {
  if (scroller().scrollTop < 1) return null;
  const top = visibleTop();
  const all = blocks();

  for (let i = 0; i < all.length; i++) {
    const box = all[i].el.getBoundingClientRect();

    if (box.bottom <= top) continue;
    if (box.top >= top) return { line: all[i].line, offset: box.top - top };
    const span = (all[i + 1]?.line ?? all[i].line + 1) - all[i].line;

    return { line: all[i].line + Math.floor(((top - box.top) / box.height) * span), offset: 0 };
  }

  return null;
}

// Back to a spot: the block holding the line, the place of the line inside it in proportion, put
// `offset` below the top of the page.
export function scrollToSpot(spot: DocSpot): void {
  const all = blocks();
  let i = all.length - 1;

  while (i > 0 && all[i].line > spot.line) i--;
  if (i < 0) return;
  const box = all[i].el.getBoundingClientRect();
  const span = (all[i + 1]?.line ?? all[i].line + 1) - all[i].line;
  const y = box.top + (Math.max(0, Math.min(spot.line - all[i].line, span)) / span) * box.height;

  scroller().scrollTop += y - spot.offset - visibleTop();
}
