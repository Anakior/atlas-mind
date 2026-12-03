// A save met a doc changed meanwhile, and both sides changed the same passages: the server merged the
// rest. Here the person settles each passage. Nothing is lost by default: a passage keeps both versions,
// the one saved meanwhile first.

import { h, createApp } from '../runtime/atlas-dom';
import { t } from '../core/i18n';

type Conflict = { mine: string; theirs: string };
type Keep = 'both' | 'mine' | 'theirs';

const KEEPS: Keep[] = ['both', 'mine', 'theirs'];
const KEEP_LABEL = { both: 'mergeKeepBoth', mine: 'mergeKeepMine', theirs: 'mergeKeepTheirs' } as const;
const CANCEL_CLASS = 'px-3 py-1.5 text-sm bg-navy-700 hover:bg-navy-600 text-ink-200 rounded';
const SAVE_CLASS = 'px-3 py-1.5 text-sm bg-accent hover:brightness-110 text-white rounded font-medium';

const backdrop = document.getElementById('merge-backdrop')!;
const card = document.getElementById('merge-card')!;

function kept(c: Conflict, keep: Keep): string {
  if (keep !== 'both') return c[keep];
  // Glued to the next line otherwise, when the passage ends the doc without a newline.
  return c.theirs && c.mine && !c.theirs.endsWith('\n') ? c.theirs + '\n' + c.mine : c.theirs + c.mine;
}

// The last line before the passage, to find it in the doc.
function landmark(before: string): string {
  const line = before.split('\n').map((l) => l.trim()).filter(Boolean).pop();

  if (!line) return t('mergeAtStart');

  return t('mergeAfter', line.length > 60 ? line.slice(0, 59) + '…' : line);
}

function side(label: string, text: string, isKept: boolean) {
  return h('div', { class: 'merge-side' + (isKept ? '' : ' dropped') },
    h('span', { class: 'merge-side-label' }, label),
    text ? h('pre', null, text.replace(/\n$/, '')) : h('pre', { class: 'empty' }, t('mergeRemoved')));
}

// The doc's text once each passage is settled, or null to keep editing.
export function settleConflicts(chunks: MergeChunk[]): Promise<string | null> {
  const conflicts: Conflict[] = [];
  const landmarks: string[] = [];
  let before = '';

  for (const c of chunks) {
    if ('text' in c) before = c.text;
    else {
      conflicts.push(c);
      landmarks.push(landmark(before));
    }
  }
  const keeps: Keep[] = conflicts.map(() => 'both');

  return new Promise((resolve) => {
    const close = (text: string | null) => {
      backdrop.classList.add('hidden');
      document.removeEventListener('keydown', onKey);
      app.unmount();
      resolve(text);
    };
    const save = () => {
      let n = 0;

      close(chunks.map((c) => ('text' in c ? c.text : kept(c, keeps[n++]))).join(''));
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      e.preventDefault();
      close(null);
    };
    const choose = (n: number, keep: Keep) => {
      keeps[n] = keep;
      app.render();
    };
    const zone = (c: Conflict, n: number) =>
      h('section', { key: n, class: 'merge-zone' },
        h('div', { class: 'merge-zone-head' },
          h('span', null, t('mergeZone', n + 1, conflicts.length) + ' · ' + landmarks[n]),
          h('div', { class: 'nf-seg', role: 'group' },
            KEEPS.map((k) =>
              h('button', {
                key: k,
                type: 'button',
                class: 'nf-seg-btn' + (keeps[n] === k ? ' active' : ''),
                'aria-pressed': String(keeps[n] === k),
                onClick: () => choose(n, k),
              }, t(KEEP_LABEL[k]))))),
        side(t('mergeTheirs'), c.theirs, keeps[n] !== 'mine'),
        side(t('mergeMine'), c.mine, keeps[n] !== 'theirs'));
    const app = createApp(card, () => [
      h('h3', { id: 'merge-title', class: 'text-base font-semibold text-ink-100' }, t('conflictTitle')),
      h('p', { class: 'text-sm text-ink-300 leading-relaxed mt-2' }, t('mergeIntro', conflicts.length)),
      h('div', { class: 'merge-zones' }, conflicts.map(zone)),
      h('div', { class: 'merge-actions' },
        h('button', { type: 'button', id: 'merge-cancel', class: CANCEL_CLASS, onClick: () => close(null) },
          t('conflictKeepEditing')),
        h('button', { type: 'button', id: 'merge-save', class: SAVE_CLASS, onClick: save }, t('mergeSave'))),
    ]);

    app.render();
    backdrop.classList.remove('hidden');
    document.addEventListener('keydown', onKey);
    setTimeout(() => document.getElementById('merge-save')?.focus(), 50);
  });
}
