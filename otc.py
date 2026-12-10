"""The $MEMORIA OTC buyback (contracts/MemoriaOTCEscrow.sol): what the website's /otc page
asks the server.

  GET  /otc/config           the escrow's address and live pool stats (read from the chain)
  POST /otc/requests         a wallet asks to be whitelisted: {wallet, amount, signed_at,
                             signature}, signed by that wallet (personal_sign), so nobody can
                             ask in someone else's name. Kept for the owner to review.
  POST /otc/admin/requests   the requests, for the escrow's owner only: {wallet, signed_at,
                             signature}, signed by the wallet that is owner() on chain.

The server only READS the chain. It never holds a key and never sends a transaction: the
owner approves wallets (setWhitelist) and funds, pauses or withdraws from the escrow with
their own wallet, on the page.

Settings:
  MEMORIA_OTC_CONTRACT   the escrow's address on Robinhood Chain (unset: the page says the
                         buyback isn't open yet, and requests are refused)
  MEMORIA_RPC_URL        the chain's JSON-RPC address (as billing.py; default: the public one)
"""
import asyncio
import json
import os
import re
import time

from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils import keccak

import db
import limits

CHAIN_ID = 4663
CHAIN_NAME = "Robinhood Chain"
PUBLIC_RPC_URL = "https://rpc.mainnet.chain.robinhood.com"
EXPLORER_URL = "https://robinhoodchain.blockscout.com"
MEMORIA_TOKEN = "0xc84b411cae3b86eec20e9699256be7c43b17bd35"
USDG_TOKEN = "0x5fc5360d0400a0fd4f2af552add042d716f1d168"
SIGNED_WITHIN_SECONDS = 600       # a signed request or admin login is good for 10 minutes
MAX_REQUESTS = 10_000             # pending requests kept, in all
MAX_LISTED = 200                  # requests the owner sees at once (newest first)
MAX_SELL_REQUEST = 1_000_000_000  # $MEMORIA, whole tokens (its whole supply)
STATS_SECONDS = 15                # how long the pool stats are kept before reading again

ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
SIGNATURE = re.compile(r"0x[0-9a-fA-F]{130}")

_stats_cache: dict = {}


def contract() -> str | None:
    value = os.environ.get("MEMORIA_OTC_CONTRACT", "").strip()
    return value.lower() if ADDRESS.fullmatch(value) else None


def rpc_url() -> str:
    return os.environ.get("MEMORIA_RPC_URL", "").strip() or PUBLIC_RPC_URL


# ---------- reading the chain ----------

def _rpc_call(method: str, params: list):
    """Ask the chain (JSON-RPC). Replaced by a local test chain in the tests."""
    import billing  # (imported here: billing imports much of Memoria)
    return billing._rpc_call(rpc_url(), method, params)


def _selector(signature: str) -> str:
    return keccak(text=signature)[:4].hex()


def _word(value: str | int) -> str:
    return (value[2:].lower() if isinstance(value, str) else format(value, "x")).rjust(64, "0")


def _read(to: str, signature: str, *args) -> int:
    """One view call that returns a single uint256, address or bool (as an int)."""
    data = "0x" + _selector(signature) + "".join(_word(a) for a in args)
    out = _rpc_call("eth_call", [{"to": to, "data": data}, "latest"])
    if not isinstance(out, str) or len(out) < 66:
        raise RuntimeError(f"{signature} gave no answer: is MEMORIA_OTC_CONTRACT right?")
    return int(out[2:66], 16)


def _address(value: int) -> str:
    return "0x" + format(value, "040x")


def read_stats(escrow: str) -> dict:
    """The pool, read from the chain now. Big numbers are strings (in token units)."""
    usdg = _address(_read(escrow, "usdg()"))
    return {
        "owner": _address(_read(escrow, "owner()")),
        "treasury": _address(_read(escrow, "treasury()")),
        "memoria_token": _address(_read(escrow, "memoria()")),
        "usdg_token": usdg,
        "usdg_in_escrow": str(_read(usdg, "balanceOf(address)", escrow)),
        "total_sold": str(_read(escrow, "totalSold()")),
        "total_cap": str(_read(escrow, "totalCap()")),
        "usdg_per_million_memoria": str(_read(escrow, "usdgPerMillionMemoria()")),
        "paused": bool(_read(escrow, "paused()")),
    }


