// Boot + the SSE soft-reload. softReload re-fetches /api/tree, re-indexes fileMap, and re-renders
// the sidebar tree through the Atlas DOM runtime (contentTree.reload) — the keyed reconciler keeps
// the open folders (state) and the scroll offset, so no DOM-sniff / save-restore crutch is needed.
// The content branch (open doc / home / route) stays imperative until those modules migrate.
import { isServerMode, editMode, EMBED_MIND, currentFile, refreshCurrentFile, mdCount, setMdCount, otherCount, setOtherCount } from '../core/state';
import { setCsrfToken, setMeState, setTotpEnabled, TREE, url } from '../core/data-csrf';
import { treeEl, contentEl, statsEl } from '../core/dom-refs';
import { t } from '../core/i18n';
import { requestError, setStatus } from '../core/net';
import { fileMap, index } from '../core/tree';
import { sse } from '../core/sse-coord';
import { startSyncBanner } from '../ui/sync-banner';
import { refreshTrashLink } from '../home/side-panels';
import { firstSteps } from '../home/first-steps';
import { showAccount, showLocal } from '../home/side-nav';
import { contentTree, setWlMaps } from '../content/content-tree';
import { decorateTreeBadges } from '../content/notes/notes-index';
import { setBacklinksIndex, setBacklinksLoading } from '../content/backlinks';
import { docRenderer } from '../content/doc-renderer';
import { setMiniSearch, setSearchInitPromise } from '../editor/search';
import { homeView } from '../home/home-view';
import { refresh } from '../graph/todos';
import { todoList, todoInput, todoForm } from '../graph/todo-surface';
import { newFileBtn, newFileBackdrop, dirRenameBackdrop } from '../modals/new-file-modal';
import { shareBackdrop } from '../admin/settings/settings-shared';
import { securityPane } from '../admin/totp/security-pane';
import { settingsPage } from '../admin/settings/settings-page';

export class Boot {
  private swReloading = false;
  private swUpdatePending = false;
  private swReg: ServiceWorkerRegistration | null = null;
  private hadController = false;
  // Soft reloads overlap (one SSE per write): each is numbered, and a tree older than the one already
  // applied is dropped instead of overwriting it.
  private reloadSeq = 0;
  private appliedSeq = 0;

  start(): void {
    if (isServerMode) {
      this.serverBoot();
    } else {
      this.fileBoot();
      // Initial route: the embed hero shows the welcome base view, otherwise route from the URL hash.
      // Server mode routes from the hash in softReload once /api/tree has populated fileMap, so it needs
      // nothing here.
      if (EMBED_MIND) homeView.showWelcome();
      else homeView.routeFromHash();
    }
  }

  private serverBoot(): void {
    // Boot skeleton: in server mode the tree + content render only AFTER /api/me + /api/tree (the
    // baked tree is the owner's full view, never shown). Until then, a shimmer instead of a flash.
    treeEl.innerHTML = Array.from({ length: 7 }, (_, i) =>
      `<div class="skeleton" style="height:1rem;margin:.55rem .5rem;width:${55 + ((i * 17) % 40)}%"></div>`).join('');
    contentEl.innerHTML =
      '<div class="not-prose" style="max-width:46rem;margin:0 auto;padding-top:2.5rem">' +
      '<div class="skeleton-title" style="height:2.2rem;width:55%;margin-bottom:1.6rem"></div>' +
      Array.from({ length: 6 }, (_, i) =>
        `<div class="skeleton" style="height:.9rem;margin:.7rem 0;width:${70 + ((i * 13) % 26)}%"></div>`).join('') +
      '</div>';

    fetch('/api/me')
      .then((r) => r.json())
      .then((data: MeResponse) => {
        setMeState(data);
        if (data.authenticated) {
          // Authoritative CSRF token for all mutating requests (cf. the fetch wrapper).
          if (data.csrf_token) setCsrfToken(data.csrf_token);
          if (typeof data.totp_enabled === 'boolean') setTotpEnabled(data.totp_enabled);

          if (data.cloud && data.email) showAccount(data);
          else if (!data.cloud) showLocal();
          // Member (non-admin): viewer-mode class (CSS hides the Todos widget); per-doc authorization
          // is enforced server-side. The write affordances stay (a disallowed action gets a clean 403).
          if (data.role && data.role !== 'admin') document.body.classList.add('viewer-mode');
          // Settings gear: cloud admins only.
          if (data.cloud && data.role === 'admin') document.body.classList.add('admin-cloud');
          if (!data.cloud || data.role === 'admin') void settingsPage.checkUpdate();
          // Security tab (2FA + sessions): any authenticated cloud account.
          if (data.cloud) {
            document.body.classList.add('cloud-authed');
            securityPane.refreshState();
            void firstSteps.mount();
          }
          startSyncBanner();
          void refreshTrashLink();
        }
        // Render the per-account FILTERED tree (the baked tree is the full build-time view).
        this.softReload();
      })
      .catch((e) => {
        // Don't strand the boot skeleton on a transient /api/me blip: log it and load the tree anyway.
        console.warn('boot /api/me failed:', e);
        this.softReload();
      });

    refresh();
    // Poll the todos widget every 10s. Content/tree live-reload is the SSE below (no fallback poll).
    setInterval(refresh, 10000);

    window.softReload = () => this.softReload();
    this.setupSse();
    this.setupServiceWorker();
  }

