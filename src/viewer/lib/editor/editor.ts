// Document editor exposed as the `editor` singleton: the chrome buttons trigger edit mode, the
// command palette (graph/command-palette.ts) and keyboard router (graph/keyboard-router.ts) call
// enterEditMode, while the doc renderer (content/doc-renderer.ts) and tag browser
// (content/tag-browse.ts) call leaveEditMode when leaving a doc.
//
// Editor owns the markdown toolbar and the edit mode: one editor, CodeMirror 6 (./codemirror), loaded
// on the first edit and living in #md-editor, in the reading column; the header is its bar (the
// toolbar, then Cancel / Save). It opens at the passage being read
// and reading comes back to the one edited (content/doc-position.ts); the panel stays beside it, with
// the outline of its text. Its live preview is the doc as it reads; the toolbar's Source button shows
// the Markdown as written, by reconfiguring the same editor, so caret / focus survive (golden E). Kept imperative on purpose: no vDOM reconciliation here. The [[wikilink]]
// candidates come from ./wikilinks; full-text search is its own concern in ./search.

import { CM_PHRASES, LANG, t } from '../core/i18n';
import { btnEdit, btnSave, btnCancel, breadcrumbActions, byId, contentEl } from '../core/dom-refs';
import { editMode, setEditMode, sourceEditor, setSourceEditor, currentFile, isServerMode } from '../core/state';
import { url } from '../core/data-csrf';
import { loadScript } from '../core/load-script';
import { Wikilinks } from './wikilinks';
import { loadContent, putDoc, rememberContent } from '../content/content-tree';
import { Dialogs } from '../modals/dialogs';
import { markdown } from '../content/markdown';
import { canEdit, docRenderer, syncDocActions } from '../content/doc-renderer';
import { openInNewTab } from '../content/doc-links';
import { readingSpot, scrollToSpot, visibleTop } from '../content/doc-position';
import { frontmatterLines, stripFrontmatter } from '../content/tags';
import { sse } from '../core/sse-coord';
import { docPanel } from '../content/doc-panel';
import { toast } from '../ui/toast';
import { settleConflicts } from './merge-dialog';

export class Editor {
  // ---- markdown toolbar ----
  // Built once when this module is first evaluated; the strings are localized via t(), so core/i18n
  // must already be evaluated — the import guarantees that ordering.
  // The toolbar: [action, tooltip, icon], drawn in the sidebar's line style (Lucide); null = a gap.
  private static readonly TOOLS: ([string, string, string] | null)[] = [
    ['bold', 'tbBold', '<path d="M14 12a4 4 0 0 0 0-8H6v8"/><path d="M15 20a4 4 0 0 0 0-8H6v8Z"/>'],
    ['italic', 'tbItalic', '<path d="M19 4h-9M14 20H5M15 4 9 20"/>'],
    ['strike', 'tbStrike', '<path d="M16 4H9a3 3 0 0 0-2.83 4"/><path d="M14 12a4 4 0 0 1 0 8H6"/><path d="M4 12h16"/>'],
    null,
    ['h1', 'tbH1', '<path d="M4 12h8M4 18V6M12 18V6"/><path d="m17 12 3-2v8"/>'],
    ['h2', 'tbH2', '<path d="M4 12h8M4 18V6M12 18V6"/><path d="M21 18h-4c0-4 4-3 4-6 0-1.5-2-2.5-4-1"/>'],
    ['h3', 'tbH3', '<path d="M4 12h8M4 18V6M12 18V6"/><path d="M17.5 10.5c1.7-1 3.5 0 3.5 1.5a2 2 0 0 1-2 2"/><path d="M17 17.5c2 1.5 4 .3 4-1.5a2 2 0 0 0-2-2"/>'],
    null,
    ['ul', 'tbUl', '<path d="M3 6h.01M3 12h.01M3 18h.01M8 6h13M8 12h13M8 18h13"/>'],
    ['ol', 'tbOl', '<path d="M10 6h11M10 12h11M10 18h11M4 6h1v4M4 10h2"/><path d="M6 18H4c0-1 2-2 2-3s-1-1.5-2-1"/>'],
    ['todo', 'tbTodo', '<rect x="3" y="5" width="6" height="6" rx="1"/><path d="m3 17 2 2 4-4M13 6h8M13 12h8M13 18h8"/>'],
    ['quote', 'tbQuote', '<path d="M17 6H3M21 12H8M21 18H8M3 12v6"/>'],
    null,
    ['link', 'tbLink', '<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>'],
    ['code', 'tbCode', '<path d="m16 18 6-6-6-6M8 6l-6 6 6 6"/>'],
    ['codeblock', 'tbCodeblock', '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="m10 9-3 3 3 3M14 15l3-3-3-3"/>'],
    ['table', 'tbTable', '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M3 15h18M12 3v18"/>'],
    ['hr', 'tbHr', '<path d="M3 12h18"/><path d="M7 6h10M7 18h10" opacity=".45"/>'],
  ];

