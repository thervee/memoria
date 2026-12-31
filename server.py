"""Memoria MCP server: gives AI agents shared long-term memory.

ONE Memoria server runs on this laptop and every agent connects to it at
    http://127.0.0.1:8765/mcp
(only this computer can reach that address). Running a single server means
agents never fight over the database files.

Agents must PROVE who they are. Every request needs the header
    Authorization: Bearer <login pass or API key>
  - this laptop's own agents use a login pass made with their secret key
    (identity.py, make_token.py); they belong to the built-in account "local".
  - developers' agents (when hosted online) use an API key (accounts.py), which
    says which account and agent they are.
Requests without a valid pass or key are refused with "401". Any agent or account
name the request claims for itself is ignored; only the proven identity is used.

Spam protection (limits.py): too many requests from one address or one agent,
too many wrong keys, or requests that are too big are refused before they reach
Memoria, with "429 Too Many Requests" or "413 Too Large".

Developers can also sign themselves up at /signup if the host turns it on
(MEMORIA_SIGNUP, see signup.py). It is off unless turned on.

The same server also serves the dashboard webpage at
    http://127.0.0.1:8765/dashboard
which opens without a password but only from this laptop (see dashboard.py).

Start it with start_memoria.bat (or: .venv\\Scripts\\python.exe server.py).
"""
import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.mcpserver import Context, MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

import accounts  # noqa: E402
import anchors  # noqa: E402
import backup  # noqa: E402
import billing  # noqa: E402
import dashboard  # noqa: E402
import demo  # noqa: E402
import identity  # noqa: E402
import limits  # noqa: E402
import memoria  # noqa: E402
import otc  # noqa: E402
import paths  # noqa: E402
import signup  # noqa: E402
import staking  # noqa: E402
import tokenprice  # noqa: E402
import viewer  # noqa: E402
import x402pay  # noqa: E402

# 127.0.0.1:8765 on this laptop; 0.0.0.0 and the host's PORT when online (see paths.py).
HOST, PORT = paths.HOST, paths.PORT
# Set ONLY by the login check below, never trusted from what a request sends.
AGENT_HEADER = "x-memoria-agent"
ACCOUNT_HEADER = "x-memoria-account"

# Sent to every client when it connects (MCP initialize), so agents use Memoria on
# their own, in any MCP client, without being asked.
AUTO_USE_INSTRUCTIONS = (
    "Memoria is this agent's long-term, signed memory. Use it automatically, without being "
    "asked:\n"
    "- At the start of a session, call start_context once and use what it returns. Don't "
    "call find_memory at the start too: call it later, only when you need something "
    "specific that start_context didn't include.\n"
    "- When you finish a task or learn something worth keeping (a decision, a fact, an "
    "outcome, a mistake to avoid), call save_memory once with a short standalone note, a "
    "clear topic like project/name, and the reason.\n"
    "- When working in a named project, pass project (e.g. the folder or git repo name) on "
    "start_context, find_memory and save_memory. If you leave project out, start_context "
    "includes every project, but save_memory saves to default.\n"
    "- Never save passwords, API keys, tokens, seed phrases or other secrets.\n"
    "- Save at most once per task, and don't save small talk."
)

__version__ = "0.6.0"  # sent to clients when they connect (see CHANGELOG.md)

mcp = MCPServer(
    "memoria",
    version=__version__,
    instructions=(
        "Memoria is your long-term memory. start_context gives you the most important things "
        "you (or other agents) already learned; find_memory looks up something specific. Save useful "
        "findings and decisions with save_memory, always with the reason, and with a source "
        "(a URL, transaction hash, file name or short note) whenever you have one. When something "
        "you remembered turns out to be outdated or wrong, use update_memory on it "
        "instead of saving a duplicate. Use delete_memory only for memories you wrote "
        "that are wrong and shouldn't be kept at all. Memories are private to you unless you share "
        "them with specific agent IDs (visibility='shared', shared_with=[...]). Every "
        "memory is signed; find_memory shows 'verified' or 'NOT verified' for each one: "
        "treat NOT verified memories with suspicion. Memories shared with you are read-only. "
        "A memory marked 'no source' says who "
        "claimed it but not where it came from, so it can't be checked.\n\n"
        + AUTO_USE_INSTRUCTIONS
    ),
)


async def _refuse(send, status: int, error: str, message: str, headers=()) -> None:
    body = json.dumps({"error": error, "message": message}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), *headers]})
    await send({"type": "http.response.body", "body": body})


async def _too_many(send, wait: float, message: str) -> None:
    seconds = max(1, round(wait))
    await _refuse(send, 429, "too_many_requests", f"{message} Try again in {seconds} seconds.",
                  [(b"retry-after", str(seconds).encode())])


def _capped(receive, most: int):
    """Stop reading a request body once it passes `most` bytes (for bodies sent in pieces)."""
    seen = 0

    async def wrapped():
        nonlocal seen
        message = await receive()
        if message["type"] == "http.request":
            seen += len(message.get("body", b""))
            if seen > most:
                return {"type": "http.disconnect"}
        return message
    return wrapped


