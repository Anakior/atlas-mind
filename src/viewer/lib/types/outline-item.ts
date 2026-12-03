// A heading of the open doc for the "On this doc" panel: produced by Markdown.renderDoc
// (content/markdown.ts) while it renders, shown by the panel (content/doc-panel.ts). `id` is the
// heading's id in the page, sanitizer prefix included; `line`, its line in the doc (from 0), where
// the editor goes.
interface OutlineItem {
  level: 2 | 3;
  text: string;
  id: string;
  line: number;
}
