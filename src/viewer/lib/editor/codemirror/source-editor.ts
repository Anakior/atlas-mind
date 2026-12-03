// The doc editor's source view: CodeMirror 6, built by build/build.mjs into vendor/codemirror.min.js
// apart from the app bundle and loaded on the first edit, so reading never pays for it. It imports
// nothing from the viewer (that would duplicate its state in a second bundle): everything it needs
// comes in SourceEditorOptions (lib/types/source-editor.ts), and window.AtlasCodeMirror is its door.

import { Compartment, EditorSelection, EditorState } from '@codemirror/state';
import { EditorView, drawSelection, keymap } from '@codemirror/view';
import { defaultKeymap, history, historyKeymap, indentWithTab } from '@codemirror/commands';
import { HighlightStyle, Language, ensureSyntaxTree, indentUnit, syntaxHighlighting } from '@codemirror/language';
import { deleteMarkupBackward, insertNewlineContinueMarkup, markdownLanguage } from '@codemirror/lang-markdown';
import { search, searchKeymap } from '@codemirror/search';
import { acceptCompletion, autocompletion, type CompletionContext } from '@codemirror/autocomplete';
import type { MarkdownConfig, MarkdownParser } from '@lezer/markdown';
import type { SyntaxNode } from '@lezer/common';
import { tags } from '@lezer/highlight';
import { livePreview } from './live-preview';
import { hangingIndent } from './hanging-indent';

// A YAML block opening the doc, between `---` lines: one quiet span, not a horizontal rule
// followed by a heading.
const frontmatter: MarkdownConfig = {
  defineNodes: [{ name: 'Frontmatter', block: true, style: tags.meta }],
  parseBlock: [{
    name: 'Frontmatter',
    before: 'HorizontalRule',
    parse(cx, line) {
      if (cx.lineStart !== 0 || line.text !== '---') return false;
      while (cx.nextLine()) {
        if (line.text === '---' || line.text === '...') {
          const end = cx.lineStart + line.text.length;

          cx.nextLine();
          cx.addElement(cx.elt('Frontmatter', 0, end));

          return true;
        }
      }
      cx.addElement(cx.elt('Frontmatter', 0, cx.lineStart));

      return true;
    },
  }],
};

// [[target]] or [[target|label]], as the viewer reads it (content/markdown.ts): one link, so the live
// preview can show it as one.
const wikilink: MarkdownConfig = {
  defineNodes: [{ name: 'WikiLink', style: tags.link }, { name: 'WikiLinkMark', style: tags.processingInstruction }],
  parseInline: [{
    name: 'WikiLink',
    before: 'Link',
    parse(cx, next, pos) {
      if (next !== 91 /* [ */ || cx.char(pos + 1) !== 91) return -1;
      const m = /^\[\[([^[\]\n]+?)\]\]/.exec(cx.slice(pos, cx.end));

      if (!m) return -1;
      const end = pos + m[0].length;
      const bar = m[1].indexOf('|');
      const marks = [cx.elt('WikiLinkMark', pos, pos + 2), cx.elt('WikiLinkMark', end - 2, end)];

      if (bar >= 0) marks.splice(1, 0, cx.elt('WikiLinkMark', pos + 2 + bar, pos + 3 + bar));

      return cx.addElement(cx.elt('WikiLink', pos, end, marks));
    },
  }],
};

// Same language data as markdownLanguage, so its list continuation still knows it is Markdown.
const parser = (markdownLanguage.parser as MarkdownParser).configure([frontmatter, wikilink]);
const language = new Language(markdownLanguage.data, parser, [], 'markdown');

// Classes, not colours: the stylesheet (04-editor.css) dresses them from the theme's tokens.
const highlight = HighlightStyle.define([
  { tag: tags.heading, class: 'md-h' },
  { tag: tags.strong, class: 'md-strong' },
  { tag: tags.emphasis, class: 'md-em' },
  { tag: tags.strikethrough, class: 'md-strike' },
  { tag: [tags.link, tags.url], class: 'md-link' },
  { tag: tags.monospace, class: 'md-code' },
  { tag: tags.quote, class: 'md-quote' },
  { tag: [tags.processingInstruction, tags.contentSeparator, tags.meta, tags.comment], class: 'md-mark' },
  { tag: tags.atom, class: 'md-atom' },
]);

// Docs after `[[`, up to a `|` (an alias follows) or the closing brackets. The rest of a name already
// there is replaced, and brackets already closed are not doubled.
function wikilinks(find: SourceEditorOptions['wikilinks']) {
  return (cx: CompletionContext) => {
    const typed = cx.matchBefore(/\[\[[^\]\n|]*/);

    if (!typed) return null;
    const rest = /^[^[\]\n|]*/.exec(cx.state.sliceDoc(cx.pos, cx.pos + 300))![0];
    const to = cx.pos + rest.length;
    const close = /^(\]\]|\|)/.test(cx.state.sliceDoc(to, to + 2)) ? '' : ']]';

    return {
      from: typed.from,
      to,
      filter: false,
      options: find(typed.text.slice(2)).map((o) => ({ label: o.label, detail: o.detail, apply: '[[' + o.target + close })),
    };
  };
}

