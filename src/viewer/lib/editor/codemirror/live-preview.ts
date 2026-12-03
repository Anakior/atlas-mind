// Live preview: away from the lines the cursor is on, the Markdown marks step aside and the text reads
// as it will, in the reading page's type. Headings take their size, bold and italics lose their stars,
// links look as they read ([[wikilinks]] as pills) and open with Ctrl+click, a plain click being for
// editing them; tasks become boxes, pictures show. Tables and the frontmatter ("Properties") are drawn
// as blocks, back to their Markdown as a whole once the cursor is in them. Only the drawing changes:
// the doc stays as written, and a box clicked changes its one character.

import { StateField, type EditorState, type Extension, type Range } from '@codemirror/state';
import { Decoration, EditorView, ViewPlugin, WidgetType, type DecorationSet, type ViewUpdate } from '@codemirror/view';
import { syntaxTree } from '@codemirror/language';
import type { SyntaxNode } from '@lezer/common';

type Options = Pick<SourceEditorOptions, 'openLink' | 'imageUrl' | 'render'>;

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

// A picture of the mind, as it reads; one from elsewhere stays a name to open by hand, as on the
// reading page (its address could carry out what an agent read).
// A drawn element that hides its Markdown: a click puts the cursor there, which brings it back.
function revealOnClick(view: EditorView, el: HTMLElement): HTMLElement {
  el.addEventListener('mousedown', (e) => {
    e.preventDefault();
    view.dispatch({ selection: { anchor: view.posAtDOM(el) } });
    view.focus();
  });

  return el;
}

class Picture extends WidgetType {
  constructor(private readonly src: string, private readonly alt: string, private readonly url: string | null) {
    super();
  }

  eq(other: Picture): boolean {
    return other.src === this.src && other.alt === this.alt && other.url === this.url;
  }

  toDOM(view: EditorView): HTMLElement {
    if (!this.url) return revealOnClick(view, Picture.named(this.alt || this.src, this.src, 'cm-remote-image'));
    const img = document.createElement('img');

    img.className = 'cm-image';
    img.src = this.url;
    img.alt = this.alt;
    img.addEventListener('load', () => view.requestMeasure());
    img.addEventListener('error', () => img.replaceWith(revealOnClick(view, Picture.named(this.alt || this.src, this.src, 'cm-image-missing'))));

    return revealOnClick(view, img);
  }

  private static named(text: string, title: string, cls: string): HTMLElement {
    const span = document.createElement('span');

    span.className = cls;
    span.textContent = text;
    span.title = title;

    return span;
  }
}

// A table or the properties, drawn as a block.
abstract class Block extends WidgetType {
  protected abstract draw(el: HTMLElement): void;

  toDOM(view: EditorView): HTMLElement {
    const el = document.createElement('div');

    this.draw(el);

    return revealOnClick(view, el);
  }

  ignoreEvent(): boolean {
    return true;
  }
}

class TableBlock extends Block {
  constructor(private readonly html: string) {
    super();
  }

  eq(other: TableBlock): boolean {
    return other.html === this.html;
  }

  protected draw(el: HTMLElement): void {
    el.className = 'cm-block cm-table-block prose prose-invert';
    el.innerHTML = this.html; // the viewer's own rendering, sanitized
  }
}

class PropertiesBlock extends Block {
  constructor(private readonly label: string, private readonly entries: [string, string[]][]) {
    super();
  }

  eq(other: PropertiesBlock): boolean {
    return other.label === this.label && JSON.stringify(other.entries) === JSON.stringify(this.entries);
  }

  protected draw(el: HTMLElement): void {
    el.className = 'cm-block cm-properties';
    el.append(span('cm-properties-title', this.label));
    for (const [key, values] of this.entries) {
      const row = document.createElement('div');
      const value = span('cm-prop-value', values.length === 1 ? values[0] : '');

      row.className = 'cm-prop';
      if (values.length > 1) value.append(...values.map((v) => span('cm-prop-pill', v)));
      row.append(span('cm-prop-key', key), value);
      el.append(row);
    }
  }
}

function span(cls: string, text: string): HTMLElement {
  const el = document.createElement('span');

  el.className = cls;
  el.textContent = text;

  return el;
}

