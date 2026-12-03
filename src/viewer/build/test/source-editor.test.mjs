// The source editor gives back the doc it was given, to the byte (vendor/codemirror.min.js, the
// bundle the viewer loads, in jsdom). The viewer hands it the text in LF (lib/editor/editor.ts) and
// fetch already dropped any BOM, which the server gives back on write; everything else, tabs,
// trailing spaces, invisible characters, odd frontmatter, must come out as it went in.
// ATLAS_ROUNDTRIP=<folder> also checks every .md under that folder (a whole mind, read only).
// Run with: npm run test:runtime (in src/viewer/build).
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';
import { JSDOM } from 'jsdom';

const BUNDLE = readFileSync(new URL('../../vendor/codemirror.min.js', import.meta.url), 'utf8');

function sourceEditor() {
  const dom = new JSDOM('<!DOCTYPE html><html><body></body></html>', { runScripts: 'outside-only', pretendToBeVisual: true });
  const { window } = dom;

  // Layout jsdom does not do: CodeMirror measures, finds nothing, and carries on.
  window.Range.prototype.getClientRects = () => [];
  window.Range.prototype.getBoundingClientRect = () => ({ left: 0, right: 0, top: 0, bottom: 0, width: 0, height: 0 });
  window.eval(BUNDLE);

  return (doc, options = {}) => {
    const host = window.document.createElement('div');

    window.document.body.appendChild(host);
    const editor = window.AtlasCodeMirror.create(host, {
      doc, label: '', source: false, onChange() {}, wikilinks: () => [], keys: {}, phrases: {},
      openLink() {}, topInset: () => 0, imageUrl: (src) => (/^https?:/.test(src) ? null : '/m/' + src), render: (md) => '<table><tr><td>' + md.split('\n').length + ' rows</td></tr></table>',
      ...options,
    });

    return Object.assign(editor, { host });
  };
}

const create = sourceEditor();
// What the viewer does before handing the text over.
const asLoaded = (text) => text.replace(/^﻿/, '').replace(/\r\n?/g, '\n');

const TRAPS = {
  crlf: '# Windows\r\n\r\nline one\r\nline two\r\n',
  'lone cr': '# Old Mac\rline\r',
  'no final newline': '# Title\n\nlast line',
  'tabs and trailing spaces': '# T\n\n\tindented\t\nhard break  \nend \t \n',
  invisibles: 'zero​width  nbsp ‍joiner  sep  para ﻿inner bom\n',
  'control characters': 'nul\u0000 bell\u0007 esc\u001B del\u007F\n',
  'emoji and accents': '# Été 🇫🇷 👩🏽‍💻\n\ncafé, naïve, Ωmega\n',
  frontmatter: '---\ntitle: "x: y"\ntags: [a, b]\n---\n# Doc\n',
  'frontmatter closed by dots': '---\nk: v\n...\nbody\n',
  'unclosed frontmatter': '---\nk: v\nno end\n',
  'rule, not frontmatter': 'text\n\n---\n\nmore\n',
  'blank lines only': '\n\n\n',
  empty: '',
  'long line': 'x'.repeat(200_000) + '\n',
  'html and wikilinks': '<!-- note -->\n<div align="center">[[a|b]] [[c#d]]</div>\n',
};

// The cursor starts past a closed frontmatter, so its properties stay folded.
const cursorAt = (text) => /^---\n(?:.*\n)*?(?:---|\.\.\.)(?:\n|$)/.exec(text)?.[0].length ?? 0;

for (const [name, text] of Object.entries(TRAPS)) {
  test(`round trip: ${name}`, () => {
    const loaded = asLoaded(text);
    const ed = create(loaded);

    assert.equal(ed.text(), loaded);
    ed.insert('x');
    assert.equal(ed.text(), loaded.slice(0, cursorAt(loaded)) + 'x' + loaded.slice(cursorAt(loaded))); // an edit changes only what it touches
    ed.destroy();
  });
}

test('round trip: every .md of ATLAS_ROUNDTRIP', { skip: !process.env.ATLAS_ROUNDTRIP }, () => {
  const root = process.env.ATLAS_ROUNDTRIP;
  const files = readdirSync(root, { recursive: true }).filter((f) => f.endsWith('.md') && !/(^|[\\/])\./.test(f));
  const differ = files.filter((f) => {
    const text = asLoaded(readFileSync(join(root, f), 'utf8'));
    const ed = create(text);
    const same = ed.text() === text;

    ed.destroy();

    return !same;
  });

  console.log(`  ${files.length} docs read, ${differ.length} differ`);
  assert.deepEqual(differ, []);
});

// The live preview: the cursor starts on the first line, which shows as written; the others read as
// the doc does, and the text underneath never changes.
const lines = (ed) => [...ed.host.querySelectorAll('.cm-line')].map((l) => l.textContent);
const press = (el, init = {}) => el.dispatchEvent(new el.ownerDocument.defaultView.MouseEvent('mousedown', { bubbles: true, cancelable: true, ...init }));
const PREVIEWED = '## Title\n\nSome **bold**, *it*, `code`, [[notes/a|alias]] and [site](https://x.y).\n\n- item\n- [ ] task\n\n> quote\n\n---\n';

