"""The memory viewer: a private, read-only page for browsing what ONE API key may read.

Someone pastes their own agent API key (mem_...) into the page and browses that agent's
memories: its own, plus ones shared with it in the same account. It never shows another
account's memories, another agent's private memories, or anything about how many
accounts, agents or memories Memoria has. Phase 1 is read-only: no saving, editing,
sharing or deleting.

  GET /viewer                the page (no key needed to load it)
  GET /viewer/app.css        its style
  GET /viewer/app.js         its script
  GET /api/viewer/memories   needs "Authorization: Bearer <API key>". One page of the key's
                             memories, newest first. Query: q (word search), project, topic,
                             saved_by, outcome, limit (default 20, at most 100), offset.
  GET /api/viewer/meta       needs the key. The projects and topics this key can see, for
                             the page's filters.

Browsing here is FREE: it uses no billing actions (the MCP tools list_memories and
find_memory still cost 1 action each). Spam protection instead: a per-address limit
(limits.viewer_per_ip), the wrong-key lockout, and the account's own request limits, like
the MCP server. Paging is the other brake: 20 memories a page by default, at most 100.

The search here is plain word search (case-insensitive text in the note, reason or topic):
it never calls Cognee or Gemini. Only API keys work: this laptop's login passes don't
(the laptop's dashboard already covers those agents).
"""
import asyncio
from pathlib import Path

import accounts
import db
import identity
import limits
import memoria
import signup

PAGE_DIR = Path(__file__).resolve().parent / "viewer"
FILES = {"/viewer": ("index.html", "text/html; charset=utf-8"),
         "/viewer/": ("index.html", "text/html; charset=utf-8"),
         "/viewer/app.css": ("app.css", "text/css; charset=utf-8"),
         "/viewer/app.js": ("app.js", "text/javascript; charset=utf-8")}