# Lets MCP clients that run in a web browser use /mcp. Safe for any website: every request
# still needs an API key or login pass in its Authorization header (no cookies are used).
CORS_HEADERS = [
    (b"access-control-allow-origin", b"*"),
    (b"access-control-allow-methods", b"GET, POST, DELETE, OPTIONS"),
    (b"access-control-allow-headers",
     b"authorization, content-type, mcp-session-id, mcp-protocol-version"),
    (b"access-control-expose-headers", b"mcp-session-id"),
]


def _with_cors(send):
    """Add the CORS headers to every response sent through `send`."""
    async def wrapped(message):
        if message["type"] == "http.response.start":
            names = {k.lower() for k, _ in message.get("headers", [])}
            extra = [(k, v) for k, v in CORS_HEADERS if k not in names]
            message = dict(message, headers=[*message.get("headers", []), *extra])
        await send(message)
    return wrapped


class LoginCheck:
    """Checks every request before it reaches Memoria: limits first, then the login."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":  # start-up / shut-down messages pass straight through
            return await self.app(scope, receive, send)
        if scope.get("path", "").rstrip("/") == "/mcp":
            send = _with_cors(send)
            # A browser asks first whether it may send the request ("preflight"). It sends
            # no Authorization header with this question, so answer it before the login check.
            if scope.get("method") == "OPTIONS":
                await send({"type": "http.response.start", "status": 204, "headers": []})
                return await send({"type": "http.response.body", "body": b""})
        ip = limits.client_ip(scope)

        # 1. Spam protection: too many requests from this address?
        if not limits.is_this_computer(ip):
            wait = limits.per_ip.allow(ip)
            if wait:
                return await _too_many(send, wait, "Too many requests from your address.")
            wait = limits.failed_logins.blocked_for(ip)
            if wait:
                return await _too_many(send, wait, "Too many wrong API keys from your address.")

        # 2. Throw away any identity the request claims for itself.
        drop = {AGENT_HEADER.encode(), ACCOUNT_HEADER.encode(), limits.PROXY_SECRET_HEADER,
                limits.CLIENT_IP_HEADER}  # (the website's proxy secret goes no further)
        headers = [(k, v) for k, v in scope["headers"] if k.lower() not in drop]
        found = dict(headers)
        length = found.get(b"content-length", b"0")
        if not length.isdigit() or int(length) > limits.MAX_REQUEST_BYTES:
            return await _refuse(send, 413, "too_large",
                                 f"Requests can be {limits.MAX_REQUEST_BYTES:,} bytes at most.")

        # 3. Who is this? A login pass (this laptop's agents) or an API key (developers).
        auth = found.get(b"authorization", b"").decode(errors="replace")
        try:
            if not auth.lower().startswith("bearer "):
                raise identity.IdentityError(
                    "No login pass or API key. Send 'Authorization: Bearer <key>'.")
            credential = auth[7:].strip()
            if credential.startswith(accounts.KEY_PREFIX):
                # (database work: in a worker thread, so other requests aren't held up)
                account, agent_id = await asyncio.to_thread(accounts.check_key, credential)
            else:
                account, agent_id = identity.LOCAL, identity.check_token(credential)
        except (identity.IdentityError, accounts.AccountError) as e:
            if not limits.is_this_computer(ip):
                limits.failed_logins.hit(ip)
            return await _refuse(send, 401, "unauthorized", str(e),
                                 [(b"www-authenticate", b"Bearer")])

        # 4. Spam protection: too many requests from this agent, or from its whole account?
        #    Both are checked before either is counted, so a refused request uses up nothing.
        account_limits = await asyncio.to_thread(accounts.limits, account)
        if account_limits:
            who = identity.principal(account, agent_id)
            wait = limits.per_agent.blocked_for(who, account_limits["requests_per_minute"])
            if wait:
                return await _too_many(send, wait, "This agent is sending too many requests.")
            wait = limits.per_account.blocked_for(
                account, account_limits["account_requests_per_minute"])
            if wait:
                return await _too_many(send, wait, "This account's agents are sending too many "
                                                   "requests between them.")
            limits.per_agent.hit(who)
            limits.per_account.hit(account)

        # 5. Pass the PROVEN identity on to the tools.
        scope = dict(scope, headers=headers + [(AGENT_HEADER.encode(), agent_id.encode()),
                                               (ACCOUNT_HEADER.encode(), account.encode())])
        await self.app(scope, _capped(receive, limits.MAX_REQUEST_BYTES), send)


def _agent(ctx: Context) -> tuple[str, str]:
    """The calling agent's ID and account, as proven by its login pass or API key."""
    headers = {k.lower(): v for k, v in (ctx.headers or {}).items()}
    agent_id = headers.get(AGENT_HEADER, "").strip()
    account = headers.get(ACCOUNT_HEADER, "").strip()
    if not agent_id or not account:  # can't happen behind LoginCheck, but never guess
        raise ToolError("Not logged in.")
    return agent_id, account


def _writer(ctx: Context) -> tuple[str, str]:
    """Like _agent, but refuses the public demo key, which may only use find_memory."""
    agent_id, account = _agent(ctx)
    if demo.is_read_only(account):
        raise ToolError("The demo key is read-only: it can only use find_memory.")
    return agent_id, account


async def _run(action):
    """Run a memory action; show the agent a clear message if its request was wrong."""
    try:
        return await action
    except memoria.MemoriaError as e:
        raise ToolError(str(e)) from e


WRITING_TOOLS = {"save_memory", "update_memory"}


