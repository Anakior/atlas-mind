// Markdown rendering: secure HTML via marked + DOMPurify, plus the [[wikilink]] resolution. The base
// marked config + the wikilink path maps live in content-tree.ts; this class adds the wikilink inline
// extension and the render behaviour. The task-checkbox source toggle lives in task-markers.ts.

import { escapeHtml } from '../core/utils';
import { BASE } from '../core/data-csrf';
import { t } from '../core/i18n';
import { wlMaps, WL_TARGET_EXTS } from './content-tree';
import { REMOTE_URL, sanitizeHtml } from './sanitize';

export class Markdown {
  // The doc being rendered: a relative image or link in it points beside it, as on GitHub.
  private docPath: string | null = null;
  // Rendering the editor's live preview: no language guessing for an unlabelled code block (hljs
  // tries them all, ~190 ms for 300 lines, on every pause of the typing).
  private live = false;

  constructor() {
    marked.use({
      extensions: [this.wikilinkExtension()],
      walkTokens: (token: { type: string; href?: string }) => {
        if ((token.type === 'image' || token.type === 'link') && token.href) token.href = this.besideDoc(token.href);
      },
      // marked ≥ v5 dropped the `highlight` option (silently ignored by the vendored v15), so highlight
      // in a custom `code` renderer instead. The hljs output survives the sanitizer; the `hljs` class
      // enables the vendored github-dark theme.
      renderer: {
        code: ({ text, lang }: { text: string; lang?: string }) => {
          const language = (lang || '').trim().split(/\s+/)[0];
          let html;

          try {
            html = language && hljs.getLanguage(language)
              ? hljs.highlight(text, { language }).value
              : this.live ? escapeHtml(text) : hljs.highlightAuto(text).value;
          } catch (e) {
            html = escapeHtml(text);
          }

          const cls = language ? ' language-' + escapeHtml(language) : '';

          return '<pre><code class="hljs' + cls + '">' + html + '</code></pre>\n';
        },
        // A picture from elsewhere would load by itself, its URL able to carry out what an agent
        // read (the CSP blocks it too): a link the reader opens by hand instead.
        image: ({ href, text }: { href: string; text: string }) => {
          if (!REMOTE_URL.test(href)) return false;

          return '<a class="remote-image" href="' + escapeHtml(href) + '">' + escapeHtml(t('remoteImage', text || href)) + '</a>';
        },
      },
    });
  }

  // marked leaves raw HTML intact — a doc with <script>/<img onerror> would run in the innerHTML.
  // The output goes through the sanitizer (DOMPurify, vendored, inlined in the offline build); if it
  // is missing that is a build bug, so show an error and NEVER render unsanitised HTML.
  render(md: string, docPath: string | null = null, live = false): string {
    if (typeof DOMPurify === 'undefined') {
      console.error('DOMPurify absent : asset /vendor/purify.min.js manquant (bug de build).');

      return '<p class="text-red-400 font-sans">' + escapeHtml(t('sanitizerMissing')) + '</p>';
    }

    this.docPath = docPath;
    this.live = live;
    try {
      return sanitizeHtml(marked.parse(md || ''));
    } finally {
      this.docPath = null;
      this.live = false;
    }
  }

  // "photo.png" in "projets/note.md" → "/projets/photo.png". A URL, an absolute path or an anchor
  // stays as written.
  private besideDoc(href: string): string {
    if (this.docPath === null || /^([a-z][a-z0-9+.-]*:|\/|#)/i.test(href)) return href;
    const dir = this.docPath.split('/').slice(0, -1).map(encodeURIComponent).join('/');
    const url = new URL(href, location.origin + BASE + '/' + (dir ? dir + '/' : ''));

    return url.pathname + url.search + url.hash;
  }

  // [[target]] / [[target|text]] → a navigable link (.broken when unresolved). Inline token, so it
  // is ignored inside code blocks.
  private wikilinkExtension() {
    return {
      name: 'wikilink',
      level: 'inline',
      start: (src: string) => src.indexOf('[['),
      tokenizer: (src: string) => {
        const m = /^\[\[([^\[\]\n]+?)\]\]/.exec(src);

        return m ? { type: 'wikilink', raw: m[0], target: m[1].trim() } : undefined;
      },
      renderer: (token: { target: string }) => {
        const parts = token.target.split('|');
        const label = (parts[1] || parts[0]).trim();
        const path = this.resolveWikilink(parts[0].trim());

        if (path) return '<a class="wikilink" data-path="' + escapeHtml(path) + '">' + escapeHtml(label) + '</a>';

        return '<a class="wikilink broken" title="' + escapeHtml(t('brokenLink', parts[0].trim())) + '">' + escapeHtml(label) + '</a>';
      },
    };
  }

  private resolveWikilink(target: string): string | null {
    const { byPath, byStem } = wlMaps();
    const norm = target.split('|')[0].trim().toLowerCase();

    if (!norm) return null;

    // Exact path, with or without one of the known extensions.
    for (const ext of ['', ...WL_TARGET_EXTS]) {
      if (byPath[norm + ext]) return byPath[norm + ext];
    }

    // Fallback: the file stem (last segment, extension stripped).
    const stem = norm.split('/').pop()!.replace(/\.[^.]+$/, '');

    return byStem[stem] || null;
  }
}

export const markdown = new Markdown();
