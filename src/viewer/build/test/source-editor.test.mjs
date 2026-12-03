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

  return (doc) => {
    const host = window.document.createElement('div');

    window.document.body.appendChild(host);

    return window.AtlasCodeMirror.create(host, { doc, label: '', onChange() {}, wikilinks: () => [], keys: {}, phrases: {} });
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

for (const [name, text] of Object.entries(TRAPS)) {
  test(`round trip: ${name}`, () => {
    const ed = create(asLoaded(text));

    assert.equal(ed.text(), asLoaded(text));
    ed.insert('x');
    assert.equal(ed.text(), 'x' + asLoaded(text)); // an edit changes only what it touches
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
