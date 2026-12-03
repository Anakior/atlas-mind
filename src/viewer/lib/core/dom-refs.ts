// Cached DOM element refs for the viewer chrome, and byId() for the others. These ids are guaranteed
// by the static viewer markup (partials): a missing one is a build bug, so it throws with its name
// rather than failing later on a null.
export function byId<T extends HTMLElement = HTMLElement>(id: string): T {
  const el = document.getElementById(id);

  if (!el) throw new Error('#' + id + ' not found');

  return el as T;
}

export const treeEl = byId('tree');
export const contentEl = byId('content');
export const breadcrumbPath = byId('breadcrumb-path');
export const breadcrumbDate = byId('breadcrumb-date');
export const breadcrumbActions = byId('breadcrumb-actions');
export const btnEdit = byId('btn-edit');
export const btnSave = byId('btn-save');
export const btnCancel = byId('btn-cancel');
export const searchEl = byId('search');
export const searchResultsEl = byId('search-results');
export const sharedSection = byId('shared-section');
export const sharedList = byId('shared-list');
export const statsEl = byId('stats');