async def _charged(account: str, agent_id: str, tool: str, work, size: int = 0):
    """Run a memory action that costs actions when billing is on (see billing.py: 1 for
    most, 2 for a save or update of a note above 1,000 characters; size is the note's
    length).

    The actions are taken first, only if the balance is high enough, and exactly those
    are given back if the work fails. Never charged: billing off, this laptop ("local") and the demo.
    `work` makes the action when called, so nothing runs if the balance is empty.

    Saves and updates are given back when Memoria refused them (a validation error or
    Memoria's own error), which always happens before anything is written, or when they
    failed or were cancelled before their write started (e.g. while waiting for the
    write lock during the daily backup). Once the write has started it runs in a worker
    thread and finishes even if the request is cancelled, so giving the action back
    then would make the save free.
    """
    try:
        # (database work: in a worker thread, so other requests aren't held up)
        charged = await billing.in_thread(billing.charge, account, agent_id, tool, size)
    except billing.BillingError as e:
        raise ToolError(str(e)) from e
    marker = {"started": False}  # memoria._locked sets it when the write begins
    token = memoria.write_started.set(marker)
    try:
        result = await _run(work())
    except BaseException as e:
        refused = isinstance(e, ToolError)  # (_run turns Memoria's errors into ToolError)
        if charged and (refused or tool not in WRITING_TOOLS or not marker["started"]):
            await billing.in_thread(billing.refund, account, agent_id, tool, charged)
        raise
    finally:
        memoria.write_started.reset(token)
    return await _noted(account, result)


async def _noted(account: str, result):
    """Add a short "balance low" note when the account is nearly out of actions
    (on a list of memories, it goes on the first one)."""
    note = await billing.in_thread(billing.low_balance_note, account)
    if not note:
        return result
    if isinstance(result, dict):
        return {**result, "balance_note": note}
    if isinstance(result, list) and result and isinstance(result[0], dict):
        return [{**result[0], "balance_note": note}, *result[1:]]
    return result


@mcp.tool()
async def save_memory(note: str, reason: str, topic: str, ctx: Context,
                      confidence: str = "medium", visibility: str = "private",
                      shared_with: list[str] | None = None, source: str | None = None,
                      valid_until: str | None = None, project: str | None = None,
                      wallet_signature: dict | None = None,
                      policy_id: str | None = None) -> dict:
    """Save a note or decision to long-term memory, with the reason behind it.

    Add a source whenever you can, so readers can check the claim itself, not just who
    made it. The source is signed with the memory: changing it breaks the signature.
    Memories saved without one are shown as "no source".

    With billing on, a save uses 1 action (2 for a note above 1,000 characters).

    A shared memory on a trading topic ("trading" or "trading/...") is only accepted from
    an agent with a current Stuntman graduation (stuntmanhq.xyz) on a wallet it linked
    with link_wallet. Private memories and other topics need nothing.

    Args:
        note: What to remember: a finding, fact or decision. Make it understandable on its own.
        reason: Why this matters or why the decision was made (sources welcome).
        topic: Short topic label, e.g. "crypto/chainlink" or "project/website".
        confidence: How sure you are: "low", "medium" or "high".
        visibility: "private" (only you can read it) or "shared" (you plus shared_with).
        shared_with: For shared memories: the agent IDs allowed to read it, e.g. ["trader"].
        source: Optional: where the information came from, so it can be checked. A URL
            ("https://..."), a transaction hash ("0x..."), a file name ("q3-report.pdf")
            or a short note ("Call with Acme's CFO, 12 Nov"). Up to 500 characters.
        valid_until: Optional end date in UTC, e.g. "2026-12-05" (the end of that day) or
            "2026-12-05T18:00:00Z": in the future, at most 5 years ahead. After it the
            memory is kept but shown as "stale": true and ranked below fresh ones. It's
            signed with the memory. Left out, the memory never goes stale.
        project: Optional: which project this memory belongs to, as a short slug (2-40
            lowercase letters, numbers and dashes), e.g. the folder or git repo name you're
            working in, like "memoria" or "my-app". It keeps one project's memories apart
            from another's. Left out, the memory goes in the "default" project. It's signed with the memory.
        wallet_signature: Optional: the agent's own wallet signature for this memory (memoryId ""), as
            {"address", "signature", "signed_at", "nonce"}: EIP-712 typed data
            "MemoriaMemory" (domain {"name": "Memoria", "version": "1"}) over the memory
            exactly as stored, signed by a wallet linked to you with link_wallet. Memoria
            stores it unchanged and shows it with the memory, so anyone can check it against
            the wallet's address without trusting Memoria. Left out, Memoria signs the memory
            for you, as always. See walletsig.py for the exact fields.
        policy_id: Optional: the ID of a policy memory this decision follows. The policy must
            be one you can read, signed by a linked wallet, with a valid_until end date that
            hasn't passed. With wallet_signature too, source must be exactly
            "memoria-policy:<policy_id>", so your wallet signs the link as well.
    """
    agent_id, account = _writer(ctx)
    await _run(_valid_until_ok(valid_until))  # a bad date is refused before any charge
    await _run(_project_ok(project))          # and so is a bad project
    await _run(_secrets_ok(note=note, reason=reason, topic=topic, source=source))  # and secrets
    size = len(note) if isinstance(note, str) else 0
    return await _charged(account, agent_id, "save_memory", lambda: memoria.save_memory(
        agent_id, note, reason, topic, confidence, visibility, shared_with, account=account,
        source=source, valid_until=valid_until, project=project,
        wallet_signature=wallet_signature, policy_id=policy_id), size=size)