  private static readonly MD_TOOLBAR_HTML =
    Editor.TOOLS.map((tool) => {
      if (!tool) return '<span class="md-tb-sep"></span>';
      const [action, tip, icon] = tool;

      return '<button type="button" data-md="' + action + '" class="md-tb-btn" title="' + t(tip) + '" aria-label="' + t(tip) + '">' +
        '<svg class="md-tb-i" viewBox="0 0 24 24" aria-hidden="true">' + icon + '</svg></button>';
    }).join('') +
    // Source is a way of seeing the doc, not a format: a word, apart.
    '<button type="button" data-source class="md-tb-btn md-tb-toggle ml-auto" title="' +
    t('tbSourceTitle') +
    '">' +
    t('tbSource') +
    '</button>';

  // The toolbar's buttons (data-md) and the shortcuts, each as its edit of the source.
  private static readonly ACTIONS: Record<string, (ed: SourceEditor) => void> = {
    bold: (ed) => ed.wrap('**', '**', t('phText')),
    italic: (ed) => ed.wrap('*', '*', t('phText')),
    strike: (ed) => ed.wrap('~~', '~~', t('phText')),
    h1: (ed) => ed.lineStart('# '),
    h2: (ed) => ed.lineStart('## '),
    h3: (ed) => ed.lineStart('### '),
    ul: (ed) => ed.lineStart('- '),
    ol: (ed) => ed.lineStart('1. '),
    todo: (ed) => ed.lineStart('- [ ] '),
    quote: (ed) => ed.lineStart('> '),
    link: (ed) => ed.wrap('[', '](url)', t('phLabel')),
    code: (ed) => ed.wrap('`', '`', 'code'),
    codeblock: (ed) => ed.wrap('\n```\n', '\n```\n', 'code'),
    hr: (ed) => ed.insert('\n\n---\n\n'),
    table: (ed) => ed.insert('\n| Col 1 | Col 2 |\n| --- | --- |\n| A | B |\n'),
  };
  // Versioned: an upgrade must not run the new viewer against a cached older editor.
  private static readonly CODEMIRROR_URL = url('/vendor/codemirror.min.js?v=__VERSION__');

  // Source or live preview: the last choice, for the next edit.
  private static readonly SOURCE_KEY = 'editor-source';

  // The local draft's and the panel outline's debounce timer, cleared on exit.
  private draftTimer: ReturnType<typeof setTimeout> | null = null;
  // The header's height while editing, for the search panel to stick under it.
  private readonly header = new ResizeObserver(([entry]) =>
    document.documentElement.style.setProperty('--crumb-h', (entry.target as HTMLElement).offsetHeight + 'px'));
  // The toolbar, in the header while editing.
  private toolbar: HTMLElement | null = null;
  private wikilinks = new Wikilinks();
  // The text the session started from: sent with the save so the server merges with a doc that changed
  // meanwhile, and compared with the editor's text to know if anything would be lost.
  private editBase = '';
  private saving = false;
  private changedBanner: HTMLElement | null = null;

