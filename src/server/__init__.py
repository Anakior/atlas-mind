#!/usr/bin/env python3
"""Knowledge-base viewer server, dual local/cloud mode.

Local mode (default):
    Run: python server.py
    Open: http://localhost:8765
    No auth, serves files from the repo directory directly.

Cloud mode (when KB_AUTH_ENABLED=1):
    Required env var: SESSION_SECRET. GITHUB_REPO_URL (with credentials embedded)
    is cloned at first boot; without it a new mind is started on the disk.
    The identity/share registry is a FileStore: users + share links in JSON
    under ROOT/.atlas/ (no database). See src/store.py.
    ATLAS_STORE_DIR relocates the registry, default ROOT/.atlas.
    The registry is NEVER committed/pushed with the content repo (it holds
    password/token hashes): point ATLAS_STORE_DIR at a persistent volume in
    cloud, otherwise users/shares are lost when the ephemeral rootfs is rebuilt.
    The repo is cloned (or started) at first boot into KB_REPO_PATH (default
    /app/repo); ATLAS_LANG (en/fr) picks a new mind's language.
    A background thread pulls the repo every GIT_PULL_INTERVAL seconds (default 300).
    All routes require a signed session cookie; /login renders an HTML form.

API:
    GET    /api/todos
    POST   /api/todos          {text}
    PATCH  /api/todos/:id      {done?, text?}
    DELETE /api/todos/:id
    GET    /api/events         (SSE, live reload in local mode)
    PUT    /api/file           {path, content}    (md edition)
    GET    /login              (cloud mode only)
    POST   /login              (cloud mode only ; 2 steps if 2FA is active)
    GET    /logout             (cloud mode only)
    POST   /api/account/logout-all          (revokes all of the user's sessions)
    POST   /api/account/totp/init           (2FA enrollment: secret + URI)
    POST   /api/account/totp/enable {code}  (enables 2FA + recovery codes)
    POST   /api/account/totp/disable {code|recovery}  (disables 2FA)

The todos live in the markdown file configured by [todo].file in atlas.toml
(GitHub Flavored Markdown checkboxes).

Configuration: src/config.py (AtlasConfig). The mind (content directory) is
resolved via ATLAS_MIND (otherwise the historical behavior), an optional
<mind>/atlas.toml provides the settings, and env vars keep priority.
"""
from pathlib import Path
import os
import re
import signal
import subprocess
import sys
import threading
import time

# Intra-package imports below are FLAT so the same code runs under both entry
# points. Bootstrapped BEFORE the first flat import:
#   • put the parent dir on sys.path so `server`/`store`/`config`/`build` resolve
#     under `python -m atlas_mind.server` (pip prod, package dir NOT on the path)
#     as well as `python -m server` (dev/tests);
#   • alias this module as flat `server` so `from server.X import` binds to THIS
#     module instead of re-importing (and double-executing) the package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.modules.setdefault("server", sys.modules[__name__])

from server.constants import (  # noqa: F401
    COOKIE_NAME, CSRF_COOKIE_NAME, MAX_BODY_BYTES, _EMAIL_PATTERN, MAX_EMAIL_LEN,
    MAX_TOKEN_LABEL_LEN, API_ROLE, NODE_LINK_PREFIX, REMOTES_DIR,
    MAX_NODE_FILE_BYTES, PROJECT_URL, _GIT_REV_RE, MCP_MODERN_VERSIONS, MCP_LEGACY_VERSIONS,
    _SHARE_ID_PATTERN,
)


import store  # identity/share registry: FileStore (JSON under .atlas/)
from store import valid_name, display_name  # noqa: F401  account name field + UI render
from config import AtlasConfig, AtlasConfigError, resolve_mind_root

# WHITE-BOX TEST CONTRACT — tests/test_admin.py imports server._is_newer and
# server._evict_stale_buckets; keep these two re-exports.
from server.services.rate_limit import _evict_stale_buckets  # noqa: F401
from server.services.update_check import _is_newer  # noqa: F401

from server.context import AppContext, AtlasHTTPServer
from server.services.git_sync import mask_url
from server.pure import docs  # document-domain logic (path validation / traversal / move)

# The single server config object. Built in run() AFTER the possible cloud clone
# so <mind>/atlas.toml is readable (env > toml > defaults, see src/config.py).
CONFIG = None  # type: AtlasConfig
# Application context (config + services), built once by run() and carried by
# AtlasHTTPServer (self.server.context).
_CTX = None  # type: AppContext

from server.pure.todos_md import (  # noqa: F401
    TODO_HEADER, _norm_cat, parse_todos, write_todos, load_todos, _write_todos_md, stable_ids,
)
from server.pure.notes_md import _notes_path, load_notes, save_notes  # noqa: F401
from server.pure.contradictions_store import (  # noqa: F401  verdict cache (13c feedback)
    VERDICTS, doc_hash, load_verdicts, verdict_index, set_verdict,
    verdict_holds, line_hashes,
)
from server.pure.params import clamp_int  # noqa: F401  request-param clamp (routes + tools)
from server.pure.auth import (  # noqa: F401  token/CSRF/share/bearer crypto + identity
    _has_control_chars, is_valid_email, _b64url_nopad, _b64url_nopad_decode,
    current_session_epoch, make_token, verify_token, authenticate_user,
    new_share_token, verify_share_token, make_csrf_token, verify_csrf_token,
    consume_recovery_code, _hash_api_token, verify_api_bearer,
    resolve_mcp_identity,
)
from server.pure.docs import (  # noqa: F401  tree ACL / git-history / live tasks / search text
    _filter_tree, _valid_git_rev, _doc_path_at,
    _live_tasks_index, _normalize_text, _html_to_text,
)
from server.pure.acl import (  # noqa: F401  per-document ACL (model B — partage à la Notion)
    ViewerCtx, viewer_ctx, share_ctx, effective_level, LEVELS, parse_ai_trailer,
    can_read as _acl_can_read, can_write as _acl_can_write,
    can_manage as _acl_can_manage, can_create as _acl_can_create,
    in_private_space as _acl_in_private_space, level_at as _acl_level_at, owner_of as _acl_owner_of,
)