async def _valid_until_ok(valid_until):
    memoria._check_valid_until(valid_until)


async def _project_ok(project):
    memoria._project_filter(project)


async def _secrets_ok(**fields):
    """With MEMORIA_SECRET_GUARD=refuse (the default), refuse text holding a secret before
    any charge. (In warn mode the save goes ahead, with the secret redacted.)"""
    if memoria.secret_guard_mode() == "refuse":
        memoria.check_secrets({k: v.strip() for k, v in fields.items() if isinstance(v, str)})


@mcp.tool()
async def find_memory(query: str, ctx: Context, topic: str | None = None,
                      saved_by: str | None = None, limit: int = 5,
                      outcome: str | None = None, project: str | None = None) -> list[dict]:
    """Search past memories by topic or question. Best matches come first.

    Only returns memories you are allowed to read: your own, plus ones shared with you.
    Each memory comes with its signature check ("verified" or "NOT verified") and its
    "source": where the claim came from, or "no source" if none was given, in which
    case the claim can't be checked. A source that is exactly a Stuntman record link
    (https://stuntmanhq.xyz/a/<0x address>/t/<number>) also comes with a "proof" (label
    "proof: Stuntman practice trade" and the link): checkable proof of a signed practice
    trade. Each also has an "outcomes" summary: how often it
    helped (success / failure / mixed), the latest outcome and whether the outcomes'
    signatures checked out. Memories that helped rank a little higher.

    Memories saved by agents with a current Stuntman graduation come first, then those by
    Stuntman-ready agents (checked on the wallets each agent linked), then the rest; each
    such memory shows "agent_trust" ({"stuntman": "graduated" or "ready", "wallet",
    "record", and "graduated_until"}). Practiced agents' lessons first.

    Args:
        query: A question or keywords, e.g. "What do we know about Chainlink's token?"
        topic: Optional: only return memories whose topic contains this text.
        saved_by: Optional: only return memories saved by this agent ID.
        limit: How many memories to return (1-20).
        outcome: Optional: only memories whose latest outcome is "success", "failure",
            "mixed", or "none" (no outcome recorded yet).
        project: Optional: only search this project, e.g. the folder or git repo name you're
            working in. It also finds older memories saved with the topic "project/<name>".
            Left out, every project is searched.
    """
    agent_id, account = _agent(ctx)
    await _run(_project_ok(project))  # a bad project is refused before any charge
    return await _charged(account, agent_id, "find_memory", lambda: memoria.find_memory(
        agent_id, query, topic, saved_by, limit, account=account, outcome=outcome,
        project=project))


@mcp.tool()
async def list_memories(ctx: Context, topic: str | None = None, saved_by: str | None = None,
                        limit: int = 20, outcome: str | None = None,
                        project: str | None = None) -> list[dict]:
    """List the memories you are allowed to read, newest first (no search question needed).

    Only lists your own memories plus ones shared with you. Each memory comes with its
    signature check ("verified" or "NOT verified"), its source and its outcomes summary,
    like find_memory.

    Args:
        topic: Optional: only this topic and everything under it, e.g. "customers" or
            "customers/" also lists "customers/acme".
        saved_by: Optional: only memories saved by this agent ID.
        limit: How many memories to return (1-100, default 20).
        outcome: Optional: only memories whose latest outcome is "success", "failure",
            "mixed", or "none" (no outcome recorded yet).
        project: Optional: only this project (it also lists older memories saved with the
            topic "project/<name>"). Left out, every project is listed.
    """
    agent_id, account = _agent(ctx)
    if demo.is_read_only(account):  # the public demo keys may only use find_memory
        raise ToolError("The demo key can only use find_memory.")
    await _run(_project_ok(project))  # a bad project is refused before any charge
    return await _charged(account, agent_id, "list_memories", lambda: memoria.list_memories(
        agent_id, topic, saved_by, limit, account=account, outcome=outcome, project=project))


@mcp.tool()
async def start_context(ctx: Context, project: str | None = None) -> dict:
    """Your most important memories, in one small pack. Call it once when a session starts.

    No question is needed. It picks from the memories you are allowed to read (your own,
    plus ones shared with you). Active policies signed by a wallet always come first: follow
    them. Then come memories that helped before (from recorded outcomes), high-confidence facts, recent decisions and memories shared with you. Any places left
    are filled with your most recent memories. Memories past their end date and expired
    shares are left out.

    At most 15 memories and about 24,000 characters. Each one has the same fields as in
    find_memory (source, saved_by, saved_at, signed_by, the signature check, outcomes), plus
    "included_because": "active_policy", "helped_before", "high_confidence",
    "recent_decision", "shared_with_you" or "recent". "more_available" is true when there is more to find with
    find_memory or list_memories. When billing is on, this uses 1 action, like find_memory.

    Args:
        project: Optional: only this project, e.g. the folder or git repo name you're
            working in (active policies in the default project are included too). Left
            out, every project is included.
    """
    agent_id, account = _agent(ctx)
    if demo.is_read_only(account):  # the public demo keys may only use find_memory
        raise ToolError("The demo key can only use find_memory.")
    await _run(_project_ok(project))  # a bad project is refused before any charge
    return await _charged(account, agent_id, "start_context", lambda: memoria.start_context(
        agent_id, project, account=account))