// The frontmatter's top-level keys and values, read for display only: `key: value`, an inline list
// `[a, b]`, or `- item` lines under a key. Anything deeper stays in the Markdown, a click away.
function properties(yaml: string): [string, string[]][] {
  const unquote = (s: string) => s.trim().replace(/^(['"])(.*)\1$/, '$2');
  const out: [string, string[]][] = [];

  for (const text of yaml.split('\n')) {
    const item = /^\s+-\s+(.*)$/.exec(text);
    const pair = /^([^\s#][^:]*):\s*(.*)$/.exec(text);

    if (item && out.length) out[out.length - 1][1].push(unquote(item[1]));
    else if (pair) {
      const list = /^\[(.*)\]$/.exec(pair[2].trim());
      const values = list ? list[1].split(',') : [pair[2]];

      out.push([pair[1].trim(), values.map(unquote).filter(Boolean)]);
    }
  }

  return out;
}

const bullet = Decoration.replace({ widget: new Bullet() });
const box = (checked: boolean) => Decoration.replace({ widget: new TaskBox(checked) });
const line = (cls: string) => Decoration.line({ class: cls });

// What blocks() draws: a table or a closed frontmatter, at the top of the doc's tree.
function drawnAsBlock(state: EditorState, name: string, from: number, to: number): boolean {
  return name === 'Table' || (name === 'Frontmatter' && /\n(---|\.\.\.)$/.test(state.doc.sliceString(Math.max(from, to - 4), to)));
}

// The lines a selection touches: there, nothing is hidden.
function activeLines(state: EditorState): (pos: number, to?: number) => boolean {
  const spans = state.selection.ranges.map((r) => [state.doc.lineAt(r.from).number, state.doc.lineAt(r.to).number]);

  return (pos, to = pos) => {
    const first = state.doc.lineAt(pos).number;
    const last = state.doc.lineAt(to).number;

    return spans.some(([from, end]) => from <= last && end >= first);
  };
}

function inline(view: EditorView, options: Options): DecorationSet {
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
        const node = ref.node;

        if (node.parent?.name === 'Document' && drawnAsBlock(state, node.name, node.from, node.to) && !active(node.from, node.to)) return false;
        if (node.name === 'Image') {
          image(node);

          return false;
        }
        visit(node);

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
    else if (name === 'Table') eachLine(a, b, (l) => out.push(line('cm-table').range(l)));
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

  // The picture in place of its Markdown; on the cursor's line, under it.
  function image(node: SyntaxNode): void {
    const url = node.getChild('URL');
    const marks = node.getChildren('LinkMark');

    if (!url || marks.length < 2) return;
    const src = doc.sliceString(url.from, url.to);
    const widget = new Picture(src, doc.sliceString(marks[0].to, marks[1].from), options.imageUrl(src));

    if (active(node.from)) out.push(Decoration.widget({ widget, side: 1 }).range(node.to));
    else out.push(Decoration.replace({ widget }).range(node.from, node.to));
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

// The top-level tables and the frontmatter the cursor is not in, as blocks. A table is rendered by
// the viewer, once per text (the cursor moving redraws this set, not the tables).
function blocks(options: Options): Extension {
  const rendered = new Map<string, string>();
  const render = (md: string) => {
    if (!rendered.has(md)) {
      if (rendered.size > 200) rendered.clear();
      rendered.set(md, options.render(md));
    }

    return rendered.get(md)!;
  };
  const build = (state: EditorState): DecorationSet => {
    const active = activeLines(state);
    const out: Range<Decoration>[] = [];
    const cursor = syntaxTree(state).cursor();

    if (cursor.firstChild()) {
      do {
        const { name } = cursor;
        // Whole lines: a block replaces nothing less.
        const from = state.doc.lineAt(cursor.from).from;
        const to = state.doc.lineAt(cursor.to).to;

        if (!drawnAsBlock(state, name, cursor.from, cursor.to) || active(from, to)) continue;
        const md = state.doc.sliceString(from, to);
        const widget = name === 'Table'
          ? new TableBlock(render(md))
          : new PropertiesBlock(state.phrase('Properties'), properties(md.slice(md.indexOf('\n') + 1, md.lastIndexOf('\n'))));

        out.push(Decoration.replace({ widget, block: true }).range(from, to));
      } while (cursor.nextSibling());
    }

    return Decoration.set(out);
  };

  return StateField.define<DecorationSet>({
    create: build,
    update: (deco, tr) => (tr.docChanged || tr.selection || syntaxTree(tr.state) !== syntaxTree(tr.startState) ? build(tr.state) : deco),
    provide: (field) => EditorView.decorations.from(field),
  });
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

export function livePreview(options: Options): Extension {
  const plugin = ViewPlugin.fromClass(
    class {
      decorations: DecorationSet;

      constructor(view: EditorView) {
        this.decorations = inline(view, options);
      }

      update(u: ViewUpdate): void {
        if (u.docChanged || u.selectionSet || u.viewportChanged || syntaxTree(u.state) !== syntaxTree(u.startState))
          this.decorations = inline(u.view, options);
      }
    },
    {
      decorations: (p) => p.decorations,
      eventHandlers: {
        mousedown(e, view) {
          if (!(e.ctrlKey || e.metaKey) || !(e.target as Element).closest('.cm-wikilink, .cm-link')) return false;
          const found = linkAt(view, view.posAtDOM(e.target as Node));

          if (!found) return false;
          e.preventDefault();
          options.openLink(found.target, found.wikilink);

          return true;
        },
      },
    },
  );

  return [plugin, blocks(options)];
}
