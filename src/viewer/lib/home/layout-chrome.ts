import { byId, treeEl } from '../core/dom-refs';
import { t } from '../core/i18n';

// The viewer's layout chrome: the menu, folded to a column of icons (Ctrl+B) on a computer, a drawer on
// a phone. Its entry points (toggleSidebar / isMobile) are public methods on the exported layoutChrome
// singleton, imported by graph/command-palette.ts, graph/keyboard-router.ts, graph/todo-surface.ts and
// home/side-nav.ts. The "On this doc" panel is content/doc-panel.ts.
const MORPH_MS = 190; // the menu's width transition (12-shell.css), plus a frame

export class LayoutChrome {
  private sidebarCollapsed = localStorage.getItem('sidebar-collapsed') === '1';
  private morphTimer = 0;

  isMobile(): boolean {
    return window.matchMedia('(max-width: 767px)').matches;
  }

  // Folded, the menu stays as a column of icons (a drawer on a phone, never folded there). Its
  // entries lose their labels, so the labels become their tooltips.
  applySidebar(): void {
    const rail = this.sidebarCollapsed && !this.isMobile();

    sidebarEl.classList.toggle('is-rail', rail);
    sidebarShowInline.classList.toggle('hidden', !this.isMobile());
    sidebarToggle.dataset.tip = t(rail ? 'expandSidebar' : 'collapseSidebar');
    sidebarEl.querySelectorAll<HTMLElement>('.side-link:not([data-i18n-tip])').forEach((a) => {
      if (rail) a.dataset.tip = a.querySelector('span:not(.side-badge)')?.textContent?.trim() || '';
      else delete a.dataset.tip;
    });
  }

  toggleSidebar(): void {
    if (this.isMobile()) {
      document.body.classList.toggle('sidebar-open');

      return;
    }

    this.sidebarCollapsed = !this.sidebarCollapsed;
    localStorage.setItem('sidebar-collapsed', this.sidebarCollapsed ? '1' : '0');
    // Only the width moves: the content is hidden while it does (it would reflow on the way), then
    // fades back in at its new layout.
    sidebarEl.classList.add('is-morphing');
    this.applySidebar();
    clearTimeout(this.morphTimer);
    this.morphTimer = window.setTimeout(() => sidebarEl.classList.remove('is-morphing'), MORPH_MS);
  }
}

const sidebarEl = byId('sidebar');
const sidebarToggle = byId('sidebar-toggle');
const sidebarShowInline = byId('sidebar-show-inline');
const sidebarBackdrop = byId('sidebar-backdrop');

export const layoutChrome = new LayoutChrome();

sidebarBackdrop.addEventListener('click', () => document.body.classList.remove('sidebar-open'));
treeEl.addEventListener('click', (e) => {
  if (layoutChrome.isMobile() && (e.target as Element).closest('a[data-path]')) document.body.classList.remove('sidebar-open');
});
window.addEventListener('resize', () => {
  if (!layoutChrome.isMobile()) document.body.classList.remove('sidebar-open');
  layoutChrome.applySidebar();
});

sidebarToggle.addEventListener('click', () => layoutChrome.toggleSidebar());
sidebarShowInline.addEventListener('click', () => layoutChrome.toggleSidebar());
layoutChrome.applySidebar();