@mcp.tool()
async def list_projects(ctx: Context) -> dict:
    """List the projects you have memories in (your own, plus ones shared with you).

    "default" (memories saved without a project) comes first, then the rest
    alphabetically. Free: it uses no billing actions.
    """
    agent_id, account = _agent(ctx)
    if demo.is_read_only(account):  # the public demo keys may only use find_memory
        raise ToolError("The demo key can only use find_memory.")
    return await _noted(account, await _run(memoria.list_projects(agent_id, account=account)))


@mcp.tool()
async def list_word_search_topics(ctx: Context) -> dict:
    """List your account's word-search-only topics.

    Memories whose topic is on this list are never sent to Google Gemini (which builds
    the knowledge graph) and aren't indexed for meaning search: they stay in Memoria's
    database and find_memory finds them only when your question shares words with their
    topic, note or reason. Each entry is a topic prefix: "sigil" covers "sigil" and
    "sigil/receipts", but not "sigilvault" or "mysigil". The list belongs to your whole
    account (every agent on it), not to one project. Free: it uses no billing actions.
    """
    agent_id, account = _agent(ctx)
    if demo.is_read_only(account):  # the public demo keys may only use find_memory
        raise ToolError("The demo key can only use find_memory.")
    return await _noted(account, await _run(
        memoria.list_word_search_topics(agent_id, account=account)))


@mcp.tool()
async def set_word_search_topics(action: str, topics: list[str], ctx: Context) -> dict:
    """Change your account's word-search-only topics (see list_word_search_topics).

    A topic prefix covers that topic and everything under it: "sigil" covers "sigil" and
    "sigil/receipts", not "sigilvault". Matching ignores case, surrounding spaces and
    trailing slashes. The list is for your whole account (every agent on it), up to 50
    prefixes. Free: it uses no billing actions.

    When you add a prefix, memories already saved under it are taken out of Gemini and
    meaning search (Memoria asks Cognee to forget them) and are found by word search only
    from then on. When you remove one, those memories are sent for meaning search again.

    Args:
        action: "add" (add these prefixes), "remove" (take them off) or "replace" (make the
            list exactly these; an empty list clears it).
        topics: The topic prefixes, e.g. ["sigil", "private-notes"].
    Returns the list after the change.
    """
    agent_id, account = _agent(ctx)
    if demo.is_read_only(account):  # the public demo keys may only use find_memory
        raise ToolError("The demo key can only use find_memory.")
    return await _noted(account, await _run(
        memoria.set_word_search_topics(agent_id, action, topics, account=account)))


@mcp.tool()
async def record_outcome(memory_id: str, result: str, ctx: Context, note: str = "") -> dict:
    """Record whether a memory actually helped, so other agents can trust it (or not).

    You can do this for any memory you can read: your own or one shared with you. You have
    one outcome per memory: recording again replaces your earlier one. Outcomes are signed
    by you, like memories. Free: it uses no billing actions.

    Args:
        memory_id: The memory's ID, from find_memory or list_memories.
        result: "success" (it helped), "failure" (it was wrong or didn't help) or "mixed".
        note: Optional: what happened, up to 500 characters, e.g. "rugged".
    """
    agent_id, account = _writer(ctx)
    return await _noted(account, await _run(memoria.record_outcome(agent_id, memory_id, result, note,
                                                             account=account)))


@mcp.tool()
async def get_outcomes(memory_id: str, ctx: Context) -> dict:
    """Every outcome recorded for a memory, newest first, each with its signature check.

    Only for memories you can read: your own or ones shared with you. When billing is on,
    this uses 1 action, like find_memory.

    Args:
        memory_id: The memory's ID, from find_memory or list_memories.
    """
    agent_id, account = _agent(ctx)
    if demo.is_read_only(account):  # the public demo keys may only use find_memory
        raise ToolError("The demo key can only use find_memory.")
    return await _charged(account, agent_id, "get_outcomes", lambda: memoria.get_outcomes(
        agent_id, memory_id, account=account))


@mcp.tool()
async def get_receipt(memory_id: str, ctx: Context, version: int | None = None) -> dict:
    """A memory version's receipt: its exact signed content and hash, Memoria's signature,
    your wallet signature (if you signed it), and, once its hourly batch is built and posted,
    the Merkle proof, batch, root, anchor contract and the transaction on chain.

    save_memory and update_memory already return a receipt: keep it, then fetch this after
    the next hourly batch to add the proof. Anyone can check a receipt without Memoria
    (receipts.py, or `memoria-agent receipt verify`). Only for memories you can read.
    Free: it uses no billing actions.

    Args:
        memory_id: The memory's ID, from save_memory, find_memory or list_memories.
        version: Optional: which version (1 is the first). Left out: the current one.
    """
    agent_id, account = _writer(ctx)
    return await _run(memoria.get_receipt(agent_id, memory_id, version, account=account))