  // Display names of the AI families the X-Atlas-Author trailer carries; any other is capitalized.
  private static readonly AI_NAMES: Record<string, string> = {
    claude: 'Claude', chatgpt: 'ChatGPT', openai: 'ChatGPT', gemini: 'Gemini', mistral: 'Mistral', copilot: 'Copilot',
  };

  constructor() {
    btnEdit.addEventListener('click', () => this.enterEditMode());
    btnSave.addEventListener('click', () => this.saveEdit());
    btnCancel.addEventListener('click', () => this.cancelEdit());
    window.addEventListener('beforeunload', (e) => {
      if (this.hasUnsavedChanges()) e.preventDefault();
    });
    document.addEventListener('atlas:doc-written', (e) => this.noticeChange((e as CustomEvent).detail));
  }

  // The doc open in the editor was just written elsewhere (an AI, another tab): say so, and that the
  // save will merge. Our own save's echo arrives while it is in flight, or right after.
  private noticeChange(written: { path: string; ai: string | null }): void {
    if (!editMode || !currentFile || written.path !== currentFile.path) return;
    if (this.saving || sse.isSelfSaveMuted(written.path)) return;
    const ai = written.ai;
    const text = !ai
      ? t('editChangedElsewhere')
      : t('editChangedBy', ai === 'unknown' ? t('yourAi') : Editor.AI_NAMES[ai] || ai.charAt(0).toUpperCase() + ai.slice(1));

    if (!this.changedBanner) {
      this.changedBanner = document.createElement('div');
      this.changedBanner.className = 'md-changed';
      this.changedBanner.setAttribute('role', 'status');
      contentEl.querySelector('.md-edit')?.prepend(this.changedBanner);
    }
    this.changedBanner.textContent = text;
  }

  private hasUnsavedChanges(): boolean {
    return editMode && sourceEditor !== null && sourceEditor.text() !== this.editBase;
  }

  // ---- local draft: an unsaved edit survives a closed tab, a crash or a click elsewhere ----
  private static readonly DRAFT_KEY = 'atlas-draft:';

  private static readDraft(path: string): string | null {
    try {
      return localStorage.getItem(Editor.DRAFT_KEY + path);
    } catch (e) {
      return null;
    }
  }

  private static writeDraft(path: string, text: string | null): void {
    try {
      if (text === null) localStorage.removeItem(Editor.DRAFT_KEY + path);
      else localStorage.setItem(Editor.DRAFT_KEY + path, text);
    } catch (e) {
      /* storage blocked or full: the beforeunload guard still protects the open tab */
    }
  }

  private async cancelEdit(): Promise<void> {
    if (
      this.hasUnsavedChanges() &&
      !(await Dialogs.confirm({
        title: t('discardTitle'),
        message: t('discardMessage'),
        confirmLabel: t('discardConfirm'),
        destructive: true,
      }))
    )
      return;
    if (currentFile) Editor.writeDraft(currentFile.path, null);
    this.exitEditMode();
  }

  private mdHandleAction(action: string): void {
    if (sourceEditor && Editor.ACTIONS[action]) Editor.ACTIONS[action](sourceEditor);
  }

