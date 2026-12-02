"""The HTTP request Handler: plumbing (cookies, sessions, CSRF, gzip, static serve)
plus the auth guard methods the router calls. Route bodies live in server/routes/*.py;
this class only carries the request machinery + guards + the do_<VERB> dispatchers.
Module-level helpers and config are reached through the `server` facade (`_s`)."""
from http.server import SimpleHTTPRequestHandler
import server as _s
from server.app import router, routes_table
from server.render import share_page
import gzip
import html
import ipaddress
import json
import os
import posixpath
import re
import secrets
import sys


def _local_host_allowed(host: str) -> bool:
    """A local-mode instance answers to loopback names and IP literals only. DNS
    rebinding (a site whose name resolves to 127.0.0.1) needs a domain name, and a
    request without Host is no browser's."""
    if not host:
        return True
    name = host[1:].split("]", 1)[0] if host.startswith("[") else host.rsplit(":", 1)[0]
    name = name.lower().rstrip(".")
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def _loopback(host: str) -> bool:
    return host.rsplit(":", 1)[0] in ("localhost", "127.0.0.1", "[::1]")


# The body types a cross-site <form> can send without a CORS preflight: refused for uploads.
_FORM_TYPES = ("", "application/x-www-form-urlencoded", "multipart/form-data", "text/plain")

# The viewer's own files served at the root (the PWA's icons and worker).
_WEB_FILES = ("/icon.svg", "/icon-192.png", "/icon-512.png", "/apple-touch-icon.png",
              "/favicon.ico", "/sw.js")

# The content files a browser runs as a page when opened on their own, and their sandbox.
_CONTENT_SANDBOX = {
    ".html": "sandbox allow-scripts", ".htm": "sandbox allow-scripts",
    ".xhtml": "sandbox allow-scripts", ".svg": "sandbox", ".xml": "sandbox",
}
# The viewer shell's policy: its own scripts only (the nonce marks its inline ones), no
# plugin, no <base>, forms and frames on this site. Styles stay open: the shell and the
# notes carry inline ones.
# img-src: a picture loads by itself when a note opens, so one from elsewhere could carry out what
# an agent read in its URL (EchoLeak). The viewer turns it into a link to open by hand.
_SHELL_CSP = ("script-src 'self' 'nonce-{nonce}'; object-src 'none'; base-uri 'none'; "
              "form-action 'self'; frame-src 'self'; frame-ancestors 'self'; img-src 'self' data: blob:; "
              "media-src 'self' data: blob:")
# The types a browser shows without running anything; every other one is sandboxed too
# (an .xsl, an .rdf… can carry a script the host's mime table lets run).
_INERT_TYPES = ("image/", "audio/", "video/", "font/", "application/pdf", "application/json",
                "text/plain", "text/csv", "text/markdown")


def _without_base(path):
    """A request path with the base path taken off ("/notes/api/me" -> "/api/me"); left as it
    came when a proxy already took it off."""
    base = _s.CONFIG.base_path
    if base and (path == base or path.startswith((base + "/", base + "?"))):
        return path[len(base):] or "/"
    return path