@mcp.tool()
async def update_memory(memory_id: str, new_note: str, reason: str, ctx: Context,
                        confidence: str | None = None, topic: str | None = None,
                        valid_until: str | None = None, project: str | None = None,
                        wallet_signature: dict | None = None) -> dict:
    """Update an existing memory with new information. The old version is kept in history.

    The memory keeps its source, which is signed again with the new version.

    Only the agent that wrote a memory can update it. Memories shared with you are
    read-only: if one is wrong, save your own memory (or ask its writer to update it).

    With billing on, an update uses 1 action (2 for a note above 1,000 characters).

    Args:
        memory_id: The memory's ID (like "mem-1a2b3c4d"), from find_memory or save_memory.
        new_note: The full, up-to-date note. It replaces the old note.
        reason: Why it changed, e.g. "Price changed" or "Earlier figure was wrong".
        confidence: Optional new confidence: "low", "medium" or "high".
        topic: Optional new topic label.
        valid_until: Optional new end date in UTC (like save_memory's). Left out, the memory
            keeps the end date it has (or stays without one).
        project: Optional: move the memory to this project (a short slug, like save_memory's).
            Left out, it stays in the project it's in.
        wallet_signature: Optional: the agent's own wallet signature for the new version (memoryId: this memory's ID, and every field as it will be after the update), as
            {"address", "signature", "signed_at", "nonce"}: EIP-712 typed data
            "MemoriaMemory" (domain {"name": "Memoria", "version": "1"}) over the memory
            exactly as stored, signed by a wallet linked to you with link_wallet. Memoria
            stores it unchanged and shows it with the memory, so anyone can check it against
            the wallet's address without trusting Memoria. Left out, Memoria signs the memory
            for you, as always. See walletsig.py for the exact fields.
    """
    agent_id, account = _writer(ctx)
    await _run(_valid_until_ok(valid_until))  # a bad date is refused before any charge
    await _run(_project_ok(project))          # and so is a bad project
    await _run(_secrets_ok(new_note=new_note, reason=reason, topic=topic))  # and secrets
    size = len(new_note) if isinstance(new_note, str) else 0
    return await _charged(account, agent_id, "update_memory", lambda: memoria.update_memory(
        agent_id, memory_id, new_note, reason, confidence, topic, account=account,
        valid_until=valid_until, project=project, wallet_signature=wallet_signature),
        size=size)


@mcp.tool()
async def share_memory(memory_id: str, visibility: str, ctx: Context,
                       shared_with: list[str] | None = None,
                       expires_in_days: int | None = None,
                       remove_expiry: bool = False) -> dict:
    """Change who can read a memory. Only the agent that wrote the memory can do this.

    Sharing a memory on a trading topic ("trading" or "trading/...") needs a current
    Stuntman graduation, the same as saving one shared.

    Args:
        memory_id: The memory's ID (like "mem-1a2b3c4d").
        visibility: "private" (only the writer) or "shared" (the writer plus shared_with).
        shared_with: For shared: the full list of agent IDs allowed to read it. It replaces the old list.
        expires_in_days: Optional, for shared: a whole number from 1 to 365. After that many
            days the agents in shared_with can no longer find, read or list it; you keep full
            access. Counted from now. Left out, the share keeps the expiry it already has
            (none: it never expires). The result shows share_expires_at (UTC).
        remove_expiry: Optional: true removes the share's expiry, so it never expires.
    """
    agent_id, account = _writer(ctx)
    result = await _run(memoria.share_memory(agent_id, memory_id, visibility, shared_with,
                                             account=account, expires_in_days=expires_in_days,
                                             remove_expiry=remove_expiry))
    if billing.is_billed(account) and result.get("shared_with"):
        result["billing_note"] = (
            "The agents you shared this with spend their own account's actions (this "
            "account's balance, since all its agents share one) when they find or list it: "
            "1 action each time.")
    return await _noted(account, result)


@mcp.tool()
async def export_memories(ctx: Context, topic: str | None = None,
                          project: str | None = None) -> dict:
    """Download every memory you wrote as signed export files (JSON), to keep or to load
    back later with restore_memories.

    The memories come in "parts" of up to about 50 KB, so each part fits in one
    restore_memories call. Each part is signed by you on its own and says which part of
    how many it is. Each memory comes with its note, reason, topic, source, confidence,
    outcomes, edit history, times (UTC) and its signature, so anyone can check nothing
    was added, removed or changed. Memories shared with you by
    other agents are not included, and no keys or secrets are.

    Args:
        topic: Optional: only this topic and the topics under it, e.g. "customers".
        project: Optional: only this project. Left out, every project is exported.
    """
    agent_id, account = _writer(ctx)
    await _run(_project_ok(project))  # a bad project is refused before any charge
    return await _charged(account, agent_id, "export_memories", lambda: memoria.export_memories(
        agent_id, topic, account=account, project=project))


@mcp.tool()
async def restore_memories(export: dict[str, Any] | str, ctx: Context) -> dict:
    """Load the memories in an export file (from export_memories) into your account.

    The file's signature and every memory's signature are checked first: a file that
    was changed is refused, and any memory that fails its own check is listed and not
    restored. Memories already in your account (or restored before) are skipped, so
    restoring twice adds nothing. Restored memories are yours and private: old sharing
    isn't carried over. A file signed by an agent that isn't on this server is still
    restored, but its memories are marked "unverified origin", get new IDs and are dated
    when restored (the file's dates are kept only as what it claimed). Each memory restored counts toward your account's memory limit
    and uses 1 action; skipped or refused ones are free.

    Args:
        export: One part of an export (from export_memories' "parts"), or its JSON text.
            Restore each part with its own call. A small export can also be passed whole.
    """
    agent_id, account = _writer(ctx)
    billed = await billing.in_thread(billing.is_billed, account)
    paid = [0]  # what the latest memory cost, so a refund gives back exactly that

    def pay():
        paid[0] = billing.charge(account, agent_id, "restore_memories")
        return paid[0]

    def refund():
        billing.refund(account, agent_id, "restore_memories", paid[0])
    if not billed:
        pay = refund = None
    result = await _run(memoria.restore_memories(agent_id, export, account=account,
                                                 pay=pay, refund=refund))
    return await _noted(account, result)


