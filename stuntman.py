"""Stuntman trust: is the agent behind a memory practiced, and has it graduated?

Stuntman (stuntmanhq.xyz) is practice mode for trading agents on Robinhood Chain: an agent
trades with practice money, and Stuntman's witness signs what happened. For a wallet
address the witness answers two questions, each signed by its own key:

  ready       GET /api/witness/ready?address=0x...       the agent's witnessed takes pass
                                                         Stuntman's checks (default
                                                         thresholds: bad-take rate at most
                                                         10%, worst drawdown at most 20%,
                                                         at least 25 takes)
  graduated   GET /api/witness/graduation?address=0x...  a current 30-day graduation, voided
                                                         by any bad take after it

Memoria asks about the wallets an agent linked itself (link_wallet: the agent signed for
them, so they're its own). Wallets the host linked by hand don't belong to one agent and
aren't asked about. Every answer's signature is checked against the witness's address
(WITNESS_SIGNER), the same way the stuntman npm package's isStuntmanReady does, so a
changed or replayed answer doesn't count. Answers are kept for a few minutes.

Memoria uses this in two places:
  find_memory  memories from graduated agents come first, then from ready agents, then the
               rest (each group keeps its order). Each result from such an agent shows
               "agent_trust". If Stuntman can't be reached, nothing changes.
  saving       a shared memory on a trading topic ("trading" or "trading/...") is only
               accepted from an agent with a current graduation (online, by default).

Settings (environment variables):
  MEMORIA_STUNTMAN=off                       never ask Stuntman (no trust, no requirement)
  MEMORIA_STUNTMAN_URL=https://stuntmanhq.xyz
  MEMORIA_STUNTMAN_SIGNER=0x1Bf6...          the witness address to trust
  MEMORIA_STUNTMAN_REQUIRE_GRADUATION=on|off default: on online, off on this laptop
"""
import asyncio
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal

from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils import keccak

import db
import paths

DEFAULT_URL = "https://stuntmanhq.xyz"
WITNESS_SIGNER = "0x1Bf66088421E5F50A7A99212C246CBc85192DaD4"  # as in stuntman/verify
ADMIN_AGENT = "admin"  # wallets the host linked by hand (billing.ADMIN_AGENT)
READY_MAX_AGE = 3600  # seconds: an older signed "ready" answer doesn't count (as in stuntman)
CACHE_SECONDS = 300  # keep an answer this long
ERROR_CACHE_SECONDS = 60  # after Stuntman couldn't be reached, wait this long to ask again
TIMEOUT = 4  # seconds per request to Stuntman
WALLETS_PER_AGENT = 3  # ask about at most this many of an agent's wallets
FIND_WAIT = 3.0  # seconds find_memory waits for answers before going on without them
SAVE_WAIT = 10.0  # seconds a save waits before saying Stuntman couldn't be reached

ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
GRADUATED, READY = "graduated", "ready"
RANK = {GRADUATED: 0, READY: 1}


class StuntmanError(ValueError):
    """Stuntman couldn't be asked (unreachable, or an answer that doesn't check out)."""


# ---------- settings ----------

def _setting(name: str) -> str:
    return os.environ.get(name, "").strip()


def enabled() -> bool:
    return _setting("MEMORIA_STUNTMAN").lower() not in ("0", "off", "false", "no")


def base_url() -> str:
    return (_setting("MEMORIA_STUNTMAN_URL") or DEFAULT_URL).rstrip("/")


def signer() -> str:
    value = _setting("MEMORIA_STUNTMAN_SIGNER")
    return (value if ADDRESS.match(value) else WITNESS_SIGNER).lower()


def graduation_required() -> bool:
    """Must a shared trading memory come from a graduated agent? (on online by default)"""
    if not enabled():
        return False
    value = _setting("MEMORIA_STUNTMAN_REQUIRE_GRADUATION").lower()
    if value in ("1", "on", "true", "yes"):
        return True
    if value in ("0", "off", "false", "no"):
        return False
    return paths.ONLINE