// The live preview, or the Markdown as written (Source), switched without rebuilding the editor.
const mode = new Compartment();
const sourceMode = EditorView.editorAttributes.of({ class: 'cm-source' });

function create(parent: HTMLElement, options: SourceEditorOptions): SourceEditor {
  const preview = livePreview(options);
  // The cursor starts past the frontmatter, so its properties stay folded.
  const frontmatter = /^---\n(?:.*\n)*?(?:---|\.\.\.)(?:\n|$)/.exec(options.doc);
  const view = new EditorView({
    parent,
    state: EditorState.create({
      doc: options.doc,
      selection: EditorSelection.cursor(frontmatter ? frontmatter[0].length : 0),
      extensions: [
        keymap.of([
          ...Object.entries(options.keys).map(([key, run]) => ({ key, run: () => (run(), true), preventDefault: true })),
          { key: 'Enter', run: insertNewlineContinueMarkup },
          { key: 'Backspace', run: deleteMarkupBackward },
          { key: 'Tab', run: acceptCompletion },
          indentWithTab,
          ...searchKeymap,
          ...historyKeymap,
          ...defaultKeymap,
        ]),
        history(),
        drawSelection(),
        language,
        syntaxHighlighting(highlight),
        mode.of(options.source ? sourceMode : preview),
        indentUnit.of('  '),
        EditorState.tabSize.of(2),
        EditorView.lineWrapping,
        hangingIndent,
        EditorView.scrollMargins.of(() => ({ top: options.topInset() })),
        search({ top: true }),
        autocompletion({ override: [wikilinks(options.wikilinks)], icons: false }),
        EditorState.phrases.of(options.phrases),
        EditorView.contentAttributes.of({ spellcheck: 'false', 'aria-label': options.label }),
        EditorView.updateListener.of((u) => {
          if (u.docChanged) options.onChange();
        }),
        // Files dropped or pasted are uploaded by the viewer (content/file-drop.ts), not read as text.
        EditorView.domEventHandlers({
          drop: (e) => !!e.dataTransfer?.files.length,
          paste: (e) => !!e.clipboardData?.files.length,
        }),
      ],
    }),
  });

  const edit = (spec: Parameters<EditorView['dispatch']>[0]) => {
    view.dispatch(spec, { scrollIntoView: true, userEvent: 'input' });
    view.focus();
  };

  return {
    text: () => view.state.doc.toString(),
    setText: (text) => view.dispatch({ changes: { from: 0, to: view.state.doc.length, insert: text } }),
    focus: () => view.focus(),
    wrap(before, after, placeholder) {
      edit(view.state.changeByRange((range) => {
        const inner = view.state.sliceDoc(range.from, range.to) || placeholder;
        const start = range.from + before.length;

        return {
          changes: { from: range.from, to: range.to, insert: before + inner + after },
          range: EditorSelection.range(start, start + inner.length),
        };
      }));
    },
    lineStart(prefix) {
      const { state } = view;
      const starts = new Set<number>();

      for (const range of state.selection.ranges) {
        for (let n = state.doc.lineAt(range.from).number; n <= state.doc.lineAt(range.to).number; n++)
          starts.add(state.doc.line(n).from);
      }
      const changes = state.changes([...starts].map((from) => ({ from, insert: prefix })));

      edit({ changes, selection: state.selection.map(changes, 1) });
    },
    insert: (text) => edit(view.state.replaceSelection(text)),
    setSource: (on) => view.dispatch({ effects: mode.reconfigure(on ? sourceMode : preview) }),
    reveal: (line, offset) => {
      const { doc } = view.state;
      const at = doc.line(Math.min(line + 1, doc.lines)).from;
      let cursor = at;

      for (let node: SyntaxNode | null = ensureSyntaxTree(view.state, at, 200)?.resolve(at, 1) ?? null; node; node = node.parent)
        if (node.name === 'Table' || node.name === 'Frontmatter') cursor = Math.min(node.to + 1, doc.length);
      view.dispatch({ selection: { anchor: cursor }, effects: EditorView.scrollIntoView(at, { y: 'start', yMargin: offset }) });
    },
    lineAt: (y) => {
      const { doc } = view.state;
      let block = view.lineBlockAtHeight(y - view.documentTop);

      // A blank line is in no block of the reading page: the next line with text.
      while (!doc.lineAt(block.from).text.trim() && block.to < doc.length) block = view.lineBlockAt(block.to + 1);
      const top = block.top + view.documentTop;
      const line = doc.lineAt(block.from).number - 1;
      const span = doc.lineAt(block.to).number - line;

      return top >= y ? { line, offset: top - y } : { line: line + ((y - top) / block.height) * span, offset: 0 };
    },
    select: (text) => {
      const at = text ? view.state.doc.toString().indexOf(text) : -1;

      if (at < 0) return false;
      view.dispatch({ selection: { anchor: at, head: at + text.length }, effects: EditorView.scrollIntoView(at, { y: 'center' }) });
      view.focus();

      return true;
    },
    destroy: () => view.destroy(),
  };
}

declare global {
  interface Window {
    AtlasCodeMirror?: { create: typeof create };
  }
}

window.AtlasCodeMirror = { create };