async def stats(escrow: str) -> dict:
    cached = _stats_cache.get(escrow)
    if cached and time.monotonic() - cached[0] < STATS_SECONDS:
        return cached[1]
    fresh = await asyncio.to_thread(read_stats, escrow)
    _stats_cache[escrow] = (time.monotonic(), fresh)
    return fresh


async def config() -> dict:
    escrow = contract()
    answer = {"open": bool(escrow), "contract": escrow, "chain_id": CHAIN_ID,
              "chain_name": CHAIN_NAME, "public_rpc": PUBLIC_RPC_URL, "explorer": EXPLORER_URL,
              "memoria_token": MEMORIA_TOKEN, "usdg_token": USDG_TOKEN,
              "memoria_decimals": 18, "usdg_decimals": 6, "stats": None}
    if escrow:
        try:
            answer["stats"] = await stats(escrow)
        except Exception as e:  # (the page still works: it reads the chain itself too)
            answer["stats_error"] = str(e) if isinstance(e, RuntimeError) else \
                "Couldn't read the chain just now."
    return answer


# ---------- signed messages ----------

def request_message(wallet: str, amount: int, escrow: str, signed_at: int) -> str:
    """What a wallet signs to ask to be whitelisted (the page builds the same text)."""
    return (f"Memoria OTC buyback: request to sell $MEMORIA\n"
            f"Wallet: {wallet.lower()}\n"
            f"Amount: {amount} $MEMORIA\n"
            f"Escrow: {escrow.lower()}\n"
            f"Chain: {CHAIN_ID}\n"
            f"Signed at: {signed_at}")


def admin_message(wallet: str, escrow: str, signed_at: int) -> str:
    """What the owner signs to see the requests (no transaction, no gas)."""
    return (f"Memoria OTC buyback: view approval requests\n"
            f"Wallet: {wallet.lower()}\n"
            f"Escrow: {escrow.lower()}\n"
            f"Chain: {CHAIN_ID}\n"
            f"Signed at: {signed_at}")


class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _signed_by(data: dict, message_for) -> tuple[str, int]:
    """Check {wallet, signed_at, signature}: recent, and signed by that wallet."""
    wallet, signed_at, signature = (data.get("wallet"), data.get("signed_at"),
                                    data.get("signature"))
    if not isinstance(wallet, str) or not ADDRESS.fullmatch(wallet):
        raise Refused(400, "wallet must be an address (0x and 40 hex characters).")
    if not isinstance(signed_at, int) or isinstance(signed_at, bool):
        raise Refused(400, "signed_at must be a whole number of seconds (Unix time).")
    if abs(time.time() - signed_at) > SIGNED_WITHIN_SECONDS:
        raise Refused(400, "The signature is too old (or from the future): sign again.")
    if not isinstance(signature, str) or not SIGNATURE.fullmatch(signature):
        raise Refused(400, "signature must be 0x and 130 hex characters.")
    message = message_for(wallet, signed_at)
    try:
        signer = Account.recover_message(encode_defunct(text=message), signature=signature)
    except Exception:
        signer = ""
    if signer.lower() != wallet.lower():
        raise Refused(401, "The signature doesn't match this wallet. Sign the message with "
                           "the wallet you're asking for.")
    return wallet.lower(), signed_at


# ---------- the requests ----------