  // ---- edit-mode lifecycle ----
  async enterEditMode(): Promise<void> {
    if (editMode || !canEdit(currentFile)) return;
    // The content and the editor itself, both before switching to edit mode.
    let content: string;
    const codemirror = loadScript(Editor.CODEMIRROR_URL, () => !!window.AtlasCodeMirror);

    try {
      // In the line endings the editor keeps (it splits on CRLF and CR too), so that its text equals
      // the doc's while nothing was typed.
      content = (await loadContent(currentFile)).replace(/\r\n?/g, '\n');
    } catch (e) {
      Dialogs.notifyError('cantLoadDoc', (e as Error).message);

      return;
    }
    try {
      await codemirror;
    } catch (e) {
      Dialogs.notifyError('cantLoadEditor', (e as Error).message);

      return;
    }

    const path = currentFile.path;
    const draft = Editor.readDraft(path);

    this.editBase = content;
    if (draft !== null && draft !== content) {
      const restore = await Dialogs.confirm({
        title: t('draftRestoreTitle'),
        message: t('draftRestoreMessage'),
        confirmLabel: t('draftRestore'),
        cancelLabel: t('draftDiscard'),
      });

      if (restore) content = draft;
      else Editor.writeDraft(path, null);
    }

    // Where the reading was: the editor opens there, in the reading column.
    const spot = readingSpot();

    setEditMode(true);
    contentEl.classList.remove('prose', 'prose-invert');

    const wrap = document.createElement('div');

    wrap.className = 'md-edit flex flex-col';

    const source = localStorage.getItem(Editor.SOURCE_KEY) === '1';
    const toolbar = document.createElement('div');

    toolbar.className = 'md-toolbar';
    toolbar.innerHTML = Editor.MD_TOOLBAR_HTML;

    const sourceBtn = toolbar.querySelector('[data-source]')!;

    sourceBtn.classList.toggle('is-on', source);
    sourceBtn.setAttribute('aria-pressed', String(source));

    // The editor alone, on the page: its live preview is the doc as it reads.
    const host = document.createElement('div');

    host.id = 'md-editor';

    wrap.appendChild(host);
    // The header becomes the edit bar: the toolbar, then Cancel and Save where the pencil was.
    byId('breadcrumb').classList.add('is-editing');
    breadcrumbActions.before(toolbar);
    this.toolbar = toolbar;

    contentEl.innerHTML = '';
    contentEl.appendChild(wrap);

    this.wikilinks.reset();
    const ed = window.AtlasCodeMirror!.create(host, {
      doc: content,
      label: t('editorLabel'),
      source,
      onChange: () => this.changed(path),
      wikilinks: (query) => this.wikilinks.find(query),
      keys: {
        'Mod-b': () => this.mdHandleAction('bold'),
        'Mod-i': () => this.mdHandleAction('italic'),
        'Mod-l': () => this.mdHandleAction('link'),
      },
      phrases: CM_PHRASES[LANG],
      openLink: (target, wikilink) => openInNewTab(target, wikilink, path),
      imageUrl: (src) => markdown.imageUrl(src, path),
      render: (md) => markdown.render(md, path, true),
      topInset: () => byId('breadcrumb').offsetHeight,
    });

    setSourceEditor(ed);
    toolbar.addEventListener('click', (e) => {
      const btn = (e.target as Element).closest('[data-md]');

      if (btn) this.mdHandleAction((btn as HTMLElement).dataset.md as string);
    });
    // Source: the Markdown as written everywhere, kept for the next edits.
    sourceBtn.addEventListener('click', () => {
      const on = !sourceBtn.classList.contains('is-on');

      sourceBtn.classList.toggle('is-on', on);
      sourceBtn.setAttribute('aria-pressed', String(on));
      localStorage.setItem(Editor.SOURCE_KEY, on ? '1' : '0');
      ed.setSource(on);
      ed.focus();
    });
    this.header.observe(byId('breadcrumb'));
    if (spot) ed.reveal(spot.line, spot.offset);
    ed.focus();

    syncDocActions(currentFile);
    // Extensions hook: entering edit mode (hide their doc actions).
    document.dispatchEvent(new CustomEvent('atlas:edit-enter'));
    this.showOutline();
  }