# ── cross-platform ACL-key integrity (canonical path) ─────────────────────────
# On a case-insensitive filesystem (Windows, macOS) a doc can be requested under a
# non-canonical spelling — different letter case, a trailing dot — that opens the
# SAME file but a DIFFERENT (or missing) acl.json key, slipping a private doc past
# the gate as "commons". Every ACL check goes through these façade wrappers, which
# canonicalize the path to its EXACT on-disk spelling first, so the ACL is always
# keyed by the real path. No-op on a case-sensitive FS (Linux, incl. the SaaS),
# where the variant is simply a different, non-existent path (→ natural 404) — so
# zero overhead in production. The pure acl.* functions stay FS-agnostic (unit-test
# friendly); only the server façade is filesystem-aware.
_fs_case_insensitive = None


def _is_fs_case_insensitive() -> bool:
    global _fs_case_insensitive
    if _fs_case_insensitive is None:
        try:
            root = str(CONFIG.content_root)
            swapped = root.swapcase()
            _fs_case_insensitive = bool(
                root != swapped and os.path.exists(swapped)
                and os.path.samefile(root, swapped))
        except Exception:
            _fs_case_insensitive = (os.name == "nt")
    return _fs_case_insensitive


def _canonical_rel(rel):
    """The EXACT on-disk spelling of doc `rel` on a case-insensitive FS, else `rel`
    unchanged (no on-disk file, a case-sensitive FS, or a not-yet-created path)."""
    if not rel or not _is_fs_case_insensitive():
        return rel
    try:
        root = CONFIG.content_root
        target = (root / rel).resolve()
        if target.exists():  # an existing file OR folder → its real on-disk key
            real = target.relative_to(root).as_posix()
            # Windows' resolve() returns the disk's case; macOS' keeps the one asked for.
            return real if os.name == "nt" else _disk_case(root, real)
    except (ValueError, OSError):
        pass
    return rel


def _disk_case(root, rel):
    """`rel` spelled as its folders hold it, one component at a time."""
    parts, here = [], root
    for part in rel.split("/"):
        with os.scandir(here) as entries:
            names = [e.name for e in entries]
        name = part if part in names else next(
            (n for n in names if n.casefold() == part.casefold()), part)
        parts.append(name)
        here = here / name
    return "/".join(parts)


def can_read(rel, ctx, store=None):
    return _acl_can_read(_canonical_rel(rel), ctx, store)


def can_write(rel, ctx, need="edit", store=None):
    return _acl_can_write(_canonical_rel(rel), ctx, need, store)


def can_manage(rel, ctx, store=None):
    return _acl_can_manage(_canonical_rel(rel), ctx, store)


def can_create(rel, ctx, store=None):
    return _acl_can_create(_canonical_rel(rel), ctx, store)


def in_private_space(rel, store=None):
    return _acl_in_private_space(_canonical_rel(rel), store)


def owner_of(rel, store=None):
    return _acl_owner_of(_canonical_rel(rel), store)


def can_read_at(rel, rev, ctx, store=None):
    """can_read for what `rel` named at commit `rev` (acl.level_at): the history tools' gate."""
    return _acl_level_at(_canonical_rel(rel), rev, ctx, store) is not None


def _stamp_new_doc(rel, ctx, *, private=None):
    """On create: stamp the creator, then (unless admin/api/in a private space) make
    the doc private to its creator. `private` overrides the default (the New-Document
    toggle); None → a human member's doc is private, an admin's or an API token's
    stays in the commons. Callers own the surrounding try/except + any clean-slate
    delete_acl (these differ per write surface)."""
    store = get_store()
    store.set_creator(rel, ctx.primary)
    if private is None:
        private = not ctx.is_admin and not ctx.api
    if private and not in_private_space(rel):
        store.set_owner(rel, ctx.primary)


def _repoint_doc(frm, to):
    """Move a doc's ACL + share-registry entries, and what is kept beside it, from `frm`
    to `to`. Best-effort and logged — called BEFORE the git sync so the moved doc never
    lands at its new path with no ACL (which would read as commons). Returns the side
    files touched, for the move's commit."""
    try:
        store = get_store()
        store.repoint_acl_by_path(frm, to)   # privacy travels first
        store.repoint_shares_by_path(frm, to)
    except Exception as e:
        print(f"[move repoint] {e}", file=sys.stderr)
    return _repoint_sidecars(frm, to)


def _repoint_sidecars(old, new):
    """Annotations, confirmations and contradiction verdicts, kept by path, follow a move of
    `old` (a doc or a folder) to `new`. Returns the files touched."""
    from server.pure import attestations, contradictions_store, notes_md
    try:
        return [*notes_md.repoint(old, new), *attestations.repoint(old, new),
                *contradictions_store.repoint(old, new)]
    except OSError as e:
        print(f"[move sidecars] {e}", file=sys.stderr)
        return []