def add_request(data: dict, escrow: str) -> dict:
    amount = data.get("amount")
    if isinstance(amount, str) and amount.isdigit():
        amount = int(amount)
    if not isinstance(amount, int) or isinstance(amount, bool) or \
            not 1 <= amount <= MAX_SELL_REQUEST:
        raise Refused(400, f"amount must be a whole number of $MEMORIA, from 1 to "
                           f"{MAX_SELL_REQUEST:,}.")
    wallet, signed_at = _signed_by(
        data, lambda w, t: request_message(w, amount, escrow, t))
    with db.transaction() as conn:
        known = conn.execute("SELECT 1 FROM otc_requests WHERE wallet = ?", (wallet,)).fetchone()
        if not known and conn.execute("SELECT count(*) FROM otc_requests").fetchone()[0] \
                >= MAX_REQUESTS:
            raise Refused(503, "Too many requests are waiting for review. Try again later.")
        conn.execute(
            "INSERT INTO otc_requests (wallet, amount, signed_at, signature, requested_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(wallet) DO UPDATE SET amount = excluded.amount, "
            "signed_at = excluded.signed_at, signature = excluded.signature, "
            "requested_at = excluded.requested_at",
            (wallet, str(amount), signed_at, data["signature"].lower(), _now()))
    return {"status": "pending", "wallet": wallet, "amount": str(amount),
            "message": "Request received. The owner will review it; once approved, your "
                       "allocation shows on this page."}


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


async def list_requests(data: dict, escrow: str) -> dict:
    wallet, _ = _signed_by(data, lambda w, t: admin_message(w, escrow, t))
    owner = _address(await asyncio.to_thread(_read, escrow, "owner()"))
    if wallet != owner:
        raise Refused(403, "Only the escrow's owner can see the requests.")
    rows = db.query("SELECT wallet, amount, requested_at FROM otc_requests "
                    "ORDER BY requested_at DESC, wallet LIMIT ?", (MAX_LISTED,))
    total = db.query("SELECT count(*) AS n FROM otc_requests")[0]["n"]
    gate = asyncio.Semaphore(8)

    async def on_chain(row):
        async with gate:
            allocation, sold = await asyncio.gather(
                asyncio.to_thread(_read, escrow, "allocation(address)", row["wallet"]),
                asyncio.to_thread(_read, escrow, "sold(address)", row["wallet"]))
        # (amounts asked are whole $MEMORIA; allocation and sold are in its smallest units)
        return {"wallet": row["wallet"], "amount": row["amount"],
                "requested_at": row["requested_at"], "allocation": str(allocation),
                "sold": str(sold), "status": "approved" if allocation else "pending"}
    requests = await asyncio.gather(*(on_chain(r) for r in rows))
    return {"owner": owner, "total": total, "requests": list(requests)}


# ---------- the web side ----------

def handles(path: str) -> bool:
    return path in ("/otc/config", "/otc/requests", "/otc/admin/requests")


async def app(scope, receive, send) -> None:
    import signup
    cors = signup._cors(scope)
    path, method = scope["path"], scope["method"]
    if method == "OPTIONS":  # (the website asking whether it may POST here)
        return await signup.send_preflight(send, cors)
    ip = limits.client_ip(scope)
    wait = limits.otc_per_ip.allow(ip) if not limits.is_this_computer(ip) else 0
    if wait:
        seconds = max(1, round(wait))
        return await signup._answer(send, 429, signup._error(
            f"Too many requests. Try again in {seconds} seconds."),
            [*cors, (b"retry-after", str(seconds).encode())])
    if path == "/otc/config":
        if method != "GET":
            return await signup._answer(send, 405, signup._error("Use GET."), cors)
        return await signup._answer(send, 200, await config(), cors)
    if method != "POST":
        return await signup._answer(send, 405, signup._error("Send a POST request with JSON."),
                                    cors)
    escrow = contract()
    if not escrow:
        return await signup._answer(send, 404, signup._error(
            "The buyback isn't open yet."), cors)
    try:
        data = json.loads(await signup._read_body(receive) or b"{}")
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        return await signup._answer(send, 400, signup._error("Send JSON."), cors)
    try:
        if path == "/otc/requests":
            answer = await asyncio.to_thread(add_request, data, escrow)
        else:
            answer = await list_requests(data, escrow)
    except Refused as e:
        return await signup._answer(send, e.status, signup._error(str(e)), cors)
    except RuntimeError as e:
        return await signup._answer(send, 502, signup._error(
            f"Couldn't read the chain just now: {e}"), cors)
    return await signup._answer(send, 200, answer, cors)
