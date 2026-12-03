// The open doc's passage notes: renderNotesFor fetches them (notesStore), resolves and highlights each
// anchor in the rendered doc (noteAnchor), then hands the list to the "On this doc" panel
// (doc-panel.ts, which draws it). Called by DocRenderer.show (doc-renderer.ts).
//
// noteContext is the one mutable seam the note pieces share: renderNotesFor fills notesForDoc here;
// notesStore.copyAllNotes reads it for the markdown export.

import { contentEl } from '../../core/dom-refs';
import { currentView, editMode, sourceEditor } from '../../core/state';
import { docPanel } from '../doc-panel';
import { noteAnchor } from './note-anchor';
import { notePopover } from './note-popover';
import { notesStore } from './notes-store';

// Current doc's resolved annotations (anchors resolved against the rendered DOM on the fly).
export const noteContext: { notesForDoc: NoteResolved[] } = { notesForDoc: [] };

export class NotesPanel {
  async renderNotesFor(file: FileNode): Promise<void> {
    const view = currentView();

    noteContext.notesForDoc = [];
    // _orphan is filled by the resolve loop below.
    const notes = (await notesStore.fetchNotes(file)) as NoteResolved[];

    if (currentView() !== view) return; // page changed during the fetch
    noteContext.notesForDoc = notes;
    notes.forEach((note) => {
      const loc = noteAnchor.locateAnchor(note);

      note._orphan = !(
        loc &&
        noteAnchor.highlightRange(loc.start, loc.end, note, (n, mark) => notePopover.openNotePopForExisting(n, mark))
      );
    });
    docPanel.setNotes(notes.length ? { notes, open: NotesPanel.open, copy: (btn) => notesStore.copyAllNotes(btn) } : null);
  }

  // A row of the panel: the passage it is on, with its note open; an orphan opens on the row itself.
  // Beside the editor, the passage is selected in it and the note opens on the row.
  private static open(note: NoteResolved, row: Element): void {
    if (editMode && sourceEditor) {
      sourceEditor.select(note.exact);
      notePopover.openNotePopForExisting(note, row);

      return;
    }
    const mark = contentEl.querySelector('mark.kb-annot[data-note-id="' + CSS.escape(note.id) + '"]');

    if (mark) {
      mark.scrollIntoView({ behavior: 'smooth', block: 'center' });
      notePopover.openNotePopForExisting(note, mark);
    } else notePopover.openNotePopForExisting(note, row);
  }
}

export const notesPanel = new NotesPanel();
