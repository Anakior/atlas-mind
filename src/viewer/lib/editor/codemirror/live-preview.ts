// Live preview: away from the lines the cursor is on, the Markdown marks step aside and the text reads
// as it will, in the reading page's type. Headings take their size, bold and italics lose their stars,
// links look as they read ([[wikilinks]] as pills) and open with Ctrl+click, a plain click being for
// editing them; tasks become boxes. On the cursor's lines everything shows again, to edit. Only the
// drawing changes: the doc stays as written, and a box clicked changes its one character.

import type { EditorState, Range } from '@codemirror/state';
import { Decoration, EditorView, ViewPlugin, WidgetType, type DecorationSet, type ViewUpdate } from '@codemirror/view';
import { syntaxTree } from '@codemirror/language';
import type { SyntaxNode } from '@lezer/common';

type OpenLink = SourceEditorOptions['openLink'];

const hide = Decoration.replace({});
const MAC = /Mac|iP(hone|ad)/.test(navigator.platform);

class Bullet extends WidgetType {
  eq(): boolean {
    return true;
  }

  toDOM(): HTMLElement {
    const dot = document.createElement('span');

    dot.className = 'cm-bullet';
    dot.textContent = '•';

    return dot;
  }
}

// Clicked, the box flips its own character and leaves the cursor where it was, so it stays a box.
class TaskBox extends WidgetType {
  constructor(private readonly checked: boolean) {
    super();
  }

  eq(other: TaskBox): boolean {
    return other.checked === this.checked;
  }

  toDOM(view: EditorView): HTMLElement {
    const box = document.createElement('input');

    box.type = 'checkbox';
    box.className = 'cm-task';
    box.checked = this.checked;
    box.addEventListener('mousedown', (e) => {
      e.preventDefault();
      const at = view.posAtDOM(box) + 1; // the character inside "[ ]"

      view.dispatch({ changes: { from: at, to: at + 1, insert: this.checked ? ' ' : 'x' }, userEvent: 'input.toggle' });
    });

    return box;
  }

  ignoreEvent(): boolean {
    return true;
  }
}

const bullet = Decoration.replace({ widget: new Bullet() });
const box = (checked: boolean) => Decoration.replace({ widget: new TaskBox(checked) });
const line = (cls: string) => Decoration.line({ class: cls });

// The lines a selection touches: there, nothing is hidden.
function activeLines(state: EditorState): (pos: number) => boolean {
  const spans = state.selection.ranges.map((r) => [state.doc.lineAt(r.from).number, state.doc.lineAt(r.to).number]);

  return (pos) => {
    const n = state.doc.lineAt(pos).number;

    return spans.some(([from, to]) => n >= from && n <= to);
  };
}