  private fileBoot(): void {
    // file:// mode: no server. Reading still works via EMBED_CONTENT.
    todoList!.innerHTML = '<li class="px-3 py-4 text-center text-xs text-slate-500">' + t('fileModeTodosHtml') + '</li>';
    (todoInput as HTMLInputElement).disabled = true;
    (todoForm!.querySelector('button') as HTMLButtonElement).disabled = true;
    setStatus(t('serverRequired'), 'err');
    newFileBtn!.classList.add('hidden');
  }

  // Bail conditions for a live-reload: anything the user is mid-action on that a re-render would
  // clobber. Pure business POLICY (no DOM-destruction crutch — the runtime handles that). Checked
  // BOTH before the fetch AND after the await (the SSE 'reload' fires exactly when a doc changed,
  // so an Edit started during the network RTT must still abort the stale reload).
  private shouldAbortReload(): boolean {
    if (editMode) return true;
    if (document.querySelector('.todo-edit')) return true;
    if (!newFileBackdrop!.classList.contains('hidden')) return true;
    if (!shareBackdrop!.classList.contains('hidden')) return true;
    if (!dirRenameBackdrop!.classList.contains('hidden')) return true;
    if (document.querySelector('[data-atlas-modal]:not(.hidden)')) return true;
    // Echo of an edit we just made (checkbox toggle): skip to avoid a flash.
    if (currentFile && sse.isSelfSaveMuted(currentFile.path)) return true;

    return false;
  }

  async softReload(): Promise<void> {
    if (this.shouldAbortReload()) return;
    const seq = ++this.reloadSeq;

    try {
      const res = await fetch('/api/tree');

      if (!res.ok) throw requestError(res.status);

      const newTree = await res.json();

      if (this.shouldAbortReload()) return; // re-check post-await: the user may have started editing
      if (seq < this.appliedSeq) return;
      this.appliedSeq = seq;

      TREE.children = newTree.children;
      TREE.name = newTree.name;

      for (const k in fileMap) delete fileMap[k];
      setMdCount(0);
      setOtherCount(0);
      index(TREE);
      statsEl.textContent = t('statsLine', mdCount, otherCount);

      // The sidebar tree, rendered through the runtime: open folders (state) + scroll survive.
      contentTree.reload();
      decorateTreeBadges();
      contentTree.decorateRemoteOrigins();

      // Invalidate the lazy indexes: content / backlinks / search / wikilink maps may have changed.
      setBacklinksIndex(null);
      setBacklinksLoading(null);
      setMiniSearch(null);
      setSearchInitPromise(null);
      setWlMaps(null);

      if (currentFile) {
        const newFile = fileMap[currentFile.path];

        if (!newFile) {
          // The open doc is gone from the viewer's filtered tree → clean not-found, not a home bounce.
          homeView.showNotFound(currentFile.path);
        } else if (newFile.mtime !== currentFile.mtime) {
          // Changed: the new mtime misses the content cache, so the doc is fetched again.
          await docRenderer.rerender(newFile);
        } else {
          // Same doc, fresher node: its own loads in flight (skeleton, notes, links) still land.
          refreshCurrentFile(newFile);
        }
      } else if (document.getElementById('home-activity-card') && window.refreshActivityData) {
        // Home on screen: do NOT re-render it (that re-mounts the activity cards and wipes the open
        // inbox editor / poll). The tree is already patched; refresh only the activity's data.
        window.refreshActivityData();
      } else {
        // First load / not-found page: (re-)route from the hash now fileMap reflects accessible docs.
        const main = document.querySelector('main')!;
        const sp = main.scrollTop;

        homeView.routeFromHash();
        main.scrollTop = sp;
      }
    } catch (e) {
      // A transient /api/tree hiccup must NOT nuke the page: the SSE fires right when the server is
      // busy writing, so a blip would destroy the state this soft path protects. Skip; the next retries.
      console.warn('softReload skipped (transient):', e);
    }
  }

  private setupSse(): void {
    try {
      const es = new EventSource(url('/api/events'));

      es.addEventListener('message', (e) => {
        if (e.data === 'reload') this.softReload();
      });
      // A doc was just written ({path, ai}): an editor open on it says so (extensions may listen too).
      es.addEventListener('doc', (e) => {
        document.dispatchEvent(new CustomEvent('atlas:doc-written', { detail: JSON.parse((e as MessageEvent).data) }));
      });
    } catch (e) {
      console.warn('SSE live-reload unavailable:', e);
    }
  }

  // Service worker (offline + instant-loading PWA). On deploy the new SW takes control → reload ONCE
  // for fresh assets. Skip the first install, never clobber an open editor (deferred update retried
  // when the tab regains focus).
  private setupServiceWorker(): void {
    if (!('serviceWorker' in navigator) || !location.protocol.startsWith('http')) return;
    this.hadController = !!navigator.serviceWorker.controller;

    navigator.serviceWorker.addEventListener('controllerchange', () => {
      if (!this.hadController) return; // first install: nothing to refresh
      this.swUpdatePending = true;
      this.reloadForUpdate();
    });
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState !== 'visible') return;
      if (this.swUpdatePending) this.reloadForUpdate();
      else if (this.swReg) this.swReg.update();
    });
    window.addEventListener('load', () => {
      navigator.serviceWorker
        .register(url('/sw.js'), { updateViaCache: 'none' })
        .then((reg) => {
          this.swReg = reg;
          reg.update();
        })
        .catch((e) => console.warn('SW register failed', e));
    });
  }

  private reloadForUpdate(): void {
    if (this.swReloading || document.getElementById('md-editor')) return; // never interrupt an edit
    this.swReloading = true;
    location.reload();
  }
}

new Boot().start();