def _promote_inbox_item(src_rel, dest, ctx, tags=None, ai=None):
    """Keep: promote an inbox item into the graph. Strips the triage envelope (keeping the
    user tags + a `promoted_from` breadcrumb), moves it out of inbox/ to `dest` (a folder),
    repoints the ACL, all in ONE attributed commit. Promotion is the instant the doc enters
    search/topology/contradictions. Returns (ok: bool, dst_rel_or_error)."""
    if not src_rel.startswith("inbox/"):
        return False, "Not an inbox item."
    src = _validate_doc_path(src_rel)
    if not src or not src.exists():
        return False, f"Item not found: {src_rel}"
    if ctx is not None and not can_write(src_rel, ctx, "owner"):
        return False, "Insufficient permission (need owner to keep this item)."
    stem = re.sub(r"\.md$", "", src_rel.rsplit("/", 1)[-1], flags=re.I)
    stem = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", stem)  # drop the inbox date prefix
    dest = (dest or "").strip().strip("/")
    dst_rel = f"{dest}/{stem}.md" if dest else f"{stem}.md"
    if ctx is not None and not can_create(dst_rel, ctx):
        return False, "Insufficient permission for that destination."
    # Move the still-enveloped source FIRST. If the destination exists or the rename fails, the inbox
    # item is left untouched: no half-stripped zombie that would re-surface as a pending item with the
    # wrong metadata. Only once the move succeeds do we strip the triage envelope, on the moved file at
    # its new path. No `promoted_from` breadcrumb: it would leak the inbox source path
    # (inbox/<user>/<source>/...) to anyone who can read the promoted doc. Git records the move.
    build = _import_build()
    parsed_tags, body = build._parse_frontmatter(src.read_text(encoding="utf-8"))
    status, payload = _move_md_with_relink(src_rel, dst_rel)
    if status != "ok":
        return False, payload
    # The kept doc carries the tags confirmed in the focus card (`tags`, the edited
    # suggest_tags); fall back to whatever the item itself declared under `tags`.
    final_tags = tags if tags is not None else parsed_tags
    if final_tags:
        clean = [str(t).strip().lstrip("#") for t in final_tags if str(t).strip()]
        new_text = "---\ntags: [" + ", ".join(clean) + "]\n---\n" + body.lstrip("\n") if clean \
            else body.lstrip("\n")
    else:
        new_text = body.lstrip("\n")
    (CONFIG.content_root / payload["to"]).write_text(new_text, encoding="utf-8", newline="\n")
    extras = _repoint_doc(payload["from"], payload["to"])  # privacy travels BEFORE the git sync
    touched = [payload["from"], payload["to"], *(r["path"] for r in payload["rewrites"])]
    commit_change(ctx, f"kept: {stem} -> {dest or '/'}",
                  *(CONFIG.content_root / p for p in touched), *extras, ai=ai)
    return True, dst_rel


def _set_inbox_status(src_rel, updates, ctx, subject, ai=None):
    """Trash / Snooze / un-trash: flip the inbox frontmatter fields in `updates` (a None
    value deletes the key) in place, in one attributed commit. The item stays in inbox/ (no
    move, no hard delete): a Trash is reversible by writing inbox_status back to pending.
    ACL: the caller must own the item. Returns (ok: bool, message)."""
    if not src_rel.startswith("inbox/"):
        return False, "Not an inbox item."
    src = _validate_doc_path(src_rel)
    if not src or not src.exists():
        return False, f"Item not found: {src_rel}"
    if ctx is not None and not can_write(src_rel, ctx, "owner"):
        return False, "Insufficient permission."
    build = _import_build()
    src.write_text(build._rewrite_inbox_fm(src.read_text(encoding="utf-8"), updates),
                   encoding="utf-8", newline="\n")
    commit_change(ctx, subject, src, ai=ai)
    return True, src_rel


def registry_503(handler, context, e):
    """Map a registry/store failure to the uniform fail-closed 503, logging
    `context` + the exception. One home for the payload so the store-op handlers
    can't drift on the error shape; each call site keeps its own except (+ return)."""
    print(f"{context}: {e}", file=sys.stderr)
    handler._send_json(503, {"error": "registry unavailable"})


from server.pure.hive import (  # noqa: F401  federation node links / mirror / fetch
    encode_node_link, decode_node_link, verify_node_bearer, _validate_node_path,
    _iter_node_files, _remote_mirror_root, _is_readonly_path, _is_safe_node_name,
    _mirror_is_under_remotes, _atomic_write_bytes,
    _http_get_bearer, _prune_empty_dirs,
)
from server.pure.queries import (  # noqa: F401  read-side corpus/feed queries
    _doc_corpus, _links_graph, _tags_for, _api_search, _api_recent,
    _api_stale, _api_inbox_list, _activity_events,
)
from server.pure.contradictions import (  # noqa: F401  13c same-subject pair generator
    find_contradictions, find_doc_neighbors, schedule_warm,
)
from server.pure.mcp_call import (  # noqa: F401  MCP tool dispatch
    trash_doc, _mcp_call_tool, _mcp_jsonrpc, _mcp_http_status, _needed_scope, _span_hash,
    run_of, undo_run,
)
from server.extensions import load_server_extensions  # noqa: F401


def _exclude_store_dir_from_git(store_dir):
    """Adds the registry directory to .git/info/exclude (idempotent).

    The registry (password/token hashes) lives by default under ROOT/.atlas,
    INSIDE the content repo that trigger_sync commits via `git add -A` and pushes.
    Without exclusion these secrets would enter git history forever (and
    state.json's per-request churn). Belt-and-braces with the "*" .gitignore
    FileStore writes. Best-effort: a failure does not block boot."""
    git_dir = CONFIG.root / ".git"
    if not git_dir.is_dir():
        return
    try:
        relative = store_dir.resolve().relative_to(CONFIG.root.resolve())
    except ValueError:
        return  # registry outside the repo (ATLAS_STORE_DIR): git does not see it
    pattern = "/" + relative.as_posix() + "/"
    exclude_path = git_dir / "info" / "exclude"
    try:
        existing = ""
        if exclude_path.exists():
            existing = exclude_path.read_text(encoding="utf-8")
        if pattern in existing.splitlines():
            return
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        with open(exclude_path, "a", encoding="utf-8") as handle:
            if existing and not existing.endswith("\n"):
                handle.write("\n")
            handle.write(pattern + "\n")
    except OSError as e:
        print(f"[get_store] could not git-exclude the registry: {e}",
              file=sys.stderr)


def build_store(config):
    """Build the identity/share registry (FileStore) and best-effort exclude its
    directory from git — it holds password/token hashes and must never be
    committed. Called once from run().

    config.store_dir defaults to <mind>/.atlas. In cloud, point it at a persistent
    volume outside the repo (the Fly rootfs is ephemeral AND the content repo must
    not carry credentials); without a volume, cloud LOSES users/shares on every
    machine recreation."""
    st = store.FileStore(config.store_dir,
                         head=lambda: git("rev-parse", "--verify", "--quiet", "HEAD").stdout.strip() or None)
    _exclude_store_dir_from_git(config.store_dir)
    return st