@mcp.tool()
async def delete_memory(memory_id: str, ctx: Context,
                        wallet_signature: dict | None = None) -> dict:
    """Delete a memory for good, including its history. Only the agent that wrote it can do this.

    Use this for memories that are wrong or no longer useful and shouldn't be kept at all.
    If a memory is only out of date, use update_memory instead: it keeps the history.

    Args:
        memory_id: The memory's ID (like "mem-1a2b3c4d"), from find_memory or save_memory.
        wallet_signature: Optional: the agent's own wallet signature for this delete, as
            {"address", "signature", "signed_at", "nonce"}: EIP-712 typed data
            "MemoriaDelete" (account, agentId, memoryId, signedAt, nonce), signed by a wallet
            linked to you. It's checked and kept in Memoria's activity log.
    """
    agent_id, account = _writer(ctx)
    return await _noted(account, await _run(memoria.delete_memory(
        agent_id, memory_id, account=account, wallet_signature=wallet_signature)))


# ---------- paying with $MEMORIA (only offered when MEMORIA_BILLING=on; see billing.py) ----------

def _payer(ctx: Context) -> tuple[str, str]:
    """The calling agent, if it may use the payment tools."""
    agent_id, account = _agent(ctx)
    if account in billing.NEVER_CHARGED:
        raise ToolError("This key can't use the payment tools.")
    if not billing.enabled():
        raise ToolError("Billing is not live yet.")
    return agent_id, account


async def _billing(action):
    try:
        # (database work: in a worker thread, so other requests aren't held up; claim_payment
        # hands back its coroutine, which runs here and moves its own database work)
        result = await billing.in_thread(action)
        return await result if asyncio.iscoroutine(result) else result
    except billing.BillingError as e:
        raise ToolError(str(e)) from e


async def wallet_challenge(ctx: Context) -> dict:
    """Start linking a wallet to your account, so you can pay with $MEMORIA.

    Returns a one-time message (valid 10 minutes). Sign it with your wallet using
    personal_sign (EIP-191), then call link_wallet with the address and signature.
    Signing is free and does not move any tokens.
    """
    agent_id, account = _payer(ctx)
    return await _noted(account, await _billing(lambda: billing.challenge(account, agent_id)))


async def link_wallet(address: str, signature: str, ctx: Context) -> dict:
    """Link a wallet to your account, using its signature of the latest wallet_challenge.

    A wallet can belong to only one account. Payments from a linked wallet to the Memoria
    treasury can then be claimed with claim_payment.

    Args:
        address: The wallet address, e.g. "0xAbC...".
        signature: The wallet's personal_sign signature of the challenge message (0x...).
    """
    agent_id, account = _payer(ctx)
    return await _noted(account, await _billing(
        lambda: billing.link_wallet(account, agent_id, address, signature)))


async def claim_payment(tx_hash: str, ctx: Context) -> dict:
    """Add credits for a $MEMORIA payment you sent to the Memoria treasury.

    Send $MEMORIA on Robinhood Chain from a linked wallet to the treasury address, wait for
    the confirmations, then claim with the transaction hash. Each payment can be claimed
    only once. 1 credit = 2 actions (the server's settings decide). The $MEMORIA amount for
    1 credit follows the live $MEMORIA price, so its dollar price stays the same; a payment
    is credited at the price when it was made. get_balance shows the amount now.

    Args:
        tx_hash: The payment's transaction hash (0x and 64 hex characters).
    """
    agent_id, account = _payer(ctx)
    return await _noted(account, await _billing(lambda: billing.claim(account, agent_id, tx_hash)))


async def get_balance(ctx: Context) -> dict:
    """How many actions your account has left (also shown as credits), its linked wallets,
    how to pay (the $MEMORIA amount for 1 credit follows the live $MEMORIA price), and what
    costs an action. save_memory and update_memory use 1 action (2 above 1,000 characters);
    find_memory, list_memories, start_context, get_outcomes and export_memories use 1 action;
    restore_memories uses 1 per memory restored; record_outcome, share_memory,
    delete_memory, get_receipt, get_balance, wallet_challenge, link_wallet and claim_payment are free.
    When staking is on, "staking" shows your account's level (0, 1 or 2) from the $MEMORIA
    its linked wallets have staked, how much that is, the memory and daily save limits it has
    now, and its processing priority.
    """
    agent_id, account = _payer(ctx)
    return await _noted(account, await _billing(lambda: billing.balance(account, agent_id)))


BILLING_TOOLS = (wallet_challenge, link_wallet, claim_payment, get_balance)


def add_billing_tools(server) -> None:
    """Offer the payment tools on this MCP server."""
    for tool in BILLING_TOOLS:
        server.tool()(tool)


