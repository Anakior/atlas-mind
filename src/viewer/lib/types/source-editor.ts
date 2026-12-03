// The source editor the doc editor drives: CodeMirror 6, built apart into vendor/codemirror.min.js
// (lib/editor/codemirror/) and loaded on the first edit. It knows nothing of the viewer: the Editor
// hands it the text, the [[wikilink]] candidates, the toolbar's shortcuts, the UI strings, and what
// the live preview needs of the viewer (where a picture is, how a table renders, opening a link).
interface SourceEditor {
  text(): string;
  setText(text: string): void;
  focus(): void;
  // The toolbar's edits, on every selection: wrap it (or a placeholder) and select what is inside,
  // put a prefix at the start of each line it covers, or replace it.
  wrap(before: string, after: string, placeholder: string): void;
  lineStart(prefix: string): void;
  insert(text: string): void;
  // The Markdown as written everywhere (true), or the live preview.
  setSource(on: boolean): void;
  // Line `line` (from 0) shown `offset` px under the page's sticky bars, the cursor on it (past a table
  // or the frontmatter, which would open).
  reveal(line: number, offset: number): void;
  // The line with text at the page's height y (viewport) or just below: how far below y it starts, or
  // the place of y inside it as a fraction of the line (offset 0).
  lineAt(y: number): { line: number; offset: number };
  // The first occurrence of text selected and shown; false if the text is not there.
  select(text: string): boolean;
  destroy(): void;
}

interface SourceEditorOptions {
  doc: string;
  label: string;
  // Start in Source rather than in the live preview.
  source: boolean;
  onChange(): void;
  // The docs to offer after `[[`, best first; `target` is what goes between the brackets.
  wikilinks(query: string): { label: string; detail: string; target: string }[];
  // CodeMirror key names ("Mod-b") → the toolbar action they run.
  keys: Record<string, () => void>;
  // CodeMirror's own UI strings (the search panel…), translated.
  phrases: Record<string, string>;
  // A link of the live preview Ctrl+clicked: a [[wikilink]]'s target, or a link's URL as written.
  openLink(target: string, wikilink: boolean): void;
  // Where a picture of the doc is, as written in it; null for one from elsewhere, not loaded.
  imageUrl(src: string): string | null;
  // A block of the doc (a table) as the reading page renders it: sanitized HTML.
  render(markdown: string): string;
  // The height of the page's sticky bars over the editor, which the cursor is kept out from under.
  topInset(): number;
}
