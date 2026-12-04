#!/usr/bin/env python3
"""Access layer for identities and share links (users + share_links).

FileStore: an on-disk registry with no external dependency.
- users.json / shares.json under <base> (ROOT/.atlas/ in practice).
  Atomic writes (tempfile + os.replace) under a per-file threading.Lock,
  re-read when the file changes. uuid4 ids (str) — find/revoke also accept legacy
  24-hex ids (plain equality, no format enforced).
  A share token is a capability URL, not an auth secret: kept in CLEARTEXT in
  shares.json so the admin can re-copy the link, alongside its SHA256 lookup
  index. Only users.json (password hashes, api_token_hash) is hash-only.
  last_used_at lives in a separate state.json, never in the durable files.
  The directory carries a .gitignore "*": the registry (password hashes,
  api_token_hash, AND the cleartext share-link tokens) must NEVER be staged by
  the `git add -A` of trigger_sync/pull_and_rebuild and pushed to the content repo.
  An ABSENT registry file counts as empty; a present-but-corrupted file raises
  (fail-CLOSED in server.py: login/share 503, Bearer 401) — an unreadable
  registry must never pass for empty, or a link revocation would be bypassed.

Login timing equalization (anti email-enumeration): dummy_verify is aligned
with the cost of the hash scheme the accounts actually use — dummy scrypt
(native scheme) plus a dummy bcrypt when importable (legacy "$2…" hashes may
coexist via verify_password).

The native password hash is scrypt (stdlib, no dependency) in the format
"scrypt$N$r$p$salt_b64$hash_b64"; verify_password falls back to bcrypt for
legacy hashes starting with "$2" (conditional import).
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import os
import tempfile
import threading
import time
import unicodedata
import uuid
from pathlib import Path

# Cross-platform advisory inter-process file lock primitive: fcntl on POSIX,
# msvcrt on Windows. Exactly one of the two imports succeeds; on an exotic
# platform exposing neither, _interprocess_lock degrades to a no-op (the
# in-process Lock still fully serializes a single-process deployment).
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None

API_ROLE = "api"


class LastAdminError(Exception):
    """Raised by delete_user(protect_last_admin=True) when the deletion would
    remove the LAST admin (total lockout of the instance). Distinct from infra
    errors: the server maps it to 409, not 503."""


# ─── Passwords (native scrypt + legacy bcrypt fallback) ────────────────────────

SCRYPT_N = 2 ** 14
SCRYPT_R = 8
SCRYPT_P = 1
_SCRYPT_DKLEN = 64
_SCRYPT_SALT_BYTES = 16


def hash_password(password: str) -> str:
    """scrypt hash in the format "scrypt$N$r$p$salt_b64$hash_b64"."""
    salt = os.urandom(_SCRYPT_SALT_BYTES)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt,
        n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=_SCRYPT_DKLEN,
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")
    hash_b64 = base64.b64encode(digest).decode("ascii")
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt_b64}${hash_b64}"


def _verify_scrypt(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt_b64, hash_b64 = stored.split("$")
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        digest = hashlib.scrypt(
            password.encode("utf-8"), salt=salt,
            n=int(n), r=int(r), p=int(p), dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)


def _verify_bcrypt(password: str, stored: str) -> bool:
    """Fallback verification for legacy "$2…" hashes (historical accounts).

    bcrypt is only imported when such a hash is actually encountered: it
    stays optional everywhere else (pure-scrypt FileStore = zero dependency)."""
    try:
        import bcrypt
    except ImportError:
        return False
    try:
        return bcrypt.checkpw(password.encode("utf-8"), stored.encode("utf-8"))
    except ValueError:
        return False


def verify_password(password: str, stored) -> bool:
    """Verify a password against a stored hash (str OR bytes).

    "$2…"      → legacy bcrypt (conditional import)
    "scrypt$…" → native scrypt
    other      → reject.
    """
    if isinstance(stored, bytes):
        stored = stored.decode("utf-8", "replace")
    if not isinstance(stored, str) or not stored:
        return False
    if stored.startswith("$2"):
        return _verify_bcrypt(password, stored)
    if stored.startswith("scrypt$"):
        return _verify_scrypt(password, stored)
    return False


_dummy_hash = None
_dummy_lock = threading.Lock()


def dummy_verify(password: str) -> None:
    """Verify a dummy scrypt hash to equalize the login response time when the
    email is unknown (or role 'api') — without it, an unknown email replies
    instantly vs ~X ms for a known email → enumeration oracle.

    scrypt cost only: this is the dummy of the NATIVE scheme. Stores expose
    dummy_verify() as a method to match the cost of the scheme their accounts
    actually use (legacy bcrypt accounts) — see the module docstring."""
    global _dummy_hash
    if _dummy_hash is None:
        with _dummy_lock:
            if _dummy_hash is None:
                _dummy_hash = hash_password("timing-equalizer")
    verify_password(password, _dummy_hash)


_dummy_bcrypt_hash = None
_dummy_bcrypt_lock = threading.Lock()


def _dummy_bcrypt_verify(password: str) -> None:
    """Verify a dummy bcrypt hash rounds=12 — the cost of a real bcrypt account, so
    a login against a non-existent user takes the same time as a real one. Without
    bcrypt installed, ImportError propagates (→ 503 on the login side)."""
    global _dummy_bcrypt_hash
    import bcrypt
    if _dummy_bcrypt_hash is None:
        with _dummy_bcrypt_lock:
            if _dummy_bcrypt_hash is None:
                _dummy_bcrypt_hash = bcrypt.hashpw(
                    b"timing-equalizer", bcrypt.gensalt(rounds=12))
    bcrypt.checkpw(password.encode("utf-8"), _dummy_bcrypt_hash)


def hash_share_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def hash_api_token(token: str) -> str:
    """SHA256 hex of an API token — the only stored form (never cleartext)."""
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


# Ordered permission ladder (model B); `comment` is reserved, resolves as `view` in
# v1. Single source of truth — acl.effective_level AND list_docs_shared_with rank
# grants through LEVELS/best_grant, so the two resolutions can never drift.
LEVELS = {"view": 1, "comment": 2, "edit": 3, "owner": 4}


def best_grant(grants, principals, now):
    """The most-permissive LIVE grant in `grants` held by one of `principals`
    (skipping expired), or None. `grants` is a list of {principal, level,
    expires_at?}; ranking is by LEVELS, so a grant with an unknown level is ignored."""
    best = None
    for g in grants:
        if g.get("principal") not in principals:
            continue
        exp = g.get("expires_at") or 0
        if exp and now > exp:
            continue
        rank = LEVELS.get(g.get("level"))
        if rank and (best is None or rank > LEVELS[best["level"]]):
            best = g
    return best


# Unusable password sentinel for 'api' accounts: looks like bcrypt but never
# verifies. Historical value shared with cli.py — an 'api' account rejects login.
UNUSABLE_PASSWORD_HASH = "$2b$12$" + "x" * 53


def slugify_token_label(label: str) -> str:
    """Slug of a token label (a-z0-9._-), to derive its identity email.

    Raises ValueError if the label produces no usable character — callers
    (CLI, server) translate that into a human-facing error."""
    slug = "".join(
        c if c in "abcdefghijklmnopqrstuvwxyz0123456789._-" else "-"
        for c in (label or "").strip().lower())
    # Collapse consecutive dashes, then trim the edges ("." and "-").
    while "--" in slug:
        slug = slug.replace("--", "-")
    slug = slug.strip("-.")
    if not slug:
        raise ValueError(f"invalid token label: {label!r}")
    return slug


def slugify_title(title: str, max_len: int = 60) -> str:
    """Slug of a HUMAN document title (filenames born from a real title), distinct from
    slugify_token_label which serves ASCII token identities. Folds accents (NFD + drop the
    combining marks) so "idée" -> "idee" instead of mangling the accent into a dash, keeps
    [a-z0-9-] with single dashes, and truncates on a word boundary (never mid-word). Empty
    or unusable input -> "note", so a file always gets a name."""
    folded = "".join(c for c in unicodedata.normalize("NFD", (title or "").lower())
                     if unicodedata.category(c) != "Mn")
    slug = "".join(c if c in "abcdefghijklmnopqrstuvwxyz0123456789-" else "-" for c in folded)
    while "--" in slug:
        slug = slug.replace("--", "-")
    slug = slug.strip("-")
    if len(slug) > max_len:
        head = slug[:max_len].rsplit("-", 1)[0].strip("-")  # drop the half word the cut left
        slug = head or slug[:max_len].strip("-")            # ...unless it was one long word
    return slug or "note"


def token_email(label: str, owner=None) -> str:
    """Identity email of a token: <slug>@api.local, or <slug>@<owner-hash>.api.local
    when bound to an owner — so two people can each label a token "claude" without
    colliding (and nobody can regenerate/hijack another's by reusing the label).

    Single source of truth for the format (CLI + admin endpoints point here)."""
    slug = slugify_token_label(label)
    if owner:
        return f"{slug}@{hashlib.sha256(owner.encode()).hexdigest()[:12]}.api.local"
    return f"{slug}@api.local"


# What an API/MCP token may do: read, drop items in its inbox lane, write the mind. A
# token without `scopes` predates them and keeps all three.
API_SCOPES = ("read", "inbox", "write")


def normalize_scopes(raw) -> list:
    """A list or comma-separated string of scopes → the canonical ordered list.
    Raises ValueError on an unknown scope or an empty set."""
    items = raw.split(",") if isinstance(raw, str) else list(raw or [])
    wanted = {str(s).strip().lower() for s in items if str(s).strip()}
    unknown = wanted - set(API_SCOPES)
    if unknown or not wanted:
        raise ValueError(f"scopes must be among {', '.join(API_SCOPES)}"
                         + (f" (unknown: {', '.join(sorted(unknown))})" if unknown else ""))
    return [s for s in API_SCOPES if s in wanted]


def _last_used_key(identity: dict) -> str:
    """state.json key of an identity's last use: its token hash, except for an OAuth grant
    whose access token rotates hourly, keyed by its stable email instead."""
    if identity.get("oauth_client_id"):
        return identity.get("email") or ""
    return identity.get("api_token_hash") or identity.get("email") or ""


def new_api_token_fields(label: str, *, set_unusable_password: bool) -> tuple:
    """Generate an API token and the block of fields to upsert for its account.

    secrets.token_hex(32) = 256 bits, only the SHA256 is stored, role 'api'.
    Returns (plaintext_token, fields) — the cleartext is exposed only here, once.

    set_unusable_password: True for a NEW 'api' account (sets the non-loggable
    password sentinel); False to regenerate an existing one (its sentinel
    password_hash stays in place)."""
    import secrets  # local: the boot does not need it

    token = secrets.token_hex(32)
    fields = {
        "role": API_ROLE,
        "label": label,
        "api_token_hash": hash_api_token(token),
        "api_token_created_at": int(time.time()),
        "api_token_revoked_at": None,
    }
    if set_unusable_password:
        fields["password_hash"] = UNUSABLE_PASSWORD_HASH
    return token, fields


# Invite link TTL: 7 days. An admin creates a PENDING account (email + role, no
# password); the invitee opens /invite/<token> and sets their OWN password. Only
# the token's SHA256 is stored on the account (invite_token_hash) — never the
# cleartext, which is returned to the admin once at creation.
INVITE_TTL_SECONDS = 7 * 86400


def new_invite_fields(role: str) -> tuple:
    """Generate an invite token + the fields for a PENDING user account.

    The account carries NO usable password (no password_hash) until the invitee
    accepts; login rejects it on invite_token_hash (see authenticate_user), so it
    never reaches verify_password. Returns (plaintext_token, fields) — the
    cleartext is exposed only here, once."""
    import secrets  # local: the boot does not need it
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    fields = {
        "role": role,
        "created_at": now,
        "invite_token_hash": hash_api_token(token),
        "invite_created_at": now,
        "invite_expires_at": now + INVITE_TTL_SECONDS,
    }
    return token, fields


MAX_NAME_LEN = 100


def valid_name(s) -> bool:
    """A first/last name field. None or empty is allowed ("no name"); otherwise
    1..MAX_NAME_LEN chars after strip, with no Unicode control/format char —
    blocks C0/C1/DEL and bidi overrides (U+202E) that would spoof the displayed name."""
    if s is None or s == "":
        return True
    if not isinstance(s, str):
        return False
    s = s.strip()
    if not (1 <= len(s) <= MAX_NAME_LEN):
        return False
    return not any(unicodedata.category(c)[0] == "C" for c in s)


def display_name(user: dict) -> str:
    """The UI display name: First Last (each half stripped, a missing half collapsed
    away). Falls back to the email when both names are absent."""
    parts = [(user.get("first_name") or "").strip(),
             (user.get("last_name") or "").strip()]
    name = " ".join(p for p in parts if p)
    return name or (user.get("email") or "")


def _public_api_identity(user: dict) -> dict:
    """Exposable view of an 'api' account: NEVER the token nor its hash.

    Stable shape shared by both stores (list_api_identities)."""
    return {
        "email": user.get("email"),
        "label": user.get("label"),
        "acts_as": user.get("acts_as"),
        "scopes": user.get("scopes") or list(API_SCOPES),
        "oauth": bool(user.get("oauth_client_id")),
        "role": API_ROLE,
        "created_at": user.get("api_token_created_at"),
        "last_used_at": user.get("api_last_used_at"),
        "revoked": not api_identity_live(user),
        "revoked_at": user.get("api_token_revoked_at"),
    }


# An OAuth grant holds one token session per authorization. claude.ai uses one client_id for
# every account, so a person who connects it from two accounts authorizes the same client
# twice: two sessions of one identity, each with the scopes and resource it was granted.
MAX_OAUTH_SESSIONS = 10
_LEGACY_GRANT_FIELDS = ("api_token_hash", "api_token_expires_at", "oauth_refresh_hash",
                        "oauth_refresh_prev_hash", "oauth_refresh_expires_at")


def _oauth_sessions(user: dict) -> list:
    """A grant's token sessions. One saved before 2.9.3 keeps its only session in its own
    fields; with either hash gone it was revoked."""
    if "oauth_sessions" in user:
        return [dict(s) for s in user["oauth_sessions"]]
    if not (user.get("api_token_hash") and user.get("oauth_refresh_hash")):
        return []
    return [{"access_hash": user["api_token_hash"], "access_expires_at": user.get("api_token_expires_at"),
             "refresh_hash": user["oauth_refresh_hash"],
             "refresh_prev_hash": user.get("oauth_refresh_prev_hash"),
             "refresh_expires_at": user.get("oauth_refresh_expires_at"),
             "scopes": user.get("scopes"), "resource": user.get("oauth_resource"),
             "at": user.get("api_token_created_at") or 0}]


def _set_oauth_sessions(user: dict, sessions: list, now: int) -> None:
    """Store a grant's sessions: the expired ones dropped, past the cap the least recently
    used, and the grant's scopes the union of its sessions' (what Settings shows)."""
    for key in _LEGACY_GRANT_FIELDS:
        user.pop(key, None)
    live = sorted((s for s in sessions if now < (s.get("refresh_expires_at") or 0)),
                  key=lambda s: s.get("at") or 0)
    user["oauth_sessions"] = live[-MAX_OAUTH_SESSIONS:]
    granted = {scope for s in user["oauth_sessions"] for scope in s.get("scopes") or ()}
    if granted:
        user["scopes"] = [s for s in API_SCOPES if s in granted]


def _session_identity(user: dict, session: dict) -> dict:
    """The grant as one of its sessions acts: with that authorization's scopes and resource."""
    identity = {k: v for k, v in user.items() if k != "oauth_sessions"}
    identity.update(scopes=session.get("scopes") or user.get("scopes"),
                    oauth_resource=session.get("resource"))
    return identity


def api_identity_live(user: dict) -> bool:
    """Whether an 'api' identity still answers: its token, or for an OAuth grant a session
    that can still be renewed."""
    if user.get("oauth_client_id"):
        now = time.time()
        return any(now < (s.get("refresh_expires_at") or 0) for s in _oauth_sessions(user))
    return bool(user.get("api_token_hash"))


def _normalize_share(record: dict) -> dict:
    """Output shape of list_shares — exactly the keys the /api/share/list
    endpoint returned when it mapped the registry documents itself. No token: the
    registry keeps only its SHA256, a link is shown once, when it is made."""
    return {
        "id": record.get("id"),
        "path": record.get("path"),
        "expires_at": record.get("expires_at", 0),
        "created_at": record.get("created_at", 0),
        "created_by": record.get("created_by"),
        "revoked": record.get("revoked", False),
        "revoked_at": record.get("revoked_at"),
    }


def _remote_public(record: dict) -> dict:
    """View of a subscription WITHOUT the token, for the UI/API (the token never leaves)."""
    return {key: value for key, value in record.items() if key != "token"}


# ─── FileStore ─────────────────────────────────────────────────────────────────


class FileStore:
    """On-disk users/shares registry (JSON), with no external dependency.

    - users.json  : list of {email, password_hash, role, api_token_hash?, …}
                    (password/token HASHES only — never a cleartext secret).
    - shares.json : list of {id, path, token, token_sha256, expires_at, created_at,
                    created_by, revoked, revoked_at?}. A share token is a
                    capability URL, not an auth secret: it is kept in cleartext so
                    the admin can re-copy the link, alongside its SHA256 lookup
                    index. The registry is never committed/pushed (gitignored).
    - state.json  : volatile data (last_used_at per identity), kept separate so
                    the durable files aren't rewritten on every Bearer request.

    Concurrency: one threading.Lock per file around each read-modify-write
    sequence (threads of the SAME process), PLUS a cross-process advisory lock
    on <base>/.lock held inside it (see _rmw / _interprocess_lock) so a CLI
    `atlas user`/`atlas token` mutation and the running server never interleave
    a read-modify-write on the same durable registry file — two RMW sequences in
    different PROCESSES would otherwise lose an update (last os.replace wins: a
    token revocation or account creation silently dropped). Atomic write tempfile
    + os.replace; re-read when the file changes (an external seed is seen
    immediately, and is exactly why durable readers need no inter-process lock).
    """

    LOCK_FILE = ".lock"  # cross-process advisory lock target (see _interprocess_lock)
    USERS_FILE = "users.json"
    SHARES_FILE = "shares.json"
    NODES_FILE = "nodes.json"
    REMOTES_FILE = "remotes.json"
    STATE_FILE = "state.json"
    ACL_FILE = "acl.json"        # per-document ACL: {path: {owner, grants[]}}
    TRAIL_FILE = "acl_trail.json"  # where rights went when a doc moved or was deleted (acl.level_at)
    GROUPS_FILE = "groups.json"  # principals: {group_name: [emails]}
    TODOS_FILE = "todos.json"    # per-member todos (private, not git): {email: [items]}
    OAUTH_CLIENTS_FILE = "oauth_clients.json"  # OAuth clients registered via DCR
    SETTINGS_FILE = "settings.json"  # instance-wide viewer settings: {appearance: {brand, show_prefix, show_tagline}}
    # What outlives a restart and isn't in git: a full backup carries these (not the volatile
    # state, nor the lock).
    DURABLE_FILES = (USERS_FILE, SHARES_FILE, NODES_FILE, REMOTES_FILE, ACL_FILE, TRAIL_FILE,
                     GROUPS_FILE, TODOS_FILE, OAUTH_CLIENTS_FILE, SETTINGS_FILE)

    def __init__(self, base_dir, head=None):
        self.base = Path(base_dir)
        # The mind's current commit, stamped on each trail step; None (no git) makes a step
        # cover every revision.
        self._head = head or (lambda: None)
        self._locks = {
            self.USERS_FILE: threading.Lock(),
            self.SHARES_FILE: threading.Lock(),
            self.NODES_FILE: threading.Lock(),
            self.REMOTES_FILE: threading.Lock(),
            self.STATE_FILE: threading.Lock(),
            self.ACL_FILE: threading.Lock(),
            self.TRAIL_FILE: threading.Lock(),
            self.GROUPS_FILE: threading.Lock(),
            self.TODOS_FILE: threading.Lock(),
            self.OAUTH_CLIENTS_FILE: threading.Lock(),
            self.SETTINGS_FILE: threading.Lock(),
        }
        self._cache: dict = {}  # name -> (_stamp, data)
        self._ensure_gitignore()
        self._forget_share_tokens()

    def _forget_share_tokens(self) -> None:
        """Share links made before only their SHA256 was kept: drop the cleartext token
        (a leaked or backed-up registry must not hand out live links). The links keep
        working; they just can't be copied again."""
        if not (self.base / self.SHARES_FILE).exists():
            return
        with self._rmw(self.SHARES_FILE):
            try:
                shares = [dict(s) for s in self._load(self.SHARES_FILE)]
            except ValueError:
                return  # unreadable: each share lookup refuses it (fail-closed), not the whole store
            if not any("token" in s for s in shares):
                return
            for share in shares:
                token = share.pop("token", None)
                if token and not share.get("token_sha256"):
                    share["token_sha256"] = hash_share_token(token)
            self._write(self.SHARES_FILE, shares)

    def _ensure_gitignore(self) -> None:
        """Write <base>/.gitignore = "*": when the registry lives INSIDE the
        content's git repo (ROOT/.atlas), the `git add -A` of trigger_sync must
        never stage it — otherwise password hashes, api_token_hash and share-token
        SHA256s end up in git history, then on GitHub at push. Best-effort: a write
        failure must not break the store (server.py also adds it to
        .git/info/exclude)."""
        try:
            self.base.mkdir(parents=True, exist_ok=True)
            if (self.base / ".git").exists():
                # The registry dir is itself a git repo root (misconfig pointing at
                # a whole mind): a .gitignore "*" would hide ALL content from git.
                # AtlasConfig already refuses store.dir = mind root; belt-and-braces
                # for FileStore instances built directly.
                return
            gitignore = self.base / ".gitignore"
            if not gitignore.exists():
                gitignore.write_text("*\n", encoding="utf-8")
        except OSError:
            pass

    # ── low-level persistence ─────────────────────────────────────────────────

    @staticmethod
    def _stamp(path) -> tuple:
        """What tells two versions of a registry file apart. The mtime alone ticks too coarsely:
        another process's write (a CLI revocation) in the same tick as the server's was missed. The
        size and the inode (os.replace makes a new one) catch it."""
        st = path.stat()
        return st.st_mtime_ns, st.st_size, st.st_ino

    def _load(self, name: str, default_type=list):
        """Parsed file contents, re-read only if the file changed (_stamp).

        ONLY an absent file counts as "empty". Present-but-unreadable /
        unparseable / wrong root type → ValueError, which server.py maps to
        fail-CLOSED. A corrupted registry must NEVER pass for an empty one, or a
        revoked link would be re-served and upsert_user would overwrite the file."""
        path = self.base / name
        try:
            stamp = self._stamp(path)
        except FileNotFoundError:
            self._cache.pop(name, None)
            return default_type()
        cached = self._cache.get(name)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            # Removed between the stat() and the read: absent → empty.
            self._cache.pop(name, None)
            return default_type()
        except (OSError, ValueError) as error:
            raise ValueError(f"{name} unreadable or corrupted: {error}")
        if not isinstance(data, default_type):
            raise ValueError(
                f"{name}: unexpected root type ({type(data).__name__} "
                f"instead of {default_type.__name__})")
        self._cache[name] = (stamp, data)
        return data

    def _write(self, name: str, data) -> None:
        """Atomic write: all or nothing, never a readable truncated JSON."""
        self.base.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            dir=str(self.base), prefix=name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=1)
            os.replace(tmp_path, self.base / name)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        try:
            self._cache[name] = (self._stamp(self.base / name), data)
        except OSError:
            self._cache.pop(name, None)

    # ── cross-process advisory lock ───────────────────────────────────────────

    @contextlib.contextmanager
    def _interprocess_lock(self):
        """Hold an EXCLUSIVE advisory lock across PROCESSES on <base>/.lock for the
        duration of the block. Single lock file for the whole store: it serializes
        every durable read-modify-write so the CLI and the server can't both load,
        mutate and atomically rewrite the same registry file and lose one update.

        fcntl.flock on POSIX, msvcrt.locking on Windows; a fresh handle per call so
        the lock follows the open file description (correct cross-process semantics).
        ALWAYS acquired INSIDE the per-file in-process Lock (see _rmw): the global
        acquisition order is in-process → inter-process and no method ever holds two
        in-process locks, so no deadlock can form. On a platform exposing neither
        primitive it degrades to a no-op (a single-process deployment is unaffected,
        the in-process Lock already serializing it)."""
        self.base.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.base / self.LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            elif msvcrt is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            yield
        finally:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            finally:
                os.close(fd)

    @contextlib.contextmanager
    def _rmw(self, name: str):
        """Critical section for a READ-MODIFY-WRITE on durable registry file `name`:
        take the per-file in-process Lock FIRST, then the cross-process advisory lock
        INSIDE it (consistent order → no deadlock). Every method that loads a durable
        file, mutates it and atomically rewrites it enters through here. Plain readers
        keep using self._locks[name] directly — atomic os.replace already gives them a
        whole-file view and a reader can't lose an update — as do the two volatile
        state.json writers (server-only, best-effort, on the per-request hot path)."""
        with self._locks[name], self._interprocess_lock():
            yield

    # ── users ────────────────────────────────────────────────────────────────

    def get_user_by_email(self, email: str):
        with self._locks[self.USERS_FILE]:
            for user in self._load(self.USERS_FILE):
                if user.get("email") == email:
                    return dict(user)
        return None

    def dummy_verify(self, password: str) -> None:
        """Timing equalization for unknown email / role 'api'.

        Always run the dummy of the NATIVE scheme (scrypt). Run the bcrypt dummy
        ONLY when the registry actually holds a legacy "$2…" account, so the
        unknown-email cost matches the heaviest scheme IN USE. Adding bcrypt
        unconditionally over a scrypt-only registry would itself be the
        enumeration oracle we defend against (unknown = scrypt+bcrypt vs real =
        scrypt-only → measurably faster)."""
        dummy_verify(password)
        if self._has_bcrypt_account():
            try:
                _dummy_bcrypt_verify(password)
            except ImportError:
                pass

    def _has_bcrypt_account(self) -> bool:
        """True if any account stores a legacy bcrypt ("$2…") password hash."""
        try:
            with self._locks[self.USERS_FILE]:
                users = self._load(self.USERS_FILE)
        except Exception:
            return False
        return any(str(u.get("password_hash", "")).startswith("$2") for u in users)

    def find_api_identity(self, token_sha256: str):
        if not token_sha256:
            return None
        with self._locks[self.USERS_FILE]:
            for user in self._load(self.USERS_FILE):
                if user.get("role") != API_ROLE:
                    continue
                if user.get("oauth_client_id"):  # an access token expires within the hour
                    for session in _oauth_sessions(user):
                        stored = session.get("access_hash") or ""
                        if stored and hmac.compare_digest(stored, token_sha256):
                            live = time.time() < (session.get("access_expires_at") or 0)
                            return _session_identity(user, session) if live else None
                    continue
                stored = user.get("api_token_hash") or ""
                if stored and hmac.compare_digest(stored, token_sha256):
                    return dict(user)
        return None

    def find_user_by_invite_token(self, token_sha256: str):
        """Find a PENDING account by its invite-token SHA256 (constant-time).
        Returns the user dict or None. Liveness (expiry / single-use) is
        re-checked atomically by accept_invite — this is a read-only lookup just
        to render the accept page."""
        if not token_sha256:
            return None
        with self._locks[self.USERS_FILE]:
            for user in self._load(self.USERS_FILE):
                stored = user.get("invite_token_hash") or ""
                if stored and hmac.compare_digest(stored, token_sha256):
                    return dict(user)
        return None

    def touch_last_used(self, identity: dict) -> None:
        """last_used_at in state.json ONLY (never in users.json): this file is
        volatile, the durable files don't churn on every Bearer request."""
        key = _last_used_key(identity)
        if not key:
            return
        with self._locks[self.STATE_FILE]:
            state = self._load(self.STATE_FILE, dict)
            state = dict(state)
            state[key] = int(time.time())
            self._write(self.STATE_FILE, state)

    def touch_last_read(self, token_hash: str, path: str) -> None:
        """The last doc an access's AI read (a read_doc that returned it): the proof it reads
        the mind, which a connection alone (last_used_at) is not. state.json too."""
        key = _last_used_key(self.find_api_identity(token_hash) or {})
        if not key:
            return
        with self._locks[self.STATE_FILE]:
            state = dict(self._load(self.STATE_FILE, dict))
            state["read:" + key] = {"at": int(time.time()), "path": path}
            self._write(self.STATE_FILE, state)

    # ── TOTP anti-replay (last accepted step per account) ─────────────────────
    # Stored in state.json (volatile) under "totp_step:<email>", namespaced so it
    # never collides with last_used_at. Best-effort: a read/write hiccup must NOT
    # block a legitimate login (the replay check is defense-in-depth).

    def get_last_totp_step(self, email: str) -> int:
        if not email:
            return 0
        try:
            with self._locks[self.STATE_FILE]:
                state = self._load(self.STATE_FILE, dict)
            return int(state.get("totp_step:" + email, 0))
        except Exception:
            return 0

    def set_last_totp_step(self, email: str, step: int) -> None:
        if not email:
            return
        try:
            with self._locks[self.STATE_FILE]:
                state = dict(self._load(self.STATE_FILE, dict))
                state["totp_step:" + email] = int(step)
                self._write(self.STATE_FILE, state)
        except Exception:
            pass

    def upsert_user(self, email: str, fields: dict) -> None:
        with self._rmw(self.USERS_FILE):
            users = [dict(u) for u in self._load(self.USERS_FILE)]
            for user in users:
                if user.get("email") == email:
                    user.update(dict(fields))
                    user["email"] = email
                    break
            else:
                users.append({"email": email, **dict(fields)})
            self._write(self.USERS_FILE, users)

    def accept_invite(self, token_sha256: str, password_hash: str,
                      first_name=None, last_name=None):
        """ATOMICALLY redeem an invite: under the USERS_FILE lock, match the
        PENDING account by invite-token hash, refuse if it has expired, set the
        real password + bump the session epoch, optionally stamp the invitee's
        first/last name, and CLEAR the invite fields (single-use). Returns
        {email, role} on success, None otherwise (unknown / expired / already
        redeemed — the SAME None, no oracle). A concurrent redeem of the same
        token loses: the second pass finds no invite_token_hash."""
        if not token_sha256 or not password_hash:
            return None
        now = int(time.time())
        with self._rmw(self.USERS_FILE):
            users = [dict(u) for u in self._load(self.USERS_FILE)]
            for user in users:
                stored = user.get("invite_token_hash") or ""
                if not stored or not hmac.compare_digest(stored, token_sha256):
                    continue
                if int(user.get("invite_expires_at") or 0) < now:
                    return None  # expired (left in place; admin re-invites or deletes)
                user["password_hash"] = password_hash
                user["session_epoch"] = int(user.get("session_epoch") or 0) + 1
                if first_name:
                    user["first_name"] = first_name
                if last_name:
                    user["last_name"] = last_name
                for key in ("invite_token_hash", "invite_created_at",
                            "invite_expires_at"):
                    user.pop(key, None)
                self._write(self.USERS_FILE, users)
                return {"email": user.get("email"), "role": user.get("role")}
        return None

    def consume_recovery_hash(self, email: str, target_hash: str,
                              field: str = "totp_recovery_hashes") -> bool:
        """ATOMICALLY remove a single-use recovery-code hash.

        Read/check/remove/write in a SINGLE critical section under USERS_FILE: no
        read-then-write window where two concurrent logins presenting the SAME
        code consume it twice. Returns True only if the hash was present AND
        removed (constant-time comparison)."""
        if not target_hash:
            return False
        with self._rmw(self.USERS_FILE):
            users = [dict(u) for u in self._load(self.USERS_FILE)]
            target = next((u for u in users if u.get("email") == email), None)
            if target is None:
                return False
            stored = list(target.get(field) or [])
            matched_index = -1
            for index, candidate in enumerate(stored):
                if hmac.compare_digest(candidate, target_hash):
                    matched_index = index
            if matched_index < 0:
                return False
            target[field] = [h for i, h in enumerate(stored) if i != matched_index]
            self._write(self.USERS_FILE, users)
            return True

    def list_users(self) -> list:
        """Copies of all user records (CLI: `atlas user list`,
        `atlas token list`). Never exposed by the HTTP server."""
        with self._locks[self.USERS_FILE]:
            return [dict(u) for u in self._load(self.USERS_FILE)]

    def delete_user(self, email: str, *, protect_last_admin: bool = False) -> bool:
        """Delete the account `email`. Returns False if it doesn't exist.

        protect_last_admin: if True, the admin count AND the deletion run under the
        SAME USERS_FILE lock, so the anti-lockout guard is atomic (concurrent
        DELETEs on the last two admins can't both drop to zero). Raises
        LastAdminError if the deletion would remove the last admin. The CLI leaves
        this False (deliberate local recovery path)."""
        with self._rmw(self.USERS_FILE):
            users = [dict(u) for u in self._load(self.USERS_FILE)]
            target = next((u for u in users if u.get("email") == email), None)
            if target is None:
                return False
            if protect_last_admin and target.get("role") == "admin":
                admin_count = sum(1 for u in users if u.get("role") == "admin")
                if admin_count <= 1:
                    raise LastAdminError("cannot delete the last admin")
            # Its access tokens and OAuth grants go with it: they act in its name.
            kept = [u for u in users if u.get("email") != email and u.get("acts_as") != email]
            self._write(self.USERS_FILE, kept)
            successor = next((u.get("email") for u in kept
                              if u.get("role") == "admin"), None)
        # ACL/share cleanup AFTER releasing the users lock (no nested locks): the
        # deleted account's owned/created docs go to a surviving admin (never to the
        # commons, which would expose a private doc), and its grants are purged so a
        # re-created same email can't silently inherit them.
        principal = "user:" + email
        if successor:
            self.reassign_principal(principal, "user:" + successor)
        self.purge_grants_for_principal(principal)
        return True

    # ── administration (cloud mode) ───────────────────────────────────────────

    def has_admin(self) -> bool:
        with self._locks[self.USERS_FILE]:
            return any(u.get("role") == "admin"
                       for u in self._load(self.USERS_FILE))

    def count_admins(self) -> int:
        with self._locks[self.USERS_FILE]:
            return sum(1 for u in self._load(self.USERS_FILE)
                       if u.get("role") == "admin")

    def list_admin_facing_users(self) -> list:
        """{email, role, pending, invite_expires_at, first_name, last_name} of
        human accounts (admin/viewer), NEVER a hash. `pending` = invited but hasn't
        set a password yet. Name-less accounts report "" for both halves. 'api'
        accounts are listed separately by list_api_identities."""
        with self._locks[self.USERS_FILE]:
            return [{"email": u.get("email"), "role": u.get("role"),
                     "pending": bool(u.get("invite_token_hash")),
                     "invite_expires_at": u.get("invite_expires_at"),
                     "first_name": u.get("first_name") or "",
                     "last_name": u.get("last_name") or ""}
                    for u in self._load(self.USERS_FILE)
                    if u.get("role") != API_ROLE]

    def list_api_identities(self) -> list:
        """'api' identities WITHOUT token or hash. last_used_at comes from
        state.json (volatile) since touch_last_used never writes users.json."""
        with self._locks[self.STATE_FILE]:
            state = dict(self._load(self.STATE_FILE, dict))
        with self._locks[self.USERS_FILE]:
            users = [dict(u) for u in self._load(self.USERS_FILE)
                     if u.get("role") == API_ROLE]
        identities = []
        for user in users:
            meta = _public_api_identity(user)
            key = _last_used_key(user)
            if key in state:
                meta["last_used_at"] = state[key]
            if "read:" + key in state:
                meta["last_read"] = state["read:" + key]
            identities.append(meta)
        return identities

    def create_api_identity(self, label: str, acts_as=None, scopes=None) -> tuple:
        """Create (or regenerate) the label's 'api' account, returns (meta, token).
        `scopes` (see normalize_scopes) narrows what the token may do; None = all.

        The cleartext is returned only HERE, once; only its SHA256 is stored.
        Critical section under the USERS_FILE lock: no TOCTOU between the
        existence check and the write."""
        scopes = normalize_scopes(scopes) if scopes is not None else None
        email = token_email(label, owner=acts_as)
        with self._rmw(self.USERS_FILE):
            users = [dict(u) for u in self._load(self.USERS_FILE)]
            existing = next((u for u in users if u.get("email") == email), None)
            if existing is not None and existing.get("role") != API_ROLE:
                raise ValueError(
                    f"{email} is already taken by a "
                    f"{existing.get('role')!r} account")
            token, fields = new_api_token_fields(
                label, set_unusable_password=existing is None)
            fields["scopes"] = scopes  # a regenerated token takes the new scopes, never the old
            if acts_as is not None:
                fields["acts_as"] = acts_as
            if existing is not None:
                existing.update(fields)
                existing["email"] = email
            else:
                users.append({"email": email, **fields})
            self._write(self.USERS_FILE, users)
        meta = _public_api_identity({"email": email, **fields})
        return meta, token

    def revoke_api_identity(self, id_or_email: str) -> bool:
        """Cut the token (api_token_hash → None). Accepts the identity email
        or the label. Returns False if not found or already revoked."""
        email = id_or_email
        if "@" not in (id_or_email or ""):
            try:
                email = token_email(id_or_email)
            except ValueError:
                return False
        with self._rmw(self.USERS_FILE):
            users = [dict(u) for u in self._load(self.USERS_FILE)]
            for user in users:
                if user.get("email") != email or user.get("role") != API_ROLE:
                    continue
                if not api_identity_live(user):
                    return False  # already revoked
                now = int(time.time())
                user["api_token_revoked_at"] = now
                if user.get("oauth_client_id"):  # a grant: every session, refresh tokens too
                    _set_oauth_sessions(user, [], now)
                else:
                    user["api_token_hash"] = None
                self._write(self.USERS_FILE, users)
                return True
        return False

    # ── OAuth 2.1: clients registered via DCR, and grants ─────────────────────
    # A grant IS an 'api' identity acting for the person who consented, so ACL, scopes,
    # attribution and revocation work unchanged. Each authorization adds a session to it,
    # whose access token expires and is renewed with a rotating refresh token; presenting a
    # refresh token a rotation already replaced means two parties hold it, so that session
    # is revoked (the grant's other sessions live on).

    MAX_OAUTH_CLIENTS = 500

    def register_oauth_client(self, client_name: str, redirect_uris: list) -> dict:
        """Store a DCR-registered public client and return it with its new client_id.
        Past MAX_OAUTH_CLIENTS the oldest registration is dropped: an unauthenticated
        endpoint must not grow the file without bound."""
        import secrets  # local: the boot does not need it

        client = {"client_id": "atlas-" + secrets.token_urlsafe(18), "client_name": client_name,
                  "redirect_uris": list(redirect_uris), "created_at": int(time.time())}
        with self._rmw(self.OAUTH_CLIENTS_FILE):
            clients = list(self._load(self.OAUTH_CLIENTS_FILE))[-(self.MAX_OAUTH_CLIENTS - 1):]
            clients.append(client)
            self._write(self.OAUTH_CLIENTS_FILE, clients)
        return dict(client)

    def get_oauth_client(self, client_id: str):
        with self._locks[self.OAUTH_CLIENTS_FILE]:
            return next((dict(c) for c in self._load(self.OAUTH_CLIENTS_FILE)
                         if c.get("client_id") == client_id), None)

    def save_oauth_grant(self, client_id: str, client_name: str, acts_as: str, scopes,
                         resource: str, access_ttl: int, refresh_ttl: int) -> tuple:
        """Add a session to the grant of `client_id` for `acts_as`, created at its first
        authorization: one identity per client per person, whose earlier sessions keep
        working. Returns (meta, access_token, refresh_token); only their SHA256 is stored."""
        import secrets  # local: the boot does not need it

        try:
            name = slugify_token_label(client_name)[:40]
        except ValueError:
            name = "client"
        tag = hashlib.sha256(client_id.encode()).hexdigest()[:6]
        email = token_email(f"{name}-oauth-{tag}", owner=acts_as)
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = int(time.time())
        session = {"access_hash": hash_api_token(access), "access_expires_at": now + access_ttl,
                   "refresh_hash": hash_api_token(refresh), "refresh_prev_hash": None,
                   "refresh_expires_at": now + refresh_ttl, "scopes": normalize_scopes(scopes),
                   "resource": resource, "at": now}
        with self._rmw(self.USERS_FILE):
            users = [dict(u) for u in self._load(self.USERS_FILE)]
            grant = next((u for u in users if u.get("email") == email), None)
            if grant is not None and grant.get("role") != API_ROLE:
                raise ValueError(f"{email} is already taken by a {grant.get('role')!r} account")
            if grant is None:
                grant = {"email": email, "password_hash": UNUSABLE_PASSWORD_HASH,
                         "api_token_created_at": now}
                users.append(grant)
            # Read first: the update overwrites the resource a legacy grant's session keeps.
            sessions = _oauth_sessions(grant) + [session]
            grant.update(role=API_ROLE, label=client_name, acts_as=acts_as, api_token_revoked_at=None,
                         oauth_client_id=client_id, oauth_resource=resource)
            _set_oauth_sessions(grant, sessions, now)
            self._write(self.USERS_FILE, users)
            return _public_api_identity(grant), access, refresh

    def rotate_oauth_refresh(self, refresh_sha256: str, client_id: str,
                             access_ttl: int, refresh_ttl: int):
        """Swap a live refresh token of `client_id` for a new access + refresh pair, the
        refresh lifetime sliding. Returns (identity, access, refresh), or None for an
        unknown, expired or replayed one (a replay revokes its session)."""
        import secrets  # local: the boot does not need it

        now = int(time.time())
        with self._rmw(self.USERS_FILE):
            users = [dict(u) for u in self._load(self.USERS_FILE)]
            for user in users:
                if user.get("role") != API_ROLE or user.get("oauth_client_id") != client_id:
                    continue
                sessions = _oauth_sessions(user)
                for session in sessions:
                    current = session.get("refresh_hash") or ""
                    previous = session.get("refresh_prev_hash") or ""
                    if previous and hmac.compare_digest(previous, refresh_sha256):
                        sessions.remove(session)
                        _set_oauth_sessions(user, sessions, now)
                        if not user["oauth_sessions"]:
                            user["api_token_revoked_at"] = now
                        self._write(self.USERS_FILE, users)
                        return None
                    if not (current and hmac.compare_digest(current, refresh_sha256)):
                        continue
                    if now >= (session.get("refresh_expires_at") or 0):
                        return None
                    access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
                    session.update(access_hash=hash_api_token(access), access_expires_at=now + access_ttl,
                                   refresh_hash=hash_api_token(refresh), refresh_prev_hash=current,
                                   refresh_expires_at=now + refresh_ttl, at=now)
                    _set_oauth_sessions(user, sessions, now)
                    self._write(self.USERS_FILE, users)
                    return _session_identity(user, session), access, refresh
        return None

    # ── shares ───────────────────────────────────────────────────────────────

    def insert_share(self, share: dict) -> str:
        record = dict(share)
        # Only the SHA256 is kept (the constant-time lookup index of each share hit):
        # the link itself is handed out once, by the request that made it.
        token = record.pop("token", None)
        record["token_sha256"] = hash_share_token(token or "")
        record["id"] = str(uuid.uuid4())
        with self._rmw(self.SHARES_FILE):
            shares = [dict(s) for s in self._load(self.SHARES_FILE)]
            shares.append(record)
            self._write(self.SHARES_FILE, shares)
        return record["id"]

    def find_share_by_token(self, token: str):
        token_sha256 = hash_share_token(token or "")
        with self._locks[self.SHARES_FILE]:
            for share in self._load(self.SHARES_FILE):
                stored = share.get("token_sha256") or ""
                if stored and hmac.compare_digest(stored, token_sha256):
                    return dict(share)
        return None

    def list_shares(self, path=None, include_revoked: bool = False,
                    limit: int = 200) -> list:
        with self._locks[self.SHARES_FILE]:
            shares = [dict(s) for s in self._load(self.SHARES_FILE)]
        if path:
            shares = [s for s in shares if s.get("path") == path]
        if not include_revoked:
            shares = [s for s in shares if not s.get("revoked", False)]
        shares.sort(key=lambda s: -(s.get("created_at") or 0))
        return [_normalize_share(s) for s in shares[:limit]]

    def list_shares_for_path(self, path: str) -> list:
        """Active (non-revoked) shares targeting EXACTLY `path`. The share adapter
        exposes each as a virtual `anon:<token_sha256>` view-grant in
        effective_level, so a /s/<token> visitor is evaluated by the SAME ACL path
        as everyone else. Returns [{token_sha256, expires_at}] — NEVER the cleartext
        token; expiry is left to effective_level's grant check (single source)."""
        with self._locks[self.SHARES_FILE]:
            shares = self._load(self.SHARES_FILE)
        return [{"token_sha256": s.get("token_sha256"),
                 "expires_at": s.get("expires_at") or 0}
                for s in shares
                if s.get("path") == path and not s.get("revoked")
                and s.get("token_sha256")]

    def delete_shares_for_path(self, path: str) -> int:
        """Revoke every active share targeting EXACTLY `path` — called when the doc
        is deleted so an orphaned token can't keep serving, and a doc later created
        at the same path doesn't inherit anonymous read. Revokes (keeps the record,
        like revoke_share) rather than dropping, preserving the 410-gone signal.
        Returns the number revoked."""
        now = int(time.time())
        with self._rmw(self.SHARES_FILE):
            shares = [dict(s) for s in self._load(self.SHARES_FILE)]
            n = 0
            for s in shares:
                if s.get("path") == path and not s.get("revoked"):
                    s["revoked"] = True
                    s["revoked_at"] = now
                    n += 1
            if n:
                self._write(self.SHARES_FILE, shares)
            return n

    def revoke_share(self, share_id: str) -> bool:
        # Plain equality on the id field: accepts native uuid4s as well as the
        # legacy 24-hex ids.
        with self._rmw(self.SHARES_FILE):
            shares = [dict(s) for s in self._load(self.SHARES_FILE)]
            for share in shares:
                if share.get("id") != share_id:
                    continue
                if share.get("revoked", False):
                    return False  # already revoked → same 404 as before
                share["revoked"] = True
                share["revoked_at"] = int(time.time())
                self._write(self.SHARES_FILE, shares)
                return True
        return False

    def repoint_share(self, share_id: str, new_path: str) -> bool:
        """Point an existing, non-revoked share at a new target path (reactivate a
        link whose document was moved/renamed). The token is unchanged — only the
        stored target moves — so the public link keeps working. Returns False if no
        active share matches the id."""
        with self._rmw(self.SHARES_FILE):
            shares = [dict(s) for s in self._load(self.SHARES_FILE)]
            for share in shares:
                if share.get("id") != share_id or share.get("revoked", False):
                    continue
                share["path"] = new_path
                self._write(self.SHARES_FILE, shares)
                return True
        return False

    def _repoint_shares(self, matches, rewrite) -> int:
        """Re-point every active share whose path `matches(path)`, rewriting it via
        `rewrite(path)`. Returns the count updated (single atomic write). Shared by
        the file-move and folder-move repointers below."""
        count = 0
        with self._rmw(self.SHARES_FILE):
            shares = [dict(s) for s in self._load(self.SHARES_FILE)]
            for share in shares:
                path = share.get("path") or ""
                if share.get("revoked", False) or not matches(path):
                    continue
                share["path"] = rewrite(path)
                count += 1
            if count:
                self._write(self.SHARES_FILE, shares)
        return count

    def repoint_shares_by_path(self, old_path: str, new_path: str) -> int:
        """Re-point active shares targeting exactly `old_path` to `new_path` (called
        when a document is moved/renamed in-app, so its links never break)."""
        return self._repoint_shares(lambda p: p == old_path, lambda p: new_path)

    def repoint_shares_under(self, old_dir: str, new_dir: str) -> int:
        """Re-point active shares under a moved folder: a target `old_dir/<rest>`
        becomes `new_dir/<rest>` (called when a folder is renamed in-app)."""
        old_prefix = old_dir.rstrip("/") + "/"
        new_prefix = new_dir.rstrip("/") + "/"
        return self._repoint_shares(
            lambda p: p.startswith(old_prefix),
            lambda p: new_prefix + p[len(old_prefix):])

    # ── per-document ACL + groups ─────────────────────────────────────────────
    # acl.json is a DICT keyed by content-relative path (file OR folder, the
    # folder without extension). Value = {owner, grants:[{principal, level, at,
    # expires_at?}]}. Same lock/atomic-write/fail-CLOSED machinery as the rest:
    # a corrupted acl.json raises (server maps it to 503), never reads as empty.

    def get_acl(self, path: str):
        """ACL entry {owner?, grants[]} for an exact path key, or None (copy)."""
        with self._locks[self.ACL_FILE]:
            entry = self._load(self.ACL_FILE, dict).get(path)
            return dict(entry) if entry else None

    def set_owner(self, path: str, principal: str) -> None:
        """Set/replace the owner of `path` (creates the entry, keeps grants)."""
        with self._rmw(self.ACL_FILE):
            acl = dict(self._load(self.ACL_FILE, dict))
            entry = dict(acl.get(path) or {})
            entry["owner"] = principal
            entry.setdefault("grants", [])
            acl[path] = entry
            self._write(self.ACL_FILE, acl)

    def grant(self, path: str, principal: str, level: str, *,
              expires_at: int = 0, by: str = None) -> None:
        """Grant (or upgrade) `principal` to `level` on `path`. One grant per
        principal: an existing grant for the same principal is replaced. `expires_at`
        (epoch) time-limits it; `by` records who granted it (audit + "shared by")."""
        with self._rmw(self.ACL_FILE):
            acl = dict(self._load(self.ACL_FILE, dict))
            entry = dict(acl.get(path) or {})
            grants = [dict(g) for g in entry.get("grants", [])
                      if g.get("principal") != principal]
            record = {"principal": principal, "level": level, "at": int(time.time())}
            if expires_at:
                record["expires_at"] = int(expires_at)
            if by:
                record["granted_by"] = by
            grants.append(record)
            entry["grants"] = grants
            acl[path] = entry
            self._write(self.ACL_FILE, acl)

    def revoke_grant(self, path: str, principal: str) -> bool:
        """Remove `principal`'s grant on `path`. False if there was none."""
        with self._rmw(self.ACL_FILE):
            acl = dict(self._load(self.ACL_FILE, dict))
            entry = acl.get(path)
            if not entry:
                return False
            entry = dict(entry)
            before = entry.get("grants", [])
            after = [g for g in before if g.get("principal") != principal]
            if len(after) == len(before):
                return False
            entry["grants"] = after
            acl[path] = entry
            self._write(self.ACL_FILE, acl)
            return True

    def list_grants(self, path: str) -> list:
        """The grants list of `path` ([] if no entry)."""
        with self._locks[self.ACL_FILE]:
            entry = self._load(self.ACL_FILE, dict).get(path) or {}
            return [dict(g) for g in entry.get("grants", [])]

    def list_docs_shared_with(self, principals) -> list:
        """Docs where one of `principals` (a viewer's user:/group: set) holds a live
        GRANT — the "shared with me" view, so a member can discover what was shared
        with them. Excludes docs the viewer OWNS and expired grants. Returns
        [{path, level, granted_by, expires_at}] (best grant per doc), path-sorted."""
        principals = set(principals or ())
        now = int(time.time())
        with self._locks[self.ACL_FILE]:
            acl = dict(self._load(self.ACL_FILE, dict))
        out = []
        for path, entry in acl.items():
            if entry.get("owner") in principals:
                continue  # the viewer owns it — not "shared WITH" them
            g = best_grant(entry.get("grants", []), principals, now)
            if g:
                exp = g.get("expires_at") or 0
                out.append({"path": path, "level": g.get("level", "view"),
                            "granted_by": g.get("granted_by"),
                            "expires_at": exp or None})
        out.sort(key=lambda d: d["path"])
        return out

    def delete_acl(self, path: str) -> bool:
        """Drop the whole ACL entry of `path`. False if there was none. A private entry
        goes to the trail first: the history of that doc stays as private as it was."""
        entry = self.get_acl(path)
        if entry and entry.get("owner"):
            self._trail({"from": path, "entry": entry})
        with self._rmw(self.ACL_FILE):
            acl = dict(self._load(self.ACL_FILE, dict))
            if path not in acl:
                return False
            del acl[path]
            self._write(self.ACL_FILE, acl)
            return True

    def set_creator(self, path: str, principal: str) -> None:
        """Stamp who created `path` (distinct from `owner`, set once at creation).
        A commons doc keeps NO owner but remembers its creator, so on the commons
        the creator — not the admin — manages its sharing. Idempotent: never
        overwrites an existing creator (survives edits/moves)."""
        with self._rmw(self.ACL_FILE):
            acl = dict(self._load(self.ACL_FILE, dict))
            entry = dict(acl.get(path) or {})
            if entry.get("creator"):
                return
            entry["creator"] = principal
            entry.setdefault("grants", [])
            acl[path] = entry
            self._write(self.ACL_FILE, acl)

    def make_commons(self, path: str) -> None:
        """Return `path` to the commons: drop `owner` and all grants, but KEEP the
        `creator` (so its creator keeps managing it). Drops the entry entirely only
        when there was no creator to remember."""
        with self._rmw(self.ACL_FILE):
            acl = dict(self._load(self.ACL_FILE, dict))
            entry = acl.get(path)
            if not entry:
                return
            creator = entry.get("creator")
            if creator:
                acl[path] = {"creator": creator, "grants": []}
            else:
                del acl[path]
            self._write(self.ACL_FILE, acl)

    def repoint_acl_by_path(self, old_path: str, new_path: str) -> bool:
        """Move a doc's ACL entry when it is renamed/moved in-app, so its sharing
        travels with it (mirror of repoint_shares_by_path). False if no entry."""
        self.trail_move(old_path, new_path)
        with self._rmw(self.ACL_FILE):
            acl = dict(self._load(self.ACL_FILE, dict))
            if old_path not in acl:
                return False
            acl[new_path] = acl.pop(old_path)
            self._write(self.ACL_FILE, acl)
            return True

    def acl_trail(self) -> list:
        """Where rights went, oldest first: a doc or folder moved ({from, to}) or a private
        doc deleted for good ({from, entry}: the rights it had), each with `before`, the
        mind's commit just before. The old path's history keeps answering to them."""
        with self._locks[self.TRAIL_FILE]:
            return self._load(self.TRAIL_FILE)

    def trail_move(self, old_path: str, new_path: str) -> None:
        """Record that `old_path` (a doc or a folder) now lives at `new_path`. Written
        before the ACL moves, so the old path's history is never left without it."""
        self._trail({"from": old_path, "to": new_path})

    def _trail(self, step: dict) -> None:
        step["before"] = self._head()
        with self._rmw(self.TRAIL_FILE):
            self._write(self.TRAIL_FILE, self._load(self.TRAIL_FILE) + [step])

    def _rewrite_trail_rights(self, change) -> None:
        """Apply `change(entry) -> entry` to the rights each deleted doc kept in the trail."""
        with self._rmw(self.TRAIL_FILE):
            trail = self._load(self.TRAIL_FILE)
            new = [{**s, "entry": change(s["entry"])} if "entry" in s else s for s in trail]
            if new != trail:
                self._write(self.TRAIL_FILE, new)

    def repoint_acl_under(self, old_dir: str, new_dir: str) -> int:
        """Move every ACL entry under a renamed folder (the folder key itself +
        each descendant). Returns the count moved (single atomic write)."""
        old = old_dir.strip("/")
        new = new_dir.strip("/")
        old_prefix = old + "/"
        new_prefix = new + "/"
        with self._rmw(self.ACL_FILE):
            acl = dict(self._load(self.ACL_FILE, dict))
            moved = {}
            for path in list(acl):
                if path == old:
                    moved[new] = acl.pop(path)
                elif path.startswith(old_prefix):
                    moved[new_prefix + path[len(old_prefix):]] = acl.pop(path)
            if moved:
                acl.update(moved)
                self._write(self.ACL_FILE, acl)
            return len(moved)

    def copy_acl_under(self, old_dir: str, new_dir: str) -> int:
        """Copy (NOT move) every ACL entry under `old_dir` to the matching key under
        `new_dir`, keeping the originals. Used to place the destination ACL BEFORE a
        folder is renamed on disk, so no doc is ever reachable at its new path
        without its ACL (which would read as commons — a transient leak). Pair with
        drop_acl_under AFTER the rename. Overwrites any dest key. Returns count."""
        old = old_dir.strip("/")
        new = new_dir.strip("/")
        old_prefix = old + "/"
        new_prefix = new + "/"
        with self._rmw(self.ACL_FILE):
            acl = dict(self._load(self.ACL_FILE, dict))
            added = {}
            for path, entry in acl.items():
                if path == old:
                    added[new] = dict(entry)
                elif path.startswith(old_prefix):
                    added[new_prefix + path[len(old_prefix):]] = dict(entry)
            if added:
                acl.update(added)
                self._write(self.ACL_FILE, acl)
            return len(added)

    def drop_acl_under(self, old_dir: str) -> int:
        """Remove every ACL entry under `old_dir` (the folder key + descendants) —
        the now-stale source keys left in place by copy_acl_under after a folder
        rename. Returns the number removed."""
        old = old_dir.strip("/")
        old_prefix = old + "/"
        with self._rmw(self.ACL_FILE):
            acl = dict(self._load(self.ACL_FILE, dict))
            stale = [p for p in acl if p == old or p.startswith(old_prefix)]
            for p in stale:
                del acl[p]
            if stale:
                self._write(self.ACL_FILE, acl)
            return len(stale)

    def reassign_principal(self, old_principal: str, new_principal: str) -> int:
        """Transfer every ``owner`` AND ``creator`` reference from ``old_principal``
        to ``new_principal`` across all ACL entries. Used when a user is deleted:
        their owned/created docs go to a surviving admin instead of either falling
        to the commons (which would EXPOSE a private doc) or stranding under a ghost
        owner that no one — not even an admin — can manage. Returns entries changed."""
        def swap(entry):
            return {**entry, **{key: new_principal for key in ("owner", "creator")
                                if entry.get(key) == old_principal}}

        self._rewrite_trail_rights(swap)
        with self._rmw(self.ACL_FILE):
            acl = dict(self._load(self.ACL_FILE, dict))
            changed = 0
            for path, entry in list(acl.items()):
                e = swap(entry)
                if e != entry:
                    acl[path] = e
                    changed += 1
            if changed:
                self._write(self.ACL_FILE, acl)
            return changed

    def purge_grants_for_principal(self, principal: str) -> int:
        """Remove every grant to ``principal`` across all ACL entries, dropping any
        entry left with no owner, creator or grant. Used when a user or group is
        deleted so re-creating the same email / group name can't silently inherit
        the old grants (privilege resurrection). Returns entries changed."""
        self._rewrite_trail_rights(lambda entry: {
            **entry, "grants": [g for g in entry.get("grants", []) if g.get("principal") != principal]})
        with self._rmw(self.ACL_FILE):
            acl = dict(self._load(self.ACL_FILE, dict))
            changed = 0
            for path, entry in list(acl.items()):
                grants = entry.get("grants", [])
                kept = [g for g in grants if g.get("principal") != principal]
                if len(kept) == len(grants):
                    continue
                e = dict(entry)
                e["grants"] = kept
                if not e.get("owner") and not e.get("creator") and not kept:
                    del acl[path]
                else:
                    acl[path] = e
                changed += 1
            if changed:
                self._write(self.ACL_FILE, acl)
            return changed

    def audit_registry(self, content_root) -> dict:
        """Scan the ACL + share registries for orphaned/stale entries — the admin
        'doctor' (`atlas doctor`). Pure detection; feed the result to
        repair_registry for the safe fixes. ``content_root`` is passed in (the store
        owns only .atlas, not content). Detects: an ACL key or active share whose
        target no longer exists on disk, and owner/creator/grant principals that
        reference a deleted user or group."""
        from pathlib import Path
        root = Path(content_root)
        user_principals = {"user:" + (u.get("email") or "")
                           for u in self.list_users() if u.get("email")}
        group_principals = {"group:" + g for g in self.list_groups()}
        known = user_principals | group_principals | {"*"}
        issues = {"acl_no_file": [], "bad_owner": [], "bad_creator": [],
                  "bad_grant": [], "share_no_file": []}
        with self._locks[self.ACL_FILE]:
            acl = dict(self._load(self.ACL_FILE, dict))
        for path, entry in acl.items():
            if not (root / path).exists():
                issues["acl_no_file"].append(path)
            owner = entry.get("owner")
            if owner and owner not in user_principals:
                issues["bad_owner"].append({"path": path, "owner": owner})
            creator = entry.get("creator")
            if creator and creator not in user_principals:
                issues["bad_creator"].append({"path": path, "creator": creator})
            for g in entry.get("grants", []):
                pr = g.get("principal") or ""
                if pr and not pr.startswith("anon:") and pr not in known:
                    issues["bad_grant"].append({"path": path, "principal": pr})
        with self._locks[self.SHARES_FILE]:
            shares = [dict(s) for s in self._load(self.SHARES_FILE)]
        for s in shares:
            if not s.get("revoked") and s.get("path") \
                    and not (root / s["path"]).exists():
                issues["share_no_file"].append(s["path"])
        return issues

    def repair_registry(self, report: dict) -> dict:
        """Apply the SAFE repairs from an audit_registry report: drop ACL entries
        whose file is gone, revoke shares whose file is gone, purge grants to a
        deleted principal. Stale owner/creator references are deliberately NOT
        touched — auto-clearing an owner drops the doc to the commons (an exposure);
        they are reported for an admin to reassign. Returns the counts applied."""
        acl_dropped = grants_purged = shares_revoked = 0
        for path in report.get("acl_no_file", []):
            # Never auto-delete an entry that still names an owner/creator: the file
            # may come back (git restore, out-of-band move) and we'd have lost the
            # privacy info irreversibly. Drop only pure-grant/empty orphans; owned
            # ones are reported for an admin to reassign or delete deliberately.
            entry = self.get_acl(path) or {}
            if entry.get("owner") or entry.get("creator"):
                continue
            if self.delete_acl(path):
                acl_dropped += 1
        for path in set(report.get("share_no_file", [])):
            shares_revoked += self.delete_shares_for_path(path)
        for item in report.get("bad_grant", []):
            if self.revoke_grant(item["path"], item["principal"]):
                grants_purged += 1
        return {"acl_dropped": acl_dropped, "shares_revoked": shares_revoked,
                "grants_purged": grants_purged}

    # groups.json: {name: [emails]} — a principal `group:<name>` resolves to its
    # member emails at evaluation time (a user inherits all its groups' grants).

    def groups_for_email(self, email: str) -> list:
        """Names of the groups `email` belongs to ([] if none). CASE-INSENSITIVE:
        both the query and the stored memberships are compared lowercased, so a
        group grant resolves whatever case a member typed at login (user emails are
        lowercased the same way) — and legacy mixed-case memberships still match."""
        if not email:
            return []
        email = email.strip().lower()
        with self._locks[self.GROUPS_FILE]:
            groups = self._load(self.GROUPS_FILE, dict)
            return [name for name, members in groups.items()
                    if isinstance(members, list)
                    and email in [m.strip().lower() for m in members
                                  if isinstance(m, str)]]

    def set_group(self, name: str, emails) -> None:
        """Create/replace a group's membership (lowercased + deduped, order kept).
        Emails are normalized to lowercase so a grant resolves regardless of the
        case typed — mirrors the user-email normalization at account creation."""
        with self._rmw(self.GROUPS_FILE):
            groups = dict(self._load(self.GROUPS_FILE, dict))
            groups[name] = list(dict.fromkeys(
                e.strip().lower() for e in emails if e and e.strip()))
            self._write(self.GROUPS_FILE, groups)

    def get_group(self, name: str):
        with self._locks[self.GROUPS_FILE]:
            members = self._load(self.GROUPS_FILE, dict).get(name)
            return list(members) if isinstance(members, list) else None

    def list_groups(self) -> dict:
        with self._locks[self.GROUPS_FILE]:
            return {name: list(members)
                    for name, members in self._load(self.GROUPS_FILE, dict).items()
                    if isinstance(members, list)}

    def delete_group(self, name: str) -> bool:
        with self._rmw(self.GROUPS_FILE):
            groups = dict(self._load(self.GROUPS_FILE, dict))
            if name not in groups:
                return False
            del groups[name]
            self._write(self.GROUPS_FILE, groups)
        # Purge dangling group:<name> grants so a recreated same-name group can't
        # inherit them (silent re-activation).
        self.purge_grants_for_principal("group:" + name)
        return True

    # ── per-member todos (private, not git) ─────────────────────────────
    # todos.json is a DICT keyed by account email; each value is that member's
    # list of {text, done, cat}. Same lock/atomic-write/fail-CLOSED machinery.

    def load_user_todos(self, email: str):
        """The member's todo list (copy), or None if they have no entry yet (lets
        the caller distinguish "never had todos" from "cleared their list")."""
        with self._locks[self.TODOS_FILE]:
            data = self._load(self.TODOS_FILE, dict)
            return [dict(t) for t in data[email]] if email in data else None

    def save_user_todos(self, email: str, items) -> None:
        """Replace the member's whole todo list (private to that account)."""
        with self._rmw(self.TODOS_FILE):
            data = dict(self._load(self.TODOS_FILE, dict))
            data[email] = [dict(t) for t in items]
            self._write(self.TODOS_FILE, data)

    # ── instance settings (the viewer's appearance) ──────────────────────
    # settings.json is a DICT. "appearance" holds what an admin picked for every account: the
    # accent ("brand", #rrggbb; absent = Atlas gold) and whether the site prefix and the tagline show.

    def get_appearance(self) -> dict:
        with self._locks[self.SETTINGS_FILE]:
            return dict(self._load(self.SETTINGS_FILE, dict).get("appearance") or {})

    def set_appearance(self, fields: dict) -> dict:
        """Merge `fields` into the appearance; a None value drops the field (back to the
        default). Returns the appearance as stored."""
        with self._rmw(self.SETTINGS_FILE):
            data = dict(self._load(self.SETTINGS_FILE, dict))
            appearance = dict(data.get("appearance") or {})
            for key, value in fields.items():
                if value is None:
                    appearance.pop(key, None)
                else:
                    appearance[key] = value
            data["appearance"] = appearance
            self._write(self.SETTINGS_FILE, data)
            return dict(appearance)

    # ── Atlas nodes (hive) ─────────────────────────────────────────────
    def create_node(self, name: str, path: str, token: str) -> dict:
        """Publish a node: the folder/file `path` (relative to content/) becomes
        readable read-only via `token` (stored as SHA256). Upsert by name:
        re-publishing an existing name regenerates the token (revokes the old one)."""
        record = {"name": name, "path": path.strip("/"),
                  "token_sha256": hash_api_token(token),
                  "created_at": int(time.time()), "revoked": False}
        with self._rmw(self.NODES_FILE):
            nodes = [dict(n) for n in self._load(self.NODES_FILE)
                     if n.get("name") != name]
            nodes.append(record)
            self._write(self.NODES_FILE, nodes)
        return {"name": name, "path": record["path"]}

    def list_nodes(self) -> list:
        with self._locks[self.NODES_FILE]:
            return [{"name": n.get("name"), "path": n.get("path"),
                     "created_at": n.get("created_at", 0),
                     "revoked": n.get("revoked", False)}
                    for n in self._load(self.NODES_FILE)]

    def find_node_by_token(self, token: str):
        """Node {name, path} matching the token (not revoked), or None."""
        token_sha256 = hash_api_token(token)
        with self._locks[self.NODES_FILE]:
            for n in self._load(self.NODES_FILE):
                if n.get("revoked"):
                    continue
                if hmac.compare_digest(n.get("token_sha256", ""), token_sha256):
                    return {"name": n.get("name"), "path": n.get("path", "")}
        return None

    def revoke_node(self, name: str) -> bool:
        with self._rmw(self.NODES_FILE):
            nodes = [dict(n) for n in self._load(self.NODES_FILE)]
            for n in nodes:
                if n.get("name") == name and not n.get("revoked"):
                    n["revoked"] = True
                    n["revoked_at"] = int(time.time())
                    self._write(self.NODES_FILE, nodes)
                    return True
        return False

    # ── Subscriptions to remote nodes (hive) ───────────────────────────
    def add_remote(self, record: dict) -> dict:
        """Register a subscription to a remote node (upsert by local name).

        The token is stored IN CLEARTEXT: we're the client, it must be sent back to
        the issuer on every sync (.atlas is gitignored → secret at rest)."""
        name = record["name"]
        clean = {
            "name": name,
            "url": record.get("url", ""),
            "path": record.get("path", ""),
            "token": record.get("token", ""),
            "added_at": int(time.time()),
            "last_sync_at": 0,
            "last_manifest_hash": "",
            "last_error": "",
        }
        with self._rmw(self.REMOTES_FILE):
            remotes = [dict(r) for r in self._load(self.REMOTES_FILE)
                       if r.get("name") != name]
            remotes.append(clean)
            self._write(self.REMOTES_FILE, remotes)
        return _remote_public(clean)

    def list_remotes(self, include_token: bool = False) -> list:
        with self._locks[self.REMOTES_FILE]:
            remotes = [dict(r) for r in self._load(self.REMOTES_FILE)]
        return remotes if include_token else [_remote_public(r) for r in remotes]

    def get_remote(self, name: str):
        with self._locks[self.REMOTES_FILE]:
            for r in self._load(self.REMOTES_FILE):
                if r.get("name") == name:
                    return dict(r)
        return None

    def remove_remote(self, name: str) -> bool:
        with self._rmw(self.REMOTES_FILE):
            remotes = [dict(r) for r in self._load(self.REMOTES_FILE)]
            kept = [r for r in remotes if r.get("name") != name]
            if len(kept) == len(remotes):
                return False
            self._write(self.REMOTES_FILE, kept)
        return True

    def update_remote_status(self, name: str, fields: dict) -> None:
        allowed = ("last_sync_at", "last_manifest_hash", "last_error")
        with self._rmw(self.REMOTES_FILE):
            remotes = [dict(r) for r in self._load(self.REMOTES_FILE)]
            for r in remotes:
                if r.get("name") == name:
                    for key in allowed:
                        if key in fields:
                            r[key] = fields[key]
                    self._write(self.REMOTES_FILE, remotes)
                    return
