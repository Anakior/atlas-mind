// Markdown rendering: secure HTML via marked + DOMPurify, plus the [[wikilink]] resolution. The base
// marked config + the wikilink path maps live in content-tree.ts; this class adds the wikilink inline
// extension and the render behaviour. The task-checkbox source toggle lives in task-markers.ts.

import { escapeHtml, slugify } from '../core/utils';
import { BASE, docUrl } from '../core/data-csrf';
import { t } from '../core/i18n';
import { wlMaps, WL_TARGET_EXTS } from './content-tree';
import { DOC_ID_PREFIX, REMOTE_URL, sanitizeHtml } from './sanitize';

export class Markdown {
  // The doc being rendered: a relative image or link in it points beside it, as on GitHub.
  private docPath: string | null = null;
  // Rendering the editor's live preview: no language guessing for an unlabelled code block (hljs
  // tries them all, ~190 ms for 300 lines, on every pause of the typing).
  private live = false;
  // The outline renderDoc collects; null for any other render, whose headings get no id.
  private outline: OutlineItem[] | null = null;
  // The line of the doc the block being rendered starts on, for the outline.
  private line = 0;

  constructor() {
    const self = this;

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
        // A function, not an arrow: marked hands its parser in `this`.
        heading(this: { parser: { parseInline(tokens: unknown[]): string } }, { tokens, depth }: { tokens: unknown[]; depth: number }) {
          if (!self.outline || (depth !== 2 && depth !== 3)) return false;

          return self.heading(this.parser.parseInline(tokens), depth as 2 | 3);
        },
      },
    });
  }

  // An h2/h3 of the doc: its id (unique in the doc, prefixed by the sanitizer as the page needs) and
  // its place in the outline.
  private heading(html: string, depth: 2 | 3): string {
    const text = new DOMParser().parseFromString(html, 'text/html').body.textContent || '';
    const base = slugify(text);
    let slug = base;

    for (let n = 2; this.outline!.some((item) => item.id === DOC_ID_PREFIX + slug); n++) slug = base + '-' + n;
    this.outline!.push({ level: depth, text, id: DOC_ID_PREFIX + slug, line: this.line });

    return '<h' + depth + ' id="' + slug + '">' + html + '</h' + depth + '>\n';
  }

  // marked leaves raw HTML intact — a doc with <script>/<img onerror> would run in the innerHTML.
  // The output goes through the sanitizer (DOMPurify, vendored, inlined in the offline build); if it
  // is missing that is a build bug, so show an error and NEVER render unsanitised HTML.
  render(md: string, docPath: string | null = null, live = false): string {
    return this.sanitized(docPath, live, () => marked.parse(md || ''));
  }

  // The doc as it reads, with the outline of its h2/h3, taken from the Markdown itself rather than
  // from the page. A heading written as raw HTML is not in it. Each top-level block carries data-line,
  // the line of the doc it starts on (firstLine: the lines above md, a frontmatter), so the editor
  // opens at the passage being read and reading comes back to the one edited.
  renderDoc(md: string, docPath: string, firstLine = 0): { html: string; outline: OutlineItem[] } {
    return this.collecting(() => this.sanitized(docPath, false, () => this.blocks(md, firstLine, (token) => marked.parser([token]))));
  }

  // The outline alone, for the editor's panel: only the headings are rendered.
  outlineOf(md: string, firstLine = 0): OutlineItem[] {
    return this.collecting(() => this.blocks(md, firstLine, (token) => (token.type === 'heading' ? marked.parser([token]) : ''))).outline;
  }

  private sanitized(docPath: string | null, live: boolean, parse: () => string): string {
    if (typeof DOMPurify === 'undefined') {
      console.error('DOMPurify absent : asset /vendor/purify.min.js manquant (bug de build).');

      return '<p class="text-red-400 font-sans">' + escapeHtml(t('sanitizerMissing')) + '</p>';
    }

    this.docPath = docPath;
    this.live = live;
    try {
      return sanitizeHtml(parse());
    } finally {
      this.docPath = null;
      this.live = false;
    }
  }

  private collecting(render: () => string): { html: string; outline: OutlineItem[] } {
    const outline: OutlineItem[] = [];

    this.outline = outline;
    try {
      return { html: render(), outline };
    } finally {
      this.outline = null;
    }
  }

  // Each top-level block of md through `render`, its first tag given the line of the doc it starts on.
  // Lexed here rather than by marked.parse, so its walkTokens hooks are run here too.
  private blocks(md: string, firstLine: number, render: (token: { type: string; raw: string }) => string): string {
    const text = md.replace(/\r\n?/g, '\n'); // as marked reads it
    const tokens: { type: string; raw: string }[] = marked.lexer(text);
    const newlines = (from: number, to: number) => text.slice(from, to).split('\n').length - 1;
    let pos = 0;
    let line = firstLine;

    marked.walkTokens(tokens, marked.defaults.walkTokens);

    return tokens.map((token) => {
      // A block the lexer folded into another (a link definition) is not found: the line stays.
      const at = text.indexOf(token.raw, pos);

      if (at >= 0) {
        line += newlines(pos, at);
        pos = at;
      }
      this.line = line;
      const html = render(token);

      if (at >= 0) {
        line += newlines(at, at + token.raw.length);
        pos = at + token.raw.length;
      }

      return html.replace(/^<([a-z][a-z0-9]*)/i, '<$1 data-line="' + this.line + '"');
    }).join('');
  }

  // A link written in the doc at docPath, made absolute as the render makes it: a [[wikilink]] to its
  // doc's file, a relative link beside the doc. Null for a missing doc, an anchor, or a scheme other
  // than web and mail.
  linkUrl(target: string, wikilink: boolean, docPath: string): string | null {
    if (wikilink) {
      const path = this.resolveWikilink(target);

      return path ? docUrl(path) : null;
    }
    if (target.startsWith('#') || (/^[a-z][a-z0-9+.-]*:/i.test(target) && !/^(https?|mailto):/i.test(target))) return null;

    return this.besideDoc(target, docPath);
  }

  // A picture written in the doc at docPath, where the reading page loads it from; null for one from
  // elsewhere, which the reading page does not load either.
  imageUrl(src: string, docPath: string): string | null {
    return REMOTE_URL.test(src) ? null : this.besideDoc(src, docPath);
  }

  // "photo.png" in "projets/note.md" → "/projets/photo.png". A URL, an absolute path or an anchor
  // stays as written.
  private besideDoc(href: string, docPath = this.docPath): string {
    if (docPath === null || /^([a-z][a-z0-9+.-]*:|\/|#)/i.test(href)) return href;
    const dir = docPath.split('/').slice(0, -1).map(encodeURIComponent).join('/');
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
