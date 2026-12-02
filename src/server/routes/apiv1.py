"""Public REST API v1 (bearer-token) routes: search, file read/create, tree, recent. What was
written outside the mind (a mirror, an inbox drop), or reads like instructions addressed to an
AI, carries `untrusted`, as over MCP; no text comes with hidden characters."""
import sys

import server as _s
from server.pure import injection, mcp_call, provenance
from server.pure.hive import _mind_rel


def _v1_search(handler, ctx, query):
    q = (query.get("q", [""])[0] or "").strip()
    if not q:
        handler._send_json(400, {"error": "missing query parameter 'q'"})
        return
    limit = _s.clamp_int(query.get("limit", [None])[0], 10, 1, 50)
    handler._send_json(200, mcp_call._without_hidden(
        [{**hit, **provenance.mark(hit["path"], hit.get("snippet"))} for hit in _s._api_search(q, limit, ctx)]))


def _v1_file(handler, ctx, query):
    rel = (query.get("path", [""])[0] or "").strip()
    target = _s._validate_doc_path(rel)
    if not target or not target.exists() or not _s.can_read(rel, ctx):
        handler._send_json(404, {"error": "document not found"})
        return
    text = target.read_text(encoding="utf-8")
    handler._send_json(200, {
        "path": rel,
        "name": target.name,
        "content": injection.strip_invisible(text),
        "mtime": int(target.stat().st_mtime),
        "words": len(text.split()),
        **provenance.mark(rel, text),
    })


def _v1_tree(handler, ctx, query):
    try:
        tree = _s._import_build().walk(_s.CONFIG.content_root)
        tree = _s._filter_tree(tree, lambda p: _s.can_read(p, ctx))
        provenance.mark_tree(tree)
        handler._send_json(200, tree)
    except Exception as e:
        _s.registry_503(handler, "[api v1 tree]", e)


def _v1_recent(handler, ctx, query):
    days = _s.clamp_int(query.get("days", [None])[0], 7, 1)
    limit = _s.clamp_int(query.get("limit", [None])[0], 20, 1, 100)
    handler._send_json(200, _s._api_recent(days, limit, ctx))


_GET = {
    "/api/v1/search": _v1_search,
    "/api/v1/file": _v1_file,
    "/api/v1/tree": _v1_tree,
    "/api/v1/recent": _v1_recent,
}


def _scoped_ctx(handler, need):
    """The bearer's ACL context, or None after a 401/403 (missing token, or a token whose
    scopes don't include `need`)."""
    sess = handler._require_api_bearer()
    if not sess:
        return None
    ctx = _s.viewer_ctx(sess)  # per-document ACL context (model B)
    if ctx.scopes is not None and need not in ctx.scopes:
        handler._send_json(403, {"error": f"token lacks the '{need}' scope"})
        return None
    return ctx


def get(handler):
    ctx = _scoped_ctx(handler, "read")
    if not ctx:
        return
    from urllib.parse import urlparse, parse_qs as _pqs
    parsed = urlparse(handler.path)
    fn = _GET.get(parsed.path)
    if not fn:
        handler._send_json(404, {"error": "unknown endpoint"})
        return
    fn(handler, ctx, _pqs(parsed.query))


def post(handler):
    ctx = _scoped_ctx(handler, "write")
    if not ctx:
        return
    if handler.path != "/api/v1/file":
        handler._send_json(404, {"error": "unknown endpoint"})
        return
    data = handler._read_json()
    rel = (data.get("path") or "").strip()
    content = data.get("content", "")
    target = _s._validate_doc_path(rel)
    if not target:
        handler._send_json(400, {"error": "invalid path (must be a .md or .html inside root, no '..')"})
        return
    rel = _mind_rel(rel)  # canonical ACL key (matches effective_level), however it was spelled
    if _s._is_readonly_path(rel):  # a doc planted there would pass for the remote node's
        handler._send_json(403, {"error": "read-only location (remote node mirror)"})
        return
    if not _s.can_create(rel, ctx):  # commons is member-writable; a private space needs edit
        handler._send_json(403, {"error": "insufficient permission to create at this location"})
        return
    if target.exists():
        handler._send_json(409, {"error": "document already exists (create-only token)"})
        return
    if not isinstance(content, str):
        handler._send_json(400, {"error": "content must be a string"})
        return
    ai = data.get("ai")  # the AI family, as over MCP; without it the commit says ai/unknown
    ai = ai if isinstance(ai, str) else None
    held = mcp_call.held_write(rel, content, ctx, ai)
    if held is not None:  # waits in the inbox for the user's review (or nowhere, said why)
        handler._send_json(202, {"ok": False, "held": True, "error": held["content"][0]["text"]})
        return
    clean = injection.strip_invisible(content)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(clean, encoding="utf-8", newline="\n")
    if ctx.primary:  # stamp creator + default visibility (member → private, admin/api → commons)
        try:
            _s._stamp_new_doc(rel, ctx)
        except Exception as e:
            # Warn and continue (matches the MCP/file_put twins): _stamp_new_doc assigns
            # the creator's ownership, so a swallowed failure would silently leave a
            # member's doc commons-by-default — a privacy inversion — instead of private.
            print(f"[api create owner] {e}", file=sys.stderr)
    removed = len(content) - len(clean)
    _s.commit_change(ctx, f"created: {target.stem}" + mcp_call._removed_note(removed), target, ai=ai)
    handler._send_json(201, {"ok": True, "path": rel, "mtime": int(target.stat().st_mtime),
                             **({"hidden_removed": removed} if removed else {})})