def get_store():
    """The identity/share registry (FileStore). Delegation seam to the AppContext."""
    return _CTX.store


# ─── First-boot: initial admin account (cloud mode) ─────────────────────────────


def maybe_init_setup_token() -> None:
    """Generate the first-boot install token (cloud mode, no admin yet).
    Delegates to the SetupToken service."""
    _CTX.setup_token.maybe_init()


def setup_is_open() -> bool:
    """Is the first-boot admin-creation window open? Delegates to the service."""
    return _CTX.setup_token.is_open()


# ─── TOTP (RFC 6238) + recovery codes ───────────────────────────────────────────
from server.totp import (  # noqa: F401
    TOTP_STEP_SECONDS, TOTP_DIGITS, TOTP_WINDOW, TOTP_SECRET_BYTES,
    generate_totp_secret,
    verify_totp_step, verify_totp, totp_provisioning_uri, generate_recovery_codes,
)



# ─── Per-account lockout (complement to the per-IP rate-limit) ──────────────────

def account_lock_remaining(email: str) -> int:
    """Remaining lock seconds for this account (0 if not locked). Delegates to the
    LockoutTracker service."""
    return _CTX.lockout.lock_remaining(email)


def register_login_failure(email: str, ip: str) -> None:
    """Records a failed login (counter + backoff + fail2ban stderr line).
    Delegates to the LockoutTracker service."""
    _CTX.lockout.register_failure(email, ip)


def reset_login_failures(email: str) -> None:
    """Clears the account's failure counter on a successful login. Delegates to
    the LockoutTracker service."""
    _CTX.lockout.reset_failures(email)


# ─── API Bearer auth (external connectors: Claude.ai, MCP, etc.) ───
#
# /api/v1/* is protected by a Bearer token independent of the cookie system
# (SHA256 hash on the api user). The 'api' role via REST is read + create only
# (POST /api/v1/file refuses overwrite); any other op (DELETE, PUT, move, share,
# todos) returns 403. MCP (/mcp/<token>) additionally exposes edit_doc (Claude
# reads then amends); REST overwriting stays forbidden.

def api_rate_limit_ok(token_hash: str) -> bool:
    """Requests per API token (60s sliding window). Delegates to the limiter."""
    return _CTX.rate_limiter.api_allowed(token_hash)


def login_rate_limit_ok(ip: str) -> bool:
    """Login attempts per client IP (60s sliding window). Delegates to the
    limiter. bcrypt (12 rounds) already slows brute-forcing; this caps attempts."""
    return _CTX.rate_limiter.login_allowed(ip)


def _safe_int(value, default: int = 0) -> int:
    """Tolerant int(): returns `default` instead of raising on a non-numeric
    input (forged Content-Length, invalid JSON field, etc.)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ─── Git helpers ───────────────────────────────────────────────────────────────


def git(*args, cwd=None, check=False, timeout=60):
    """Run a git command in the mind repo. Delegation seam to the GitSync service."""
    return _CTX.git_sync.run(*args, cwd=cwd, check=check, timeout=timeout)


def sync_health() -> dict:
    """Where the mind stands against its remote. Delegates to GitSync."""
    return _CTX.git_sync.health()


def whole_mind_owner():
    """The email of the mind's only account, whose mind it is whole (every file, the
    whole history: the export's bundle, a git copy); None once it is shared."""
    humans = [u for u in get_store().list_users() if u.get("role") != API_ROLE]
    return humans[0].get("email") if len(humans) == 1 else None


# ─── Update check (admin Settings banner) ──────────────────────────────────────
# Compares the running version to the latest on PyPI. This is the ONLY outbound
# call the engine makes on its own: admin-only, cached ~1 day, best-effort, and
# disabled when CONFIG.update_check is False.

def current_version():
    """Running atlas-mind version: the __version__ of the package this code belongs to
    (two levels up from this server sub-package, in both install modes), so a source run
    never reports an older pip install found on the path. Package metadata as a fallback."""
    try:
        init = (Path(__file__).resolve().parent.parent / "__init__.py").read_text(encoding="utf-8")
        match = re.search(r'__version__\s*=\s*"([^"]+)"', init)
        if match:
            return match.group(1)
    except OSError:
        pass
    try:
        from importlib.metadata import version
        return version("atlas-mind")
    except Exception:
        return None


def set_identity(values: dict, ctx) -> None:
    """Settings › Apparence: the prefix, tagline and/or language written into atlas.toml,
    committed like any edit (the push worker then rebuilds the viewer), and live at once for
    the pages the server renders itself."""
    from config import set_toml_root_keys
    toml = CONFIG.root / "atlas.toml"
    text = toml.read_text(encoding="utf-8") if toml.exists() else ""
    toml.write_text(set_toml_root_keys(text, values), encoding="utf-8", newline="\n")
    CONFIG.set_identity(**values)
    commit_change(ctx, "appearance: " + ", ".join(sorted(values)), toml)


def latest_pypi_version(max_age=None):
    """Latest atlas-mind version on PyPI (cached, `max_age` seconds at most when given)."""
    return _CTX.update_checker.latest(max_age)


def _start_new_mind(root: Path) -> bool:
    """First boot with nothing to clone: scaffold the mind on the persistent disk, with
    its first commit. Never over files it doesn't know: a non-empty folder that isn't
    a repo stops the boot."""
    if root.exists() and any(root.iterdir()):
        sys.exit(f"FATAL: {root} holds files but no git repo, and GITHUB_REPO_URL is not "
                 "set: refusing to start a new mind over them.")
    from cli import init_mind
    lang = os.environ.get("ATLAS_LANG", "en")
    done = init_mind(root, lang if lang in ("en", "fr") else "en")
    print(f"[boot] no remote to clone: new mind created in {root} ({done['commit'].rstrip('.')}). "
          "Connect a remote later to keep a copy elsewhere.", flush=True)
    return True


