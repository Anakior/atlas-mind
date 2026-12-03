// The "On this doc" panel (#toc-panel): the open doc's outline, its links and its passage notes, drawn
// by the runtime from one state. Each part comes from its own source and may land late (the outline
// with the render, the links from the backlinks index, the notes from the server); the panel shows
// once one of them has something, on a doc the reader did not hide it for, beside the editor too
// (which hands in the outline of its text). On a phone it waits behind its handle (#toc-show). Its
// owners hand in their data with what a click does, so this module imports none of them.

import { createApp, h, raw } from '../runtime/atlas-dom';
import { t } from '../core/i18n';
import { relativeDate } from '../core/utils';
import { byId } from '../core/dom-refs';
import { currentFile } from '../core/state';
import { layoutChrome } from '../home/layout-chrome';

export type DocLinks = { incoming: FileNode[]; outgoing: FileNode[]; related: FileNode[]; open(file: FileNode): void };
export type DocNotes = { notes: NoteResolved[]; open(note: NoteResolved, row: Element): void; copy(btn: Element): void };

const HIDDEN_KEY = 'toc-hidden-per-doc';
const COPY_ICON =
  '<svg class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path stroke-linecap="round" stroke-linejoin="round" d="M15.666 3.888A2.25 2.25 0 0 0 13.5 2.25h-3c-1.03 0-1.9.693-2.166 1.638m7.332 0c.055.194.084.4.084.612v0a.75.75 0 0 1-.75.75H9a.75.75 0 0 1-.75-.75v0c0-.212.03-.418.084-.612m7.332 0c.646.049 1.288.11 1.927.184 1.1.128 1.907 1.077 1.907 2.185V19.5a2.25 2.25 0 0 1-2.25 2.25H6.75A2.25 2.25 0 0 1 4.5 19.5V6.257c0-1.108.806-2.057 1.907-2.185a48.208 48.208 0 0 1 1.927-.184"/></svg>';
const SECTION = 'overflow-y-auto scrollbar-thin px-2 pt-2 pb-2 text-xs max-h-[28vh] shrink-0';

const clip = (s: string, n: number) => (s.length > n ? s.slice(0, n) + '…' : s);

function readHidden(): Record<string, boolean> {
  try {
    return JSON.parse(localStorage.getItem(HIDDEN_KEY) || '{}');
  } catch {
    return {}; // corrupt JSON: nothing hidden
  }
}

class DocPanel {
  private readonly el = byId('toc-panel');
  private readonly handle = byId('toc-show');
  private readonly app = createApp(byId('toc-body'), () => this.view());
  private outline: OutlineItem[] = [];
  private jump = DocPanel.toHeading;
  private links: DocLinks | null = null;
  private notes: DocNotes | null = null;
  private hiddenFor = readHidden();
  private openOnPhone = false;

  constructor() {
    byId('toc-close').addEventListener('click', () => this.toggle());
    this.handle.addEventListener('click', () => this.toggle());
    window.addEventListener('resize', () => this.apply());
  }

  // A new doc: its outline now, its links and notes when they come.
  showDoc(outline: OutlineItem[]): void {
    this.outline = outline;
    this.jump = DocPanel.toHeading;
    this.links = null;
    this.notes = null;
    this.openOnPhone = false;
    this.update();
  }

  // A page that is not a doc read here (the home, the settings, a framed file): nothing to show.
  clear(): void {
    this.showDoc([]);
  }

  // The editor's outline, from its text as it changes: an entry takes the editor to its line.
  setOutline(outline: OutlineItem[], jump: (item: OutlineItem) => void): void {
    this.outline = outline;
    this.jump = jump;
    this.update();
  }

  setLinks(links: DocLinks | null): void {
    this.links = links;
    this.update();
  }

  setNotes(notes: DocNotes | null): void {
    this.notes = notes;
    this.update();
  }

  // Shown, hidden or behind its handle, from what it holds and what the reader chose.
  apply(): void {
    const has = !!currentFile && (this.outline.length >= 2 || !!this.links || !!this.notes);
    const hidden = layoutChrome.isMobile() ? !this.openOnPhone : !!currentFile && this.hiddenFor[currentFile.path] === true;
    const shown = has && !hidden;

    this.el.classList.toggle('hidden', !shown);
    this.el.classList.toggle('flex', shown);
    this.handle.classList.toggle('hidden', !has || shown);
  }

