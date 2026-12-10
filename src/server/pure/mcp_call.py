"""MCP tool dispatch (read-side queries live in pure/queries.py, git parsing in pure/git_history.py)."""
import base64
import collections
import contextvars
import datetime
import difflib
import functools
import hashlib
import hmac
import json
import mimetypes
import posixpath
import re
import subprocess
import sys
import time
from pathlib import Path

import server as _s
from store import slugify_token_label, slugify_title
from server.pure.queries import (
    _visible, _visible_at, _touched_visible, _readable, _doc_corpus, _links_graph, _tags_for, _api_search,
    _api_stale, _api_outdated, _activity_feed, _doc_preview, _headings, _strip_content, _MONTH_SECONDS,
    _OVERFETCH,
)
from server.pure import (
    attestations, attribution, contradictions, docs, file_links, file_text, grep_lines, injection, kinds,
    merge3, proposals, provenance, quotes, resources, voices,
)
from server.pure.acl import ViewerCtx
from server.pure.hive import _mind_rel, _top_dir
from server.pure.uploads import clean_path
from server.pure.git_history import (
    _capped, _fmt_commit, _git_doc_records, _safe_path_prefix, _parse_namestatus_log,
    _scrub_commits, _doc_diff_between, _parse_blame, _EMPTY_TREE, _MAX_BLAME_LINES,
    _MAX_OUTPUT_CHARS, _attributed_log, _name_status,
)
from server.pure.params import clamp_int


def _soft_delete(target: Path) -> str:
    """Move a doc or a file into content_root/.trash/ (reversible) instead of erasing it.

    delete_doc is called by an AI with no confirmation box, so a wrong call must
    stay recoverable. '.trash' is dot-prefixed → auto-hidden from tree/search/links
    (build and _iter_doc_files both skip dot-prefixed parts). Returns the
    trash-relative path."""
    content_root = _s.CONFIG.content_root
    rel = target.relative_to(content_root)
    dest = content_root / ".trash" / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Don't clobber an earlier trashed copy: suffix -2, -3, …
    n = 2
    while dest.exists():
        dest = dest.with_name(f"{rel.stem}-{n}{rel.suffix}")
        n += 1
    target.replace(dest)
    return dest.relative_to(content_root).as_posix()


def trash_doc(target: Path, ctx, ai=None) -> str:
    """Delete a doc or a file the reversible way, for the viewer and delete_doc alike: into
    .trash/ with its ACL (so the freed path keeps no stale entry a future doc there
    would inherit), its share links revoked (a trashed doc must stop serving them),
    then one attributed commit. Returns the trash path."""
    rel = target.relative_to(_s.CONFIG.content_root).as_posix()
    owner = _s.owner_of(rel)
    trashed = _soft_delete(target)
    try:
        store = _s.get_store()
        store.repoint_acl_by_path(rel, trashed)
        if owner:  # private through its folder, which the trash is outside of
            store.set_owner(trashed, owner)
        store.delete_shares_for_path(rel)
    except Exception as e:
        print(f"[delete cleanup] {e}", file=sys.stderr)
    _s.commit_change(ctx, f"deleted: {target.stem}", target, _s.CONFIG.content_root / trashed,
                     *_s._repoint_sidecars(rel, trashed), ai=ai)
    return trashed


def text_result(s: str, is_error: bool = False) -> dict:
    """Wrap a string as an MCP CallToolResult (with isError set when it's an error)."""
    out = {"content": [{"type": "text", "text": s}]}
    if is_error:
        out["isError"] = True
    return out


def json_result(payload: dict) -> dict:
    """A JSON tool result: compact text for the model, the same object as structuredContent
    for clients that consume it programmatically."""
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return {"content": [{"type": "text", "text": text}], "structuredContent": payload}


def _version(text: str) -> str:
    """The content fingerprint read_doc reports and edit_doc's base_version is checked against."""
    return _s.doc_hash(text)


def _near_paths(rel: str, ctx, n: int = 3) -> list:
    """Visible doc paths closest to `rel`: the same filename in another folder first, then
    near spellings of the whole path."""
    by_path, by_name = {}, {}
    for p, _ in _readable(ctx):
        by_path[p.lower()] = p
        by_name.setdefault(posixpath.basename(p).lower(), []).append(p)
    rel = rel.lower()
    near = [p for m in difflib.get_close_matches(posixpath.basename(rel), by_name, n, 0.6)
            for p in by_name[m]]
    near += [by_path[m] for m in difflib.get_close_matches(rel, by_path, n, 0.6)]
    return list(dict.fromkeys(near))[:n]


def _not_found(rel: str, ctx, hint: str = "") -> dict:
    """'Document not found' plus the likeliest intended paths: agents misremember a folder
    or a slug far more often than they ask for a doc that doesn't exist."""
    near = _near_paths(rel, ctx)
    tip = (f" Did you mean: {', '.join(near)}?" if near
           else " Use search_docs or list_tree to find the right path.")
    return text_result(f"Document not found: {rel}{hint}.{tip}", is_error=True)


_PASSAGE_MAX_LINES = 15
_DIFF_MAX_LINES = 60


def _closest_passage(text: str, needle: str, rel: str) -> str:
    """Where `needle` most likely sits in `text` (doc `rel`, its first line fuzzily matched),
    quoted verbatim so the agent can copy the real text instead of re-reading the whole doc."""
    first = next((ln.strip() for ln in needle.splitlines() if ln.strip()), "")
    lines = text.splitlines()
    stripped = [ln.strip() for ln in lines]
    match = difflib.get_close_matches(first, stripped, 1, 0.6) if first else []
    if not match:
        return " No similar passage either: read_doc it to see the current text."
    lo = stripped.index(match[0])
    hi = min(len(lines), lo + min(max(1, len(needle.splitlines())), _PASSAGE_MAX_LINES))
    return f" Closest passage (lines {lo + 1}-{hi}):\n" + provenance.fence("\n".join(lines[lo:hi]), rel)


def _occurrence_lines(text: str, needle: str, cap: int = 10) -> list:
    """1-based lines where `needle` starts, to point at what makes an old_string ambiguous."""
    out, i = [], text.find(needle)
    while i != -1 and len(out) < cap:
        out.append(text.count("\n", 0, i) + 1)
        i = text.find(needle, i + 1)
    return out


def _diff(old: str, new: str, rel: str) -> str:
    """Unified diff of an edit to doc `rel` (one line of context), capped: enough for the agent
    to check its change without reading the doc back."""
    lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), n=1, lineterm=""))[2:]
    if len(lines) > _DIFF_MAX_LINES:
        lines = lines[:_DIFF_MAX_LINES] + [f"… ({len(lines) - _DIFF_MAX_LINES} more diff lines)"]
    return provenance.fence("\n".join(lines), rel)


_STALE_MONTHS = 6  # the stale tool's default threshold


# The latest commit of every doc, read once per HEAD: each search walked the history of its
# hits again. A lone doc (read_doc) asks git for its own latest commit only, which is quick.
_LAST_AT_HEAD = {"head": None, "all": None, "one": {}}


def _latest_commits(*log_args) -> dict:
    """{rel: (unix ts, author, AI family or None)} of the latest commit of each doc a git log
    over `log_args` lists, in its order: newest first."""
    result = _s.git("--literal-pathspecs", "log", "--no-renames", "--name-only", "-z",
                    "--format=%x1e%H%x1f%ct%x1f%an%x1f%(trailers:key=X-Atlas-Author,valueonly)", *log_args)
    found = {}
    if result.returncode != 0:
        return found
    ai_of = attribution.reader()
    for rec in result.stdout.split("\x1e"):
        meta, _, files = rec.partition("\x00")
        sha, ts, author, trailer = (meta.split("\x1f") + ["", "", ""])[:4]
        if not ts.strip().isdigit():
            continue
        for f in files.split("\x00"):
            rel = _strip_content(f.strip("\n"))
            if rel and rel not in found:
                found[rel] = (int(ts), author, ai_of(sha, trailer))
    return found


def _last_commits(rels) -> dict:
    """{rel: (unix ts, author, AI family or None)} of the latest commit touching each doc, in
    git log's order (newest first: it settles two commits of the same second)."""
    if not rels:
        return {}
    memo = _LAST_AT_HEAD
    head = _s.git("rev-parse", "--verify", "--quiet", "HEAD").stdout.strip()
    if memo["head"] != head:
        memo.update(head=head, all=None, one={})
    if len(rels) == 1 and memo["all"] is None:
        rel = rels[0]
        if rel not in memo["one"]:
            memo["one"][rel] = _latest_commits("-n", "1", "--", "content/" + rel).get(rel)
        return {rel: memo["one"][rel]} if memo["one"][rel] else {}
    if memo["all"] is None:
        memo["all"] = _latest_commits("--", "content")
    wanted = set(rels)
    return {rel: last for rel, last in memo["all"].items() if rel in wanted}


def _contested(paths: set, ctx) -> dict:
    """{path: [docs it was judged to contradict]} for 'real' verdicts that still hold and
    whose two sides ctx can see."""
    out = {}
    for e in _s.load_verdicts():
        a, b = e.get("a") or "", e.get("b") or ""
        if e.get("verdict") != "real" or (a not in paths and b not in paths):
            continue
        ta, tb = _s._validate_doc_path(a), _s._validate_doc_path(b)
        if not (ta and tb and _visible(a, ctx) and _visible(b, ctx)):
            continue
        try:
            xa, xb = ta.read_text(encoding="utf-8-sig"), tb.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        if not _s.verdict_holds(e, _s.doc_hash(xa), _s.doc_hash(xb),
                                _s.line_hashes(xa), _s.line_hashes(xb)):
            continue
        for doc, other in ((a, b), (b, a)):
            if doc in paths and other not in out.setdefault(doc, []):
                out[doc].append(other)
    return out


def _voiced(rel: str) -> bool:
    """Whether the words of `rel` are the mind's own, to tell apart by voices. Not those of a
    mirror, an inbox drop, a PDF or an office file: someone outside wrote them, whoever stored them."""
    return not provenance.origin(rel) and posixpath.splitext(rel)[1].lower() not in file_text.EXTS


def _hit_voice(said, hit: dict):
    """Whose words a hit is (voices): the section it was found in, else the whole doc."""
    rel = hit["path"]
    if not _voiced(rel):
        return None
    try:
        text = (_s.CONFIG.content_root / rel).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    lines = text.splitlines()
    start, end = (_enclosing_section(lines, hit["line"]) if "line" in hit and rel.endswith(".md")
                  else (1, len(lines)))
    return said.of(rel, text, start, end)


def _add_trust_signals(hits: list, ctx, voice: bool = True) -> None:
    """What an agent needs to weigh each hit: the date of its last edit, whose words it is
    (`voice`, which read_doc gives per section instead), staleness, or the date a record speaks
    for (kinds), the docs it was judged to contradict, and where it came from when written
    outside the mind. Replaces mtime, which is the boot time on a cloud clone."""
    paths = [h["path"] for h in hits]
    last, contested = _last_commits(paths), _contested(set(paths), ctx)
    stale_before = time.time() - _STALE_MONTHS * _MONTH_SECONDS
    confirmed = attestations.load()
    said = voices.Voices() if voice else None
    for h in hits:
        mtime = h.pop("mtime")
        ts = last[h["path"]][0] if h["path"] in last else mtime
        h["last_modified"] = time.strftime("%Y-%m-%d", time.gmtime(ts))
        if said and (who := _hit_voice(said, h)):
            h["voice"] = who
        if as_of := kinds.doc_as_of(h["path"], _s.CONFIG.content_root / h["path"], ts, confirmed):
            h["as_of"] = as_of
        elif ts < stale_before:
            h["stale"] = True
        if h["path"] in contested:
            h["contested_with"] = contested[h["path"]]
        h.update(provenance.mark(h["path"], h.get("snippet")))


def _signal_notes(hit: dict) -> list:
    """A hit's trust signals as short phrases, for a text result's footer."""
    notes = [f"last edited {hit['last_modified']}", *([hit["voice"]] if "voice" in hit else [])]
    if "as_of" in hit:
        notes.append(f"a record as of {hit['as_of']}, not the current state")
    if hit.get("stale"):
        notes.append(f"untouched for {_STALE_MONTHS}+ months")
    if "contested_with" in hit:
        notes.append("contested with " + ", ".join(hit["contested_with"]))
    return notes


def _section_span(lines: list, query: str):
    """1-based (start, end) of the first heading containing `query` (case and accent
    insensitive), down to the next heading of the same or a higher level."""
    want = _s._normalize_text(query)
    heads = list(_headings(lines))
    for k, (i, level, title) in enumerate(heads):
        if want in _s._normalize_text(title):
            end = next((j for j, lv, _ in heads[k + 1:] if lv <= level), len(lines))
            return i + 1, end
    return None


def _tool_search_docs(args, ctx):
    q = (args.get("q") or "").strip()
    if not q:
        return text_result("Error: missing 'q' parameter", is_error=True)
    limit = clamp_int(args.get("limit"), 10, 1, 50)
    tag = (args.get("tag") or "").strip().lower()
    # Tag filter is additive: over-fetch then keep only hits that carry the tag.
    hits = _api_search(q, 50 if tag else limit, ctx)
    if tag:
        build = _s._import_build()
        kept = []
        for h in hits:
            fp = _s.CONFIG.content_root / h.get("path", "")
            try:
                if tag in _tags_for(build, h.get("path", ""), fp.read_text(encoding="utf-8-sig")):
                    kept.append(h)
            except (OSError, UnicodeDecodeError):
                continue
            if len(kept) >= limit:
                break
        hits = kept
    _add_trust_signals(hits, ctx)
    payload = {"query": q, "hits": hits}
    if tag:
        payload["tag"] = tag
    result = json_result(payload)
    # The docs among them, attachable as resources.
    result["content"] += [resources.link(h["path"]) for h in hits if h["path"].endswith((".md", ".html"))]
    return result