def ensure_repo_cloned(root: Path) -> bool:
    """Clone the repo into `root` if not present — or, with no GITHUB_REPO_URL, start
    a new mind there (a remote can be connected later). Cloud mode only.

    Reads GITHUB_REPO_URL and ATLAS_LANG from the env (not CONFIG: atlas.toml lives
    INSIDE the not-yet-existing mind). Returns True on a fresh clone or a new mind —
    run() then sets the git identity."""
    if (root / ".git").exists():
        return False
    repo_url = os.environ.get("GITHUB_REPO_URL")
    if not repo_url:
        return _start_new_mind(root)
    root.parent.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(
            ["git", "clone", repo_url, str(root)],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        # Without a timeout, a slow GitHub at boot hung the server indefinitely
        # (silent Fly restart loop). Fail outright instead.
        sys.exit("git clone timed out after 120s")
    if result.returncode != 0:
        print(
            f"git clone failed (exit {result.returncode}):\n"
            f"{mask_url(result.stderr)}",
            file=sys.stderr,
        )
        sys.exit(1)
    return True


def pull_and_rebuild():
    """Commit pending edits, pull --rebase, rebuild, push. Delegates to GitSync."""
    _CTX.git_sync.pull_and_rebuild()
    schedule_warm()  # a pull may bring content: rescan once it settles


def git_pull_loop():
    """Fallback periodic pull (the webhook does instant sync when active).

    Piggybacks a resync of subscribed remote nodes at the same cadence — a
    refreshed mirror triggers an index rebuild so it shows up."""
    while True:
        time.sleep(CONFIG.git_pull_interval)
        pull_and_rebuild()
        try:
            if _CTX.remote_sync.sync_all():
                trigger_sync()
        except Exception as e:
            print(f"[git_pull_loop] remote sync error: {e}", file=sys.stderr, flush=True)


def _graceful_flush(signum, frame):
    """SIGTERM (Fly before a stop/redeploy) → flush git before dying.

    The Fly rootfs is ephemeral: a write on local disk but not yet pushed is lost
    if the machine is recreated. trigger_sync pushes in the background, but a
    redeploy landing in that window would cut the daemon thread. Here we push
    pending changes DURING the grace period, closing that durability gap."""
    print("[shutdown] SIGTERM -> flushing git (commit + push) before exit", flush=True)
    try:
        _CTX.git_sync.pull_and_rebuild()
    except Exception as e:
        print(f"[shutdown] flush error: {e}", file=sys.stderr, flush=True)
    finally:
        sys.exit(0)


def trigger_sync():
    """Background commit + push of local edits (todos / file PUT). Delegates to
    GitSync."""
    _CTX.git_sync.trigger_sync()
    schedule_warm()


def writing():
    """The mind's write lock (GitSync.writing): held by every MCP write tool and write route."""
    return _CTX.git_sync.writing()


def commit_change(ctx, subject, *paths, ai=None, approved=False):
    """Attributed commit of ONE content action then a background push: `paths` are the
    absolute files it touched (doc + side effects), `subject` the commit summary, `ctx`
    the actor, `ai` its self-reported AI family (MCP only → the ai/<family> trailer).
    `approved`: the person `ctx` applies words AI `ai` proposed (X-Atlas-Reviewed-By).
    Falls back to the anonymous trigger_sync backstop when the actor is unknown or the
    attributed commit errors — the content is already on disk, so a git hiccup must
    never fail the caller's write."""
    from server.pure import acl
    schedule_warm()  # the content changed: rescan once it settles
    author, trailers = acl.attribution_for(ctx, ai=ai)
    if approved:
        trailers.append("X-Atlas-Reviewed-By: " + (author[1] if author else "person"))
    _announce(paths, trailers)
    if author is None and not trailers:      # anonymous / local / system → backstop
        _CTX.git_sync.trigger_sync()
        return
    try:
        rel = [Path(p).resolve().relative_to(CONFIG.root).as_posix() for p in paths]
        _CTX.git_sync.commit_change(subject, rel, author=author, trailers=trailers)
    except Exception as e:
        print(f"[commit_change] {e}", file=sys.stderr, flush=True)
        _CTX.git_sync.trigger_sync()         # content is on disk; let the backstop catch it


def _announce(paths, trailers):
    """Tell the open viewers allowed to read them that these docs were just written, and
    by which AI (the X-Atlas-Author trailer), so an editor open on one says so."""
    mark = "X-Atlas-Author: ai/"
    ai = next((t[len(mark):] for t in trailers if t.startswith(mark)), None)
    for p in paths:
        try:
            rel = Path(p).resolve().relative_to(CONFIG.content_root).as_posix()
        except ValueError:  # outside content/: not a doc
            continue
        _CTX.reload_hub.announce(rel, ai)


def revert_commits(ctx, subject, shas, ai=None, only=None):
    """Undo `shas` (newest first) as one commit attributed to `ctx` (+ its AI), limited to
    the repo paths `only` when given. Returns (new commit sha, None), or (None, why) with
    the tree left untouched."""
    from server.pure import acl
    author, trailers = acl.attribution_for(ctx, ai=ai)
    return _CTX.git_sync.revert(shas, subject, author=author, trailers=trailers, only=only)


def _clean_subject(text, limit=100):
    """Collapse free-form text (an AI commit_message, a task label) into a single,
    length-capped line — so it can't break the commit subject or inject a trailer."""
    return " ".join((text or "").split())[:limit]


# Only the legacy-format migration stays here (boot-time IO); todos/notes are
# re-exported above.


def migrate_legacy_format():
    if not CONFIG.todo_file.exists():
        return
    text = CONFIG.todo_file.read_text(encoding="utf-8")
    if re.search(r"^- \[[ xX]\]", text, re.MULTILINE):
        return
    blocks = re.split(r"^## \d{4}-\d{2}-\d{2} \d{2}:\d{2}\s*$", text, flags=re.MULTILINE)
    todos = []
    for block in blocks[1:]:
        first = block.strip().split("\n", 1)[0].strip()
        if first:
            todos.append({"text": first, "done": False})
    if todos:
        # The markdown list itself, in either mode: a cloud admin's own list is read from it once.
        _write_todos_md(stable_ids(todos))


# Live reload (local-dev): SSE fan-out + dist/index.html watcher live in the
# ReloadHub service; run() starts reload_hub.watch_loop as a daemon thread.

# Bounded ceiling on concurrent held-open SSE streams (DoS guard): every SSE route
# claims a slot via this shared gate and refuses with 503 once the cap is reached.
from server.services.sse_gate import SSE_GATE  # noqa: F401


from server.render.i18n import _strings, _t  # noqa: F401
from server.render.pages import (  # noqa: F401
    render_page, share_extension_assets,
)


def _import_build():
    """Imports (and caches) the ENGINE's build.py.

    ALWAYS the engine's own build.py (engine src/ on sys.path), NEVER any
    src/build.py present in the cloned mind — else a historical repo with the old
    embedded engine would run old code on the new image (clone↔image shadowing).
    Configured exclusions are injected into build.EXCLUDED_NAMES (single source)."""
    import build as _build
    _build.EXCLUDED_NAMES = CONFIG.excluded_names
    return _build


def _validate_doc_path(rel: str):
    """Resolve+validate a doc path inside CONFIG.content_root (None if invalid).
    Injects the content root into docs.validate_doc_path."""
    return docs.validate_doc_path(rel, CONFIG.content_root)


def _iter_doc_files(suffixes=(".md", ".html")):
    """Yields (relative_path, Path) for each doc tracked by the viewer (.md + .html), or
    each file with one of `suffixes`. Injects the content root + build exclusions into
    docs.iter_doc_files."""
    return docs.iter_doc_files(CONFIG.content_root, _import_build().EXCLUDED_NAMES, suffixes)


# ─── Subscriptions: read-only mirror of remote nodes (hive, #10 B) ───────


def sync_remote(remote: dict) -> dict:
    """Pull one remote node's manifest + delta into remotes/<name>/. Delegates to
    the RemoteSync service."""
    return _CTX.remote_sync.sync_one(remote)


from server.render.search_cache import _doc_entry, _doc_text  # noqa: F401
from server.render.mcp_tools import _mcp_tools  # noqa: F401


def _move_md_with_relink(src_rel: str, dst_rel: str, dry_run=False):
    """Move a .md/.html and rewrite the incoming [[wikilinks]] that target it.
    Injects the content root + build module into docs.move_md_with_relink. The doc's
    privacy is copied to the new path BEFORE the rename (the caller's _repoint_doc then
    moves it): the doc never reads as commons there, and a registry that fails stops
    the move rather than leave it so."""
    target = _validate_doc_path(dst_rel)
    placed = not dry_run and target is not None and not target.exists()
    if placed:
        try:
            get_store().copy_acl_under(_canonical_rel(src_rel), dst_rel)
        except Exception as e:
            print(f"[move acl] {e}", file=sys.stderr)
            return "error", "Move failed: the document's sharing could not follow it"
    status, payload = docs.move_md_with_relink(src_rel, dst_rel, CONFIG.content_root, _import_build(),
                                               dry_run, index=CONFIG.dist_dir / "_backlinks.json",
                                               may_relink=_may_relink)
    if placed and status != "ok":
        get_store().drop_acl_under(dst_rel)
    return status, payload


def _may_relink(linking_rel, old_rel, new_rel):
    """Whether a move may rewrite its link in `linking_rel`, which shows the new name to
    everyone who reads that doc. A doc that is commons once moved: anywhere. A private one
    (its own entry travels with it, or its new folder is private): only in docs private to
    the same owner; the others keep the old name, which they could not open anyway."""
    entry = get_store().get_acl(_canonical_rel(old_rel)) or {}
    owner = entry.get("owner") or owner_of(new_rel)
    return owner is None or owner_of(linking_rel) == owner


# ─── Folders: create, move, delete an empty one ─────────────────────────────────
# A .gitkeep keeps an empty folder in git and carries its privacy.

FOLDER_KEEP = ".gitkeep"
_RESERVED_DIRS = {"skill", "tools", "__pycache__", "node_modules", REMOTES_DIR}


def _folder(rel):
    """(`rel` as a folder path open to people, None), or (None, the refusal for the route)."""
    from server.pure.uploads import clean_path
    rel = (rel or "").strip().strip("/")
    parts = rel.split("/")
    if not rel or any(p in ("", ".", "..") for p in parts):
        return None, (400, {"error": "invalid path"})
    hidden = next((p for p in parts if p in _RESERVED_DIRS or p.startswith(".")), None)
    if hidden:
        return None, (403, {"error": f"protected dir: {hidden}"})
    if clean_path(rel) is None:
        return None, (400, {"error": "invalid path"})
    return rel, None


def create_dir(rel, ctx, *, private=None):
    """A new folder (and its parents). Returns (status, payload) for the route."""
    rel, refused = _folder(rel)
    if refused:
        return refused
    if not ctx.superuser and not can_create(rel + "/" + FOLDER_KEEP, ctx):
        return 403, {"error": "insufficient permission for this place"}
    target = CONFIG.content_root / rel
    if target.exists():
        return 409, {"error": "already exists"}
    target.mkdir(parents=True)
    keep = target / FOLDER_KEEP
    keep.write_text("", encoding="utf-8")
    try:
        _stamp_new_doc(keep.relative_to(CONFIG.content_root).as_posix(), ctx, private=private)
    except Exception as e:
        print(f"[folder create acl] {e}", file=sys.stderr)
    commit_change(ctx, f"folder created: {rel}", keep)
    return 200, {"ok": True, "path": rel}


def delete_empty_dir(rel, ctx):
    """Remove a folder that holds nothing but its .gitkeep. Returns (status, payload)."""
    rel, _ = _folder(rel)
    target = CONFIG.content_root / rel if rel else None
    if target is None or not target.is_dir():
        return 404, {"error": "folder not found"}
    keep_rel = rel + "/" + FOLDER_KEEP
    if not ctx.superuser and not can_write(keep_rel, ctx, "owner"):
        return 404, {"error": "folder not found"}
    if any(p.name != FOLDER_KEEP for p in target.iterdir()):
        return 409, {"error": "the folder is not empty"}
    keep = target / FOLDER_KEEP
    keep.unlink(missing_ok=True)
    target.rmdir()
    try:
        get_store().delete_acl(keep_rel)
    except Exception as e:
        print(f"[folder delete acl] {e}", file=sys.stderr)
    commit_change(ctx, f"folder deleted: {rel}", keep)
    return 200, {"ok": True}


def move_dir(src_rel, dst_rel, ctx, *, ai=None):
    """Move or rename a folder with everything in it: its privacy and share links follow,
    and the [[links]] that reach its docs by path are rewritten. Returns (status, payload),
    payload {"from", "to", "rewrites", "links_updated"} on success."""
    (src_rel, refused), (dst_rel, refused_dst) = _folder(src_rel), _folder(dst_rel)
    if refused or refused_dst:
        return refused or refused_dst
    src = (CONFIG.content_root / src_rel).resolve()
    dst = (CONFIG.content_root / dst_rel).resolve()
    if not src.is_dir():
        return 404, {"error": "source dir not found"}
    if dst.exists():
        return 409, {"error": "destination exists"}
    if src == dst or src in dst.parents:
        return 400, {"error": "destination is inside source"}
    if ctx is not None and not ctx.superuser:  # MCP without an account: no ctx, no ACL
        if not can_read(src_rel, ctx):
            return 404, {"error": "source dir not found"}
        if not can_manage(src_rel, ctx):
            return 403, {"error": "insufficient permission (need owner to move this folder)"}
        if not can_create(dst_rel, ctx):
            return 403, {"error": "insufficient permission for the destination"}
    store = get_store()
    # Canonical on-disk spelling, so the ACL and share keys are found on a case-insensitive
    # disk. The destination ACL is placed BEFORE the move: no doc is ever reachable at its
    # new path without its privacy (it would read as commons).
    csrc = src.relative_to(CONFIG.content_root).as_posix()
    try:
        store.copy_acl_under(csrc, dst_rel)
    except Exception as e:
        print(f"[folder move copy_acl] {e}", file=sys.stderr)
    try:
        # A doc moving with the folder already shows its new name: its links may follow.
        within = csrc.lower() + "/"
        rewrites = docs.move_dir_with_relink(
            src, dst, CONFIG.content_root, _import_build(), index=CONFIG.dist_dir / "_backlinks.json",
            may_relink=lambda linking, old, new: (linking.lower().startswith(within)
                                                  or _may_relink(linking, old, new)))
    except OSError:
        try:
            store.drop_acl_under(dst_rel)  # roll back the speculative ACL copy
        except Exception:
            pass
        return 500, {"error": "move failed"}
    try:
        store.trail_move(csrc, dst_rel)
        store.drop_acl_under(csrc)
        store.repoint_shares_under(csrc, dst_rel)
    except Exception as e:
        print(f"[folder move repoint] {e}", file=sys.stderr)
    relinked = [CONFIG.content_root / r["path"] for r in rewrites]
    commit_change(ctx, f"folder moved: {src_rel} → {dst_rel}", src, dst, *relinked,
                  *_repoint_sidecars(csrc, dst_rel), ai=ai)
    return 200, {"ok": True, "from": src_rel, "to": dst_rel, "rewrites": rewrites,
                 "links_updated": sum(r["count"] for r in rewrites)}


from server.app.handler import Handler  # noqa: E402


# ─── Bootstrap ─────────────────────────────────────────────────────────────────


def _seed_dev_admin() -> None:
    """Dev sandbox only: create a known admin (dev@local / dev) if none exists so
    /login works immediately. Skipped with ATLAS_DEV_FRESH=1 (to exercise the
    first-boot /setup flow). Best-effort — a failure does not block boot."""
    try:
        registry = get_store()
        if registry.has_admin():
            return
        registry.upsert_user("dev@local", {
            "password_hash": store.hash_password("dev"),
            "role": "admin",
            "created_at": int(time.time()),
        })
        print("[dev] seeded admin  ->  login at /login with  dev@local / dev",
              file=sys.stderr, flush=True)
    except Exception as e:
        print(f"[dev] could not seed admin: {e}", file=sys.stderr, flush=True)


_WEAK_SECRET_EXIT = (
    "FATAL: SESSION_SECRET is missing or too weak in cloud mode (KB_AUTH_ENABLED=1).\n"
    "  fly secrets set SESSION_SECRET=$(python3 -c \"import secrets;print(secrets.token_hex(32))\")"
)


def _weak_secret(secret: bytes) -> bool:
    """A session secret anyone could guess: it signs sessions and share links, so it would
    let them forge either. Placeholders from the templates and short values are refused."""
    return (not secret or len(secret) < 16 or b"change-me" in secret.lower()
            or b"changeme" in secret.lower())


def run() -> None:
    """Boot the server: resolve the mind, (cloud) clone + secret guard, load the
    config, start the background threads and serve forever. Invoked by
    `python -m server` (see __main__); a plain `import server` never triggers it."""
    global CONFIG, _CTX
    # The clone can only depend on the env: atlas.toml lives INSIDE the mind,
    # which doesn't exist yet on the cloud side here.
    mind_root = resolve_mind_root()
    freshly_cloned = False
    if os.environ.get("KB_AUTH_ENABLED"):
        # Fail-fast BEFORE the clone on an explicitly empty/default SESSION_SECRET,
        # so a Fly restart loop doesn't pay for a full clone before dying. A secret
        # ABSENT from the env is still accepted here — atlas.toml (inside the clone)
        # may provide it; the full guard after AtlasConfig.load is the authority.
        env_secret = os.environ.get("SESSION_SECRET")
        if env_secret is not None and _weak_secret(env_secret.encode()):
            sys.exit(_WEAK_SECRET_EXIT)
        freshly_cloned = ensure_repo_cloned(mind_root)

    # Config built HERE and nowhere else: after the clone, so <mind>/atlas.toml
    # is readable. Everything derived goes through CONFIG.
    try:
        CONFIG = AtlasConfig.load(root=mind_root)
    except AtlasConfigError as e:
        sys.exit(f"FATAL: {e}")

    if CONFIG.auth_enabled:
        # Refuse to start in cloud with the default secret: it is public →
        # forgeable session AND share tokens = total auth bypass. Crash instead.
        if _weak_secret(CONFIG.session_secret):
            sys.exit(_WEAK_SECRET_EXIT)

    # Build the application context (config + store + services) now that CONFIG is
    # final and the secret guard has passed; the HTTP server carries it. Built
    # BEFORE the cold-start git identity + rebuild below (which go through
    # _CTX.git_sync).
    _CTX = AppContext.build(CONFIG, build_store(CONFIG))

    if CONFIG.auth_enabled:
        if not CONFIG.dev_mode:
            # Cloud only. The dev sandbox runs NO git op (commits/pull/push are all
            # short-circuited to a rebuild in GitSync), and its throwaway mind is not
            # its own repo — so a `git config`/`git pull` here, with cwd in a dir that
            # has no .git, walks up and hits the ENCLOSING repo (the engine checkout):
            # it would re-stamp the dev's identity and even rebase their working tree.
            # Set always (idempotent): a checkout restored from the volume may lack it.
            git("config", "user.email", CONFIG.git_author_email)
            git("config", "user.name", CONFIG.git_author_name)
            _CTX.git_sync.recover()
            if not freshly_cloned:
                # Repo persisted on the volume: refresh now instead of waiting for the pull loop.
                _CTX.git_sync.catch_up()
        _CTX.git_sync.build()
    else:
        _CTX.git_sync.ensure_identity()

    # Mind's server extensions, loaded once at boot. A broken one is reported on
    # stderr and ignored — the server still starts.
    load_server_extensions(CONFIG, _CTX.extension_routes)

    # First-boot (cloud): if no admin exists, generate+print a setup token to open
    # the /setup window. The dev sandbox seeds a known admin first (unless
    # ATLAS_DEV_FRESH=1), making maybe_init a no-op.
    if CONFIG.auth_enabled:
        if CONFIG.dev_mode and not os.environ.get("ATLAS_DEV_FRESH"):
            _seed_dev_admin()
        maybe_init_setup_token()

    os.chdir(CONFIG.root)
    migrate_legacy_format()
    threading.Thread(target=_CTX.reload_hub.watch_loop, args=(CONFIG,), daemon=True).start()
    if CONFIG.dev_mode:
        # Dev sandbox: rebuild the viewer when its sources change for a real
        # edit-and-see loop (the rebuilt dist/index.html drives watch_loop's
        # browser reload). Dev-only: cloud/prod builds once at boot / on pull.
        threading.Thread(
            target=_CTX.reload_hub.watch_sources_loop,
            args=(CONFIG, _CTX.git_sync.build), daemon=True).start()
    if CONFIG.auth_enabled and not CONFIG.dev_mode:
        # The dev sandbox NEVER pulls/pushes (would touch prod's GitHub repo): skip
        # the periodic pull loop AND the SIGTERM git-flush.
        threading.Thread(target=git_pull_loop, daemon=True).start()
        # Flush unpushed writes when Fly stops the machine (deploy/scale).
        signal.signal(signal.SIGTERM, _graceful_flush)
    schedule_warm()  # a restart empties the memo: the first contradictions call shouldn't pay

    # Dev sandbox + local both bind loopback; only real cloud listens on 0.0.0.0.
    # ATLAS_BIND overrides this (docker dev sets it to 0.0.0.0 so the host port
    # map — pinned to 127.0.0.1 — can reach the container).
    bind = CONFIG.bind_host or (
        "0.0.0.0" if (CONFIG.auth_enabled and not CONFIG.dev_mode) else "127.0.0.1")
    mode = "dev sandbox" if CONFIG.dev_mode else ("cloud" if CONFIG.auth_enabled else "local")
    shown = f"[{bind}]" if ":" in bind else bind
    print(f"{CONFIG.site_name} ({mode}) : http://{shown}:{CONFIG.port}")
    if not CONFIG.auth_enabled:
        # Only local mode uses the single git-versioned todo file; cloud/dev store
        # todos per-account in .atlas/todos.json, so there is no single file to show.
        try:
            todo_display = CONFIG.todo_file.relative_to(CONFIG.root)
        except ValueError:
            # An absolute [todo].file outside the mind: show as-is, don't kill boot.
            todo_display = CONFIG.todo_file
        print(f"Todo -> {todo_display}")
    print("Ctrl+C to stop")
    try:
        AtlasHTTPServer((bind, CONFIG.port), _CTX, Handler).serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
        sys.exit(0)


def run_stdio(stdin, stdout) -> None:
    """Boot a local mind for `atlas mcp` and answer MCP over stdin/stdout, no HTTP server:
    the client launches it and stops it. Local only: a cloud mind has accounts and ACL, which
    an AI reaches through /mcp, signed in."""
    global CONFIG, _CTX
    try:
        CONFIG = AtlasConfig.load(root=resolve_mind_root())
    except AtlasConfigError as e:
        sys.exit(f"FATAL: {e}")
    if CONFIG.auth_enabled:
        sys.exit("FATAL: atlas mcp serves a local mind; an AI reaches a cloud one at its /mcp "
                 "URL, signed in.")
    _CTX = AppContext.build(CONFIG, build_store(CONFIG))
    _CTX.git_sync.ensure_identity()
    os.chdir(CONFIG.root)
    migrate_legacy_format()
    schedule_warm()
    from server import stdio
    stdio.serve(stdin, stdout)
    _CTX.git_sync.drain(30)