API = ("/api/viewer/memories", "/api/viewer/meta")
PAGE_DEFAULT, PAGE_MAX = 20, 100
SECURITY_HEADERS = [  # (the same as the laptop's dashboard)
    (b"content-security-policy", b"default-src 'self'; img-src 'self' data:; "
                                 b"frame-ancestors 'none'; base-uri 'none'; form-action 'self'"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
]


class ViewerError(ValueError):
    """A request the viewer refuses, explained in plain words (HTTP 400)."""


def handles(path: str) -> bool:
    return path in FILES or path in API or path.startswith("/api/viewer/")


# ---------- reading this key's memories (database work: run in a worker thread) ----------

def _query(params: dict) -> dict:
    """The filters from the query string, checked."""
    def one(name):
        value = params.get(name, "")
        return value.strip() if isinstance(value, str) else ""
    q = one("q")
    if len(q) > memoria.MAX_LENGTHS["query"]:
        raise ViewerError(f"The search can be {memoria.MAX_LENGTHS['query']:,} characters at most.")
    topic = one("topic").strip("/") or None
    if topic and len(topic) > memoria.MAX_LENGTHS["topic"]:
        raise ViewerError(f"topic can be {memoria.MAX_LENGTHS['topic']} characters at most.")
    try:
        project = memoria._project_filter(one("project") or None)
        outcome = memoria._check_outcome_filter(one("outcome") or None)
    except memoria.MemoriaError as e:
        raise ViewerError(str(e)) from None
    try:
        limit = int(one("limit") or PAGE_DEFAULT)
        offset = int(one("offset") or 0)
    except ValueError:
        raise ViewerError("limit and offset must be whole numbers.") from None
    if offset < 0:
        raise ViewerError("offset can't be negative.")
    return {"q": q.lower(), "topic": topic, "project": project, "outcome": outcome,
            "saved_by": one("saved_by").lower() or None,
            "limit": max(1, min(limit, PAGE_MAX)), "offset": offset}


def memories_page(account: str, agent: str, params: dict) -> dict:
    """One page of the memories this agent may read, newest first (never ranked)."""
    f = _query(params)
    # Only the memories this agent may read: its own, plus ones shared with it in its own
    # account (the same check as list_memories). Newest first, by coalesce(updated_at,
    # created_at) and then ID.
    found = [m for m in db.visible_memories(account, agent, topic_under=f["topic"],
                                            saved_by=f["saved_by"], project=f["project"],
                                            latest_outcome=f["outcome"])
             if memoria.can_see(m, agent, account)]
    if f["q"]:  # plain word search: text in the note, reason or topic (no Cognee, no Gemini)
        found = [m for m in found
                 if f["q"] in f"{m['note']}\n{m['reason']}\n{m['topic']}".lower()]
    total = len(found)
    page = found[f["offset"]:f["offset"] + f["limit"]]
    memoria._flag_word_search(page, account)
    summaries = memoria._summaries(page)
    return {"memories": [memoria._with_outcomes(m, summaries[m["id"]]) for m in page],
            "paging": {"offset": f["offset"], "limit": f["limit"], "total": total,
                       "has_more": f["offset"] + len(page) < total}}


def meta(account: str, agent: str) -> dict:
    """Who this key is, and the projects and topics it can see (for the filters)."""
    visible = db.visible_memories(account, agent)
    topics = sorted({m["topic"] for m in visible if memoria.can_see(m, agent, account)},
                    key=str.lower)
    return {"account": account, "agent": agent,
            "projects": db.projects_for(account, agent), "topics": topics}


# ---------- the HTTP side ----------

async def _file(send, path: str) -> None:
    name, media_type = FILES[path]
    body = (PAGE_DIR / name).read_bytes()
    await send({"type": "http.response.start", "status": 200, "headers": [
        (b"content-type", media_type.encode()), (b"cache-control", b"no-store"),
        *SECURITY_HEADERS]})
    await send({"type": "http.response.body", "body": body})


async def _preflight(send, cors) -> None:
    await send({"type": "http.response.start", "status": 204, "headers": [
        *cors, (b"access-control-allow-methods", b"GET"),
        (b"access-control-allow-headers", b"authorization"),
        (b"access-control-max-age", b"600")]})
    await send({"type": "http.response.body", "body": b""})


def _too_many(wait: float, message: str, cors) -> tuple[int, dict, list]:
    seconds = max(1, round(wait))
    return 429, signup._error(f"{message} Try again in {seconds} seconds."), \
        [*cors, (b"retry-after", str(seconds).encode())]


async def _api(scope, path: str, cors) -> tuple[int, dict, list]:
    """Answer one API request: (status, JSON body, extra headers)."""
    ip = limits.client_ip(scope)
    # 1. Spam protection: too many requests from this address, or too many wrong keys?
    wait = limits.viewer_per_ip.blocked_for(ip) or limits.failed_logins.blocked_for(ip)
    if wait:
        return _too_many(wait, "Too many requests.", cors)
    limits.viewer_per_ip.hit(ip)

    # 2. Whose key is this? API keys only (never a login pass); never logged.
    auth = dict(scope.get("headers", [])).get(b"authorization", b"").decode(errors="replace")
    key = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    try:
        if not key.startswith(accounts.KEY_PREFIX):
            raise accounts.AccountError("not an API key")
        account, agent = await asyncio.to_thread(accounts.check_key, key)
    except accounts.AccountError:
        limits.failed_logins.hit(ip)
        return 401, signup._error("That API key isn't valid. Check you copied all of it "
                                  "(it starts with mem_)."), \
            [*cors, (b"www-authenticate", b"Bearer")]

    # 3. The account's own request limits, as on the MCP server (checked before counted).
    account_limits = await asyncio.to_thread(accounts.limits, account)
    if account_limits:
        who = identity.principal(account, agent)
        wait = limits.per_agent.blocked_for(who, account_limits["requests_per_minute"])
        if wait:
            return _too_many(wait, "This agent is sending too many requests.", cors)
        wait = limits.per_account.blocked_for(account,
                                              account_limits["account_requests_per_minute"])
        if wait:
            return _too_many(wait, "This account's agents are sending too many requests "
                                   "between them.", cors)
        limits.per_agent.hit(who)
        limits.per_account.hit(account)

    # 4. Read (free: no billing actions are used here).
    try:
        if path == "/api/viewer/memories":
            from urllib.parse import parse_qs
            raw = parse_qs(scope.get("query_string", b"").decode(errors="replace"))
            params = {k: v[0] for k, v in raw.items()}
            result = await asyncio.to_thread(memories_page, account, agent, params)
        else:
            result = await asyncio.to_thread(meta, account, agent)
    except ViewerError as e:
        return 400, signup._error(str(e)), cors
    return 200, result, cors


async def app(scope, receive, send) -> None:
    path, method = scope["path"], scope["method"]
    if path in FILES:
        if method not in ("GET", "HEAD"):
            return await signup._answer(send, 405, signup._error("Use GET."))
        return await _file(send, path)
    cors = signup._cors(scope)  # only the Memoria website (never "*")
    if method == "OPTIONS":
        return await _preflight(send, cors)
    if path not in API:
        return await signup._answer(send, 404, signup._error("Not found."), cors)
    if method != "GET":  # read-only: nothing here changes a memory
        return await signup._answer(send, 405, signup._error("Use GET."), cors)
    status, data, headers = await _api(scope, path, cors)
    await signup._answer(send, status, data, [*headers, (b"x-content-type-options", b"nosniff")])