test('live preview: off the cursor line, the marks step aside', () => {
  const ed = create('\n' + PREVIEWED);

  assert.deepEqual(lines(ed), ['', 'Title', '', 'Some bold, it, code, alias and site.', '', '• item', ' task', '', 'quote', '', '', '']);
  assert.ok(ed.host.querySelector('.cm-line.cm-h2'));
  assert.ok(ed.host.querySelector('.cm-line.cm-quote'));
  assert.ok(ed.host.querySelector('.cm-line.cm-hr'));
  assert.equal(ed.text(), '\n' + PREVIEWED);
  ed.destroy();
});

test("live preview: the cursor's line shows as written", () => {
  const ed = create(PREVIEWED);

  assert.equal(lines(ed)[0], '## Title');
  ed.destroy();
});

test('live preview: a box clicked flips its one character, and stays a box', () => {
  const ed = create('\n- [ ] task\n- [X] done\n');

  press(ed.host.querySelector('input.cm-task'));
  assert.equal(ed.text(), '\n- [x] task\n- [X] done\n');
  press(ed.host.querySelectorAll('input.cm-task')[1]);
  assert.equal(ed.text(), '\n- [x] task\n- [ ] done\n');
  assert.equal(ed.host.querySelectorAll('input.cm-task').length, 2);
  ed.destroy();
});

test('live preview: Ctrl+click opens a link, a plain click does not', () => {
  const opened = [];
  const ed = create('\n' + PREVIEWED, { openLink: (target, wikilink) => opened.push([target, wikilink]) });

  press(ed.host.querySelector('.cm-wikilink'));
  assert.deepEqual(opened, []);
  press(ed.host.querySelector('.cm-wikilink'), { ctrlKey: true });
  press(ed.host.querySelector('.cm-link'), { metaKey: true });
  assert.deepEqual(opened, [['notes/a', true], ['https://x.y', false]]);
  ed.destroy();
});

const FRONTMATTER = '---\ntitle: "Plan: x"\ntags: [a, b]\nlist:\n  - one\n  - two\n---\n# Doc\n';

test('live preview: the frontmatter folds into its properties, the cursor starts past it', () => {
  const ed = create(FRONTMATTER);
  const props = ed.host.querySelector('.cm-properties');
  const rows = [...props.querySelectorAll('.cm-prop')].map((r) => [
    r.querySelector('.cm-prop-key').textContent,
    [...r.querySelectorAll('.cm-prop-pill')].map((p) => p.textContent).join(',') || r.querySelector('.cm-prop-value').textContent,
  ]);

  assert.equal(props.querySelector('.cm-properties-title').textContent, 'Properties');
  assert.deepEqual(rows, [['title', 'Plan: x'], ['tags', 'a,b'], ['list', 'one,two']]);
  assert.deepEqual(lines(ed), ['# Doc', '']);

  press(props);
  assert.ok(lines(ed).includes('tags: [a, b]'));
  assert.equal(ed.text(), FRONTMATTER);
  ed.destroy();
});

test('live preview: a table is drawn by the viewer, and comes back as Markdown once clicked', () => {
  const ed = create('\n| a | b |\n| --- | --- |\n| 1 | 2 |\n\nend\n');
  const table = ed.host.querySelector('.cm-table-block');

  assert.equal(table.textContent, '3 rows');
  assert.ok(!lines(ed).includes('| a | b |'));
  press(table);
  assert.ok(lines(ed).includes('| a | b |'));
  assert.equal(ed.host.querySelector('.cm-table-block'), null);
  ed.destroy();
});

test('live preview: a picture shows; one from elsewhere stays its name', () => {
  const ed = create('\n![a cat](cat.png) and ![far](https://ex.com/p.png)\n');
  const img = ed.host.querySelector('img.cm-image');

  assert.equal(img.getAttribute('src'), '/m/cat.png');
  assert.equal(img.alt, 'a cat');
  assert.equal(ed.host.querySelector('.cm-remote-image').textContent, 'far');
  assert.equal(ed.host.querySelector('img[src^="https"]'), null);

  press(img); // its line shows as written, the picture under it
  assert.equal(lines(ed)[1].startsWith('![a cat](cat.png) and ![far](https://ex.com/p.png)'), true);
  assert.ok(ed.host.querySelector('img.cm-image'));
  ed.destroy();
});

test('Source shows the Markdown as written, and switches back to the live preview', () => {
  const ed = create('\n## Title\n', { source: true });

  assert.deepEqual(lines(ed), ['', '## Title', '']);
  assert.ok(ed.host.querySelector('.cm-editor.cm-source'));
  ed.setSource(false);
  assert.deepEqual(lines(ed), ['', 'Title', '']);
  assert.equal(ed.host.querySelector('.cm-editor.cm-source'), null);
  ed.destroy();
});

test('reveal puts the cursor on a line, or just past the table it is in', () => {
  const ed = create('# T\n\npara\n\n| a | b |\n| - | - |\n| 1 | 2 |\n\nafter\n');

  ed.reveal(2, 0);
  ed.insert('X');
  assert.equal(ed.text(), '# T\n\nXpara\n\n| a | b |\n| - | - |\n| 1 | 2 |\n\nafter\n');
  ed.reveal(5, 0);
  ed.insert('Y');
  assert.equal(ed.text(), '# T\n\nXpara\n\n| a | b |\n| - | - |\n| 1 | 2 |\nY\nafter\n');
  ed.destroy();
});

test('select finds a passage, and says when it is not there', () => {
  const ed = create('one two three two\n');

  assert.equal(ed.select('two'), true);
  ed.insert('2');
  assert.equal(ed.text(), 'one 2 three two\n');
  assert.equal(ed.select('four'), false);
  ed.destroy();
});