_REGEX_TIMEOUT_S = 10


def _regex_hits(pattern, flags, docs, limit):
    """grep_lines.line_hits for an agent's regex, run in a child (see grep_lines), or None when
    it ran past _REGEX_TIMEOUT_S and was killed there."""
    try:
        done = subprocess.run([sys.executable, "-I", "-X", "utf8", grep_lines.__file__],
                              input=json.dumps([pattern, flags, limit, docs]), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=_REGEX_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return None
    if done.returncode != 0:
        print(f"[mcp] grep_docs regex child: {done.stderr.strip()[-500:]}", file=sys.stderr)
        raise ValueError("the search failed")
    return [tuple(hit) for hit in json.loads(done.stdout)]


def _tool_grep_docs(args, ctx):
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern.strip():
        return text_result("Error: missing 'pattern' parameter", is_error=True)
    prefix = _safe_path_prefix(_folder_arg(args))
    if prefix is None:
        return text_result("Invalid 'path_prefix'", is_error=True)
    limit = clamp_int(args.get("limit"), 50, 1, 200)
    flags = 0 if args.get("case_sensitive") else re.IGNORECASE
    try:
        rx = re.compile(pattern if args.get("regex") else re.escape(pattern), flags)
    except re.error as e:
        return text_result(f"Invalid regex: {e}", is_error=True)
    docs = [(rel, text) for rel, _name, text in sorted(_doc_corpus(ctx))
            if not prefix or rel == prefix or rel.startswith(prefix + "/")]
    if args.get("regex"):
        try:
            hits = _regex_hits(pattern, flags, docs, limit)
        except ValueError as e:
            return text_result(f"Error: {e}", is_error=True)
        if hits is None:
            return text_result(f"This regex ran over {_REGEX_TIMEOUT_S} s (it backtracks): simplify it "
                               "(no nested repeats like (a+)+), or narrow path_prefix.", is_error=True)
    else:  # a literal matches in linear time: no child needed
        hits = grep_lines.line_hits(rx, docs, limit)
    matches = [{"path": rel, **provenance.mark(rel, text), "line": n, "text": text}
               for rel, n, text in hits[:limit]]
    payload = {"pattern": pattern, "matches": matches, "truncated": len(hits) > limit}
    # Agents write `a|b` and forget regex=true (seen in the evals): say so rather than let an
    # empty literal search pass for "the mind doesn't mention it". Never retried as a regex
    # on our own: a literal like `| 29 |` would then match every line.
    if not matches and not args.get("regex") and re.search(r"[|*+?\\\[\](){}^$]", pattern):
        payload["hint"] = ("No line contains this exact text. It reads like a regex: pass "
                           "regex=true to search it as one.")
    return json_result(payload)


# Files read as they are, like a note (without one to edit them through).
_PLAIN_TEXT = (".txt", ".csv", ".tsv", ".json")
_INLINE_IMAGE_MAX = 1 << 20
# The current MCP request's public URL, for the links a tool hands out.
request_base = contextvars.ContextVar("request_base", default="")


def _file_text(target):
    """The text inside a file that is not a doc, or None when it has none to give."""
    ext = target.suffix.lower()
    if ext in file_text.EXTS:
        return file_text.extract(target)
    if ext in _PLAIN_TEXT:
        return target.read_text(encoding="utf-8", errors="replace")
    return None


def _read_cut(body: str, start: int, total: int):
    """`body`, read from line `start` of `total`, cut to whole lines within _MAX_OUTPUT_CHARS, and
    the scope saying where to read on: a doc of megabytes would fill the agent's context alone."""
    cut = body[:_MAX_OUTPUT_CHARS]
    if "\n" in cut:
        cut = cut.rsplit("\n", 1)[0]
        last = start + cut.count("\n")
        return cut, f"lines {start}-{last} of {total}, cut to fit: read on with start_line={last + 1}"
    more = f": read on with start_line={start + 1}" if start < total else ""
    return cut, f"line {start} of {total}, cut after {_MAX_OUTPUT_CHARS} characters{more}"


def _file_pointer(rel, target):
    """Where to open a file with no text to return (a scanned PDF, an image, a recording): its
    path on disk to a local agent, a link valid an hour online. A small image also comes inline."""
    why = ("is a PDF with no text in it (a scan, or locked)" if target.suffix.lower() == ".pdf"
           else "has no text to return here")
    if not _s.CONFIG.auth_enabled:
        return text_result(f"{rel} {why}. Open the file itself: {target}")
    url = request_base.get() + file_links.make(rel)
    out = {"content": [{"type": "text", "text": f"{rel} {why}. Fetch the file itself "
                        f"(link valid one hour, no sign-in needed): {url}"}]}
    mime = mimetypes.guess_type(target.name)[0] or ""
    if mime.startswith("image/") and mime != "image/svg+xml" and target.stat().st_size <= _INLINE_IMAGE_MAX:
        out["content"].append({"type": "image", "mimeType": mime,
                               "data": base64.b64encode(target.read_bytes()).decode()})
    return out


def _voices_block(runs: list, rel: str) -> str:
    """Whose words each part read is, a line per run of sections (voices)."""
    rows = []
    for first, last, heads, voice in runs:
        where = f"lines {first}-{last}"
        if heads:
            where += " (" + ", ".join(heads[:3]) + (", …" if len(heads) > 3 else "") + ")"
        rows.append(f"- {where}: {voice}")
    return provenance.fence("Voices:\n" + "\n".join(rows), rel)


def _tool_read_doc(args, ctx):
    rel = (args.get("path") or "").strip()
    target = _s._validate_doc_path(rel)
    if target and target.exists() and _visible(rel, ctx):
        text, kind = target.read_text(encoding="utf-8"), None
    else:
        target = docs.content_file(rel, _s.CONFIG.content_root)
        if target is None or not _visible(rel, ctx):
            return _not_found(rel, ctx)
        text, kind = _file_text(target), f"text of the {target.suffix} file, read-only"
        if text is None:
            return _file_pointer(rel, target)
    lines = text.splitlines()
    start = clamp_int(args.get("start_line"), 0, 0)
    end = clamp_int(args.get("end_line"), 0, 0)
    section = (args.get("section") or "").strip()
    if section:
        span = _section_span(lines, section)
        if span is None:
            titles = [title for _, _, title in _headings(lines)][:30]
            return text_result(f"No section matching '{section}' in {rel}. Its headings: "
                               + (provenance.fence("; ".join(titles), rel) if titles else "none"),
                               is_error=True)
        start, end = span
    if start or end:
        start, end = max(start, 1), min(end or len(lines), len(lines))
        if start > end:
            return text_result(f"Line range out of bounds: {rel} has {len(lines)} lines.",
                               is_error=True)
        body, scope = "\n".join(lines[start - 1:end]), f"lines {start}-{end} of {len(lines)}"
    else:
        start, end = 1, len(lines)
        body, scope = text, f"{len(lines)} lines"
    if len(body) > _MAX_OUTPUT_CHARS:
        body, scope = _read_cut(body, start, len(lines))
    hit = {"path": rel, "mtime": target.stat().st_mtime}
    _add_trust_signals([hit], ctx, voice=False)
    shown = min(start + body.count("\n"), len(lines))  # the last line returned
    runs = voices.Voices().sections(rel, text, start, shown) if _voiced(rel) else []
    if len(runs) == 1:
        hit["voice"] = runs[0][3]
    checked = quotes.check(rel, text, ctx, (start, end)) if kind is None and rel.endswith(".md") else []
    footer = " · ".join([rel, scope, *_signal_notes(hit), *([quotes.tally(checked)] if checked else []),
                         kind or f"version {_version(text)}"])
    content = [{"type": "text", "text": provenance.fence(body, rel)}]
    if len(runs) > 1:
        content.append({"type": "text", "text": _voices_block(runs, rel)})
    # Its own block, so the version never gets copied into an edit along with the text.
    content.append({"type": "text", "text": f"[{footer}]"})
    if said := quotes.report(checked):
        content.append({"type": "text", "text": said})
    return {"content": content}


def _inbox_tree(ctx):
    """The caller's waiting inbox items as an `inbox` folder, or None. The walk seals inbox/ off
    the tree, yet an agent asked to go through the inbox has to find what waits there. What the
    caller may read, like the viewer's inbox: a person's lane is theirs (create_inbox_item owns it)."""
    root = {"name": "inbox", "type": "dir", "children": []}
    for it in sorted(_s._api_inbox_list(200, ctx), key=lambda i: i["path"]):
        node = root
        *dirs, name = it["path"].split("/")[1:]
        for d in dirs:
            sub = next((c for c in node["children"] if c["type"] == "dir" and c["name"] == d), None)
            if sub is None:
                sub = {"name": d, "type": "dir", "children": []}
                node["children"].append(sub)
            node = sub
        node["children"].append({"name": name, "type": "file", "path": it["path"], "ext": ".md",
                                 "mtime": it["captured_at"], "title": it["title"]})
    return root if root["children"] else None


def _with_sync_warning(payload):
    """Add a `warning` the agent should relay when changes stopped reaching the remote:
    the person may never open the viewer that shows the banner."""
    try:
        health = _s.sync_health()
    except Exception:
        return payload
    if health["status"] == "error":
        err = health["error"]
        what = ("could not record the latest changes in its history" if err["op"] == "commit"
                else f"could not save changes online; {health['unpushed']} change(s) "
                     "exist only on this server")
        payload["warning"] = (f"Atlas {what} ({err['kind']} error on git {err['op']}). "
                              "Tell the user so they can fix it from Atlas.")
    return payload


def _folder_arg(args) -> str:
    """The folder a tool is scoped to, under any name tools have given it: path_prefix (the one
    documented), prefix or path."""
    for key in ("path_prefix", "prefix", "path"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


# Nodes list_tree returns before it folds folders: the whole tree of a mind of a few hundred
# docs, as before, and a page an agent can read of a mind of thousands (1 MB unfolded at 3,000).
_TREE_MAX_NODES = 250


def _subtree(tree, folder):
    """The node of `folder` in `tree`, or None."""
    node = tree
    for name in folder.split("/"):
        node = next((c for c in node["children"] if c["type"] == "dir" and c["name"] == name), None)
        if node is None:
            return None
    return node


def _fold(tree, folder) -> int:
    """Fold, in place, the folders of `tree` (at `folder`) past _TREE_MAX_NODES, the top levels
    opened first: a folded one keeps its name, gives its `path` and its count of `files`, and
    loses its children. Returns how many were folded."""
    def files(node):
        return sum(1 if c["type"] == "file" else files(c) for c in node.get("children", []))

    queue, listed, folded = collections.deque([(tree, folder)]), 0, 0
    while queue:
        node, path = queue.popleft()
        if node is not tree and listed + len(node["children"]) > _TREE_MAX_NODES:
            node.update(path=path, files=files(node), folded=True)
            del node["children"]
            folded += 1
            continue
        listed += len(node["children"])
        queue.extend((c, posixpath.join(path, c["name"])) for c in node["children"] if c["type"] == "dir")
    return folded


def _tagged_paths(node, tag) -> set:
    """Paths of the tree's files carrying `tag`: their folders' and their frontmatter's, as
    the walk tagged them for the viewer."""
    paths = set()
    for child in node["children"]:
        if child["type"] == "dir":
            paths |= _tagged_paths(child, tag)
        elif tag in (t.lower() for t in child.get("tags", ())):
            paths.add(child["path"])
    return paths


def _tool_list_tree(args, ctx):
    prefix = _safe_path_prefix(_folder_arg(args))
    if prefix is None:
        return text_result("Invalid 'path_prefix'", is_error=True)
    tag = (args.get("tag") or "").strip().lower()
    try:
        tree = _s._import_build().walk(_s.CONFIG.content_root)
        if ctx is not None:  # the walk's paths are spelled as on disk: no canonical one to look up
            tree = _s._filter_tree(tree, lambda p: _s._acl_can_read(p, ctx))
        if tag:
            tree = _s._filter_tree(tree, _tagged_paths(tree, tag).__contains__)
        else:
            inbox = _inbox_tree(ctx)
            if inbox:
                tree["children"].append(inbox)
    except Exception as e:
        print(f"[mcp] list_tree failed: {e}", file=sys.stderr)
        return text_result("Error listing the tree", is_error=True)
    if prefix:
        tree = _subtree(tree, prefix)
        if tree is None:
            tagged = f" holding a file tagged {tag!r}" if tag else ""
            return text_result(f"No folder {prefix} that you can see{tagged}: list_tree without "
                               "path_prefix shows the top folders.", is_error=True)
    if tag and not tree["children"]:
        tree["hint"] = (f"No document you can see carries the tag {tag!r}: get_mind_topology "
                        "lists the most frequent tags.")
    provenance.mark_tree(tree, prefix)
    folded = _fold(tree, prefix)
    if folded:
        tree["hint"] = (f"{folded} folder(s) are folded into their count of `files` to keep this "
                        "short: list_tree with path_prefix set to a folded folder's `path` opens it.")
    return json_result(_with_sync_warning(tree))


def _create_doc_impl(rel, content, ai, ctx, subject=None):
    """Write + ACL-stamp + commit a new doc. The shared core of create_doc and
    create_inbox_item (the inbox guard lives in the public create_doc wrapper, not here).
    `subject` overrides the commit subject: create_inbox_item passes a `received:` verb so the
    activity feed reads "a reçu" — the item is staged, not yet a doc in the mind."""
    target = _s._validate_doc_path(rel)
    if not target:
        return text_result("Invalid path (must be a relative .md or .html, no '..')", is_error=True)
    rel = _mind_rel(rel)  # canonical ACL key (matches effective_level), however it was spelled
    if _s._is_readonly_path(rel):
        return text_result("Read-only location (remote node mirror) — choose another path.", is_error=True)
    if ctx is not None and not _s.can_create(rel, ctx):
        return text_result("Insufficient permission to create at this location.", is_error=True)
    if target.exists():
        return text_result(f"Document already exists: {rel} (create never overwrites: "
                           "use edit_doc to change it)", is_error=True)
    if not isinstance(content, str):
        return text_result("'content' must be a string", is_error=True)
    clean = injection.strip_invisible(content)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(clean, encoding="utf-8", newline="\n")
    # On create: stamp the creator + default visibility (a human member's doc is
    # private; an admin's or an API token's stays in the commons).
    if ctx is not None and ctx.primary:
        try:
            _s._stamp_new_doc(rel, ctx)
        except Exception as e:
            print(f"[create_doc owner] {e}", file=sys.stderr)
    removed = len(content) - len(clean)
    _s.commit_change(ctx, (subject or f"created: {target.stem}") + _removed_note(removed), target, ai=ai)
    written = target.read_text(encoding="utf-8")
    return text_result(f"Document created: {rel} (version {_version(written)})" + _removed_reply(removed)
                       + _huissier(rel, written, "", ctx))


def _removed_note(n: int) -> str:
    """What a commit subject says of the hidden characters its write dropped: the Activity shows it."""
    return f" ({n} hidden character{'s' * (n > 1)} removed)" if n else ""


def _removed_reply(n: int) -> str:
    return (f"\n{n} hidden character{'s' * (n > 1)} removed: invisible text, the kind that carries "
            "instructions past a reader." if n else "")


def _agent_write(ctx) -> bool:
    """A write by an agent (every MCP or API token), not a person in the viewer."""
    return ctx is None or ctx.api


def _added_text(before: str, after: str) -> str:
    """The lines `after` adds to `before`, each run its own paragraph: what an edit wrote."""
    a, b = before.splitlines(), after.splitlines()
    ops = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    return "\n\n".join("\n".join(b[j1:j2]) for op, _, _, j1, j2 in ops if op in ("replace", "insert"))


def _suspect(rel: str, text: str, ctx) -> tuple:
    """The passages of an agent's write to `rel` that read like instructions addressed to an
    AI surely enough to hold it for review, or () when it may land: a person's write, an exempt
    doc, nothing alarming (a weak passage lands, and is fenced when read)."""
    if not _agent_write(ctx):
        return ()
    found = tuple(f for f in injection.scan(text) if f.level == "strong")
    return found if found and not provenance.exempt(rel) else ()


def _guarded(rel: str, before: str, after, ctx) -> list:
    """The lines (1-based) of a person's own words an agent's write would rewrite or drop
    (`after` None: delete the doc); [] when it may land, a person's write among them."""
    if not _agent_write(ctx):
        return []
    return proposals.touched(voices.protected(rel, before), injection.strip_invisible(before), after)


def _item_diff(old: str, new: str) -> str:
    """The diff an inbox item shows of a change it stands for: its hunks, one line of context."""
    return "\n".join(list(difflib.unified_diff(old.splitlines(), new.splitlines(), n=1, lineterm=""))[2:])


def _where(lines: list) -> str:
    return f"line {lines[0]}" if len(lines) == 1 else "lines " + ", ".join(map(str, lines[:10])) + "…" * (len(lines) > 10)


def _propose(rel: str, before: str, after, lines: list, ctx, ai):
    """The inbox item standing in for an agent's change to a person's words (`after` None: the
    doc's deletion), as the result that tells the agent. `before`: the text as the agent read it."""
    stem, where = posixpath.splitext(posixpath.basename(rel))[0], _where(lines)
    if after is None:
        title, said = f"Delete {stem}", f"An AI proposes to delete [[{rel}]], which holds words a person wrote ({where})."
    else:
        title = f"Change to {stem}"
        said = (f"An AI proposes this change to [[{rel}]], where it rewrites words a person wrote ({where}):"
                f"\n\n```diff\n{_item_diff(before, after)}\n```")
    return _tool_create_inbox_item(
        {"title": title, "type": "proposal", "ai": ai, "suggest_dest": posixpath.dirname(_mind_rel(rel)),
         "content": f"{said}\n\nApply it from your inbox, or trash it.\n\n{proposals.seal(rel, before, after, ai)}\n"},
        ctx, held=(), proposes=(rel, where))


def apply_proposal(item_rel: str, ctx):
    """The Inbox's Apply: make the change an agent proposed to a person's words, merged with what
    the doc became since, as the editor merges a save. One commit: the words stay the AI's,
    approved by whoever applies them, and the item leaves the inbox. (HTTP status, answer)."""
    item = _s._validate_doc_path(item_rel) if _top_dir(_mind_rel(item_rel)) == "inbox" else None
    if item is None or not item.exists():
        return 404, {"error": "Item not found."}
    if ctx is not None and not _s.can_write(item_rel, ctx, "owner"):
        return 403, {"error": "Insufficient permission."}
    build = _s._import_build()
    text = item.read_text(encoding="utf-8")
    change = proposals.unseal(text)
    if not change or change["path"] != build._inbox_meta(text).get("proposes"):
        return 400, {"error": "This item proposes no change."}
    rel, after = change["path"], change["after"]
    target = _s._validate_doc_path(rel)
    if target is None or not target.exists():
        return 404, {"error": f"{rel} is gone."}
    if ctx is not None and not _s.can_write(rel, ctx, "edit" if after is not None else "owner"):
        return 403, {"error": f"Insufficient permission on {rel}."}
    current = injection.strip_invisible(target.read_text(encoding="utf-8"))
    if current != change["before"]:
        merged = None if after is None else merge3.text(merge3.merge(change["before"], after, current))
        if merged is None:  # a deletion, or both sides changed the same lines: the person decides by hand
            return 409, {"error": f"{rel} changed since the proposal, where it proposes a change."}
        after = merged
    item.write_text(build._rewrite_inbox_fm(text, {"inbox_status": "applied"}), encoding="utf-8", newline="\n")
    if after is None:  # no words of the AI's to keep: the person's own deletion
        trashed = trash_doc(target, ctx)
        _s.commit_change(ctx, f"applied: delete {target.stem}", item)
        return 200, {"ok": True, "path": rel, "trashed": trashed}
    target.write_text(after, encoding="utf-8", newline="\n")
    _s.commit_change(ctx, f"applied: {target.stem}", target, item, ai=change["ai"] or "unknown", approved=True)
    return 200, {"ok": True, "path": rel}


def _held_item(rel: str) -> bool:
    """Whether `rel` is an inbox item waiting for a person: held as a suspected injection, or
    an agent's proposed change to their words. Only a person keeps, changes or moves it, from
    the Inbox. An agent that could would launder its own write."""
    rel = _mind_rel(rel)
    if _top_dir(rel) != "inbox":
        return False
    path = _s.CONFIG.content_root / rel
    if path.is_dir():
        return any(_held_item(p.relative_to(_s.CONFIG.content_root).as_posix()) for p in path.rglob("*.md"))
    try:
        meta = _s._import_build()._inbox_meta(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return False
    return bool(meta.get("suspected_injection") or meta.get("proposes"))


_HELD = ("This inbox item waits for the user's review (a suspected injection, or an AI's change to a "
         "person's words): only the user can keep, change or move it, from the Inbox. Leave it to them.")


def _huissier(rel: str, text: str, before: str, ctx) -> str:
    """What the huissier says of the quotes a write just added to a note: none on the others."""
    if not rel.endswith(".md"):
        return ""
    checked = quotes.check(rel, text, ctx, skip={q["text"] for q in quotes.extract(before)})
    if not checked:
        return ""
    said = quotes.report(checked, nowhere=True)
    return f"\nNew {quotes.tally(checked)}" + (f"\n{said}" if said else "")


def _tool_create_doc(args, ctx):
    rel = (args.get("path") or "").strip()
    # The inbox is managed (per-person, owned lanes): it must be filled via create_inbox_item,
    # never planted directly here. A direct create under inbox/ would stamp NO owner (api =>
    # commons), leaving the item readable by every authenticated user via the activity feed.
    if _top_dir(_mind_rel(rel)) == "inbox":
        return text_result("The inbox is managed: use create_inbox_item, not create_doc, to drop "
                           "an item there.", is_error=True)
    content = args.get("content", "")
    return held_write(rel, content, ctx, args.get("ai")) or _create_doc_impl(rel, content, args.get("ai"), ctx)


def held_write(rel: str, content, ctx, ai=None):
    """The inbox item standing in for an agent's new doc that reads like instructions addressed
    to an AI, as the result that says so; None when it may be written (create_doc, the API)."""
    if not isinstance(content, str) or not (held := _suspect(rel, content, ctx)):
        return None
    title = next((ln[2:].strip() for ln in content.splitlines() if ln.startswith("# ")), "")
    return _tool_create_inbox_item({"title": title or posixpath.splitext(posixpath.basename(rel))[0],
                                    "content": content, "type": "alert", "ai": ai,
                                    "suggest_dest": posixpath.dirname(_mind_rel(rel))},
                                   ctx, held=held, instead_of=rel)


def _inbox_dupe(lane, dk):
    """First non-trashed item in the `lane` folder already carrying this dedupe_key, or None. Best-effort
    (a scan failure must never block a drop): honours the idempotency the tool promises agents, so a
    re-run with the same key returns the existing item instead of creating a duplicate."""
    try:
        base = _s.CONFIG.content_root / lane
        if not base.is_dir():
            return None
        inbox_meta = _s._import_build()._inbox_meta
        for p in base.rglob("*.md"):
            try:
                m = inbox_meta(p.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                continue
            if m.get("dedupe_key") == dk and m.get("inbox_status") != "trashed":
                return p.relative_to(_s.CONFIG.content_root).as_posix()
    except Exception:
        pass
    return None


def _inbox_lane(user, owner) -> str:
    """inbox/<user>, or inbox/<user>-2, -3… when another person's email gives the same slug: a
    lane belongs to its person and is never taken over. A lane is the owner's, or new."""
    store, lane, n = _s.get_store(), f"inbox/{user}", 2
    while True:
        held = (store.get_acl(lane) or {}).get("owner")
        if held == owner or (held is None and not (_s.CONFIG.content_root / lane).exists()):
            return lane
        lane, n = f"inbox/{user}-{n}", n + 1


def _fm_value(value) -> str:
    """A frontmatter value on one line: a line break would start a key of its own (a forged
    source or confidence) or close the frontmatter."""
    return " ".join(str(value).split())


def _fm_list(values) -> str:
    """A frontmatter list of one-line items, without the brackets and commas that delimit it."""
    items = (_fm_value(re.sub(r"[\[\],]", " ", str(v))) for v in values)
    return "[" + ", ".join(v for v in items if v) + "]"


def _tool_create_inbox_item(args, ctx, held=None, instead_of=None, proposes=None):
    """Drop an item into your USER's inbox (the on-ramp to the mind).

    `held`: the passages that make it a suspected injection (scanned here when None): the item
    says so, and only a person may keep, change or move it. `instead_of`: the doc an agent
    meant to write, the item standing in for it. `proposes`: (doc, its lines) when the item is
    an agent's change to a person's words, which only that person applies.

    Multi-user: the item lands in inbox/<user>/<source>/ where <user> is the PERSON the token
    acts for (acts_as) and <source> is the token's own label. Both come from the token, never an
    argument, so an agent can neither pick another person's inbox nor impersonate another source.
    The owning person triages it later (Keep/Trash/Snooze); it stays sealed from the corpus
    (search/topology/contradictions) until kept. A token NOT bound to a person has no inbox.
    Reuses create_doc for path validation, ACL and the attributed commit.

    args: title (required), content, type?, confidence?, suggest_dest?, suggest_tags?, dedupe_key?.
    `type` is the optional KIND of item (note/task/idea/question/reference/alert…), used by the human
    to sort their inbox; it is normalized to a lowercase slug and defaults to "note" when absent."""
    title = _fm_value(args.get("title") or "")  # one line: the H1
    if not title:
        return text_result("'title' is required", is_error=True)
    content = args.get("content", "")
    if not isinstance(content, str):
        return text_result("'content' must be a string", is_error=True)
    # The owning person = the acts_as principal. An unbound API token carries only its own
    # <slug>@<hash>.api.local identity (no person), so it has no inbox. A local agent (stdio)
    # works for the mind's single operator: the shared inbox.
    owner = getattr(ctx, "primary", None)
    email = owner[5:] if owner and owner.startswith("user:") else ""
    domain = email.rsplit("@", 1)[-1] if "@" in email else ""
    is_token_identity = domain == "api.local" or domain.endswith(".api.local")  # not a real person
    if ctx is not None and ctx.api and not ctx.superuser and (not email or is_token_identity):
        if proposes:
            return text_result(f"Not written: {proposes[0]} holds a person's own words at {proposes[1]}, and "
                               "this token has no inbox to propose the change to the user. Tell the user.",
                               is_error=True)
        if instead_of:
            return text_result(f"Not written: {instead_of} reads like {injection.describe(held)}, and this "
                               "token has no inbox to hold it for the user's review. Tell the user; do "
                               "not write it again in other words.", is_error=True)
        return text_result("This token is not bound to a person, so it has no inbox. Create it "
                           "with `atlas token create --acts-as <email>`.", is_error=True)
    if held is None:
        held = tuple(f for f in injection.scan(content) if f.level == "strong") if _agent_write(ctx) else ()
    try:
        user = slugify_token_label(email) if email else "shared"
    except ValueError:
        user = "shared"
    source = getattr(ctx, "source", None) or "manual"
    try:
        source = slugify_token_label(source)
    except ValueError:
        source = "agent"
    # Human title -> a readable filename slug: fold accents (idée -> idee) and cut on a word
    # boundary. slugify_token_label is for ASCII token identities and would mangle accents into
    # dashes and truncate mid-word, leaking an ugly "id-e-...-d-mo" stem into the activity feed.
    slug = slugify_title(title)
    # Optional item KIND (what the human sorts on), NOT the source. Free vocabulary, normalized to a
    # lowercase slug; anything empty/unusable falls back to "note" so an item always carries a type.
    raw_type = args.get("type")
    try:
        item_type = slugify_token_label(raw_type) if isinstance(raw_type, str) and raw_type.strip() else "note"
    except ValueError:
        item_type = "note"
    try:
        conf = max(0.0, min(1.0, float(args.get("confidence"))))
    except (TypeError, ValueError):
        conf = 0.5
    lines = ["---", "origin: inbox", f"source: {source}", f"type: {item_type}",
             f"captured_at: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}",
             f"confidence: {conf}"]
    dest = _fm_value(args.get("suggest_dest") or "")
    if dest:
        lines.append(f"suggest_dest: {dest}")
    tags = args.get("suggest_tags")
    if isinstance(tags, list) and (clean := _fm_list(tags)) != "[]":
        lines.append("suggest_tags: " + clean)
    folder = _inbox_lane(user, owner if email else None)
    # Read back the way it is written, quotes stripped, so a re-run finds it.
    dk = _fm_value(args.get("dedupe_key") or "").strip("'\"")
    if dk:
        existing = _inbox_dupe(folder, dk)  # idempotent: a re-run with the same key returns the existing item
        if existing:
            return text_result(f"Already in your inbox (dedupe_key match): {existing}")
        lines.append(f"dedupe_key: {dk}")
    lines.append("inbox_status: pending")
    if held:
        lines.append("suspected_injection: " + ", ".join(sorted({c for f in held for c in f.categories})))
    if proposes:
        lines.append("proposes: " + _fm_value(proposes[0]))
    # No date in the filename: the capture instant already lives in `captured_at` + the git log,
    # and the date prefix only made the staging stem (and the activity feed) noisier. Collisions
    # fall back to a -N suffix.
    rel = f"{folder}/{source}/{slug}.md"
    n = 2
    while (_s.CONFIG.content_root / rel).exists():
        rel = f"{folder}/{source}/{slug}-{n}.md"
        n += 1
    # Pre-compute same-subject neighbors at ingestion and freeze them in the frontmatter, so triage
    # reads them without re-scanning the corpus. Best-effort: never fail the drop on a scan error.
    try:
        rels = [nb["rel"] for nb in _s.find_doc_neighbors(rel, f"# {title}\n{content}", ctx, top=3)]
        rels = [r for r in rels if _fm_list([r]) == f"[{r}]"]  # a path the list can't hold is left out
        if rels:
            lines.append("neighbors: [" + ", ".join(rels) + "]")
    except Exception as e:
        print(f"[create_inbox_item neighbors] {e}", file=sys.stderr)
    lines += ["---", "", f"# {title}", "", content]
    # Fail-closed multi-user privacy: own the person's lane BEFORE writing the item, so it is
    # never even momentarily commons (no race window), and ABORT if the ACL cannot be set (never
    # an unprotected drop). set_owner is idempotent and keeps grants, so re-running per drop is safe.
    if email:
        try:
            _s.get_store().set_owner(folder, owner)  # "user:<email>" -> lane private to that person
        except Exception as e:
            print(f"[create_inbox_item owner] {e}", file=sys.stderr)
            return text_result("Could not secure your inbox lane; nothing was created.", is_error=True)
    result = _create_doc_impl(rel, "\n".join(lines), args.get("ai"), ctx, subject=f"received: {slug}")
    if proposes and not result.get("isError"):
        # An error, so the agent never takes the doc as written; writing around their words is free.
        return text_result(f"Not written: {proposes[0]} holds a person's own words at {proposes[1]}, and an "
                           f"AI may only propose changes to them. Your change waits in the user's inbox ({rel}), "
                           "where they apply it in one click: tell the user. Text added beside theirs, their "
                           "lines left as they are, is written at once.", is_error=True)
    if not held or result.get("isError"):
        return result
    what = injection.describe(held)
    if instead_of:
        # An error, so the agent never takes the doc as written. The matched words stay in the
        # item, for the user: told to the agent, they would show it what to reword.
        return text_result(f"Not written: {instead_of} reads like {what}. It waits in the user's inbox "
                           f"for their review instead ({rel}). Tell the user; do not write it again in "
                           "other words.", is_error=True)
    return text_result(result["content"][0]["text"] + f"\nHeld as a suspected injection ({what}): only "
                       "the user can keep it.")


def _tool_edit_doc(args, ctx):
    rel = (args.get("path") or "").strip()
    target = _s._validate_doc_path(rel)
    if not target:
        return text_result("Invalid path (must be a relative .md or .html, no '..')", is_error=True)
    if _s._is_readonly_path(rel):
        return text_result("Read-only document (remote node mirror). Use \"Appropriate\" to make an editable copy.", is_error=True)
    if not target.exists() or not _visible(rel, ctx):
        return _not_found(rel, ctx, " (use create_doc to create a new one)")
    if ctx is not None and not _s.can_write(rel, ctx, "edit"):
        return text_result("Insufficient permission (need edit on this document).", is_error=True)
    if _agent_write(ctx) and _held_item(rel):
        return text_result(_HELD, is_error=True)
    current = target.read_text(encoding="utf-8")
    base = (args.get("base_version") or "").strip()
    if base and base != _version(current):
        return text_result(f"{rel} changed since you read it (now version {_version(current)}, "
                           f"you edited {base}): read_doc it again and redo the edit on the "
                           "current text.", is_error=True)
    old_string = args.get("old_string")
    new_string = args.get("new_string")
    content = args.get("content")
    # The text as read_doc showed it, hidden characters gone: an edit matches it and drops them.
    strip, seen = injection.strip_invisible, injection.strip_invisible(current)
    # Patch mode: targeted replacement, takes priority over full rewrite.
    if old_string is not None:
        if not isinstance(old_string, str) or not isinstance(new_string, str):
            return text_result("'old_string' and 'new_string' must be strings", is_error=True)
        if old_string == "":
            return text_result("'old_string' cannot be empty", is_error=True)
        old_string, given = strip(old_string), new_string
        count = seen.count(old_string)
        if count == 0:
            return text_result("'old_string' not found in the document."
                               + _closest_passage(seen, old_string, rel), is_error=True)
        if count > 1:
            where = ", ".join(map(str, _occurrence_lines(seen, old_string)))
            return text_result(f"'old_string' appears {count} times (lines {where}): it must be "
                               "unique. Add surrounding context to make it unique.", is_error=True)
        new, done = seen.replace(old_string, strip(given), 1), "Document edited (targeted replacement)"
    elif content is not None:
        if not isinstance(content, str):
            return text_result("'content' must be a string", is_error=True)
        given = content
        new, done = strip(content), "Document rewritten"
    else:
        return text_result("Provide either 'old_string'+'new_string' (patch) or 'content' (rewrite)", is_error=True)
    if new == current:
        return text_result(f"No change: {rel} already reads like that (version {_version(current)}).")
    held = _suspect(rel, _added_text(seen, new), ctx)
    mine = [] if held else _guarded(rel, current, new, ctx)
    if args.get("dry_run"):
        return text_result(f"Dry run, nothing written. {rel} would change like this:\n" + _diff(current, new, rel)
                           + (f"\nIt would not be written: it reads like {injection.describe(held)}, so it "
                              "would wait in the user's inbox for their review." if held else "")
                           + (f"\nIt would not be written: it rewrites a person's own words ({_where(mine)}), "
                              "so it would wait in the user's inbox as a proposal." if mine else ""))
    if mine:
        return _propose(rel, seen, new, mine, ctx, args.get("ai"))
    if held:
        return _tool_create_inbox_item(
            {"title": f"Change to {target.stem}", "type": "alert", "ai": args.get("ai"),
             "suggest_dest": posixpath.dirname(_mind_rel(rel)),
             "content": f"A change an agent wanted to make to [[{rel}]]:\n\n```diff\n{_item_diff(seen, new)}\n```\n"},
            ctx, held=held, instead_of=rel)
    target.write_text(new, encoding="utf-8", newline="\n")
    removed = len(current) - len(seen) + len(given) - len(strip(given))
    subject = (_s._clean_subject(args.get("commit_message")) or f"edited: {target.stem}") + _removed_note(removed)
    _s.commit_change(ctx, subject, target, ai=args.get("ai"))
    # Versioned as read_doc will read it back (newlines normalized).
    now = target.read_text(encoding="utf-8")
    return text_result(f"{done}: {rel} (now version {_version(now)})" + _removed_reply(removed) + "\n"
                       + _diff(current, now, rel) + _huissier(rel, now, current, ctx))


def _move_folder(src_rel, dst_rel, ctx, args):
    """move_doc on a folder: it moves with everything in it (server.move_dir)."""
    if args.get("dry_run"):
        return text_result("dry_run previews a document move; a folder moves at once.", is_error=True)
    status, payload = _s.move_dir(src_rel, dst_rel, ctx, ai=args.get("ai"))
    if status == 404:
        return _not_found(src_rel, ctx)
    if status != 200:
        return text_result(f"Cannot move this folder: {payload['error']}.", is_error=True)
    relinked = ", ".join(f"{r['path']} ({r['count']})" for r in payload["rewrites"][:20])
    return text_result(f"Moved folder: {payload['from']} -> {payload['to']}, with everything in it."
                       + (f" {payload['links_updated']} wikilink(s) rewritten in: {relinked}."
                          if payload["rewrites"] else " No wikilink to fix."))


def _tool_move_doc(args, ctx):
    src_rel = (args.get("from") or "").strip()
    dst_rel = (args.get("to") or "").strip()
    if not src_rel or not dst_rel:
        return text_result("'from' and 'to' are required", is_error=True)
    if _s._is_readonly_path(src_rel) or _s._is_readonly_path(dst_rel):
        return text_result("Read-only location (remote node mirror) — \"Appropriate\" it first to get an editable copy.", is_error=True)
    if _top_dir(_mind_rel(dst_rel)) == "inbox":  # like create_doc: the inbox fills through its owned lanes
        return text_result("The inbox is managed: use create_inbox_item to drop an item there.", is_error=True)
    if _agent_write(ctx) and _held_item(src_rel):
        return text_result(_HELD, is_error=True)
    if (_s.CONFIG.content_root / src_rel).is_dir():
        return _move_folder(src_rel, dst_rel, ctx, args)
    if ctx is not None and not _visible(src_rel, ctx):
        return _not_found(src_rel, ctx)
    if ctx is not None and not _s.can_write(src_rel, ctx, "owner"):
        return text_result("Insufficient permission (need owner to move this document).", is_error=True)
    # Gate the DESTINATION too: you can't plant a doc into a space you can't
    # see (e.g. another user's private folder). Mirrors create_doc's check.
    if ctx is not None and not _s.can_create(dst_rel, ctx):
        return text_result("Insufficient permission to move to this destination.", is_error=True)
    src_rel = _s._canonical_rel(src_rel)  # match the on-disk ACL key
    dry_run = bool(args.get("dry_run"))
    if _s._validate_doc_path(src_rel):
        status, payload = _s._move_md_with_relink(src_rel, dst_rel, dry_run)
    elif dry_run:
        return text_result(f"Dry run, nothing moved. {src_rel} is a file: no [[link]] names it.")
    else:  # a PDF, an image: nothing to relink
        status, payload = docs.move_file(src_rel, dst_rel, _s.CONFIG.content_root)
    if status == "not_found":
        return _not_found(src_rel, ctx)
    if status != "ok":
        return text_result(payload, is_error=True)
    rewrites = payload["rewrites"]
    relinked = ", ".join(f"{r['path']} ({r['count']})" for r in rewrites[:20])
    if dry_run:
        return text_result(f"Dry run, nothing moved. {payload['from']} -> {payload['to']} would "
                           + (f"rewrite {payload['links_updated']} incoming wikilink(s) in: {relinked}."
                              if rewrites else "need no wikilink fix."))
    # Repoint the ACL + shares BEFORE the git sync (privacy travels with the doc).
    extras = _s._repoint_doc(payload["from"], payload["to"])
    touched = [payload["from"], payload["to"], *(r["path"] for r in rewrites)]
    subject = (f"moved: {posixpath.splitext(payload['from'])[0]}"
               f" → {posixpath.splitext(payload['to'])[0]}")
    _s.commit_change(ctx, subject,
                     *(_s.CONFIG.content_root / p for p in touched), *extras, ai=args.get("ai"))
    msg = f"Moved: {payload['from']} -> {payload['to']}."
    msg += (f" {payload['links_updated']} incoming wikilink(s) rewritten in: {relinked}."
            if rewrites else " No incoming wikilink to fix.")
    return text_result(msg)


# direction → (the graph's side, the key it answers under)
_LINK_SIDES = {"out": [("out", "links")], "in": [("in", "backlinks")],
               "both": [("out", "links"), ("in", "backlinks")]}


def _tool_get_links(args, ctx):
    rel = (args.get("path") or "").strip()
    sides = _LINK_SIDES.get((args.get("direction") or "both").strip().lower())
    if sides is None:
        return text_result("Invalid 'direction': out, in or both.", is_error=True)
    target = _s._validate_doc_path(rel)
    if not target or not target.exists() or not _visible(rel, ctx):
        return _not_found(rel, ctx)
    entry = _links_graph(ctx).get(rel) or {"out": [], "in": []}
    return json_result({"path": rel, **{key: [p for p in entry[side] if _visible(p, ctx)]
                                        for side, key in sides}})


def _tool_get_mind_topology(args, ctx):
    build = _s._import_build()
    corpus = _doc_corpus(ctx)
    graph = build.build_links_index(
        [{"path": rel, "name": name_, "body": text} for rel, name_, text in corpus])
    all_paths = [rel for rel, _, _ in corpus]
    edges = sum(len(v["out"]) for v in graph.values())
    hubs = sorted(
        ({"path": p, "in_degree": len(v["in"])} for p, v in graph.items() if v["in"]),
        key=lambda h: (-h["in_degree"], h["path"]))[:10]
    linked = set(graph)
    orphans = [p for p in all_paths if p not in linked]
    tag_counts: dict = {}
    for rel, _, text in corpus:
        for t in _tags_for(build, rel, text):
            tag_counts[t] = tag_counts.get(t, 0) + 1
    top_tags = sorted(({"tag": t, "count": c} for t, c in tag_counts.items()),
                      key=lambda x: (-x["count"], x["tag"]))[:15]
    n = len(all_paths)
    payload = {
        "counts": {"docs": n, "edges": edges},
        "density": round(edges / n, 4) if n else 0,
        "hubs": hubs,
        "orphans": orphans[:50],
        "orphans_total": len(orphans),
        "top_tags": top_tags,
    }
    return json_result(payload)


def _tool_delete_doc(args, ctx):
    rel = (args.get("path") or "").strip()
    if _s._is_readonly_path(rel):
        return text_result("Read-only location (remote node mirror) — cannot delete.", is_error=True)
    if clean_path(rel) is None:
        return text_result("Invalid path (inside the mind, no '..')", is_error=True)
    target = docs.content_file(rel, _s.CONFIG.content_root)  # a note or any file
    if target is None or not _visible(rel, ctx):
        return _not_found(rel, ctx)
    if ctx is not None and not _s.can_write(rel, ctx, "owner"):
        return text_result("Insufficient permission (need owner to delete this document).", is_error=True)
    if _agent_write(ctx) and _held_item(rel):
        return text_result(_HELD, is_error=True)
    if _s._validate_doc_path(rel):
        before = target.read_text(encoding="utf-8")
        if mine := _guarded(rel, before, None, ctx):
            return _propose(rel, injection.strip_invisible(before), None, mine, ctx, args.get("ai"))
    trashed = trash_doc(target, ctx, ai=args.get("ai"))
    return text_result(f"Document moved to trash (reversible): {rel} -> {trashed}")


def _tool_doc_history(args, ctx):
    rel = (args.get("path") or "").strip()
    if _s._validate_doc_path(rel) is None:
        return text_result(f"Invalid path (relative .md or .html, no '..'): {rel}", is_error=True)
    if not _visible(rel, ctx):
        return text_result(f"Document not found: {rel}", is_error=True)
    limit = clamp_int(args.get("limit"), 30, 1, 100)
    since = (args.get("since") or "").strip()
    until = (args.get("until") or "").strip()
    grep = (args.get("grep") or "").strip()
    repo_rel = "content/" + rel
    # since/until/grep are git-native FILTERS (dates/text), never revs — passed as
    # fused argv tokens, deliberately NOT through _valid_git_rev (which rejects them).
    opts = ["-n", str(limit)]
    if since:
        opts.append("--since=" + since)
    if until:
        opts.append("--until=" + until)
    if grep:
        opts.append("--grep=" + grep)

    def readable(records):
        commits = [_fmt_commit(r) for r in records or []]
        return [c for c in commits if _touched_visible(rel, c["sha"], ctx)]

    records = _git_doc_records(repo_rel, *opts)
    if records is None:
        return text_result("git log failed", is_error=True)
    head = _s.git("rev-parse", "HEAD").stdout.strip()
    revisions = readable(records)
    for commit in revisions:
        commit["is_current"] = commit["sha"] == head
    # Lifecycle header (absorbs the would-be doc_first_seen): --diff-filter=A gives
    # the true birth even past the -n cap; take the OLDEST add (delete+re-add -> >1).
    adds = readable(_git_doc_records(repo_rel, "--diff-filter=A"))
    created = adds[-1] if adds else None
    if since or until or grep:
        newest = readable(_git_doc_records(repo_rel, "-n", "1"))
        last_modified = newest[0] if newest else None
    else:
        last_modified = revisions[0] if revisions else None
    return json_result({"path": rel, "created": created,
                        "last_modified": last_modified, "revisions": revisions})


def _tool_doc_at(args, ctx):
    rel = (args.get("path") or "").strip()
    if _s._validate_doc_path(rel) is None:
        return text_result(f"Invalid path: {rel}", is_error=True)
    if not _visible(rel, ctx):
        return text_result(f"Document not found: {rel}", is_error=True)
    rev = (args.get("rev") or "").strip()
    at = (args.get("at") or "").strip()
    repo_rel = "content/" + rel
    if at and not rev:
        # Resolve a date to a SHA server-side. --until=<date> is a fused token and a
        # trailing -- precedes the pathspec, so a leading-dash date can't become a flag.
        resolved = _s.git("log", "--follow", "-n", "1", "--format=%H",
                          "--until=" + at, "--", repo_rel).stdout.strip()
        if not resolved:
            return text_result(f"No revision of {rel} on or before '{at}'", is_error=True)
        rev = resolved
    elif rev:
        if not _s._valid_git_rev(rev):
            return text_result("Invalid 'rev' (a commit SHA or HEAD~N; put a date in 'at')", is_error=True)
    else:
        rev = "HEAD"
    rev_sha = _s.git("rev-parse", rev).stdout.strip() or rev
    if not _visible_at(rel, rev_sha, ctx):
        return text_result(f"Document not found: {rel}", is_error=True)
    show = _s.git("show", rev_sha + ":" + _s._doc_path_at(repo_rel, rev_sha))
    if show.returncode != 0:
        return text_result(f"Revision not found: {rev}", is_error=True)
    date = _s.git("show", "-s", "--format=%aI", rev_sha).stdout.strip()
    lines = show.stdout.splitlines()
    start = clamp_int(args.get("start_line"), 1, 1)
    end = min(clamp_int(args.get("end_line"), len(lines), 1), len(lines))
    if lines and start > end:
        return text_result(f"Line range out of bounds: {rel} had {len(lines)} lines then.", is_error=True)
    content = "\n".join(lines[start - 1:end])
    scope = (f"{len(lines)} lines" if (start, end) == (1, len(lines))
             else f"lines {start}-{end} of {len(lines)}")
    if len(content) > _MAX_OUTPUT_CHARS:
        content, scope = _read_cut(content, start, len(lines))
    header = f"[doc_at] {rel} @ {rev_sha[:8]} ({date}) · {scope}"
    return text_result(header + "\n\n" + provenance.fence(content, rel))


def _tool_doc_diff(args, ctx):
    rel = (args.get("path") or "").strip()
    if _s._validate_doc_path(rel) is None:
        return text_result(f"Invalid path: {rel}", is_error=True)
    if not _visible(rel, ctx):
        return text_result(f"Document not found: {rel}", is_error=True)
    rev = (args.get("rev") or "HEAD").strip() or "HEAD"
    base = (args.get("base") or "").strip()
    if not _s._valid_git_rev(rev):
        return text_result("Invalid 'rev' (a commit SHA or HEAD~N)", is_error=True)
    if base and not _s._valid_git_rev(base):
        return text_result("Invalid 'base' (a commit SHA or HEAD~N)", is_error=True)
    repo_rel = "content/" + rel
    rev_sha = _s.git("rev-parse", rev).stdout.strip()
    if not rev_sha:
        return text_result(f"Revision not found: {rev}", is_error=True)
    if base:
        base_sha = _s.git("rev-parse", base).stdout.strip()
        if not base_sha:
            return text_result(f"Revision not found: {base}", is_error=True)
    else:
        # Default base = the doc's PREVIOUS touch (not literal rev~1, which may not
        # have changed this doc). Empty -> rev is the doc's first appearance.
        prev = _s.git("log", "--follow", "--format=%H", "-n", "1",
                      rev_sha + "~1", "--", repo_rel)
        base_sha = prev.stdout.strip() if prev.returncode == 0 else ""
        if not base_sha:
            base_sha = _EMPTY_TREE
    if not all(_visible_at(rel, sha, ctx) for sha in (rev_sha, base_sha) if sha != _EMPTY_TREE):
        return text_result(f"Document not found: {rel}", is_error=True)
    diff_text, added, removed = _doc_diff_between(repo_rel, base_sha, rev_sha)
    if diff_text is None:
        return text_result("git diff failed", is_error=True)
    base_label = "(initial)" if base_sha == _EMPTY_TREE else base_sha[:8]
    body, truncated = _capped(diff_text)
    header = (f"[doc_diff] {rel}  {base_label} → {rev_sha[:8]}  (+{added} −{removed})"
              + ("  [truncated]" if truncated else ""))
    if not diff_text.strip():
        return text_result(header + "\n\n(no changes to this document between these revisions)")
    return text_result(header + "\n\n" + provenance.fence(body, rel))


def _tool_search_history(args, ctx):
    query = (args.get("query") or "").strip()
    if not query:
        return text_result("Error: missing 'query' parameter", is_error=True)
    regex = bool(args.get("regex"))
    prefix = _safe_path_prefix(_folder_arg(args))
    if prefix is None:
        return text_result("Invalid 'path_prefix'", is_error=True)
    limit = clamp_int(args.get("limit"), 20, 1, 50)
    pathspec = "content/" + prefix if prefix else "content"
    # Pickaxe: -S<str> finds commits where the OCCURRENCE COUNT of the term changed
    # (it entered or left history); -G<regex> matches added/removed lines. Fused
    # token so a leading-dash query is read as a value, not a flag.
    pick = ("-G" if regex else "-S") + query
    log = _visible_log([pick, "--format=%x1e%H\x1f%an\x1f%aI\x1f%s", "--name-status", "-z",
                        "--", pathspec], limit, ctx)
    if log is None:
        return text_result("git history search failed (check the regex)" if regex
                           else "git history search failed", is_error=True)
    commits, truncated = log
    return json_result({"query": query, "regex": regex, "matches": commits, "truncated": truncated})


def _visible_log(log_args, limit, ctx):
    """The commits of `git log <log_args>` that ctx may see, `limit` at most, and whether more
    may exist: git's -n counts before the ACL scrub drops some, so it reads more. None on failure."""
    fetch = limit * _OVERFETCH
    result = _s.git("log", "-n", str(fetch), *log_args)
    if result.returncode != 0:
        return None
    commits = _scrub_commits(
        _parse_namestatus_log(result.stdout, _s._import_build().EXCLUDED_NAMES), ctx)
    for f in (f for c in commits[:limit] for f in c["files"]):
        f.update(provenance.mark(f["path"]))  # a mirror's file names are its text too
    return commits[:limit], len(commits) > limit or result.stdout.count("\x1e") >= fetch


def _tool_activity(args, ctx):
    days = clamp_int(args.get("days"), 14, 1, 365)
    limit = clamp_int(args.get("limit"), 50, 1, 200)
    author = (args.get("author") or "").strip() or None
    type_filter = (args.get("type") or "").strip() or None
    prefix = _safe_path_prefix(_folder_arg(args))
    if prefix is None:
        return text_result("Invalid 'path_prefix'", is_error=True)
    feed = _activity_feed(days, limit, author, type_filter, ctx, prefix)
    if feed is None:
        return text_result("git log failed", is_error=True)
    events, truncated = feed
    for event in events:  # its `files` name the same paths, with their status
        del event["paths"]
    return json_result({"since_days": days, "events": events, "truncated": truncated})


def _tool_stale(args, ctx):
    months = clamp_int(args.get("months"), _STALE_MONTHS, 1, 24)
    limit = clamp_int(args.get("limit"), 30, 1, 100)
    prefix = _safe_path_prefix(_folder_arg(args))
    if prefix is None:
        return text_result("Invalid 'path_prefix'", is_error=True)
    if prefix and not prefix.endswith((".md", ".html")):
        prefix += "/"  # the folder, not its namesakes (specs/ but not specs-old/)
    return json_result({"months": months, "stale": _api_stale(months, limit, ctx, prefix),
                        "outdated": [o for o in _api_outdated(ctx) if o["path"].startswith(prefix)]})


def _as_person(ctx):
    """ctx for the person's own click in an app view (confirm_doc, undo_run): attributed to
    them alone like the same click in the viewer, not to an agent."""
    if ctx is None or not ctx.api:
        return ctx
    return ViewerCtx(ctx.principals, ctx.is_admin, ctx.primary, superuser=ctx.superuser,
                     scopes=ctx.scopes)


# The token a view sends back with a click: the only proof a call comes from the person and not
# the model, since a host relays both the same way. It rides in the result's _meta, which hosts
# hand the view and keep out of the model's context (MCP Apps 2026-01-26).
_VIEW_META = "app.anakior.atlas-mind/view"
_VIEW_TTL = 24 * 3600
_VIEW_TOKEN = re.compile(r"(\d{1,12})\.([0-9a-f]{32})", re.ASCII)


def _view_sig(ctx, exp: int) -> str:
    who = (ctx.primary if ctx is not None else None) or ""
    return hmac.new(_s.CONFIG.session_secret, f"view:{who}|{exp}".encode(), hashlib.sha256).hexdigest()[:32]


def _with_view(result: dict, ctx) -> dict:
    """`result`, of a tool that answers with a view, carrying the token of the person it shows."""
    exp = int(time.time()) + _VIEW_TTL
    result["_meta"] = {**result.get("_meta", {}), _VIEW_META: f"{exp}.{_view_sig(ctx, exp)}"}
    return result


def _clicked(args, ctx):
    """ctx as the person when `args` carry their view's token, None when they carry none (an
    agent's call). Raises PermissionError on a stale or forged token."""
    token = args.get("view")
    if not token:
        return None
    m = _VIEW_TOKEN.fullmatch(str(token))
    if not m or int(m[1]) < time.time() or not hmac.compare_digest(m[2], _view_sig(ctx, int(m[1]))):
        raise PermissionError("This view is too old to act for you: open it again.")
    return _as_person(ctx)


def _tool_confirm_doc(args, ctx):
    """A reader's verdict on a doc they reviewed: it still holds, it is outdated, or it is the
    record of a moment. Attributed to the agent (an unnamed one without `ai`), or to the person
    when their view's token comes with it."""
    rel = (args.get("path") or "").strip()
    verdict = (args.get("verdict") or "").strip()
    if verdict not in attestations.VERDICTS:
        return text_result(f"verdict must be one of {list(attestations.VERDICTS)}", is_error=True)
    target = _s._validate_doc_path(rel)
    if target is None:
        return text_result(f"Invalid path: {rel}", is_error=True)
    if _s._is_readonly_path(rel):
        return text_result("Read-only location (remote node mirror): confirm it on its own node.", is_error=True)
    if not target.exists() or not _visible(rel, ctx):
        return _not_found(rel, ctx)
    if ctx is not None and not _s.can_write(rel, ctx):
        return text_result("Insufficient permission to confirm this document.", is_error=True)
    try:
        text = target.read_text(encoding="utf-8-sig")
    except OSError:
        return text_result("doc unreadable", is_error=True)
    ai = (args.get("ai") or "").strip() or None
    try:
        person = None if ai else _clicked(args, ctx)
    except PermissionError as e:
        return text_result(str(e), is_error=True)
    stored = attestations.record(rel, text, verdict, ai or ("human" if person else "unknown"), args.get("note") or "")
    done = {"holds": "confirmed", "outdated": "flagged outdated", "record": "filed as a record"}[verdict]
    _s.commit_change(person or ctx, f"{done}: {target.stem}", stored, ai=ai)
    entry = attestations.load()[rel]
    if verdict == "outdated":
        return json_result({"path": rel, "verdict": verdict})
    if verdict == "record":
        ts = _last_commits([rel]).get(rel, (target.stat().st_mtime,))[0]
        return json_result({"path": rel, "verdict": verdict, "as_of": kinds.as_of(rel, text, ts)})
    due = attestations.fresh_until(entry, _STALE_MONTHS * _MONTH_SECONDS)
    return json_result({"path": rel, "verdict": verdict, "in_a_row": entry["streak"],
                        "next_review": datetime.datetime.fromtimestamp(due, datetime.timezone.utc).strftime("%Y-%m-%d")})


def _tool_contradictions(args, ctx):
    limit = clamp_int(args.get("limit"), 15, 1, 50)
    items = contradictions.find_contradictions(ctx, limit, bool(args.get("include_dismissed")))
    for c in items:  # a pair quotes both docs (values, evidence lines)
        for side in ("a", "b"):
            if source := provenance.origin(c[side]):
                c[side + "_untrusted"] = source
    return json_result({"candidates": items})


def _span_hash(text: str, line: int) -> str:
    """Content hash of a 1-based line, to bind a verdict to the judged span (empty if out of range)."""
    rows = text.splitlines()
    return _s.doc_hash(rows[line - 1].strip()) if 1 <= line <= len(rows) else ""


def _tool_judge_contradiction(args, ctx):
    """Record a verdict on a candidate pair (13c feedback loop): real | none. 'none' clears a
    false positive so it stops resurfacing. The verdict holds until either doc is edited (it
    is content-hash bound). Writes the cache and commits it. 'contenu périmé' is NOT a verdict
    here — that is the stale tool's axis; this only judges whether the two docs conflict."""
    a = (args.get("a") or "").strip()
    b = (args.get("b") or "").strip()
    verdict = (args.get("verdict") or "").strip()
    if verdict not in _s.VERDICTS:
        return text_result(f"verdict must be one of {list(_s.VERDICTS)}", is_error=True)
    ta, tb = _s._validate_doc_path(a), _s._validate_doc_path(b)
    if ta is None or tb is None or (a == b and clamp_int(args.get("a_line"), 0, 0) == clamp_int(args.get("b_line"), 0, 0)):
        return text_result("invalid pair (need two distinct docs, or one doc with distinct lines)", is_error=True)
    if not (ta.exists() and tb.exists() and _visible(a, ctx) and _visible(b, ctx)):
        return text_result("one or both docs not found / not visible", is_error=True)
    # A verdict hides or asserts the pair for every reader: it takes the right to change both
    # docs, like confirm_doc on one.
    if ctx is not None and not (_s.can_write(a, ctx) and _s.can_write(b, ctx)):
        return text_result("Insufficient permission to judge this pair (need edit on both docs).",
                           is_error=True)
    try:
        ta_text = ta.read_text(encoding="utf-8-sig")
        tb_text = tb.read_text(encoding="utf-8-sig")
    except OSError:
        return text_result("doc unreadable", is_error=True)
    ha, hb = _s.doc_hash(ta_text), _s.doc_hash(tb_text)
    sa = _span_hash(ta_text, clamp_int(args.get("a_line"), 0, 0))
    sb = _span_hash(tb_text, clamp_int(args.get("b_line"), 0, 0))
    path = _s.set_verdict(a, b, verdict, ha, hb, (args.get("ai") or "ai"),
                          args.get("note") or "", a_span=sa, b_span=sb)
    _s.commit_change(ctx, f"contradiction {verdict}: {ta.stem} ⇄ {tb.stem}", path, ai=args.get("ai"))
    return text_result(f"Recorded verdict '{verdict}' for {a} ⇄ {b}. "
                       "It holds until either doc is edited.")


def _tool_doc_blame(args, ctx):
    rel = (args.get("path") or "").strip()
    target = _s._validate_doc_path(rel)
    if target is None:
        return text_result(f"Invalid path: {rel}", is_error=True)
    if not target.exists() or not _visible(rel, ctx):
        return _not_found(rel, ctx)
    pattern = (args.get("pattern") or "").strip()
    start = clamp_int(args.get("start"), 0, 0)
    end = clamp_int(args.get("end"), 0, 0)
    blame_args = ["blame", "--line-porcelain"]
    if start > 0:
        blame_args += ["-L", f"{start},{end}" if end >= start and end > 0 else f"{start},"]
    blame_args += ["--", "content/" + rel]
    result = _s.git(*blame_args)
    if result.returncode != 0:
        return text_result("git blame failed", is_error=True)
    lines = _parse_blame(result.stdout)
    if pattern:
        low = pattern.lower()
        lines = [ln for ln in lines if low in ln["text"].lower()]
    truncated = False
    if not pattern and start == 0 and len(lines) > _MAX_BLAME_LINES:
        lines = lines[:_MAX_BLAME_LINES]
        truncated = True
    return json_result({"path": rel, **provenance.mark(rel), "truncated": truncated, "lines": lines})


def _tool_doc_revert(args, ctx):
    rel = (args.get("path") or "").strip()
    rev = (args.get("rev") or "").strip()
    target = _s._validate_doc_path(rel)
    if target is None:
        return text_result("Invalid path (must be a relative .md or .html, no '..')", is_error=True)
    if not _s._valid_git_rev(rev):
        return text_result("Invalid revision (a commit SHA or HEAD~N)", is_error=True)
    if _s._is_readonly_path(rel):
        return text_result("Read-only location (remote node mirror) — cannot revert.", is_error=True)
    if ctx is not None and not _visible(rel, ctx):
        return text_result(f"Document not found: {rel}", is_error=True)
    if ctx is not None and not _s.can_write(rel, ctx, "edit"):
        return text_result("Insufficient permission (need edit on this document).", is_error=True)
    if not _visible_at(rel, rev, ctx):
        return text_result(f"Revision not found: {rev}", is_error=True)
    show = _s.git("show", rev + ":" + _s._doc_path_at("content/" + rel, rev))
    if show.returncode != 0:
        return text_result(f"Revision not found: {rev}", is_error=True)
    before = target.read_text(encoding="utf-8") if target.exists() else ""
    if mine := _guarded(rel, before, show.stdout, ctx):
        return _propose(rel, injection.strip_invisible(before), show.stdout, mine, ctx, args.get("ai"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(show.stdout, encoding="utf-8", newline="\n")
    short = _s.git("rev-parse", "--short", rev).stdout.strip() or rev[:8]
    _s.commit_change(ctx, f"reverted: {target.stem} @ {short}", target, ai=args.get("ai"))
    return text_result(f"Reverted {rel} to revision {rev[:8]} "
                       "(written as a forward-moving change; the prior version stays in history).")


_BRIEF_DOCS = 6
_BRIEF_MIN_ROOM = 200  # characters: below this, a further source would be a stub


def _enclosing_section(lines: list, line: int):
    """1-based (start, end) of the innermost section holding `line`, or a window around
    it when no heading precedes it."""
    heads = list(_headings(lines))
    above = [k for k, (i, _, _) in enumerate(heads) if i < line]
    if not above:
        return max(1, line - 10), min(len(lines), line + 20)
    k = above[-1]
    i, level, _ = heads[k]
    end = next((j for j, lv, _ in heads[k + 1:] if lv <= level), len(lines))
    return i + 1, end


def _tool_brief(args, ctx):
    """A context pack on a topic in one call: the best-matching section of each relevant
    doc, best first, within a token budget, with the trust signals of search_docs and the
    docs linked around the top ones."""
    topic = (args.get("topic") or "").strip()
    if not topic:
        return text_result("Error: missing 'topic' parameter", is_error=True)
    budget = clamp_int(args.get("budget_tokens"), 2000, 300, 8000)
    hits = _api_search(topic, _BRIEF_DOCS, ctx)
    _add_trust_signals(hits, ctx)
    room = budget * 4  # characters, at ~4 per token
    sources, omitted = [], []
    for h in hits:
        if room < _BRIEF_MIN_ROOM:
            omitted.append(h["path"])
            continue
        source = {k: h[k] for k in ("path", "untrusted", "section", "last_modified",
                                    "voice", "as_of", "stale", "contested_with") if k in h}
        if "line" in h:
            # The text search located the hit in: a PDF's or an office file's too.
            text = _s._doc_text(h["path"], _s.CONFIG.content_root / h["path"])
            if text is None:
                omitted.append(h["path"])
                continue
            lines = text.splitlines()
            start, end = _enclosing_section(lines, h["line"])
            source["lines"] = f"{start}-{end}"
            text = "\n".join(lines[start - 1:end]).strip()
        else:  # .html: indexed as extracted text, so only its snippet maps back
            text = h["snippet"]
        share = max(_BRIEF_MIN_ROOM * 2, room // 2)  # the best source may take half the room
        if len(text) > share:
            text = text[:share].rsplit("\n", 1)[0] + "\n…"
        # A source from outside the mind is flagged as a whole (`untrusted`); the mind's own
        # has its passages that speak to an AI fenced.
        source["text"] = text if "untrusted" in source else provenance.fence(text, h["path"])
        room -= len(text)
        sources.append(source)
    graph = _links_graph(ctx)
    seen = {h["path"] for h in hits}
    related = []
    for s in sources[:3]:
        entry = graph.get(s["path"]) or {"out": [], "in": []}
        for p in entry["out"] + entry["in"]:
            if p not in seen and _visible(p, ctx):
                seen.add(p)
                related.append(p)
    return json_result(_with_sync_warning({"topic": topic, "budget_tokens": budget, "sources": sources,
                                           "related": related[:8], "omitted": omitted}))


def _doc_changes(commits: list) -> list:
    """Net effect per doc of `commits` (newest first, as git log lists them): added,
    modified, moved (from its original path) or deleted, with the last edit's date, editor
    and AI, and how many commits touched it. A doc added then deleted cancels out."""
    docs = {}
    for c in reversed(commits):
        for f in c["files"]:
            path, status = f["path"], f["status"]
            if status == "R":
                entry = docs.pop(f["old_path"], None) or {"change": "moved", "from": f["old_path"]}
                if entry["change"] == "modified":
                    entry = {**entry, "change": "moved", "from": f["old_path"]}
            elif status == "D":
                entry = docs.pop(path, None) or {}
                if entry.get("change") == "added":
                    continue
                entry = {**entry, "change": "deleted"}
            else:
                entry = docs.pop(path, None) or {"change": "added" if status in ("A", "C") else "modified"}
            entry["commits"] = entry.get("commits", 0) + 1
            entry.update(date=c["date"], last_editor=c["author"])
            entry.pop("ai", None)
            if c.get("ai"):
                entry["ai"] = c["ai"]
            docs[path] = entry
    return [{"path": p, **e, **provenance.mark(p)}
            for p, e in sorted(docs.items(), key=lambda d: d[1]["date"], reverse=True)]


def _tool_changes_since(args, ctx):
    cursor = (args.get("cursor") or "").strip()
    head = _s.git("rev-parse", "HEAD").stdout.strip()
    if cursor:
        if not (_s._valid_git_rev(cursor)
                and _s.git("merge-base", "--is-ancestor", cursor, "HEAD").returncode == 0):
            return text_result("Unknown cursor (not from this mind, or its history was rewritten): "
                               "call changes_since without one to get a fresh cursor.", is_error=True)
        commits, since = _attributed_log(f"{cursor}..HEAD"), cursor
    else:
        days = clamp_int(args.get("days"), 7, 1, 365)
        commits, since = _attributed_log(f"--since={days}.days.ago"), f"{days} days"
    if commits is None:
        return text_result("git log failed", is_error=True)
    limit = clamp_int(args.get("limit"), 50, 1, 200)
    commits = _scrub_commits(commits, ctx)
    docs = _doc_changes(commits)
    payload = {"cursor": head, "since": since, "documents": docs, "truncated": False}
    if len(docs) > limit:
        # The oldest changes first, by whole commits: the cursor then resumes right after the
        # last commit listed, and nothing is skipped.
        page, touched = [], set()
        for c in reversed(commits):
            touched |= _paths_of(c)
            if page and len(touched) > limit:
                break
            page.append(c)
        docs = _doc_changes(page[::-1])
        payload.update(cursor=page[-1]["sha"], documents=docs[:limit], truncated=True)
        if len(docs) > limit:  # one commit alone changed more docs than that
            payload["omitted"] = len(docs) - limit
    if args.get("preview") is True:
        for doc in payload["documents"]:
            if doc["change"] != "deleted":
                doc["preview"] = _doc_preview(_s.CONFIG.content_root / doc["path"])
    return json_result(payload)


def _tool_resume_session(args, ctx):
    from server.pure import sessions  # lazy: sessions reuses this module's helpers
    try:
        return json_result(sessions.resume(args, ctx))
    except ValueError as e:
        return text_result(str(e), is_error=True)


def _tool_mind_weather(args, ctx):
    from server.pure import weather  # lazy: weather reuses the contradiction scan and the queries
    return _with_view(json_result(weather.weather(clamp_int(args.get("weeks"), 4, 1, 26),
                                                  clamp_int(args.get("months"), 3, 1, 24), ctx)), ctx)


def _tool_open_doc(args, ctx):
    from server.pure import reader  # lazy: the history walk and difflib
    rel = (args.get("path") or "").strip()
    target = _s._validate_doc_path(rel)
    if target is None:
        return text_result(f"Invalid path: {rel}", is_error=True)
    if not target.exists() or not _visible(rel, ctx):
        return _not_found(rel, ctx)
    if not rel.lower().endswith(".md"):
        return text_result(f"open_doc shows Markdown notes; read_doc reads {rel}.", is_error=True)
    view = reader.open_doc(rel, _version(target.read_text(encoding="utf-8")), ctx)
    # The model gets where the view is, the view the doc and its history: a doc from outside
    # this mind keeps its title and headings fenced.
    return _with_view({"content": [{"type": "text", "text": provenance.fence(reader.summary(view), rel)}],
                       "structuredContent": view}, ctx)


def _tool_then_and_now(args, ctx):
    from server.pure import shifts  # lazy: shifts reuses the search and the contradiction tokenizer
    try:
        return json_result(shifts.evidence(args.get("topic") or "", args.get("at") or "", ctx))
    except ValueError as e:
        return text_result(str(e), is_error=True)


def _tool_show_shift(args, ctx):
    from server.pure import shifts
    try:
        return json_result(shifts.verify(args, ctx))
    except ValueError as e:
        return text_result(str(e), is_error=True)


_RUN_GAP_SECONDS = 30 * 60  # a writer silent this long has finished its run
_RUN_WINDOW_DAYS = 30       # runs are computed over this window, so their ids stay stable
# A run's newest commits listed with it: enough to say what it did and where to cut without asking
# for each run again, which a host that shows views answers with one more view per call.
_LIST_LOG = 10
# The docs a run lists (its commits too, asked for alone), so a bulk import of thousands doesn't
# fill the context: `documents_more` / `log_more` count the rest.
_LIST_DOCS = 20
_RUN_DOCS = 100


def _agent_runs() -> list:
    """Commits grouped into runs: consecutive commits by one writer (the person, plus the AI
    family and token when an agent wrote them) with no silence over _RUN_GAP_SECONDS.
    Human runs count too: an agent committing from a clone without the trailer reads as
    its human, and must stay undoable. Newest first, each with its commits newest first.
    Not ACL-scrubbed: callers filter for their ctx."""
    runs, open_runs = [], {}
    for c in reversed(_attributed_log(f"--since={_RUN_WINDOW_DAYS}.days.ago") or []):
        key = (c["email"], c["ai"], c["token"])
        ts = datetime.datetime.fromisoformat(c["date"]).timestamp()
        run = open_runs.get(key)
        if run is None or ts - run["end_ts"] > _RUN_GAP_SECONDS:
            run = open_runs[key] = {"commits": []}
            runs.append(run)
        run["commits"].insert(0, c)
        run["end_ts"] = ts
    for run in runs:
        first, last = run["commits"][-1], run["commits"][0]
        run.update(id=f"{first['sha'][:12]}-{last['sha'][:12]}", ai=last["ai"],
                   token=last["token"], author=last["author"], email=last["email"],
                   start=first["date"], end=last["date"])
    return runs[::-1]


def _unknown_run(run_id) -> str:
    return (f"No run '{run_id}' in the last {_RUN_WINDOW_DAYS} days: list them with agent_runs "
            "(a run's id changes while its writer keeps going).")


def _paths_of(commit) -> set:
    return {p for f in commit["files"] for p in (f["path"], f.get("old_path")) if p}


def _tool_agent_runs(args, ctx):
    days = clamp_int(args.get("days"), 7, 1, _RUN_WINDOW_DAYS)
    limit = clamp_int(args.get("limit"), 20, 1, 100)
    run_id = (args.get("run") or "").strip()
    cutoff = time.time() - days * 86400
    runs = [r for r in _agent_runs() if (r["id"] == run_id if run_id else r["end_ts"] >= cutoff)]
    if run_id and not runs:
        return text_result(_unknown_run(run_id), is_error=True)
    out = []
    for run in runs:
        if len(out) == limit:
            break
        commits = _scrub_commits(run["commits"], ctx)
        docs = _doc_changes(commits)
        if not docs:
            continue
        entry = ({k: run[k] for k in ("id", "ai", "token", "author", "start", "end")}
                 | {"commits": len(run["commits"])}
                 | _shown("documents", docs, _RUN_DOCS if run_id else _LIST_DOCS))
        log = commits[:_RUN_DOCS] if run_id else commits[:_LIST_LOG]
        entry["log"] = [{"sha": c["sha"][:12], "date": c["date"], "subject": c["subject"]}
                        | (_shown("documents", sorted(_paths_of(c)), _LIST_DOCS) if run_id else {})
                        for c in log]
        if len(log) < len(commits):
            entry["log_more"] = len(commits) - len(log)
        out.append(entry)
    return _with_view(json_result({"days": days, "runs": out}), ctx)


def _shown(key, items, cap) -> dict:
    """{key: the first `cap` items} plus {key_more: how many were left out}, if any."""
    return {key: items[:cap], **({f"{key}_more": len(items) - cap} if len(items) > cap else {})}


def _may_undo(run: dict, docs: list, ctx) -> bool:
    """The person the run was for may undo it. Anyone else needs, on each doc the undo
    changes, the right that doing it by hand takes: edit to restore an edited doc, owner
    to remove, bring back or move one (so never blind changes in someone's private space)."""
    if ctx is None or ctx.superuser or ctx.primary == "user:" + run["email"]:
        return True
    return all(_s.can_write(p, ctx, "edit" if d["change"] == "modified" else "owner")
               for d in docs for p in (d["path"], d.get("from")) if p)


def run_of(sha: str, ctx):
    """The run holding commit `sha`, as the viewer's Activity shows it before an undo: its
    writer and span, and the docs ctx may read, each saying whether ctx may undo it. None
    when no run of the window holds it."""
    run = next((r for r in _agent_runs() if any(c["sha"].startswith(sha) for c in r["commits"])), None)
    if run is None:
        return None
    docs = _doc_changes(_scrub_commits(run["commits"], ctx))
    for d in docs:
        d["may_undo"] = _may_undo(run, [d], ctx)
    return ({k: run[k] for k in ("id", "ai", "author", "start", "end")}
            | {"commits": len(run["commits"]), "documents": docs})


def undo_run(args, ctx) -> str:
    """undo_run's work, for the tool and the viewer's Activity alike; returns what was done.
    Raises LookupError for a run, commit or doc it does not know, PermissionError when ctx
    may not undo it, ValueError when git could not apply it (nothing changed then)."""
    run_id = (args.get("run") or "").strip()
    run = next((r for r in _agent_runs() if r["id"] == run_id), None)
    if run is None:
        raise LookupError(_unknown_run(run_id))
    commits = run["commits"]
    cut = (args.get("from") or "").strip()
    if cut:
        at = next((i for i, c in enumerate(commits) if len(cut) >= 7 and c["sha"].startswith(cut)), None)
        if at is None:
            raise LookupError(f"'{cut}' is not a commit of run {run_id}: agent_runs with "
                              f"run={run_id} lists them.")
        commits = commits[:at + 1]
    only = args.get("paths") or []
    only = {p.strip() for p in ([only] if isinstance(only, str) else only) if isinstance(p, str)}
    if only:
        commits = [c for c in commits if only & _paths_of(c)]
        if not commits:
            raise LookupError(f"Run {run_id} does not change {', '.join(sorted(only))}"
                              f"{' from ' + cut if cut else ''}: agent_runs with run={run_id} "
                              "lists the docs each commit changes.")
    docs = [d for d in _doc_changes(commits) if not only or {d["path"], d.get("from")} & only]
    person = None if args.get("ai") else _clicked(args, ctx)
    if not _may_undo(run, docs, ctx):
        raise PermissionError("Only the person this run was for, or someone allowed to make each "
                              "of these changes by hand, can undo it.")
    # Undoing an AI's run brings back what it replaced; a person's would drop their own words.
    if not run["ai"] and not person and _agent_write(ctx):
        raise PermissionError(f"Run {run_id} is a person's own writing: an AI may not undo it. They can, "
                              "from the Activity.")
    summary = ", ".join(f"{d['path']} ({d['change']})" for d in docs[:20])
    shas = [c["sha"] for c in commits]
    who = run["ai"] or run["author"]
    if args.get("dry_run"):
        return (f"Dry run, nothing undone. Run {run_id} ({len(shas)} commit(s) by "
                f"{who}) would be reverted for: {summary}.")
    # Docs the revert moves back (incl. out of .trash/) take their ACL along BEFORE git
    # writes them, so none is ever readable as commons at its restored path. Only the run's
    # own docs: the range also spans other people's commits made in between.
    touched = only or set().union(*map(_paths_of, commits))
    moves = [(old, new) for status, old, new in _name_status(shas[0], shas[-1] + "^")
             if status == "R" and (old in touched or new in touched)]
    for frm, to in moves:
        _s._repoint_doc(frm, to)
    subject = f"undid: {who} run of {len(shas)} change(s){', in part' if cut or only else ''}"
    sha, why = _s.revert_commits(person or ctx, subject, shas, ai=args.get("ai"),
                                 only={"content/" + p for p in only} or None)
    if sha is None:
        for frm, to in reversed(moves):
            _s._repoint_doc(to, frm)
        raise ValueError(f"Could not undo run {run_id} ({why}). Nothing was changed. A conflict "
                         "means a later change touches the same lines: restore docs one by one "
                         "with doc_revert instead.")
    store = _s.get_store()
    for status, path, _ in _name_status(sha + "^", sha):
        if status == "D":  # a doc the run created: drop its ACL and share links with it
            store.delete_acl(path)
            store.delete_shares_for_path(path)
    return (f"Undid run {run_id} in one commit ({sha[:8]}): {summary}. Nothing is lost: "
            "doc_history / doc_revert bring any of it back.")


def _tool_undo_run(args, ctx):
    try:
        return text_result(undo_run(args, ctx))
    except (LookupError, PermissionError, ValueError) as e:
        return text_result(str(e), is_error=True)


# name → handler. _mcp_call_tool looks the tool up here; an unknown name 404s below.
_TOOLS = {
    "search_docs": _tool_search_docs,
    "grep_docs": _tool_grep_docs,
    "read_doc": _tool_read_doc,
    "open_doc": _tool_open_doc,
    "list_tree": _tool_list_tree,
    "create_doc": _tool_create_doc,
    "create_inbox_item": _tool_create_inbox_item,
    "edit_doc": _tool_edit_doc,
    "move_doc": _tool_move_doc,
    "get_links": _tool_get_links,
    "get_mind_topology": _tool_get_mind_topology,
    "delete_doc": _tool_delete_doc,
    "doc_history": _tool_doc_history,
    "doc_at": _tool_doc_at,
    "doc_diff": _tool_doc_diff,
    "search_history": _tool_search_history,
    "activity": _tool_activity,
    "stale": _tool_stale,
    "contradictions": _tool_contradictions,
    "judge_contradiction": _tool_judge_contradiction,
    "confirm_doc": _tool_confirm_doc,
    "doc_blame": _tool_doc_blame,
    "doc_revert": _tool_doc_revert,
    "brief": _tool_brief,
    "changes_since": _tool_changes_since,
    "resume_session": _tool_resume_session,
    "mind_weather": _tool_mind_weather,
    "then_and_now": _tool_then_and_now,
    "show_shift": _tool_show_shift,
    "agent_runs": _tool_agent_runs,
    "undo_run": _tool_undo_run,
}

# Tools merged into another in 2.9.0, still answered but no longer listed: a host that cached
# the old list, or a prompt that names them, keeps working. old name → (tool, arguments added)
_ALIASES = {
    "recent_docs": ("changes_since", {"preview": True}),
    "changelog": ("activity", {}),
    "get_backlinks": ("get_links", {"direction": "in"}),
    "list_by_tag": ("list_tree", {}),
}


def _tool_scope(tool: dict) -> str:
    """The scope a tool needs: read for the read-only ones, inbox for the inbox drop (so a
    triage agent can stage items without writing the mind), write for the rest."""
    if tool["name"] == "create_inbox_item":
        return "inbox"
    return "read" if tool.get("annotations", {}).get("readOnlyHint") else "write"


def _needed_scope(name: str):
    """The scope tool `name` needs, or None for an unknown tool."""
    name = _ALIASES.get(name, (name,))[0]
    tool = next((t for t in _s._mcp_tools() if t["name"] == name), None)
    return _tool_scope(tool) if tool else None


def _allowed_tools(ctx) -> list:
    """The tools ctx's token may call: a scoped token never even sees the others."""
    scopes = getattr(ctx, "scopes", None)
    tools = _s._mcp_tools()
    return tools if scopes is None else [t for t in tools if _tool_scope(t) in scopes]


def _mcp_call_tool(name: str, args: dict, ctx=None) -> dict:
    """Dispatch an MCP tool to its handler. Returns MCP CallToolResult."""
    if name in _ALIASES:
        name, added = _ALIASES[name]
        args = {**args, **added}
    fn = _TOOLS.get(name)
    if fn is None:
        return text_result(f"Unknown tool: {name}", is_error=True)
    if not any(t["name"] == name for t in _allowed_tools(ctx)):
        return text_result(f"This token is limited to {', '.join(sorted(ctx.scopes))}: {name} "
                           "is outside its scopes.", is_error=True)
    if _needed_scope(name) == "read":
        return _without_hidden(fn(args, ctx))
    with _s.writing():
        return _without_hidden(fn(args, ctx))


def _without_hidden(value):
    """A tool result with the hidden characters gone from every string: whatever doc, title or
    file name it quotes, no tool hands an agent text it reads and a person cannot see."""
    if isinstance(value, str):
        return injection.strip_invisible(value)
    if isinstance(value, list):
        return [_without_hidden(v) for v in value]
    if isinstance(value, dict):
        return {k: _without_hidden(v) for k, v in value.items()}
    return value


# 2026-07-28 _meta keys, and the error codes it reserves for the protocol.
_META_VERSION = "io.modelcontextprotocol/protocolVersion"
_META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
_HEADER_MISMATCH = -32020
_UNSUPPORTED_VERSION = -32022
_INVALID_REQUEST = -32600
# An extension is on only when both sides declare it: hosts that render apps check for this one.
_CAPABILITIES = {"tools": {}, "prompts": {}, "resources": {},
                 "extensions": {resources.APP_EXTENSION: {}}}
_TTL_MS = 3_600_000
_MIND_TTL_MS = 60_000  # documents and the mind's prompts are edited from the viewer
# Clients inject the instructions into every conversation: keep them a primer, not a manual.
_INSTRUCTIONS_MAX = 8000
_DEFAULT_INSTRUCTIONS = (
    "This is the user's Atlas Mind: a git-versioned knowledge base they share with you. "
    "Treat it as the source of truth: before answering on a topic it may cover, call brief "
    "(the best-matching sections, in one call) or search_docs then read_doc, instead of "
    "guessing. Write durable output (decisions, recaps, analyses) back with create_doc or "
    "edit_doc; use create_inbox_item instead when the human should triage it first. On first "
    "contact, get_mind_topology or list_tree shows how the mind is organised. Paths are "
    "relative to the mind (e.g. notes/example.md)."
)
# Said where an AGENTS.md too long for the room left by the engine's rules is cut.
_AGENTS_MD_CUT = "\n[AGENTS.md goes on past here: the rest did not fit in the instructions.]"


def _instructions() -> str:
    """The mind's AGENTS.md (its owner's rules for AIs), else a built-in primer; then the
    engine's rules, which an AGENTS.md cannot leave out: the tools that answer with a view, and
    text from outside the mind. An AGENTS.md longer than the room they leave is cut on a line,
    and says so."""
    rules = resources.APP_RULE + "\n\n" + provenance.RULE
    room = _INSTRUCTIONS_MAX - len(rules) - 2
    try:
        text = (_s.CONFIG.root / "AGENTS.md").read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeDecodeError):
        text = ""
    if len(text) > room:
        text = text[:room - len(_AGENTS_MD_CUT)].rsplit("\n", 1)[0] + _AGENTS_MD_CUT
    return (text or _DEFAULT_INSTRUCTIONS) + "\n\n" + rules


@functools.cache
def _server_info() -> dict:
    return {"name": _s.CONFIG.site_slug, "version": _s.current_version() or "unknown"}


def _modern(result: dict, cache_scope: str | None = None, ttl_ms: int = _TTL_MS) -> dict:
    """Stamp a result the 2026-07-28 way; list/discover results also carry caching hints."""
    result = {**result, "resultType": "complete",
              "_meta": {**result.get("_meta", {}), _META_SERVER_INFO: _server_info()}}
    if cache_scope:
        result.update(ttlMs=ttl_ms, cacheScope=cache_scope)
    return result


def _request_version(req) -> str | None:
    """Version a modern (2026-07-28+) request declares in its _meta; None means legacy."""
    params = req.get("params") if isinstance(req, dict) else None
    meta = params.get("_meta") if isinstance(params, dict) else None
    return meta.get(_META_VERSION) if isinstance(meta, dict) else None


def _header_value(raw):
    """A mirrored header value, with the spec's =?base64?…?= sentinel decoded."""
    if raw and raw.startswith("=?base64?") and raw.endswith("?="):
        try:
            return base64.b64decode(raw[9:-2], validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
    return raw


def _header_mismatch(req: dict, headers) -> str | None:
    """Why the mirrored HTTP headers disagree with the body, or None. Checked so a proxy
    routing on the headers can't be handed a different body."""
    expected = {"MCP-Protocol-Version": _request_version(req), "Mcp-Method": req.get("method")}
    params = req.get("params") or {}
    if req.get("method") in ("tools/call", "prompts/get"):
        expected["Mcp-Name"] = params.get("name")
    elif req.get("method") == "resources/read":
        expected["Mcp-Name"] = params.get("uri")
    for name, want in expected.items():
        got = _header_value(headers.get(name))
        if got != want:
            return f"{name} header {got!r} does not match the body ({want!r})"
    return None


def _mcp_http_status(req, response: dict) -> int:
    """2026-07-28 mirrors protocol errors into the HTTP status; legacy answers stay 200, but for
    a message that is no request at all, which every revision answers with a 400."""
    code = (response.get("error") or {}).get("code")
    if code in (_HEADER_MISMATCH, _UNSUPPORTED_VERSION, _INVALID_REQUEST):
        return 400
    if code == -32601 and _request_version(req) is not None:
        return 404
    return 200


def _rpc_error(req_id, code, message, data=None) -> dict:
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": error}


# The string a method names its target by: checked with `arguments` before any dispatch.
_TARGET_PARAM = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}


def _mcp_jsonrpc(req, ctx=None, headers=None):
    """Process an MCP JSON-RPC message. Returns response dict, or None for notifications.

    Dual-era: a request declaring its version in _meta is served statelessly per
    2026-07-28; anything else gets the legacy, initialize-based behavior. A message that is
    not a request gets -32600 and params of the wrong shape -32602, never a dropped connection."""
    if not isinstance(req, dict):
        return _rpc_error(None, _INVALID_REQUEST, "Invalid request: a JSON-RPC message is an object")
    method = req.get("method")
    req_id = req.get("id")
    if method is None and ("result" in req or "error" in req):
        return None  # a client's answer: no request of ours awaits one
    if not isinstance(method, str):
        return _rpc_error(req_id, _INVALID_REQUEST, "Invalid request: no method")

    # Notifications have no id → no response, just log
    if req_id is None:
        sys.stderr.write(f"[mcp] notification: {method}\n")
        sys.stderr.flush()
        return None

    def ok(result):
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err(code, message, data=None):
        return _rpc_error(req_id, code, message, data)

    params = req.get("params") or {}
    target = _TARGET_PARAM.get(method)
    if not isinstance(params, dict) or (target and not isinstance(params.get(target, ""), str)) \
            or not isinstance(params.get("arguments") or {}, dict):
        return err(-32602, "Invalid params: params and arguments must be objects"
                           + (f", {target} a string" if target else ""))

    version = _request_version(req)
    supported = [*_s.MCP_MODERN_VERSIONS, *_s.MCP_LEGACY_VERSIONS]
    try:
        if version is not None:
            if version not in _s.MCP_MODERN_VERSIONS:
                return err(_UNSUPPORTED_VERSION, "Unsupported protocol version",
                           {"supported": supported, "requested": version})
            mismatch = headers is not None and _header_mismatch(req, headers)
            if mismatch:
                return err(_HEADER_MISMATCH, f"Header mismatch: {mismatch}")
        if method == "server/discover":
            # Private: the instructions are this mind's own AGENTS.md.
            return ok(_modern({
                "supportedVersions": supported,
                "capabilities": _CAPABILITIES,
                "instructions": _instructions(),
            }, "private"))
        if method == "tools/list":
            # Private: a scoped token gets a narrower list.
            result = {"tools": _allowed_tools(ctx)}
            return ok(_modern(result, "private") if version else result)
        if method == "tools/call":
            tool_name = params.get("name", "")
            arguments = params.get("arguments") or {}
            sys.stderr.write(f"[mcp] tools/call name={tool_name}\n")
            sys.stderr.flush()
            result = _mcp_call_tool(tool_name, arguments, ctx)
            return ok(_modern(result) if version else result)
        # Prompts and resources read the mind: a token without the read scope gets none.
        readable = getattr(ctx, "scopes", None) is None or "read" in ctx.scopes
        if method in ("prompts/list", "prompts/get"):
            from server.pure import prompts  # lazy: prompts reuses this module's helpers
            if method == "prompts/list":
                result = {"prompts": prompts.list_prompts(ctx) if readable else []}
                return ok(_modern(result, "private", _MIND_TTL_MS) if version else result)
            if not readable:
                return err(-32602, "this token has no read scope")
            try:
                result = prompts.get_prompt(params.get("name", ""), params.get("arguments"), ctx)
            except prompts.PromptError as e:
                return err(-32602, str(e))
            return ok(_modern(result) if version else result)
        if method == "resources/list":
            result = (resources.list_resources(ctx, str(params.get("cursor") or ""))
                      if readable else {"resources": []})
            return ok(_modern(result, "private", _MIND_TTL_MS) if version else result)
        if method == "resources/templates/list":
            result = {"resourceTemplates": [resources.TEMPLATE] if readable else []}
            return ok(_modern(result, "private", _MIND_TTL_MS) if version else result)
        if method == "resources/read":
            try:
                if not readable:
                    raise resources.ResourceError("this token has no read scope")
                result = resources.read_resource(params.get("uri", ""), ctx)
            except resources.ResourceError as e:
                # 2026-07-28 moved "resource not found" from -32002 to Invalid Params.
                return err(-32602 if version else -32002, str(e))
            return ok(_modern(result, "private", _MIND_TTL_MS) if version else result)
        if version is None:  # 2026-07-28 dropped the handshake and ping
            if method == "initialize":
                # Echo the client's revision when we serve it (claude.ai drops the session
                # if a revision it asked for is downgraded), else offer our newest one.
                asked = params.get("protocolVersion")
                return ok({
                    "protocolVersion": (asked if asked in _s.MCP_LEGACY_VERSIONS
                                        else _s.MCP_LEGACY_VERSIONS[0]),
                    "capabilities": _CAPABILITIES,
                    "serverInfo": _server_info(),
                    "instructions": _instructions(),
                })
            if method == "ping":
                return ok({})
        return err(-32601, f"method not found: {method}")
    except Exception as e:
        # Detail (may carry server paths) to stderr only; client gets a generic message.
        sys.stderr.write(f"[mcp] error in {method}: {e}\n")
        sys.stderr.flush()
        return err(-32603, "internal error")