class Handler(SimpleHTTPRequestHandler):
    _body_ahead = None  # a write route's body, read before the lock (router._write)
    # Explicit MIME types for /vendor/: the system mimetypes table can miss
    # woff2 on some distros, and the browser then rejects mistyped fonts/CSS.
    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".woff2": "font/woff2",
    }

    def __init__(self, *args, **kwargs):
        # Static handler serves content/ (.md); dist/ indices are intercepted
        # before it, PWA assets (web/) redirected by translate_path below.
        super().__init__(*args, directory=str(_s.CONFIG.content_root), **kwargs)

    def parse_request(self):
        """Every verb passes here first. Local mode has no login, so a page on
        another site must not reach it through a name resolving to 127.0.0.1."""
        if not super().parse_request():
            return False
        if self._came_in_clear():
            # Online, Atlas is https only (Secure cookies, HSTS): over http a sign-in loops on
            # the login page. A link in the host's admin (alwaysdata) opens the http address.
            self.send_response(308)
            public = _s.CONFIG.public_url or ""
            origin = public if public.startswith("https://") else "https://" + self.headers["Host"]
            super().send_header("Location", origin + self.path)
            super().send_header("Content-Length", "0")
            self.end_headers()
            return False
        base = _s.CONFIG.base_path
        if base and self.path.split("?", 1)[0] == base:
            # The page's relative links need it to end with a slash.
            self.send_response(308)
            super().send_header("Location", base + "/" + self.path[len(base):])
            super().send_header("Content-Length", "0")
            self.end_headers()
            return False
        self.path = _without_base(self.path)
        if not _s.CONFIG.auth_enabled and not _local_host_allowed(self.headers.get("Host", "")):
            self.send_error(421, "Misdirected Request",
                            "Local mode answers to localhost or an IP address only.")
            return False
        return True

    def _came_in_clear(self) -> bool:
        """Whether the proxy in front says this request reached it over plain http."""
        host = self.headers.get("Host", "")
        if not _s.CONFIG.auth_enabled or _s.CONFIG.dev_mode or not host or _loopback(host):
            return False
        proto = self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        if proto:
            return proto == "http"
        # alwaysdata's proxy marks https requests only (measured, unlike its doc): through it,
        # no mark is plain http. Another proxy without the header proves nothing.
        return "alproxy" in self.headers.get("Via", "")

    def send_header(self, keyword, value):
        """A local redirect, and a cookie's scope, carry the base path (the routes write
        paths as if Atlas sat at the root of its address)."""
        base = _s.CONFIG.base_path
        if base and keyword == "Location" and value.startswith("/") and not value.startswith("//"):
            value = base + value
        elif base and keyword == "Set-Cookie":
            value = value.replace("; Path=/;", f"; Path={base};", 1)
        super().send_header(keyword, value)

    def list_directory(self, path):
        """No autoindex: a folder listing would name the private docs in it."""
        self.send_error(404)

    def translate_path(self, path):
        clean = path.split("?", 1)[0].split("#", 1)[0]
        if clean == "/manifest.json":
            # PWA manifest is generated by build.py into dist/, not static in web/.
            return str(_s.CONFIG.dist_dir / "manifest.json")
        if clean in _WEB_FILES:
            return str(_s.CONFIG.web_dir / clean.lstrip("/"))
        if clean.startswith("/vendor/"):
            # Open prefix → anti-traversal: after normpath a path escaping
            # /vendor/ (/vendor/../src/server.py) no longer starts with it → 404.
            from urllib.parse import unquote as _unquote
            normalized = posixpath.normpath(_unquote(clean))
            if normalized.startswith("/vendor/"):
                target = _s.CONFIG.web_dir / normalized.lstrip("/")
                if target.is_dir():
                    # Refuse directories: a trailing slash would otherwise render
                    # an HTML autoindex. Only FILES are served under /vendor/.
                    return str(_s.CONFIG.web_dir / "vendor" / "__refused__")
                return str(target)
            return str(_s.CONFIG.web_dir / "vendor" / "__refused__")
        return super().translate_path(path)

    def end_headers(self):
        # Security headers on ALL responses, centralized here. `no-referrer`
        # prevents a /share link token leaking via Referer to an external link
        # clicked from the doc. HSTS only in cloud (HTTPS).
        self.send_header("X-Content-Type-Options", "nosniff")
        # SAMEORIGIN (not DENY): the viewer renders .html docs in a same-origin
        # iframe (standalone deck/dashboard) which DENY would break; SAMEORIGIN
        # still blocks third-party clickjacking. Iframe stays sandbox=allow-scripts.
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        sandbox = getattr(self, "_content_sandbox", None)
        if sandbox:
            self.send_header("Content-Security-Policy", sandbox)
        if _s.CONFIG.auth_enabled:
            self.send_header("Strict-Transport-Security",
                             "max-age=63072000; includeSubDomains")
        super().end_headers()

    # ── auth ─────────────────────────────────────────────────────────────────

    def _session(self):
        """Returns {'email','role'} or None. In local mode, fakes an admin session."""
        if not _s.CONFIG.auth_enabled:
            return {"email": "local", "role": "admin"}
        cookie_header = self.headers.get("Cookie", "")
        for part in cookie_header.split(";"):
            part = part.strip()
            if part.startswith(_s.COOKIE_NAME + "="):
                return _s.verify_token(part[len(_s.COOKIE_NAME) + 1:])
        return None

    def _viewer_ctx(self):
        """Per-request ACL context (model B). No session (local mode / no-auth) →
        superuser bypass (single operator on their own machine). A logged-in
        account (admin or viewer) → subject to the per-document ACL; the admin
        additionally curates the commons but does NOT see another user's private
        doc. The 'api' role never reaches here (no cookie session)."""
        sess = self._session()
        # Local mode (auth disabled) = single operator on their own machine →
        # superuser, regardless of the simulated admin session.
        if not _s.CONFIG.auth_enabled:
            return _s.ViewerCtx(set(), True, None, superuser=True)
        # Cloud + no session → anonymous, NOT superuser (fail closed). Content
        # routes are AUTH-guarded so this is defensive, but it must never grant a
        # full bypass to an unauthenticated caller.
        if not sess:
            return _s.viewer_ctx(None)
        return _s.viewer_ctx(sess)

    def _serve_index_filtered(self, rel):
        """Serve _backlinks.json / _notes-index.json with docs the current viewer
        can't read REMOVED (else the Mind/backlinks leak their names). Admin (no
        restriction) → fast static gzip path."""
        ctx = self._viewer_ctx()
        if ctx.superuser:
            self._serve_static_gzip(rel, "application/json; charset=utf-8")
            return
        try:
            data = json.loads((_s.CONFIG.dist_dir / rel).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.send_error(404)
            return
        if isinstance(data, list):  # _tasks-index.json: [{path, line, text, done}]
            self._send_json(200, [
                it for it in data
                if isinstance(it, dict) and _s.can_read(it.get("path", ""), ctx)])
            return
        out = {}
        for path, val in data.items():
            if not _s.can_read(path, ctx):
                continue
            if isinstance(val, dict):  # _backlinks.json: {path: {in:[...], out:[...]}}
                val = {k: ([x for x in v if _s.can_read(x, ctx)]
                           if isinstance(v, list) else v)
                       for k, v in val.items()}
            out[path] = val
        self._send_json(200, out)

    def _is_authed(self):
        return self._session() is not None

    def _is_admin(self):
        sess = self._session()
        return sess is not None and sess.get("role") == "admin"

    def _require_auth_or_redirect(self):
        if self._is_authed():
            return True
        self.send_response(303)
        self.send_header("Location", "/login")
        self.end_headers()
        return False

    def _require_auth_or_401(self):
        if self._is_authed():
            return True
        self._send_json(401, {"error": "unauthorized"})
        return False

    def _require_admin_or_403(self):
        if not self._is_authed():
            self._send_json(401, {"error": "unauthorized"})
            return False
        if not self._is_admin():
            self._send_json(403, {"error": "forbidden"})
            return False
        return True

    def _request_origin_host(self):
        """Host of the request's origin (Origin, else Referer), or None if
        neither header is present. Used for the same-origin CSRF check."""
        from urllib.parse import urlsplit
        for header in ("Origin", "Referer"):
            value = self.headers.get(header)
            if value:
                # Origin "null" (sandbox/file://): no usable host → cross-origin.
                if value == "null":
                    return ""
                return urlsplit(value).netloc
        return None

    def _check_csrf_base_or_403(self, upload=False):
        """Base CSRF defense (JSON Content-Type + same-origin). Defense-in-depth
        AND the only defense enforceable BEFORE a session exists (first-admin
        setup, otherwise protected by the constant-time setup-token) — or in
        local mode, which has no session at all: there it is what keeps a page
        on another site from writing through the visitor's browser. An `upload`
        takes any body type a cross-site <form> cannot send."""
        ctype = self.headers.get("Content-Type", "")
        content_length = int(self.headers.get("Content-Length") or 0)
        # Content-Type is only enforceable with a BODY: a bodyless mutating
        # request (DELETE /api/share/<id>, user delete) legitimately has none —
        # its CSRF defense then rests on same-origin + the X-CSRF-Token below.
        # Without this nuance every bodyless DELETE 415'd (share revoke broken).
        mime = ctype.split(";", 1)[0].strip().lower()
        refused = (mime in _FORM_TYPES) if upload else ("application/json" not in ctype.lower())
        if content_length > 0 and refused:
            self._send_json(415, {"error": "Content-Type must be application/json"})
            return False
        origin_host = self._request_origin_host()
        if origin_host is not None and origin_host != self.headers.get("Host", ""):
            self._send_json(403, {"error": "cross-origin request refused"})
            return False
        return True

    def _check_csrf_or_403(self, upload=False):
        """Full CSRF defense for authenticated mutating requests, in order:
          1. application/json Content-Type required — a cross-site <form> can't
             emit it without a CORS preflight (blocked: no third-party origin).
          2. Same-origin Origin/Referer when present (else 403).
          3. Synchronizer X-CSRF-Token bound to the session, HMAC(secret,
             email|epoch): a third-party page can neither read the kb_csrf cookie
             (Same-Origin Policy) nor forge the HMAC. The strong barrier.

        Local mode (auth disabled) has no session to bind a token to: 1 and 2
        hold there, with the Host guard of parse_request."""
        if not self._check_csrf_base_or_403(upload):
            return False
        if not _s.CONFIG.auth_enabled:
            return True
        sess = self._session()
        if sess is None:
            self._send_json(401, {"error": "unauthorized"})
            return False
        epoch = _s.current_session_epoch(sess.get("email"))
        provided = self.headers.get("X-CSRF-Token", "")
        if not _s.verify_csrf_token(sess.get("email"), epoch, provided):
            self._send_json(403, {"error": "missing or invalid CSRF token"})
            return False
        return True

    def _require_api_bearer(self):
        """Verifies the Authorization: Bearer header + rate limit.

        Returns the user dict on success, or sends an error and returns None.
        Logs every successful call to stderr for audit.
        """
        sess = _s.verify_api_bearer(self.headers.get("Authorization", ""))
        if not sess:
            self._send_json(401, {"error": "invalid or missing bearer token"})
            return None
        auth = self.headers.get("Authorization", "")
        token = auth.strip().split(None, 1)[1] if " " in auth else ""
        if not _s.api_rate_limit_ok(_s._hash_api_token(token)):
            self._send_json(429, {"error": "rate limit exceeded (120/min)"})
            return None
        sys.stderr.write(f"[api] {self.command} {self.path} email={sess['email']}\n")
        sys.stderr.flush()
        return sess

    def _send_login_page(self, error=None, status=200, next_url="/"):
        error_html = f'<p class="err">{html.escape(error)}</p>' if error else ""
        body = _s.render_page("login",
            error_html=error_html,
            next=html.escape(next_url, quote=True),
            site_name=html.escape(_s.CONFIG.site_name, quote=True),
            site_prefix=html.escape(_s.CONFIG.prefix, quote=True),
            lang=html.escape(_s.CONFIG.lang, quote=True),
            login_subtitle=html.escape(_s._t("login_subtitle"), quote=True),
            email_placeholder=html.escape(_s._t("login_email_placeholder"), quote=True),
            password_placeholder=html.escape(_s._t("login_password_placeholder"), quote=True),
            submit_label=_s._t("login_submit"),
            totp_subtitle=html.escape(_s._t("login_totp_subtitle"), quote=True),
            totp_intro=html.escape(_s._t("login_totp_intro")),
            totp_placeholder=html.escape(_s._t("login_totp_placeholder"), quote=True),
            totp_submit=_s._t("login_totp_submit"),
            totp_use_recovery=_s._t("login_totp_use_recovery"),
            totp_use_app=_s._t("login_totp_use_app"),
            recovery_intro=html.escape(_s._t("login_recovery_intro")),
            recovery_placeholder=html.escape(_s._t("login_recovery_placeholder"), quote=True),
            back_label=_s._t("login_back"),
            forgot_label=_s._t("login_forgot"),
            forgot_subtitle=html.escape(_s._t("login_forgot_subtitle"), quote=True),
            forgot_intro=html.escape(_s._t("login_forgot_intro")),
            forgot_code=html.escape(_s._t("login_forgot_code"), quote=True),
            forgot_new=html.escape(_s._t("login_forgot_new"), quote=True),
            forgot_again=html.escape(_s._t("login_forgot_again"), quote=True),
            forgot_submit=_s._t("login_forgot_submit"),
            forgot_mismatch=html.escape(_s._t("login_forgot_mismatch"), quote=True),
            generic_error=html.escape(_s._t("login_generic_error"), quote=True),
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _public_url(self, suffix=""):
        """Absolute URL for `suffix`: the configured public_url when a proxy or tunnel
        rewrites Host, else from the request Host — https in real cloud, http on
        dev/local loopback. Falls back to the relative `suffix` when there's no Host."""
        suffix = _s.CONFIG.base_path + suffix
        if _s.CONFIG.public_url:
            return _s.CONFIG.public_url + suffix
        host = self.headers.get("Host", "")
        if not host:
            return suffix
        scheme = ("https" if _s.CONFIG.auth_enabled and not _s.CONFIG.dev_mode and not _loopback(host)
                  else "http")
        return f"{scheme}://{host}{suffix}"

    def _client_ip(self) -> str:
        """Real client IP behind a reverse proxy.

        If server.trusted_ip_header is configured, that header is authoritative
        — the LAST element if it carries a list: with an appending proxy (nginx
        `$proxy_add_x_forwarded_for`) only the last element is set by the trusted
        proxy; the left ones are client-supplied and forgeable (an attacker
        could rotate them to bypass the login rate limit)."""
        trusted_header = _s.CONFIG.trusted_ip_header
        if trusted_header:
            value = self.headers.get(trusted_header, "").split(",")[-1].strip()
            return value or self.client_address[0]
        # No trusted header: honor Fly-Client-IP only when actually on Fly
        # (platform-injected at the edge). We do NOT trust X-Forwarded-For here —
        # its leftmost element is client-forgeable. Self-hosters behind a proxy
        # must set server.trusted_ip_header.
        if os.environ.get("FLY_APP_NAME") or os.environ.get("FLY_ALLOC_ID"):
            fly_ip = self.headers.get("Fly-Client-IP", "").strip()
            if fly_ip:
                return fly_ip
        return self.client_address[0]

    def _session_cookie_pair(self, email: str, role: str, epoch: int):
        """The TWO Set-Cookie headers of an open session: the signed session
        cookie (HttpOnly) and the readable CSRF cookie (NOT HttpOnly, read by the
        page to set X-CSRF-Token). Same Max-Age, same Secure policy."""
        secure = "; Secure" if _s.CONFIG.auth_enabled else ""
        max_age = _s.CONFIG.session_max_age
        session_token = _s.make_token(email, role, epoch)
        csrf_token = _s.make_csrf_token(email, epoch)
        return [
            (f"{_s.COOKIE_NAME}={session_token}; Path=/; HttpOnly; "
             f"SameSite=Lax; Max-Age={max_age}{secure}"),
            # NOT HttpOnly on purpose: the page must read it to replay as a
            # header. Carries no secret (derived HMAC) and stealing it is not
            # enough — the HttpOnly session cookie is also required.
            (f"{_s.CSRF_COOKIE_NAME}={csrf_token}; Path=/; "
             f"SameSite=Lax; Max-Age={max_age}{secure}"),
        ]

    def _open_session_response(self, email: str, role: str, location: str = "/"):
        """303 to `location` (a vetted local path) with the session+CSRF cookies set."""
        epoch = _s.current_session_epoch(email)
        self.send_response(303)
        self.send_header("Location", location)
        for cookie in self._session_cookie_pair(email, role, epoch):
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def _reauthenticate(self, email: str, password: str, code: str):
        """The account again from its password (and its 2FA code when on), for what an open
        session alone must not do; a wrong one counts like a failed sign-in. The user, or
        None once the refusal is sent."""
        ip = self._client_ip()
        if not _s.login_rate_limit_ok(ip) or _s.account_lock_remaining(email) > 0:
            self._send_json(429, {"error": "locked"})
            return None
        user = _s.authenticate_user(email, password or "")
        code = (code or "").strip()
        if user and user.get("totp_enabled") and not code:
            self._send_json(401, {"error": "code_required"})
            return None
        if not user or (user.get("totp_enabled") and not self._verify_second_factor(
                user, code if code.isdigit() else "", "" if code.isdigit() else code)):
            _s.register_login_failure(email, ip)
            self._send_json(401, {"error": "bad_code" if user else "bad_password"})
            return None
        _s.reset_login_failures(email)
        return user

    def _verify_second_factor(self, user: dict, totp_code: str,
                              recovery_code: str) -> bool:
        """Validate the 2nd factor: TOTP code (constant time) OR single-use
        recovery code (consumed). The recovery code is only attempted if no TOTP
        code is provided, to avoid consuming a code by mistake."""
        if totp_code:
            step = _s.verify_totp_step(user.get("totp_secret") or "", totp_code)
            if step is None:
                return False
            # Anti-replay: refuse reusing a step already accepted (proxy-phishing
            # / shoulder-surf, a code is valid ~90s). Fail-open on a store hiccup
            # — never lock out a legitimate login over a hardening control.
            email = user.get("email") or ""
            if step <= _s.get_store().get_last_totp_step(email):
                return False
            _s.get_store().set_last_totp_step(email, step)
            return True
        if recovery_code:
            return _s.consume_recovery_code(user.get("email"), recovery_code)
        return False

    def _login_error(self, is_json: bool, message: str, status: int,
                     extra: dict = None):
        """Login error response: JSON for the SPA (with totp_required/locked
        flags), re-rendered HTML page for the form POST."""
        if is_json:
            payload = {"error": message}
            if extra:
                payload.update(extra)
            self._send_json(status, payload)
            return
        self._send_login_page(error=message, status=status)

    def _send_setup_page(self, error=None, status=200):
        error_html = f'<p class="err">{html.escape(error)}</p>' if error else ""
        body = _s.render_page("setup",
            error_html=error_html,
            site_name=html.escape(_s.CONFIG.site_name, quote=True),
            site_prefix=html.escape(_s.CONFIG.prefix, quote=True),
            lang=html.escape(_s.CONFIG.lang, quote=True),
            setup_subtitle=_s._t("setup_subtitle"),
            setup_intro=_s._t("setup_intro"),
            token_label=html.escape(_s._t("setup_token_label")),
            token_help=html.escape(_s._t("setup_token_help")),
            token_placeholder=html.escape(_s._t("setup_token_placeholder"), quote=True),
            first_name_label=html.escape(_s._t("setup_first_name_label")),
            first_name_placeholder=html.escape(_s._t("setup_first_name_placeholder"), quote=True),
            last_name_label=html.escape(_s._t("setup_last_name_label")),
            last_name_placeholder=html.escape(_s._t("setup_last_name_placeholder"), quote=True),
            email_label=html.escape(_s._t("setup_email_label")),
            email_placeholder=html.escape(_s._t("setup_email_placeholder"), quote=True),
            password_label=html.escape(_s._t("setup_password_label")),
            password_placeholder=html.escape(_s._t("setup_password_placeholder"), quote=True),
            submit_label=_s._t("setup_submit"),
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.end_headers()
        self.wfile.write(body)

    def _send_invite_page(self, email, token, error=None, status=200):
        """The invite-accept page: the invitee sets their OWN password. The
        email is display-only (bound to the invite) and the opaque token rides in a
        hidden field (already in the invitee's URL)."""
        error_html = f'<p class="err">{html.escape(error)}</p>' if error else ""
        body = _s.render_page("invite",
            error_html=error_html,
            site_name=html.escape(_s.CONFIG.site_name, quote=True),
            site_prefix=html.escape(_s.CONFIG.prefix, quote=True),
            lang=html.escape(_s.CONFIG.lang, quote=True),
            invite_token=html.escape(token, quote=True),
            invite_email=html.escape(email, quote=True),
            invite_subtitle=_s._t("invite_subtitle"),
            invite_intro=_s._t("invite_intro"),
            email_label=html.escape(_s._t("invite_email_label")),
            first_name_label=html.escape(_s._t("invite_first_name_label")),
            first_name_placeholder=html.escape(_s._t("invite_first_name_placeholder"), quote=True),
            last_name_label=html.escape(_s._t("invite_last_name_label")),
            last_name_placeholder=html.escape(_s._t("invite_last_name_placeholder"), quote=True),
            password_label=html.escape(_s._t("invite_password_label")),
            password_placeholder=html.escape(_s._t("invite_password_placeholder"), quote=True),
            submit_label=_s._t("invite_submit"),
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.end_headers()
        self.wfile.write(body)

    def _send_json_after_cookie(self, payload):
        """Sends a JSON body when the caller has already started the response
        (send_response + Set-Cookie set): we do NOT call send_response again,
        only the body headers + the body itself."""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_share_error(self, reason: str):
        statuses = {"expired": 410, "revoked": 410, "invalid": 404,
                    "unavailable": 503}
        if reason not in statuses:
            reason = "invalid"
        body = _s.render_page("share-error",
            title=_s._t(f"share_{reason}_title"),
            message=_s._t(f"share_{reason}_message"),
            hint=_s._t(f"share_{reason}_hint"),
            site_name=html.escape(_s.CONFIG.site_name, quote=True),
            lang=html.escape(_s.CONFIG.lang, quote=True),
        ).encode("utf-8")
        status = statuses[reason]
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.end_headers()
        self.wfile.write(body)

    def _serve_share(self, token):
        path, error = _s.verify_share_token(token)
        if error:
            self._send_share_error(error)
            return
        # Authorize through the unified ACL path — the verified token is an
        # anon:<token_sha256> principal that effective_level grants `view` via the
        # share adapter (store.list_shares_for_path). verify_share_token already
        # gated revoked/expired/unknown above; this is fail-closed belt-and-braces
        # on the SAME eval used everywhere else (no separate share-auth system).
        if not _s.can_read(path, _s.share_ctx(token)):
            self._send_share_error("invalid")
            return
        target = (_s.CONFIG.content_root / path).resolve()
        try:
            target.relative_to(_s.CONFIG.content_root)
        except ValueError:
            self._send_share_error("invalid")
            return
        if not target.exists() or target.suffix.lower() not in (".md", ".html"):
            self._send_share_error("invalid")
            return
        # A shared .html is a standalone page (slide deck / dashboard): served as-is
        # (noindex, no marked re-rendering — the owner's work, like a shared .md), but
        # SANDBOXED. Without this it runs top-level on the atlas origin, so its JS could
        # read kb_csrf and act as a logged-in visitor who opens the link. `sandbox
        # allow-scripts` keeps the deck's own JS working in an opaque origin (no cookie /
        # atlas-origin access) — the exact posture the in-app viewer already gives it
        # (it iframes the same .html with sandbox="allow-scripts").
        if target.suffix.lower() == ".html":
            body = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Robots-Tag", "noindex, nofollow")
            self.send_header("Content-Security-Policy", "sandbox allow-scripts")
            self.end_headers()
            self.wfile.write(body)
            return
        body = share_page.render(path, target)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("Content-Security-Policy", "img-src 'self' data: blob:; media-src 'self' data: blob:")  # as in the viewer
        self.end_headers()
        self.wfile.write(body)

    def _bump_session_epoch(self, email: str) -> int:
        """Increments the account's session epoch → invalidates ALL issued
        cookies (the user's own AND any thief's). The read-increment-write isn't
        strictly atomic, but the monotonic increment suffices: two concurrent
        bumps invalidate the old sessions either way."""
        new_epoch = _s.current_session_epoch(email) + 1
        _s.get_store().upsert_user(email, {"session_epoch": new_epoch})
        return new_epoch

    # ── JSON helpers ─────────────────────────────────────────────────────────

    def _read_body(self) -> bytes:
        """Reads the request body, bounded to MAX_BODY_BYTES. Beyond the bound:
        return b"" and close the connection to discard the unread body (avoids
        memory blow-up). Callers treat b"" as an empty/invalid body."""
        if self._body_ahead is not None:  # read by the router before a write
            body, self._body_ahead = self._body_ahead, None
            return body
        length = _s._safe_int(self.headers.get("content-length"))
        if length > _s.MAX_BODY_BYTES:
            self.close_connection = True
            return b""
        return self.rfile.read(length) if length > 0 else b""

    def _spool_body_or_4xx(self, dst, cap: int):
        """A large body (a push, a backup) into the file `dst`, never whole in memory:
        sized, or chunked as git sends a big push. Its length, or None once a 413/400
        is sent (the connection then closes on the unread rest)."""
        def copy(n):
            while n > 0:
                block = self.rfile.read(min(n, 1 << 16))
                if not block:
                    raise EOFError
                dst.write(block)
                n -= len(block)

        try:
            if "chunked" not in self.headers.get("Transfer-Encoding", "").lower():
                total = _s._safe_int(self.headers.get("Content-Length"))
                if total > cap:
                    raise OverflowError
                copy(total)
                return total
            total = 0
            while size := int(self.rfile.readline(1024).split(b";")[0].strip() or b"0", 16):
                total += size
                if total > cap:
                    raise OverflowError
                copy(size)
                self.rfile.readline(16)
            while self.rfile.readline(1024).strip():
                pass
            return total
        except OverflowError:
            self.close_connection = True
            self._send_json(413, {"error": "too_large"})
        except (EOFError, ValueError):
            self.close_connection = True
            self._send_json(400, {"error": "bad_body"})
        return None

    def _read_json(self):
        body = self._read_body()
        if not body:
            return {}
        try:
            return json.loads(body)
        except (ValueError, json.JSONDecodeError):
            return {}

    def _query(self):
        """Parsed query-string dict ({k: [v, ...]}), the read sibling of _read_json."""
        from urllib.parse import urlparse, parse_qs
        return parse_qs(urlparse(self.path).query)

    def _accepts_gzip(self):
        return "gzip" in self.headers.get("Accept-Encoding", "").lower()

    def _send_bytes(self, status, body, content_type, extra_headers=None):
        """Sends bytes with gzip compression if the client supports it and body > 1KB."""
        headers = list(extra_headers or [])
        if self._accepts_gzip() and len(body) > 1024:
            body = gzip.compress(body, compresslevel=6)
            headers.append(("Content-Encoding", "gzip"))
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8",
                         [("Cache-Control", "no-store")])

    def _serve_static_gzip(self, rel, content_type):
        """Serves a static dist/ file with gzip + ETag revalidation (304).

        SimpleHTTPRequestHandler doesn't compress; for the large prose JSON
        indices we go through _send_bytes (gzip >1KB). The ETag (mtime-size) lets
        the browser revalidate and get a 304 when nothing changed."""
        target = (_s.CONFIG.dist_dir / rel).resolve()
        try:
            target.relative_to(_s.CONFIG.dist_dir)
        except ValueError:
            self.send_error(404)
            return
        if not target.is_file():
            self.send_error(404)
            return
        st = target.stat()
        etag = f'"{int(st.st_mtime)}-{st.st_size}"'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return
        body = target.read_bytes()
        self._send_bytes(200, body, content_type,
                         [("ETag", etag), ("Cache-Control", "no-cache")])

    def _todo_index_from_path(self):
        m = re.match(r"^/api/todos/(\d+)$", self.path)
        return int(m.group(1)) if m else None

    # ── extensions ───────────────────────────────────────────────────────────

    def _dispatch_extension(self):
        """Route the request to a server extension, first matching route wins.
        Returns True if one handled it (response already sent, including 401/403
        from the role guard), else False (caller falls through). A raising
        handler doesn't kill the thread: generic 500 + stderr log."""
        path = self.path.split("?", 1)[0]
        for method, regex, handler, role in _s._CTX.extension_routes:
            if method != self.command:
                continue
            match = regex.match(path)
            if not match:
                continue
            if role == "admin" and not self._require_admin_or_403():
                return True
            if role == "auth" and not self._require_auth_or_401():
                return True
            # CSRF: a mutating POST extension route that requires a session
            # must carry the same synchronizer-token defense as the core POST
            # routes (CSRF_BASE / ADMIN_CSRF) — otherwise a third-party page could
            # drive it with the visitor's cookie. A `public` route self-protects.
            if (self.command == "POST" and role in ("auth", "admin")
                    and not self._check_csrf_or_403()):
                return True
            try:
                handler(self, match)
            except Exception as e:
                print(f"[extensions] handler error {self.command} {path}: {e}",
                      file=sys.stderr)
                try:
                    self._send_json(500, {"error": "extension error"})
                except Exception:
                    pass  # response already partially sent by the handler
            return True
        return False

    # ── verbs ────────────────────────────────────────────────────────────────

    def do_HEAD(self):
        # No HEAD pipeline: the parent's default serves file metadata straight from
        # disk, bypassing the route tables, the session guard and the per-document
        # ACL (an existence oracle on private docs). The viewer never uses HEAD.
        self.send_error(405)

    def do_GET(self):
        if router.dispatch(self, routes_table.GET_ROUTES):
            return
        # Extension routes BEFORE the session guard — role applied per route.
        if self._dispatch_extension():
            return
        # First-boot (cloud, no admin): navigable pages redirect to /setup until
        # the initial admin exists. Placed after the explicit API/Bearer/MCP/share
        # routes so it doesn't hijack those independent auth channels or /api/me.
        if _s.setup_is_open():
            self.send_response(303)
            self.send_header("Location", "/setup")
            self.end_headers()
            return
        if not self._require_auth_or_redirect():
            return
        self._serve_navigable()

    def _serve_navigable(self):
        """Static / navigable tail of do_GET (after the explicit routes,
        extension dispatch, setup redirect and session guard): dotfile/source
        ACL, per-document ACL, gzip dist indices, .html intercept, then the
        stdlib static handler."""
        rel = self.path.split("?", 1)[0].split("#", 1)[0].lstrip("/")
        # Security: the static handler serves any file under ROOT, dotfiles
        # included. Refuse dotfiles (.git/config holds the GitHub PAT) and source
        # code (*.py/*.pyc). The checks run on the very file translate_path will
        # serve, so no spelling of the URL (/a//b, %2f, a raw '#', a backslash)
        # can check one path and serve another — a real ACL bypass otherwise.
        served = os.path.relpath(self.translate_path(self.path), _s.CONFIG.content_root)
        _decoded = "" if served == "." else served.replace(os.sep, "/")
        if (_decoded.startswith("../") or _decoded == ".."
                or any(p.startswith(".") for p in _decoded.split("/"))
                or _decoded.endswith((".py", ".pyc"))):
            self.send_error(404)
            return
        # Per-document ACL (model B): a doc the viewer can't read is "not found"
        # (no-existence-oracle). The same posixpath-normalized form is checked, so
        # %2f / double-slash tricks can't slip a private doc past the gate.
        _vctx = self._viewer_ctx()
        if not _vctx.superuser and not _s.can_read(_decoded, _vctx):
            self.send_error(404)
            return
        # _backlinks.json: served gzip + ETag 304 (static handler doesn't compress).
        if rel == "_backlinks.json":
            self._serve_index_filtered(rel)
            return
        # _notes-index.json (dist/): counters for the tree's badges. Without this
        # route the static handler (content/) 404'd and the viewer fell back to {}.
        if rel == "_notes-index.json":
            self._serve_index_filtered(rel)
            return
        # _tasks-index.json — computed LIVE from current files (not the dist
        # snapshot) so ticking a checkbox reflects immediately. Filtered per-viewer.
        if rel == "_tasks-index.json":
            tasks = _s._live_tasks_index()
            ctx = self._viewer_ctx()
            if not ctx.superuser:
                tasks = [t for t in tasks if _s.can_read(t.get("path", ""), ctx)]
            self._send_json(200, tasks)
            return
        if not rel or rel.endswith("/"):
            rel = (rel + "index.html") if rel else "index.html"
        if rel.endswith(".html"):
            target = (_s.CONFIG.dist_dir / rel).resolve()
            try:
                target.relative_to(_s.CONFIG.dist_dir)
                if target.is_file():
                    # Only the shell's own scripts run: a fresh nonce on them, and a note that
                    # slips markup past the sanitizer still runs nothing.
                    nonce = secrets.token_urlsafe(16)
                    body = target.read_bytes().replace(b"__CSP_NONCE__", nonce.encode())
                    # no-store: the shell inlines the app JS, so a cached shell = stale
                    # JS; it must be revalidated every load for a deploy to land.
                    self._send_bytes(200, body, "text/html; charset=utf-8",
                                     [("Cache-Control", "no-store"),
                                      ("Content-Security-Policy", _SHELL_CSP.format(nonce=nonce))])
                    return
            except (ValueError, OSError):
                pass
        # A mind's own page or image opened on its own (the viewer's "open full screen", a
        # link) runs top-level on the atlas origin, where its script could read kb_csrf and
        # act as the visitor: sandboxed, like a shared .html (route /share) and the viewer's
        # iframe. A deck keeps its own JS; an .svg or .xml needs none.
        mime = self.guess_type(_decoded)
        self._content_sandbox = _CONTENT_SANDBOX.get(posixpath.splitext(_decoded)[1].lower()) or (
            None if mime.startswith(_INERT_TYPES) and mime != "image/svg+xml" else "sandbox")
        try:
            return super().do_GET()
        finally:
            self._content_sandbox = None

    def do_POST(self):
        if router.dispatch(self, routes_table.POST_ROUTES):
            return
        # Extension routes (POST): after native routes, before the 404. Role per
        # route, default "admin".
        if self._dispatch_extension():
            return
        self.send_response(404)
        self.end_headers()

    def do_PATCH(self):
        # Per-route guards (like do_POST): notes + share repoint keep ADMIN_CSRF,
        # todos is CSRF_BASE (a member patches its OWN list). No blanket admin.
        if router.dispatch(self, routes_table.PATCH_ROUTES):
            return
        self.send_response(404)
        self.end_headers()

    def do_DELETE(self):
        # Per-route guards (like do_POST): admin routes carry ADMIN_CSRF, content
        # routes their own Guard (/api/file is CSRF_BASE → authorized per-document
        # in docs.delete). No blanket admin, so a member can delete a doc they own.
        if router.dispatch(self, routes_table.DELETE_ROUTES):
            return
        self.send_response(404)
        self.end_headers()

    def do_PUT(self):
        # Per-route guards (like do_POST): /api/file is CSRF_BASE → authorized
        # per-document in docs.file_put (create/edit ladder). No blanket admin.
        if router.dispatch(self, routes_table.PUT_ROUTES):
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, fmt, *args):
        if _s.CONFIG.auth_enabled:
            # Mask the MCP token in the path (/mcp/<token>) so it is not written
            # in clear text in the Fly logs.
            msg = re.sub(r"/mcp/[^/\s\"?]+", "/mcp/***", fmt % args)
            sys.stderr.write("%s - %s\n" % (self.address_string(), msg))
            sys.stderr.flush()
