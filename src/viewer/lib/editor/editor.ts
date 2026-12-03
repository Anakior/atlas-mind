// Document editor exposed as the `editor` singleton: the chrome buttons trigger edit mode, the
// command palette (graph/command-palette.ts) and keyboard router (graph/keyboard-router.ts) call
// enterEditMode, while the doc renderer (content/doc-renderer.ts) and tag browser
// (content/tag-browse.ts) call leaveEditMode when leaving a doc.
//
// Editor owns the markdown toolbar and the split-view edit mode (the source editor + live preview, one
// at a time on a phone). The source editor is CodeMirror 6 (./codemirror), loaded on the first edit and
// living in #md-editor; the debounced preview rewrite touches ONLY #md-preview, so caret / focus
// survive (golden E). Kept imperative on purpose: no vDOM reconciliation here. The [[wikilink]]
// candidates come from ./wikilinks; full-text search is its own concern in ./search.

import { CM_PHRASES, LANG, t } from '../core/i18n';
import { btnEdit, btnSave, btnCancel, contentEl, tocPanel } from '../core/dom-refs';
import { editMode, setEditMode, sourceEditor, setSourceEditor, currentFile, isServerMode } from '../core/state';
import { url } from '../core/data-csrf';
import { loadScript } from '../core/load-script';
import { stripFrontmatter } from '../content/tags';
import { Wikilinks } from './wikilinks';
import { loadContent, putDoc, rememberContent } from '../content/content-tree';
import { Dialogs } from '../modals/dialogs';
import { markdown } from '../content/markdown';
import { canEdit, docRenderer } from '../content/doc-renderer';
import { sse } from '../core/sse-coord';
import { tocShow } from '../home/layout-chrome';
import { toast } from '../ui/toast';
import { settleConflicts } from './merge-dialog';

export class Editor {
  // ---- markdown toolbar ----
  // Built once when this module is first evaluated; the strings are localized via t(), so core/i18n
  // must already be evaluated — the import guarantees that ordering.
  private static readonly MD_TOOLBAR_HTML =
    '' +
    '<button data-md="bold" class="md-tb-btn" title="' +
    t('tbBold') +
    '"><b>B</b></button>' +
    '<button data-md="italic" class="md-tb-btn" title="' +
    t('tbItalic') +
    '"><i>I</i></button>' +
    '<button data-md="strike" class="md-tb-btn" title="' +
    t('tbStrike') +
    '"><s>S</s></button>' +
    '<span class="md-tb-sep"></span>' +
    '<button data-md="h1" class="md-tb-btn">H1</button>' +
    '<button data-md="h2" class="md-tb-btn">H2</button>' +
    '<button data-md="h3" class="md-tb-btn">H3</button>' +
    '<span class="md-tb-sep"></span>' +
    '<button data-md="ul" class="md-tb-btn" title="' +
    t('tbUl') +
    '">' +
    t('tbUlLabel') +
    '</button>' +
    '<button data-md="ol" class="md-tb-btn" title="' +
    t('tbOl') +
    '">' +
    t('tbOlLabel') +
    '</button>' +
    '<button data-md="todo" class="md-tb-btn" title="' +
    t('tbTodo') +
    '">' +
    t('tbTodoLabel') +
    '</button>' +
    '<button data-md="quote" class="md-tb-btn" title="' +
    t('tbQuote') +
    '">' +
    t('tbQuoteLabel') +
    '</button>' +
    '<span class="md-tb-sep"></span>' +
    '<button data-md="link" class="md-tb-btn" title="' +
    t('tbLink') +
    '">' +
    t('tbLinkLabel') +
    '</button>' +
    '<button data-md="code" class="md-tb-btn" title="' +
    t('tbCode') +
    '">&lt;/&gt;</button>' +
    '<button data-md="codeblock" class="md-tb-btn" title="' +
    t('tbCodeblock') +
    '">' +
    t('tbCodeblockLabel') +
    '</button>' +
    '<button data-md="table" class="md-tb-btn" title="' +
    t('tbTable') +
    '">' +
    t('tbTableLabel') +
    '</button>' +
    '<button data-md="hr" class="md-tb-btn" title="' +
    t('tbHr') +
    '">' +
    t('tbHrLabel') +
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

  // The split-view live-preview and local-draft debounce timers, cleared on exit.
  private previewTimer: ReturnType<typeof setTimeout> | null = null;
  private draftTimer: ReturnType<typeof setTimeout> | null = null;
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