function build(view: EditorView): DecorationSet {
  const { state } = view;
  const doc = state.doc;
  const active = activeLines(state);
  const title = state.phrase(MAC ? 'Cmd+click to open' : 'Ctrl+click to open');
  const wikiPill = Decoration.mark({ class: 'cm-wikilink', attributes: { title } });
  const linkText = Decoration.mark({ class: 'cm-link', attributes: { title } });
  const out: Range<Decoration>[] = [];
  const hideOff = (from: number, to: number) => {
    if (from < to && !active(from)) out.push(hide.range(from, to));
  };
  const space = (pos: number) => doc.sliceString(pos, pos + 1) === ' ';

  for (const { from, to } of view.visibleRanges) {
    syntaxTree(state).iterate({
      from,
      to,
      enter: (ref) => {
        if (ref.name === 'Image') return false; // pictures come in a later step: left as written
        visit(ref.node);

        return true;
      },
    });
  }

  function visit(node: SyntaxNode): void {
    const { name, from: a, to: b } = node;

    if (/^ATXHeading[1-6]$/.test(name)) out.push(line('cm-h' + name.slice(-1)).range(doc.lineAt(a).from));
    else if (name === 'HeaderMark' && /^ATX/.test(node.parent?.name ?? '')) {
      if (a === node.parent!.from) hideOff(a, space(b) ? b + 1 : b);
      else hideOff(space(a - 1) ? a - 1 : a, b); // closing #s
    } else if (name === 'EmphasisMark' || name === 'StrikethroughMark' || name === 'Escape') hideOff(a, name === 'Escape' ? a + 1 : b);
    else if (name === 'CodeMark' && node.parent?.name === 'InlineCode') hideOff(a, b);
    else if (name === 'Link' || name === 'Autolink' || name === 'WikiLink') link(node);
    else if (name === 'URL' && node.parent?.name !== 'Link' && node.parent?.name !== 'Autolink') out.push(linkText.range(a, b));
    else if (name === 'Blockquote') eachLine(a, b, (l) => out.push(line('cm-quote').range(l)));
    else if (name === 'QuoteMark') hideOff(a, space(b) ? b + 1 : b);
    else if (name === 'FencedCode') eachLine(a, b, (l) => out.push(line('cm-codeblock').range(l)));
    else if (name === 'Frontmatter') eachLine(a, b, (l) => out.push(line('cm-frontmatter').range(l)));
    else if (name === 'Table') eachLine(a, b, (l) => out.push(line('cm-table').range(l))); // drawn in a later step: aligned meanwhile
    else if (name === 'HorizontalRule' && !active(a)) out.push(line('cm-hr').range(doc.lineAt(a).from), hide.range(a, b));
    else if (name === 'ListMark' && !active(a)) listMark(node);
    else if (name === 'TaskMarker' && !active(a)) out.push(box(/x/i.test(doc.sliceString(a, b))).range(a, b));
  }

  function eachLine(from: number, to: number, add: (lineStart: number) => void): void {
    for (let n = doc.lineAt(from).number; n <= doc.lineAt(to).number; n++) add(doc.line(n).from);
  }

  // The text stays, dressed as a link; the brackets and where it points step aside.
  function link(node: SyntaxNode): void {
    const marks = node.getChildren(node.name === 'WikiLink' ? 'WikiLinkMark' : 'LinkMark');

    if (marks.length < 2 || active(node.from)) return;
    const textFrom = marks[0].to;
    const textTo = node.name === 'WikiLink' ? marks[marks.length - 1].from : marks[1].from;
    const label = node.name === 'WikiLink' && marks.length === 3 ? marks[1].to : textFrom; // [[target|label]]

    if (label >= textTo) return;
    out.push(hide.range(node.from, label), (node.name === 'WikiLink' ? wikiPill : linkText).range(label, textTo), hide.range(textTo, node.to));
  }

  // A bullet becomes a dot, a task's dash gives way to its box; numbers stay.
  function listMark(node: SyntaxNode): void {
    const mark = doc.sliceString(node.from, node.to);

    if (!/^[-*+]$/.test(mark)) return;
    if (node.parent?.getChild('Task')) out.push(hide.range(node.from, space(node.to) ? node.to + 1 : node.to));
    else out.push(bullet.range(node.from, node.to));
  }

  return Decoration.set(out, true);
}

// Where a link under the pointer leads: a [[wikilink]]'s target, a link's URL.
function linkAt(view: EditorView, pos: number): { target: string; wikilink: boolean } | null {
  for (let node: SyntaxNode | null = syntaxTree(view.state).resolveInner(pos, 1); node; node = node.parent) {
    if (node.name === 'WikiLink') {
      const inner = view.state.sliceDoc(node.from + 2, node.to - 2);

      return { target: inner.split('|')[0].trim(), wikilink: true };
    }
    if (node.name === 'URL') return { target: view.state.sliceDoc(node.from, node.to), wikilink: false };
    if (node.name === 'Link' || node.name === 'Autolink') {
      const url = node.getChild('URL');

      return url ? { target: view.state.sliceDoc(url.from, url.to), wikilink: false } : null;
    }
  }

  return null;
}

export function livePreview(open: OpenLink) {
  return ViewPlugin.fromClass(
    class {
      decorations: DecorationSet;

      constructor(view: EditorView) {
        this.decorations = build(view);
      }

      update(u: ViewUpdate): void {
        if (u.docChanged || u.selectionSet || u.viewportChanged || syntaxTree(u.state) !== syntaxTree(u.startState))
          this.decorations = build(u.view);
      }
    },
    {
      decorations: (p) => p.decorations,
      eventHandlers: {
        mousedown(e, view) {
          if (!(e.ctrlKey || e.metaKey) || !(e.target as Element).closest('.cm-wikilink, .cm-link')) return false;
          const pos = view.posAtDOM(e.target as Node);
          const found = linkAt(view, pos);

          if (!found) return false;
          e.preventDefault();
          open(found.target, found.wikilink);

          return true;
        },
      },
    },
  );
}