def is_trading_topic(topic) -> bool:
    """Trading topics: "trading" and anything under "trading/" (any letter case)."""
    t = str(topic or "").strip().lower()
    return t == "trading" or t.startswith("trading/")


# ---------- the witness's signed answers ----------

def _js_number(value) -> str:
    """A number written the way JavaScript's JSON.stringify writes it."""
    if isinstance(value, int):
        return str(value)
    if value != value or value in (float("inf"), float("-inf")):
        return "null"
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    digits_tuple, exponent = Decimal(repr(abs(value))).as_tuple()[1:]
    digits = "".join(map(str, digits_tuple)).rstrip("0") or "0"
    exponent += len("".join(map(str, digits_tuple))) - len(digits)
    k = len(digits)
    n = exponent + k  # value = 0.digits x 10^n
    if k <= n <= 21:
        text = digits + "0" * (n - k)
    elif 0 < n <= 21:
        text = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        text = "0." + "0" * (-n) + digits
    else:
        e = n - 1
        text = (digits if k == 1 else digits[0] + "." + digits[1:]) + \
            f"e{'+' if e >= 0 else '-'}{abs(e)}"
    return sign + text


def canonical_json(value) -> str:
    """JSON with keys sorted at every level: the text Stuntman's witness signs."""
    if isinstance(value, dict):
        return "{" + ",".join(f"{json.dumps(k, ensure_ascii=False)}:{canonical_json(value[k])}"
                              for k in sorted(value)) + "}"
    if isinstance(value, list):
        return "[" + ",".join(canonical_json(v) for v in value) + "]"
    if isinstance(value, bool) or value is None:
        return json.dumps(value)
    if isinstance(value, (int, float)):
        return _js_number(value)
    return json.dumps(value, ensure_ascii=False)


def _signed_by(fields: dict, signature) -> str | None:
    """Who signed these fields (an EIP-191 message of their 32-byte keccak hash)."""
    try:
        digest = keccak(canonical_json(fields).encode("utf-8"))
        return Account.recover_message(encode_defunct(primitive=digest),
                                       signature=signature).lower()
    except Exception:  # noqa: BLE001 - any bad signature just doesn't check out
        return None


def _split(answer: dict) -> tuple[dict, object, str]:
    fields = {k: v for k, v in answer.items() if k not in ("signature", "signer")}
    return fields, answer.get("signature"), str(answer.get("signer") or "").lower()


def _when(text) -> datetime:
    return datetime.fromisoformat(str(text).replace("Z", "+00:00"))


def check_ready(answer: dict, address: str, now: datetime | None = None) -> tuple[bool, str]:
    """(ready, why) for the witness's signed answer to /api/witness/ready."""
    now = now or datetime.now(timezone.utc)
    fields, signature, claimed = _split(answer)
    trusted = signer()
    if _signed_by(fields, signature) != trusted or claimed != trusted:
        return False, "the witness signature doesn't match"
    if fields.get("kind") != "stuntman-ready" \
            or str(fields.get("address", "")).lower() != address.lower():
        return False, "the answer is for another agent"
    try:
        age = (now - _when(fields.get("at"))).total_seconds()
    except (TypeError, ValueError):
        return False, "the answer has no valid time"
    if not age < READY_MAX_AGE:
        return False, "the answer is too old"
    failed = [c.get("name") for c in fields.get("checks") or [] if not c.get("pass")]
    if fields.get("ready") is not True or failed:
        return False, "not ready" + (f" ({', '.join(map(str, failed))})" if failed else "")
    return True, "ready"