if billing.enabled():  # with billing off, agents see exactly the same tools as before
    add_billing_tools(mcp)


def _already_running() -> bool:
    import socket
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1" if HOST == "0.0.0.0" else HOST, PORT)) == 0


async def health(scope, receive, send) -> None:
    """GET /health: is Memoria up and can it reach its database? (Railway checks this.)"""
    try:
        import db
        await asyncio.to_thread(db.query, "SELECT 1")
        status, body = 200, {"status": "ok"}
    except Exception:
        status, body = 503, {"status": "database unavailable"}
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": json.dumps(body).encode()})


RECEIPT_PATH = re.compile(r"/receipts/([^/?#]{1,200})")


async def receipts_http(scope, receive, send) -> None:
    """GET /receipts/<memory_id>?version=N: what get_receipt returns, for scripts. Behind the
    same login as /mcp (an API key or login pass), and free."""
    import signup
    headers = {k.decode().lower(): v.decode(errors="replace") for k, v in scope["headers"]}
    agent_id, account = headers.get(AGENT_HEADER, ""), headers.get(ACCOUNT_HEADER, "")
    if scope["method"] != "GET":
        return await signup._answer(send, 405, signup._error("Use GET."))
    if not agent_id or not account or demo.is_read_only(account):
        return await signup._answer(send, 403, signup._error(
            "Use your own API key (the demo key can only use find_memory)."))
    query = scope.get("query_string", b"").decode(errors="replace")
    version = None
    if query:
        match = re.fullmatch(r"version=(\d{1,9})", query)
        if not match:
            return await signup._answer(send, 400, signup._error(
                "The only option is ?version=N (a whole number)."))
        version = int(match.group(1))
    memory_id = RECEIPT_PATH.fullmatch(scope["path"]).group(1)
    try:
        receipt = await memoria.get_receipt(agent_id, memory_id, version, account=account)
    except memoria.MemoriaError as e:
        return await signup._answer(send, 404, signup._error(str(e)))
    return await signup._answer(send, 200, receipt)


def build_app():
    """The whole of Memoria: the agents' server, the dashboard and sign-up, at one address."""
    agents_app = LoginCheck(mcp.streamable_http_app(host=HOST))
    receipts_app = LoginCheck(receipts_http)

    async def memoria_app(scope, receive, send):
        """Send each address to the right part of Memoria."""
        if scope["type"] == "lifespan":  # on start-up, finish memories left half-processed
            async def receive_and_resume():
                message = await receive()
                if message["type"] == "lifespan.startup":
                    if paths.ONLINE:  # the public read-only demo key (see demo.py)
                        try:
                            await demo.ensure()
                        except Exception as e:
                            print(f"Memoria demo key not set up: {e}", file=sys.stderr)
                    memoria.start_background_work()
                    backup.start()  # daily backups of memory_store
                    tokenprice.start()  # the live $MEMORIA price (only with billing on)
                    staking.start()  # staked $MEMORIA (only with a staking contract set)
                    x402pay.enabled()  # (logs why, if x402 is on but can't start)
                    memoria.start_anchoring()  # (off unless MEMORIA_ANCHORS is set)
                    memoria.log_memory("after startup")
                return message
            return await agents_app(scope, receive_and_resume, send)
        if scope["type"] == "http" and scope["path"] == "/health":
            return await health(scope, receive, send)
        if scope["type"] == "http" and dashboard.handles(scope["path"]):
            return await dashboard.app(scope, receive, send)
        if scope["type"] == "http" and signup.handles(scope["path"]):
            return await signup.app(scope, receive, send)
        if scope["type"] == "http" and billing.handles(scope["path"]):
            return await billing.app(scope, receive, send)
        if scope["type"] == "http" and x402pay.handles(scope["path"]):
            return await x402pay.app(scope, receive, send)  # (off unless MEMORIA_X402=on)
        if scope["type"] == "http" and anchors.handles(scope["path"]):
            return await anchors.app(scope, receive, send)  # (public, read-only)
        if scope["type"] == "http" and otc.handles(scope["path"]):
            return await otc.app(scope, receive, send)  # (the website's /otc page)
        if scope["type"] == "http" and staking.handles(scope["path"]):
            return await staking.app(scope, receive, send)  # (the website's staking page)
        if scope["type"] == "http" and RECEIPT_PATH.fullmatch(scope["path"]):
            return await receipts_app(scope, receive, send)  # (needs a login, like /mcp)
        if scope["type"] == "http" and viewer.handles(scope["path"]):
            return await viewer.app(scope, receive, send)  # (checks its own API key)
        return await agents_app(scope, receive, send)

    return memoria_app


if __name__ == "__main__":
    problems = paths.online_problems()
    if problems:  # online, refuse to start rather than run half set up
        print("Memoria can't start online yet:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        sys.exit(1)
    if _already_running():
        print("Memoria is already running. Nothing to do.", file=sys.stderr)
        sys.exit(0)
    if paths.ONLINE:
        print(f"Memoria is running online on port {PORT} (data in {paths.DATA_DIR}).",
              file=sys.stderr)
    else:
        print(f"Memoria is running at http://{HOST}:{PORT}/mcp  (close this window to stop it)",
              file=sys.stderr)
    import uvicorn

    uvicorn.run(build_app(), host=HOST, port=PORT, log_level="warning")