  // The preview shows the doc as it will read: no frontmatter, no language guessing (see Markdown).
  private static preview(text: string, path: string): string {
    return markdown.render(stripFrontmatter(text), path, true);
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

    setEditMode(true);
    contentEl.classList.remove('max-w-4xl', 'px-10', 'py-10', 'prose', 'prose-invert');
    contentEl.classList.add('max-w-none', 'px-4', 'py-4');

    const wrap = document.createElement('div');

    wrap.className = 'md-edit flex flex-col';

    // On a phone the two panes don't fit side by side: one at a time, Write or Preview.
    const modes = document.createElement('div');

    modes.className = 'md-modes nf-seg';
    modes.innerHTML =
      '<button type="button" class="nf-seg-btn active" data-pane="write">' + t('editWrite') + '</button>' +
      '<button type="button" class="nf-seg-btn" data-pane="preview">' + t('editPreview') + '</button>';

    const toolbar = document.createElement('div');

    toolbar.className =
      'flex flex-wrap items-center gap-1 px-3 py-2 border subtle-border rounded-t-md bg-navy-800';
    toolbar.innerHTML = Editor.MD_TOOLBAR_HTML;

    const splitWrap = document.createElement('div');

    splitWrap.className =
      'md-split flex flex-1 min-h-0 border-l border-r border-b subtle-border rounded-b-md overflow-hidden bg-navy-900';

    const host = document.createElement('div');

    host.id = 'md-editor';
    host.className = 'min-w-0';
    host.style.flex = '1 1 0';

    const divider = document.createElement('div');

    divider.className = 'md-divider w-px bg-[#2a2a32] flex-shrink-0';

    const previewEl = document.createElement('article');

    previewEl.id = 'md-preview';
    previewEl.className =
      'min-w-0 px-8 py-6 overflow-y-auto scrollbar-thin prose prose-sm prose-invert max-w-none';
    previewEl.style.flex = '1 1 0';
    previewEl.innerHTML = Editor.preview(content, path);

    splitWrap.appendChild(host);
    splitWrap.appendChild(divider);
    splitWrap.appendChild(previewEl);

    wrap.appendChild(modes);
    wrap.appendChild(toolbar);
    wrap.appendChild(splitWrap);

    contentEl.innerHTML = '';
    contentEl.appendChild(wrap);

    this.wikilinks.reset();
    const ed = window.AtlasCodeMirror!.create(host, {
      doc: content,
      label: t('editorLabel'),
      onChange: () => this.changed(path, previewEl),
      wikilinks: (query) => this.wikilinks.find(query),
      keys: {
        'Mod-b': () => this.mdHandleAction('bold'),
        'Mod-i': () => this.mdHandleAction('italic'),
        'Mod-l': () => this.mdHandleAction('link'),
      },
      phrases: CM_PHRASES[LANG],
    });

    setSourceEditor(ed);
    toolbar.addEventListener('click', (e) => {
      const btn = (e.target as Element).closest('[data-md]');

      if (btn) this.mdHandleAction((btn as HTMLElement).dataset.md as string);
    });
    modes.addEventListener('click', (e) => {
      const btn = (e.target as Element).closest('[data-pane]') as HTMLElement | null;

      if (!btn) return;
      const preview = btn.dataset.pane === 'preview';

      if (preview) previewEl.innerHTML = Editor.preview(ed.text(), path);
      splitWrap.classList.toggle('show-preview', preview);
      modes.querySelectorAll('[data-pane]').forEach((b) => b.classList.toggle('active', b === btn));
    });
    ed.focus();

    btnEdit.classList.add('hidden');
    btnSave.classList.remove('hidden');
    btnCancel.classList.remove('hidden');
    // Extensions hook: entering edit mode (hide their doc actions).
    document.dispatchEvent(new CustomEvent('atlas:edit-enter'));
    tocPanel.classList.add('hidden');
    tocPanel.classList.remove('flex');

    if (typeof tocShow !== 'undefined' && tocShow) tocShow.classList.add('hidden');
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
      rememberContent(file, res.merged ?? newContent);
      // Neutralize the live-reload SSE that follows the commit, to avoid a 2nd
      // re-render (flash) on top of the one done when exiting edit mode. Same trick
      // as the checkboxes.
      sse.muteSelfSave(file.path);
      this.exitEditMode();
      if (res.merged !== undefined) toast(t('docMerged'));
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

  // Back to reading the doc, through the normal rendering (frontmatter off, tags, notes, links). Its
  // text is in hand (saved, or the one the session started from), so nothing is fetched.
  exitEditMode(): void {
    this.leaveEditMode();
    if (currentFile) void docRenderer.show(currentFile);
  }

  // Leave the session for another page: tear it down, the next page renders itself.
  leaveEditMode(): void {
    this.teardownEditSession();
    setEditMode(false);
    contentEl.classList.add('max-w-4xl', 'px-10', 'py-10', 'prose', 'prose-invert');
    contentEl.classList.remove('max-w-none', 'px-4', 'py-4');
  }

  // The text changed: the preview follows, and so does the local draft, each after a pause.
  private changed(path: string, previewEl: HTMLElement): void {
    if (this.previewTimer) clearTimeout(this.previewTimer);
    this.previewTimer = setTimeout(() => {
      if (sourceEditor) previewEl.innerHTML = Editor.preview(sourceEditor.text(), path);
    }, 150);
    if (this.draftTimer) clearTimeout(this.draftTimer);
    this.draftTimer = setTimeout(() => {
      const text = sourceEditor?.text();

      if (text !== undefined) Editor.writeDraft(path, text === this.editBase ? null : text);
    }, 400);
  }

  // Clear the timers and destroy the source editor, so nothing survives the session.
  private teardownEditSession(): void {
    sourceEditor?.destroy();
    setSourceEditor(null);
    this.changedBanner = null; // the next session makes its own

    if (this.previewTimer) {
      clearTimeout(this.previewTimer);
      this.previewTimer = null;
    }
    // Dropped, not flushed: after a save or a discard the draft is already gone and must stay so.
    if (this.draftTimer) {
      clearTimeout(this.draftTimer);
      this.draftTimer = null;
    }
  }
}

export const editor = new Editor();