  // Ctrl+J, the close button and the handle. On a computer the choice is kept per doc.
  toggle(): void {
    if (!currentFile) return;

    if (layoutChrome.isMobile()) this.openOnPhone = !this.openOnPhone;
    else {
      if (this.hiddenFor[currentFile.path]) delete this.hiddenFor[currentFile.path];
      else this.hiddenFor[currentFile.path] = true;
      localStorage.setItem(HIDDEN_KEY, JSON.stringify(this.hiddenFor));
    }
    this.apply();
  }

  private update(): void {
    this.app.render();
    this.apply();
  }

  private static toHeading(item: OutlineItem): void {
    document.getElementById(item.id)?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  private view() {
    return [this.outlineView(), this.linksView(), this.notesView()];
  }

  // Under two headings an outline says nothing: the section stays empty.
  private outlineView() {
    const items = this.outline.length >= 2 ? this.outline : [];

    return h(
      'nav',
      { key: 'outline', id: 'toc-list', class: 'overflow-y-auto scrollbar-thin p-2 text-xs max-h-[32vh]' + (items.length ? '' : ' hidden') },
      ...items.map((item) =>
        h(
          'a',
          {
            key: item.id,
            href: '#' + item.id,
            class: 'block px-2 py-1 rounded hover:bg-ink-100/5 text-ink-300 hover:text-accent truncate ' +
              (item.level === 3 ? 'pl-5 text-[11px] text-ink-400' : 'font-medium'),
            onClick: (e: Event) => {
              e.preventDefault();
              this.jump(item);
            },
          },
          item.text,
        ),
      ),
    );
  }

  private linksView() {
    const links = this.links;
    const card = (f: FileNode) =>
      h(
        'a',
        {
          key: f.path,
          class: 'block px-2 py-1 rounded hover:bg-ink-100/5 text-ink-300 hover:text-accent cursor-pointer truncate',
          'data-conn': f.path,
          title: f.path,
          onClick: (e: Event) => {
            e.preventDefault();
            links!.open(f);
          },
        },
        f.name,
      );
    const group = (key: string, title: string, items: FileNode[]) =>
      items.length
        ? h('div', { key, class: 'mt-2' },
          h('div', { class: 'px-2 pb-0.5 text-[10px] uppercase tracking-[0.1em] text-ink-500 font-bold' }, title),
          ...items.map(card))
        : null;

    return h(
      'div',
      { key: 'links', id: 'toc-links', class: SECTION + (links ? ' border-t panel-divider' : ' hidden') },
      links && [
        h('div', { class: 'px-2 pb-1 text-[10px] uppercase tracking-[0.12em] text-accent font-bold' }, t('linksTitle')),
        group('in', t('referencedBy', links.incoming.length), links.incoming),
        group('out', t('outgoingLinks', links.outgoing.length), links.outgoing),
        group('topic', t('sameTopic', links.related.length), links.related),
      ],
    );
  }

  private notesView() {
    const notes = this.notes;

    return h(
      'div',
      { key: 'notes', id: 'toc-notes', class: SECTION + (notes ? ' border-t panel-divider' : ' hidden') },
      notes && [
        h('div', { class: 'px-2 pb-1 flex items-center justify-between gap-2' },
          h('span', { class: 'text-[10px] uppercase tracking-[0.12em] text-amber-300 font-bold' }, t('notesTitle', notes.notes.length)),
          h('button', {
            id: 'toc-notes-copy',
            class: 'p-0.5 -mr-0.5 text-ink-500 hover:text-amber-300 rounded hover:bg-ink-100/5 flex-shrink-0',
            title: t('copyAllNotes'),
            onClick: (e: Event) => {
              e.stopPropagation();
              notes.copy(e.currentTarget as Element);
            },
          }, raw(COPY_ICON))),
        ...notes.notes.map((note) => this.noteRow(note, notes)),
      ],
    );
  }

  private noteRow(note: NoteResolved, notes: DocNotes) {
    const by = note.author ? '✍ ' + String(note.author).split('@')[0] : '';
    const byline = [by, note.created ? relativeDate(note.created) : ''].filter(Boolean).join(' · ');

    return h(
      'button',
      {
        key: note.id,
        class: 'kb-note-row' + (note._orphan ? ' kb-orphan' : ''),
        'data-note-id': note.id,
        onClick: (e: Event) => notes.open(note, e.currentTarget as Element),
      },
      h('span', { class: 'kb-note-snip' }, clip(note.note, 90)),
      h('span', { class: 'kb-note-meta' }, note._orphan ? t('orphanShort') : '“' + clip(note.exact, 40) + '”'),
      byline ? h('span', { class: 'kb-note-meta', style: 'opacity:.65' }, byline) : null,
    );
  }
}

export const docPanel = new DocPanel();