def check_graduation(answer: dict, address: str,
                     now: datetime | None = None) -> tuple[bool, str, str | None]:
    """(graduated, why, expires_at) for the answer to /api/witness/graduation."""
    now = now or datetime.now(timezone.utc)
    statement = answer.get("statement") if isinstance(answer, dict) else None
    if not isinstance(statement, dict):
        return False, "no graduation", None
    fields, signature, claimed = _split(statement)
    trusted = signer()
    if _signed_by(fields, signature) != trusted or claimed != trusted:
        return False, "the graduation signature doesn't match", None
    if fields.get("kind") != "stuntman-graduation" \
            or str(fields.get("address", "")).lower() != address.lower():
        return False, "the graduation is for another agent", None
    try:
        expires = _when(fields.get("expiresAt"))
    except (TypeError, ValueError):
        return False, "the graduation has no valid end date", None
    if not expires > now:
        return False, "the graduation has expired", None
    if answer.get("valid") is not True:
        return False, f"the graduation is void ({answer.get('reason') or 'not valid'})", None
    return True, "graduated", fields["expiresAt"]


# ---------- asking Stuntman ----------

def _fetch(url: str) -> tuple[int, dict | None]:
    """GET a JSON answer: (HTTP status, body). Replaced by a fake witness in the tests."""
    request = urllib.request.Request(url, headers={
        "Accept": "application/json", "User-Agent": "Memoria (+https://www.memoriaagent.site)"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as r:
            return r.status, json.loads(r.read(200_000) or b"null")
    except urllib.error.HTTPError as e:
        return e.code, None


_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.Lock()


def _ask(address: str) -> dict:
    """What the witness says about one wallet (in a worker thread): {"level", ...}.

    level is "graduated", "ready" or None. Raises StuntmanError when it can't be asked.
    """
    address = address.lower()
    with _cache_lock:
        hit = _cache.get(address)
    if hit and hit[0] > time.monotonic():
        if hit[1].get("error"):
            raise StuntmanError(hit[1]["error"])
        return hit[1]
    query = urllib.parse.urlencode({"address": address})
    try:
        status, body = _fetch(f"{base_url()}/api/witness/graduation?{query}")
        if status == 200 and isinstance(body, dict):
            ok, why, until = check_graduation(body, address)
            if ok:
                return _keep(address, {"level": GRADUATED, "address": address,
                                       "graduated_until": until, "why": why})
        elif status != 404:
            raise StuntmanError(f"Stuntman answered {status}")
        status, body = _fetch(f"{base_url()}/api/witness/ready?{query}")
        if status == 200 and isinstance(body, dict):
            ok, why = check_ready(body, address)
            return _keep(address, {"level": READY if ok else None, "address": address,
                                   "why": why, "record": body.get("record")})
        if status == 404:
            return _keep(address, {"level": None, "address": address,
                                   "why": "no witnessed practice"})
        raise StuntmanError(f"Stuntman answered {status}")
    except StuntmanError as e:
        _keep(address, {"error": str(e)}, ERROR_CACHE_SECONDS)
        raise
    except (OSError, ValueError) as e:  # unreachable, timed out, or not JSON
        message = f"Stuntman couldn't be reached ({type(e).__name__})"
        _keep(address, {"error": message}, ERROR_CACHE_SECONDS)
        raise StuntmanError(message) from e


def _keep(address: str, result: dict, seconds: float = CACHE_SECONDS) -> dict:
    with _cache_lock:
        _cache[address] = (time.monotonic() + seconds, result)
        if len(_cache) > 10_000:
            now = time.monotonic()
            for key in [k for k, (until, _) in _cache.items() if until <= now]:
                _cache.pop(key, None)
    return result


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def wallets_of_agent(account: str, agent: str) -> list[str]:
    """The wallets this agent linked itself (it signed for them), oldest first."""
    if agent == ADMIN_AGENT:
        return []
    try:
        rows = db.query("SELECT address FROM wallets WHERE account = ? AND agent = ? "
                        "ORDER BY linked_at, address LIMIT ?",
                        (account, agent, WALLETS_PER_AGENT))
    except Exception:  # noqa: BLE001 - no wallets table yet: no wallets
        return []
    return [r["address"].lower() for r in rows]


def _best(answers: list[dict]) -> dict | None:
    found = [a for a in answers if a.get("level") in RANK]
    return min(found, key=lambda a: RANK[a["level"]]) if found else None


async def agent_trust(account: str, agent: str) -> dict | None:
    """The agent's best Stuntman standing over its own wallets, or None.

    Raises StuntmanError only when no wallet could be checked because Stuntman
    couldn't be asked.
    """
    if not enabled():
        return None
    wallets = await asyncio.to_thread(wallets_of_agent, account, agent)
    if not wallets:
        return None
    results = await asyncio.gather(*(asyncio.to_thread(_ask, w) for w in wallets),
                                   return_exceptions=True)
    answers = [r for r in results if isinstance(r, dict)]
    best = _best(answers)
    if best is None and not answers:
        raise StuntmanError(str(results[0]))
    return best


def public_trust(best: dict | None) -> dict | None:
    """What results show about the agent behind a memory."""
    if not best:
        return None
    out = {"stuntman": best["level"], "wallet": best["address"],
           "record": f"{base_url()}/a/{best['address']}"}
    if best.get("graduated_until"):
        out["graduated_until"] = best["graduated_until"]
    return out


async def trust_for_agents(account: str, agents: set[str]) -> dict[str, dict | None]:
    """Each agent's standing, for find_memory. Unknown (Stuntman not answering in time,
    or not reachable) counts as no standing: results then keep their usual order."""
    if not enabled() or not agents:
        return {}

    async def one(agent: str):
        try:
            return agent, await agent_trust(account, agent)
        except StuntmanError:
            return agent, None
    try:
        pairs = await asyncio.wait_for(asyncio.gather(*(one(a) for a in sorted(agents))),
                                       timeout=FIND_WAIT)
    except asyncio.TimeoutError:
        return {}
    return dict(pairs)


def order_by_trust(results: list[dict], trust: dict[str, dict | None]) -> list[dict]:
    """Graduated agents' memories first, then ready agents', then the rest. Each group
    keeps its order (relevance, outcomes and freshness, as ranked before)."""
    for r in results:
        shown = public_trust(trust.get(r.get("saved_by")))
        if shown:
            r["agent_trust"] = shown
    return sorted(results, key=lambda r: RANK.get(
        (r.get("agent_trust") or {}).get("stuntman"), len(RANK)))


async def require_graduation(account: str, agent: str, topic: str) -> None:
    """Refuse a shared memory on a trading topic unless the agent has graduated."""
    from memoria import MemoriaError  # (memoria imports this module)
    if not graduation_required() or not is_trading_topic(topic):
        return
    wallets = await asyncio.to_thread(wallets_of_agent, account, agent)
    if not wallets:
        raise MemoriaError(
            f"Shared memories on trading topics (like '{topic}') need an agent with a current "
            f"Stuntman graduation, and '{agent}' has no wallet linked. Link the wallet it "
            "practices with on Stuntman (wallet_challenge, then link_wallet), graduate it "
            "there (npx stuntman graduate), then try again. Or keep the memory private.")
    try:
        best = await asyncio.wait_for(agent_trust(account, agent), timeout=SAVE_WAIT)
    except (StuntmanError, asyncio.TimeoutError):
        raise MemoriaError(
            "Couldn't check this agent's Stuntman graduation just now, so this shared "
            "trading memory wasn't saved. Please try again in a minute, or keep it private.")
    if not best or best["level"] != GRADUATED:
        standing = "is ready but hasn't graduated" if best else "hasn't graduated"
        raise MemoriaError(
            f"Shared memories on trading topics (like '{topic}') need an agent with a current "
            f"Stuntman graduation, and '{agent}' {standing} (wallets checked: "
            f"{', '.join(wallets)}). Graduate it on Stuntman (npx stuntman graduate) with "
            "one of those wallets, then try again. Or keep the memory private.")
