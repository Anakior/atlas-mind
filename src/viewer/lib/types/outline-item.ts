// A heading of the open doc for the "On this doc" panel: produced by Markdown.renderDoc
// (content/markdown.ts) while it renders, shown by the panel (content/doc-panel.ts). `id` is the
// heading's id in the page, sanitizer prefix included.
interface OutlineItem {
  level: 2 | 3;
  text: string;
  id: string;
}