  private async saveEdit(): Promise<void> {
    if (!editMode || !currentFile) return;

    if (!isServerMode) {
      Dialogs.notifyError('fileModeNoEdit');

      return;
    }

    const file = currentFile;
    const newContent = sourceEditor!.text();

    // Nothing changed: nothing is written, so the file stays as it was to the byte (its line endings,
    // its BOM), whatever the editor normalised on the way in.
    if (newContent === this.editBase) {
      Editor.writeDraft(file.path, null);
      this.exitEditMode();

      return;
    }
    (btnSave as HTMLButtonElement).disabled = true;
    btnSave.textContent = t('saving');
    this.saving = true;

    try {
      const res = await putDoc({ path: file.path, content: newContent, base_content: this.editBase });

      if (!res.ok) {
        await this.settle(res.current, res.chunks);

        return;
      }
      Editor.writeDraft(file.path, null);
      file.mtime = res.mtime;
      rememberContent(file, res.written ?? newContent);
      // Neutralize the live-reload SSE that follows the commit, to avoid a 2nd
      // re-render (flash) on top of the one done when exiting edit mode. Same trick
      // as the checkboxes.
      sse.muteSelfSave(file.path);
      this.exitEditMode();
      const notes = [res.merged && t('docMerged'), res.hiddenRemoved && t('hiddenRemoved', res.hiddenRemoved)];

      if (notes.some(Boolean)) toast(notes.filter(Boolean).join(' '));
    } catch (e) {
      Dialogs.notifyError('err', (e as Error).message);
    } finally {
      this.saving = false;
      (btnSave as HTMLButtonElement).disabled = false;
      btnSave.textContent = t('saveBtn');
    }
  }

  // The doc changed since the session opened it (an AI edit, another tab) and both sides changed the
  // same passages: the person settles each one, and the result is saved on top of the version that
  // came in. Keep editing leaves the text as it is; the next save merges again.
  private async settle(current: string, chunks: MergeChunk[]): Promise<void> {
    const text = await settleConflicts(chunks);

    if (text === null || !sourceEditor) return;
    sourceEditor.setText(text);
    this.editBase = current;
    await this.saveEdit();
  }

  // Back to reading the doc, through the normal rendering (frontmatter off, tags, notes, links), at the
  // passage being edited. Its text is in hand (saved, or the one the session started from), so
  // nothing is fetched.
  exitEditMode(): void {
    const spot = sourceEditor && document.querySelector('main')!.scrollTop > 0 ? sourceEditor.lineAt(visibleTop()) : null;

    this.leaveEditMode();
    if (currentFile) void docRenderer.show(currentFile).then(() => spot && scrollToSpot(spot));
  }

  // Leave the session for another page: tear it down, the next page renders itself.
  leaveEditMode(): void {
    this.teardownEditSession();
    setEditMode(false);
    contentEl.classList.add('prose', 'prose-invert');
  }

  // The text changed: the local draft and the panel's outline follow, after a pause.
  private changed(path: string): void {
    if (this.draftTimer) clearTimeout(this.draftTimer);
    this.draftTimer = setTimeout(() => {
      const text = sourceEditor?.text();

      if (text !== undefined) Editor.writeDraft(path, text === this.editBase ? null : text);
      this.showOutline();
    }, 400);
  }

  // The panel's outline, from the editor's text: an entry takes the editor to its heading.
  private showOutline(): void {
    const text = sourceEditor?.text();

    if (text === undefined) return;
    docPanel.setOutline(markdown.outlineOf(stripFrontmatter(text), frontmatterLines(text)), (item) => {
      sourceEditor?.reveal(item.line, 0);
      sourceEditor?.focus();
    });
  }

  // Clear the timer and destroy the source editor, so nothing survives the session.
  private teardownEditSession(): void {
    sourceEditor?.destroy();
    setSourceEditor(null);
    this.header.disconnect();
    this.toolbar?.remove();
    this.toolbar = null;
    byId('breadcrumb').classList.remove('is-editing');
    this.changedBanner = null; // the next session makes its own

    // Dropped, not flushed: after a save or a discard the draft is already gone and must stay so.
    if (this.draftTimer) {
      clearTimeout(this.draftTimer);
      this.draftTimer = null;
    }
  }
}

export const editor = new Editor();
