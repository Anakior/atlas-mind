// A list item's wrapped lines start under its text, not under its bullet. What comes before the text
// (indent, marker, box) is measured as drawn, in the live preview or Source, on the cursor's line or
// not, and becomes the line's hanging indent (--hang, in 04-editor.css).

import { StateEffect, type EditorState, type Range } from '@codemirror/state';
import { Decoration, EditorView, ViewPlugin, type DecorationSet, type ViewUpdate } from '@codemirror/view';
import { syntaxTree } from '@codemirror/language';

const measured = StateEffect.define<DecorationSet>();
const hangs = new Map<number, Decoration>();
const hang = (px: number) => {
  if (!hangs.has(px)) hangs.set(px, Decoration.line({ class: 'cm-hang', attributes: { style: `--hang: ${px}px` } }));

  return hangs.get(px)!;
};

// Where the text of each list item drawn starts (keyed by its line): past the marker, the box, their spaces.
function textStarts(view: EditorView): Map<number, number> {
  const { state } = view;
  const starts = new Map<number, number>();

  syntaxTree(state).iterate({
    from: view.viewport.from,
    to: view.viewport.to,
    enter: (ref) => {
      if (ref.name !== 'ListMark') return;
      const line = state.doc.lineAt(ref.from);
      const task = ref.node.parent?.getChild('Task')?.getChild('TaskMarker');

      starts.set(line.from, pastSpaces(state, task && task.from < line.to ? task.to : ref.to, line.to));
    },
  });

  return starts;
}

function pastSpaces(state: EditorState, pos: number, end: number): number {
  while (pos < end && /[ \t]/.test(state.doc.sliceString(pos, pos + 1))) pos++;

  return pos;
}

function measure(view: EditorView): DecorationSet {
  const content = view.contentDOM;
  const left = content.getBoundingClientRect().left + parseFloat(getComputedStyle(content).paddingLeft);
  const out: Range<Decoration>[] = [];

  for (const [lineFrom, start] of textStarts(view)) {
    const at = view.coordsAtPos(start, 1);
    const px = at ? Math.round(at.left - left) : 0;

    if (px > 0) out.push(hang(px).range(lineFrom));
  }

  return Decoration.set(out);
}

const same = (a: DecorationSet, b: DecorationSet) => {
  const x = a.iter();
  const y = b.iter();

  for (; x.value && y.value; x.next(), y.next()) if (x.from !== y.from || x.value !== y.value) return false;

  return !x.value && !y.value;
};

export const hangingIndent = ViewPlugin.fromClass(
  class {
    decorations: DecorationSet = Decoration.none;
    private live = true;

    constructor(view: EditorView) {
      this.schedule(view);
    }

    update(u: ViewUpdate): void {
      const next = u.transactions.flatMap((tr) => tr.effects).find((e) => e.is(measured));

      if (next) {
        this.decorations = next.value as DecorationSet;

        return;
      }
      this.decorations = this.decorations.map(u.changes);
      if (u.docChanged || u.viewportChanged || u.geometryChanged || u.selectionSet) this.schedule(u.view);
    }

    // Measured in the view's read phase; a change is dispatched once the phase is over (the view takes
    // no update while it measures), before the frame is painted.
    private schedule(view: EditorView): void {
      view.requestMeasure({
        key: this,
        read: measure,
        write: (set) => {
          if (!same(set, this.decorations)) queueMicrotask(() => this.live && view.dispatch({ effects: measured.of(set) }));
        },
      });
    }

    destroy(): void {
      this.live = false;
    }
  },
  { decorations: (plugin) => plugin.decorations },
);
