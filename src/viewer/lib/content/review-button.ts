// The « Relu » button: the reader read the note and it holds. Their confirmation is what tells the
// AIs reading the mind that its AI-written text was reviewed by a person; without it, that text
// reaches them as hearsay. Tinted while part of the note was written by an AI nobody reviewed;
// done once confirmed, until the note changes.

import { LANG, t } from '../core/i18n';
import { api } from '../core/net';
import { currentFile } from '../core/state';
import { toast } from '../ui/toast';
import { canEdit } from './doc-renderer';

interface ReviewState {
  reviewed_at: number | null;
  unreviewed: number;
  can_review: boolean;
}

class ReviewButton {
  private btn = document.getElementById('btn-review') as HTMLButtonElement;

  constructor() {
    this.btn.addEventListener('click', () => void this.confirm());
  }

  async show(file: FileNode): Promise<void> {
    this.hide();
    if (!canEdit(file)) return;
    let state: ReviewState;

    try {
      state = await api('GET', '/api/review?path=' + encodeURIComponent(file.path));
    } catch (e) {
      return; // a plus: without its state, no button
    }

    if (currentFile?.path === file.path) this.paint(state);
  }

  hide(): void {
    this.btn.classList.add('hidden');
    this.btn.classList.remove('flex');
  }

  private paint(state: ReviewState): void {
    if (!state.can_review) return;
    const done = state.reviewed_at !== null;
    const due = !done && state.unreviewed > 0;

    this.btn.classList.remove('hidden');
    this.btn.classList.add('flex');
    this.btn.classList.toggle('is-done', done);
    this.btn.classList.toggle('is-due', due);
    this.btn.disabled = done;
    this.btn.title = done
      ? t('reviewDoneTitle', new Date(state.reviewed_at! * 1000).toLocaleDateString(LANG, { dateStyle: 'long' }))
      : due
        ? t('reviewDueTitle', Math.max(1, Math.round(state.unreviewed * 100)))
        : t('reviewTitle');
  }

  private async confirm(): Promise<void> {
    const file = currentFile;

    if (!file) return;
    this.btn.disabled = true;

    try {
      const state = await api<ReviewState>('POST', '/api/review', { path: file.path });

      if (currentFile?.path === file.path) this.paint(state);
      toast(t('reviewDone'));
    } catch (e) {
      this.btn.disabled = false;
      toast(t('reviewFailed', (e as Error).message));
    }
  }
}

export const reviewButton = new ReviewButton();
