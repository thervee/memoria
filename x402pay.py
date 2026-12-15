"""Buying Memoria actions with stablecoins over x402. OFF unless MEMORIA_X402=on.

Any agent with a USDC wallet on Base, or a USDG wallet on Robinhood Chain, can buy credits
without signing up:

  POST /x402/credits?credits=N   (N: any whole number from 1 up, in one purchase)
      With no payment it answers 402 Payment Required with the x402 price, with one option
      per network in MEMORIA_X402_NETWORKS that its facilitator handles (the
      PAYMENT-REQUIRED header, and the same as JSON in the body). The agent's x402 client
      picks one, signs a payment for that price and sends the request again with it (the
      PAYMENT-SIGNATURE header). Memoria has the facilitator for that payment's network
      verify the payment, then settle it on chain, and only then adds N credits (N x MEMORIA_ACTIONS_PER_CREDIT
      actions, like $MEMORIA credits).
      - With a Memoria API key ("Authorization: Bearer mem_..."), the credits go to that
        key's account.
      - Without one, they go to the account tied to the paying wallet. A wallet that has
        none gets a new account with one agent ("main"), and its API key is returned ONCE
        in that answer. The same wallet buying again, on any of the networks, tops up that
        same account (no new key).
  GET /x402/config               whether x402 is on, the networks, their tokens and
                                 facilitators, the price and the pay-to address

Each payment counts only once, even if the same one arrives twice at the same moment: it is
written down (the x402_payments table refuses a second copy) before it is settled. A payment
the facilitator refuses or can't settle adds nothing. Every settled payment (wallet, network,
token, amount, credits, settle transaction) is in the account's payments history, and in
/purchases/<account> when the account made that public, like $MEMORIA payments.

The server only checks payments through the facilitator. It never holds, asks for or stores
a private key or seed phrase: the agent's own x402 client signs the payment.

Settings (environment variables):
  MEMORIA_X402                   "off" (default) or "on". x402 also stays off (with a message
                                 in the log) without a valid MEMORIA_SECRET_KEY, which new
                                 accounts' agent keys are locked with
  MEMORIA_X402_NETWORKS          the networks to take payments on, separated by commas:
                                 base-sepolia (USDC, the test network; the default), base
                                 (USDC) and robinhood (USDG on Robinhood Chain, eip155:4663).
                                 A network its facilitator doesn't handle (or that can't be
                                 reached) is left out, with a warning in the log; the others
                                 keep working
  MEMORIA_X402_PAY_TO            the wallet that receives the payments, on every network. If
                                 x402 is on but this isn't a valid address, x402 stays off
                                 (with a warning)
  MEMORIA_X402_USD_PER_CREDIT    0.15
  MEMORIA_X402_FACILITATOR_URL   the facilitator (default: the public x402.org one, which
                                 handles the test network), for every network not given its
                                 own in MEMORIA_X402_FACILITATORS
  MEMORIA_X402_FACILITATORS      optional: a facilitator per network, as network=url pairs
                                 separated by commas, e.g.
                                 base=https://facilitator.payai.network,robinhood=https://facilitator.priors.trade
                                 Each payment is verified and settled by its own network's
                                 facilitator. A pair that can't be read is left out, with a
                                 warning in the log
  MEMORIA_X402_FACILITATOR_KEYS  optional: a facilitator API key per network, as network=key
                                 pairs separated by commas (e.g. robinhood=<key>). Sent as
                                 "Authorization: Bearer <key>" on every call to that network's
                                 facilitator (supported, verify and settle). Never logged,
                                 printed or shown in /x402/config

USDG on Robinhood Chain moves nothing on an authorization that was already used or cancelled,
yet the transaction still succeeds, so neither the facilitator's settle answer nor the
transaction's status proves a payment (see @priors/x402 on npm). For it, Memoria reads the
settle transaction's receipt from the Robinhood Chain RPC (MEMORIA_RPC_URL, as for $MEMORIA)
and adds credits only if it has USDG's AuthorizationUsed for this payment followed by a
Transfer of the full price to MEMORIA_X402_PAY_TO. Otherwise the answer says the payment moved
nothing and no credits are added.
"""
import asyncio
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs

from x402 import PaymentPayload, ResourceConfig, ResourceInfo, x402ResourceServer
from x402.http import FacilitatorConfig, HTTPFacilitatorClient
from x402.http.facilitator_client_base import AuthHeaders
from x402.http.constants import DEFAULT_FACILITATOR_URL
from x402.http.utils import (decode_payment_signature_header, encode_payment_required_header,
                             encode_payment_response_header)
from x402.mechanisms.evm.default_assets import find_default_asset, get_default_asset
from x402.mechanisms.evm.exact import ExactEvmServerScheme

import accounts
import billing
import db
import identity
import limits
import signup

# name: (CAIP-2 ID, block explorer). Each pays in the network's default stablecoin, as the
# x402 package lists it: USDC on Base, USDG ("Global Dollar") on Robinhood Chain.
NETWORKS = {
    "base-sepolia": ("eip155:84532", "https://sepolia.basescan.org"),
    "base": ("eip155:8453", "https://basescan.org"),
    "robinhood": ("eip155:4663", billing.EXPLORER_URL),
}
NAMES = {caip: name for name, (caip, _) in NETWORKS.items()}
DEFAULT_NETWORKS = ["base-sepolia"]
DEFAULT_USD_PER_CREDIT = Decimal("0.15")
MIN_CREDITS = 1  # no maximum: any whole number of credits in one purchase, as long as the
# price fits in one on-chain payment (UINT256_MAX token units) and the actions fit in the
# database (SQLITE_MAX, its largest whole number). Both are checked before any payment.
TOKEN_DECIMALS = 6  # USDC and USDG both have 6
UINT256_MAX = 2 ** 256 - 1
SQLITE_MAX = 2 ** 63 - 1
NEW_ACCOUNT_AGENT = accounts.SIGNUP_AGENT  # "main"
PATHS = ("/x402/credits", "/x402/config")


class X402Error(ValueError):
    """A payment refused, explained in plain words."""


# ---------- settings ----------

_warned: set[str] = set()


def _warn(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        print(f"Memoria x402: {message}", file=sys.stderr, flush=True)


def _networks() -> list[str]:
    """MEMORIA_X402_NETWORKS: known names (or their eip155: IDs), in order, no repeats."""
    names = []
    for item in re.split(r"[\s,]+", os.environ.get("MEMORIA_X402_NETWORKS", "").strip().lower()):
        if not item:
            continue
        name = NAMES.get(item, item)
        if name not in NETWORKS:
            _warn(f"MEMORIA_X402_NETWORKS: '{item}' isn't a network Memoria takes payments on "
                  f"({', '.join(NETWORKS)}), so it's left out.")
        elif name not in names:
            names.append(name)
    return names or list(DEFAULT_NETWORKS)


def _facilitators(networks: list[str], default: str) -> dict[str, str]:
    """Each network's facilitator: its own from MEMORIA_X402_FACILITATORS (network=url pairs,
    the network by name or eip155: ID), otherwise MEMORIA_X402_FACILITATOR_URL."""
    own: dict[str, str] = {}
    for item in re.split(r"[\s,]+", os.environ.get("MEMORIA_X402_FACILITATORS", "").strip()):
        if not item:
            continue
        name, sep, url = item.partition("=")
        name = NAMES.get(name.strip().lower(), name.strip().lower())
        if not sep or name not in NETWORKS:
            _warn(f"MEMORIA_X402_FACILITATORS: '{item}' isn't network=url for a network Memoria "
                  f"takes payments on ({', '.join(NETWORKS)}), so it's left out.")
        elif not re.fullmatch(r"https?://[^\s/]+(/\S*)?", url):
            _warn(f"MEMORIA_X402_FACILITATORS: the facilitator for {name} isn't a web address "
                  "(https://...), so it's left out.")
        elif name in own and own[name] != url:
            _warn(f"MEMORIA_X402_FACILITATORS: {name} is given twice; using the first, "
                  f"{own[name]}.")
        else:
            own.setdefault(name, url)
    return {name: own.get(name, default) for name in networks}


def _facilitator_keys(networks: list[str]) -> dict[str, str]:
    """Each network's facilitator API key from MEMORIA_X402_FACILITATOR_KEYS (network=key
    pairs), for the networks that have one. Kept out of settings(), and never logged: a
    warning names the network at most, never the key."""
    keys: dict[str, str] = {}
    for item in re.split(r"[\s,]+", os.environ.get("MEMORIA_X402_FACILITATOR_KEYS", "").strip()):
        if not item:
            continue
        name, sep, key = item.partition("=")
        name = NAMES.get(name.strip().lower(), name.strip().lower())
        if not sep or name not in NETWORKS:
            _warn("MEMORIA_X402_FACILITATOR_KEYS: an entry isn't network=key for a network "
                  f"Memoria takes payments on ({', '.join(NETWORKS)}), so it's left out.")
        elif not re.fullmatch(r"[\x21-\x7e]+", key):
            _warn(f"MEMORIA_X402_FACILITATOR_KEYS: the key for {name} is empty or has characters "
                  "a key can't have, so it's left out.")
        elif name in keys and keys[name] != key:
            _warn(f"MEMORIA_X402_FACILITATOR_KEYS: {name} is given twice; using the first.")
        else:
            keys.setdefault(name, key)
    return {name: key for name, key in keys.items() if name in networks}


def token_of(network_id: str) -> dict:
    """The network's stablecoin: {"asset", "symbol", "decimals", ...} (from the x402 package)."""
    return get_default_asset(network_id)


def settings() -> dict:
    text = os.environ.get("MEMORIA_X402_USD_PER_CREDIT", "").strip()
    try:
        price = Decimal(text) if text else DEFAULT_USD_PER_CREDIT
        if not price.is_finite() or price <= 0:
            raise InvalidOperation
    except InvalidOperation:
        _warn(f"MEMORIA_X402_USD_PER_CREDIT isn't a price above 0; using {DEFAULT_USD_PER_CREDIT}.")
        price = DEFAULT_USD_PER_CREDIT
    if price.normalize().as_tuple().exponent < -TOKEN_DECIMALS:
        # (so any number of credits costs a whole number of token units: never rounded)
        _warn(f"MEMORIA_X402_USD_PER_CREDIT can have at most {TOKEN_DECIMALS} decimals (the "
              f"tokens' smallest unit); using {DEFAULT_USD_PER_CREDIT}.")
        price = DEFAULT_USD_PER_CREDIT
    networks = _networks()
    facilitator_url = (os.environ.get("MEMORIA_X402_FACILITATOR_URL", "").strip()
                       or DEFAULT_FACILITATOR_URL)
    return {
        "networks": networks,
        "pay_to": os.environ.get("MEMORIA_X402_PAY_TO", "").strip().lower(),
        "usd_per_credit": price,  # (a whole number of the tokens' smallest unit: see below)
        "facilitator_url": facilitator_url,  # (for networks without their own)
        "facilitators": _facilitators(networks, facilitator_url),  # network name: its URL
    }


def enabled() -> bool:
    """True when x402 is on and set up correctly."""
    if os.environ.get("MEMORIA_X402", "off").strip().lower() != "on":
        return False
    if not billing.ADDRESS.match(settings()["pay_to"]):
        _warn("MEMORIA_X402 is on, but MEMORIA_X402_PAY_TO isn't a valid wallet address "
              "(0x and 40 hex characters), so x402 stays OFF.")
        return False
    try:  # (a wallet's new account gets an agent key, locked with the server secret)
        identity._server_secret()
    except identity.IdentityError:
        _warn("MEMORIA_X402 is on, but MEMORIA_SECRET_KEY is missing or isn't a valid secret, "
              "so x402 stays OFF: new accounts' agent keys couldn't be made. Make one with "
              "'manage_accounts.py make-secret' and set it, then restart Memoria.")
        return False
    return True


def _usd(amount: Decimal) -> str:
    """Dollars as plain text, e.g. 0.075."""
    return format(amount.normalize(), "f")


async def config() -> dict:
    """GET /x402/config. The networks are only those their facilitators take, as in the 402
    answer (none while x402 is off; a network whose facilitator can't be reached is left out),
    each with its facilitator."""
    s = settings()
    on = enabled()
    b = billing.settings()
    per_credit = b["actions_per_credit"]

    def usd(actions: int) -> str:  # the dollar price of this many actions
        return _usd(s["usd_per_credit"] * actions / per_credit)
    costs = {"character_limit": b["long_save_chars"],
             "save_or_update": usd(b["save_actions"]),
             "save_or_update_above_limit": usd(b["long_save_actions"]),
             "search_list_outcomes_export": usd(b["search_actions"]),
             "restore_per_memory": usd(b["save_actions"])}
    networks = []
    if on:
        try:
            servers = await asyncio.to_thread(_resource_servers, s)
            names = _available(servers, s)
        except Exception as e:
            _warn(f"the facilitator isn't ready: {type(e).__name__}")
            names = []
        for name in names:
            network_id = NETWORKS[name][0]
            token = token_of(network_id)
            networks.append({"network": name, "network_id": network_id,
                             "token": token["symbol"], "token_address": token["asset"],
                             "facilitator": s["facilitators"][name]})
    return {
        "x402": on,
        "networks": networks,
        "usd_per_credit": format(s["usd_per_credit"].normalize(), "f"),
        "usd_per_action": _usd(s["usd_per_credit"] / per_credit),
        "actions_per_credit": per_credit,
        "costs": costs,
        "pay_to": s["pay_to"] if on else None,
        "facilitator": s["facilitator_url"],
        "buy": f"POST /x402/credits?credits=N (N: any whole number from {MIN_CREDITS} up)",
    }


# ---------- the facilitator (replaced in the tests) ----------

class _BearerKey:
    """Sends "Authorization: Bearer <key>" on supported, verify and settle."""

    def __init__(self, key: str):
        self._key = key

    def __repr__(self) -> str:  # (never shows the key)
        return "_BearerKey(<hidden>)"

    def get_auth_headers(self) -> AuthHeaders:
        header = {"Authorization": f"Bearer {self._key}"}
        return AuthHeaders(verify=dict(header), settle=dict(header), supported=dict(header))


def _facilitator(url: str, key: str | None = None):
    return HTTPFacilitatorClient(FacilitatorConfig(
        url=url, auth_provider=_BearerKey(key) if key else None))


_servers: dict = {}
_servers_lock = threading.Lock()


def _resource_server(url: str, names: list[str], api_key: str | None = None) -> x402ResourceServer:
    """The x402 resource server for one facilitator (with its API key, if any) and the
    networks it's used for, set up once (it asks the facilitator which networks it handles,
    so this runs in a worker thread)."""
    key = (url, tuple(names),  # (a hash of the API key, so a new key gets a new setup)
           hashlib.sha256(api_key.encode()).hexdigest() if api_key else None)
    with _servers_lock:
        if key not in _servers:
            server = x402ResourceServer(_facilitator(url, api_key))
            for name in names:
                server.register(NETWORKS[name][0], ExactEvmServerScheme())
            server.initialize()
            _servers[key] = server
        return _servers[key]


def _resource_servers(s: dict) -> dict:
    """Each network's x402 resource server: one per facilitator, used only for the networks
    it's set for, so each payment is verified and settled by its own network's facilitator.
    A facilitator that can't be reached leaves out only its own networks (with a warning)."""
    keys = _facilitator_keys(s["networks"])
    groups: dict[tuple, list[str]] = {}
    for name in s["networks"]:
        groups.setdefault((s["facilitators"][name], keys.get(name)), []).append(name)
    servers = {}
    for (url, api_key), names in groups.items():
        try:
            server = _resource_server(url, names, api_key)
        except Exception as e:
            _warn(f"the facilitator for {', '.join(names)} isn't ready: {type(e).__name__}. "
                  "It's left out; the other networks keep working.")
            continue
        servers.update({name: server for name in names})
    return servers


def _units(s: dict, credits: int, decimals: int) -> int:
    """The exact price of these credits in a token's smallest units, in whole-number maths
    (no rounding and no overflow, however many credits). The price per credit has at most
    TOKEN_DECIMALS decimals (see settings), so this is always a whole number."""
    per_credit = s["usd_per_credit"].scaleb(decimals)  # (exact: only moves the point)
    if per_credit != per_credit.to_integral_value():
        raise ValueError("the price per credit has more decimals than the token")
    return credits * int(per_credit)


def too_many(s: dict, credits: int) -> str | None:
    """Why this many credits can't be bought in one purchase, or None if they can."""
    if credits * billing.settings()["actions_per_credit"] > SQLITE_MAX:
        return "That's more actions than one account can hold."
    if _units(s, credits, TOKEN_DECIMALS) > UINT256_MAX:
        return "That price is too large to pay in one payment."
    return None


def _options(servers: dict, s: dict, credits: int) -> list[tuple[str, list]]:
    """(network name, its payment requirements) for each network its facilitator takes.
    A network it doesn't handle (or whose facilitator isn't ready) is left out (with a warning
    in the log). The price is given in the token's smallest units, worked out exactly by
    _units."""
    options = []
    for name in s["networks"]:
        server = servers.get(name)
        if server is None:  # (its facilitator isn't ready: warned in _resource_servers)
            continue
        network_id = NETWORKS[name][0]
        token = token_of(network_id)
        try:
            price = {"amount": str(_units(s, credits, token["decimals"])), "asset": token["asset"]}
            options.append((name, server.build_payment_requirements(ResourceConfig(
                scheme="exact", pay_to=s["pay_to"], price=price, network=network_id,
                max_timeout_seconds=300))))
        except Exception as e:
            _warn(f"the facilitator doesn't take payments on {name} ({network_id}): "
                  f"{type(e).__name__}. It's left out; the other networks keep working.")
    return options


def _available(servers: dict, s: dict) -> list[str]:
    """The networks their facilitators take, in MEMORIA_X402_NETWORKS order."""
    return [name for name, _ in _options(servers, s, MIN_CREDITS)]


def _requirements(servers: dict, s: dict, credits: int) -> list:
    """One payment option per network its facilitator takes, all for the same price and to
    the same address."""
    options = [req for _, reqs in _options(servers, s, credits) for req in reqs]
    if not options:
        raise X402Error("the facilitator takes none of the networks in MEMORIA_X402_NETWORKS")
    return options


def _plain(units, decimals: int) -> str:
    """Smallest token units as a plain number, exactly (whole-number maths, so very large
    amounts aren't rounded), e.g. 50000 -> "0.05"."""
    whole, part = divmod(int(units), 10 ** decimals)
    fraction = f"{part:0{decimals}d}".rstrip("0")
    return f"{whole}.{fraction}" if fraction else str(whole)


def _token_amount(amount, network_id: str, asset: str) -> tuple[str, str]:
    """(symbol, amount as a plain number) for atomic units, e.g. 50000 -> ("USDC", "0.05")."""
    token = find_default_asset(asset, network_id) or token_of(network_id)
    return token["symbol"], _plain(amount, token["decimals"])


def _payment_key(payload: PaymentPayload) -> str:
    """The same signed payment always gives the same key, so it can count only once."""
    signed = json.dumps(payload.payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{payload.accepted.network}|{signed}".encode()).hexdigest()


# ---------- recording payments (database work: run in a worker thread) ----------

def _reserve(payment_key: str, wallet: str, network: str, token: str, token_address: str,
             amount: str, credits: int) -> None:
    """Write the payment down before settling it. Raises X402Error if it was seen before."""
    try:
        db.execute("INSERT INTO x402_payments (payment_key, status, wallet, network, token, "
                   "token_address, amount, credits, created_at) "
                   "VALUES (?, 'pending', ?, ?, ?, ?, ?, ?, ?)",
                   (payment_key, wallet, network, token, token_address.lower(), amount, credits,
                    billing._now()))
    except sqlite3.IntegrityError:
        raise X402Error("This payment was already used.") from None


def _release(payment_key: str) -> None:
    """The facilitator refused to settle it: nothing was paid, so it may be tried again."""
    db.execute("DELETE FROM x402_payments WHERE payment_key = ? AND status = 'pending'",
               (payment_key,))


def _mark_unsettled(payment_key: str, tx: str | None = None) -> str | None:
    """Settling failed in a way that doesn't say whether the money moved, or something failed
    after it was settled: keep the payment (so it can't be used again), with its settle
    transaction when there is one, for the host to credit by hand. Returns its status now
    ("settled" if its credits were already added)."""
    db.execute("UPDATE x402_payments SET status = 'unsettled', tx_hash = coalesce(?, tx_hash) "
               "WHERE payment_key = ? AND status = 'pending'", (tx, payment_key))
    rows = db.query("SELECT status FROM x402_payments WHERE payment_key = ?", (payment_key,))
    return rows[0]["status"] if rows else None


_wallet_lock = threading.Lock()  # one new account per wallet, even for two payments at once


def _new_account_name(wallet: str) -> str:
    for length in (8, 12, 16, 24, 35):  # ("x402-" + 35 hex is the longest name allowed)
        name = f"x402-{wallet[2:2 + length]}"
        if accounts.get_account(name) is None:
            return name
    raise X402Error("Could not make an account name for this wallet.")


def _account_for_wallet(wallet: str) -> tuple[str, str, str | None]:
    """(account, agent, new API key or None) for a payment without an API key: the account
    tied to this wallet, or a new one tied to it (its key is returned once).

    A new account, its API key and the wallet link are written in ONE database transaction,
    so a failure never leaves an account without its key or wallet. The agent's signing key
    (a file) is made first; if the rest then fails, the next try reuses it."""
    agent = NEW_ACCOUNT_AGENT
    with _wallet_lock:
        rows = db.query("SELECT account, agent FROM wallets WHERE address = ?", (wallet,))
        if rows:
            return rows[0]["account"], rows[0]["agent"], None
        account = _new_account_name(wallet)
        who = identity.principal(account, agent)
        if identity.public_key_of(who) is None:
            identity.register_agent(who)
        key_id, secret = secrets.token_hex(6), secrets.token_urlsafe(32)
        now = billing._now()
        with db.transaction() as conn:
            conn.execute("INSERT INTO accounts (id, name, email, created_at) VALUES (?, ?, '', ?)",
                         (account, f"x402 wallet {wallet}", now))
            conn.execute("INSERT INTO api_keys (key_id, account, agent, hash, created_at) "
                         "VALUES (?, ?, ?, ?, ?)", (key_id, account, agent,
                                                    accounts._hash(secret), now))
            conn.execute("INSERT INTO wallets (address, account, agent, linked_at) "
                         "VALUES (?, ?, ?, ?)", (wallet, account, agent, now))
        return account, agent, f"{accounts.KEY_PREFIX}{key_id}_{secret}"


def _room_for(account: str | None, wallet: str, credits: int) -> bool:
    """Can the account these credits would go to (the key's, or the wallet's) hold them? A
    balance can't go past SQLITE_MAX (SQLite would quietly turn it into an inexact number)."""
    if account is None:
        rows = db.query("SELECT account FROM wallets WHERE address = ?", (wallet,))
        account = rows[0]["account"] if rows else None
    rows = db.query("SELECT actions FROM billing WHERE account = ?", (account,)) if account else []
    held = rows[0]["actions"] if rows else 0
    return held + credits * billing.settings()["actions_per_credit"] <= SQLITE_MAX


def _add_credits(payment_key: str, account: str, agent: str, wallet: str, amount: str,
                 credits: int, tx: str) -> tuple[int, int]:
    """Mark the payment settled and add its credits. Returns (actions added, starter added)."""
    actions = credits * billing.settings()["actions_per_credit"]
    now = billing._now()
    with db.transaction() as conn:
        row, starter = billing._ensure(conn, account)
        if row["actions"] + actions > SQLITE_MAX:  # (checked before paying too: see _room_for)
            raise X402Error("That's more actions than one account can hold.")
        if conn.execute("UPDATE x402_payments SET status = 'settled', account = ?, agent = ?, "
                        "wallet = ?, amount = ?, actions = ?, tx_hash = ?, settled_at = ? "
                        "WHERE payment_key = ? AND status = 'pending'",
                        (account, agent, wallet, amount, actions, tx, now,
                         payment_key)).rowcount != 1:
            raise X402Error("This payment was already used.")
        conn.execute("UPDATE billing SET actions = actions + ?, updated_at = ? WHERE account = ?",
                     (actions, now, account))
        billing._reset_alerts(conn, account)
    return actions, starter


def payments_of(account: str) -> list[dict]:
    """The account's settled x402 payments, newest first (for billing.payments_of)."""
    rows = db.query("SELECT * FROM x402_payments WHERE account = ? AND status = 'settled' "
                    "ORDER BY settled_at DESC, tx_hash", (account,))
    out = []
    for r in rows:
        explorer = NETWORKS.get(r["network"], (None, None))[1]
        network_id = NETWORKS.get(r["network"], (None,))[0]
        token = r["token"] or token_of(network_id)["symbol"]
        decimals = (find_default_asset(r["token_address"] or "", network_id)
                    or token_of(network_id))["decimals"]
        out.append({
            "date": r["settled_at"][:10],
            "claimed_at": r["settled_at"],
            "tx_hash": r["tx_hash"],
            "explorer": f"{explorer}/tx/{r['tx_hash']}" if explorer else None,
            "paid_with": f"{token} (x402)",
            "network": r["network"],
            "token": token,
            "wallet": r["wallet"],
            "amount": _plain(r["amount"], decimals),
            "credits": r["credits"],
            "actions": r["actions"],
        })
    return out


# ---------- buying credits ----------

async def buy(credits: int, payment_header: str | None, account: str | None, agent: str | None,
              url: str) -> tuple[int, dict, list]:
    """One request to /x402/credits. Returns (HTTP status, JSON answer, extra headers)."""
    s = settings()
    try:
        servers = await asyncio.to_thread(_resource_servers, s)
        requirements = _requirements(servers, s, credits)
    except Exception as e:  # no facilitator can be reached, or none handles its network
        _warn(f"the facilitator isn't ready: {type(e).__name__}")
        return 503, signup._error("Payments can't be taken just now. Try again later."), []
    resource = ResourceInfo(url=url, description=f"{credits} Memoria credits",
                            mime_type="application/json")
    server = next(iter(servers.values()))  # (builds the 402 answer: the same from any of them)

    async def payment_required(message: str | None = None):
        required = await server.create_payment_required_response(
            requirements, resource=resource, error=message)
        body = required.model_dump(mode="json", by_alias=True, exclude_none=True)
        return 402, body, [(b"payment-required", encode_payment_required_header(required).encode())]

    if not payment_header:
        return await payment_required()
    try:
        payload = decode_payment_signature_header(payment_header)
        if not isinstance(payload, PaymentPayload):
            raise ValueError("x402 version 1 payments aren't taken")
    except Exception:
        return await payment_required("That payment couldn't be read. Pay with an x402 "
                                      "(version 2) client.")
    matched = server.find_matching_requirements(requirements, payload)
    if matched is None:
        return await payment_required("That payment doesn't match this price: pay what this "
                                      "answer asks for.")
    server = servers[NAMES[matched.network]]  # its own network's facilitator verifies and settles
    try:
        verified = await server.verify_payment(payload, matched)
    except Exception as e:
        _warn(f"verifying a payment failed: {type(e).__name__}")
        return 503, signup._error("The payment couldn't be checked just now, so nothing was "
                                  "taken or added. Try again later."), []
    if not verified.is_valid:
        return await payment_required("The payment was refused: "
                                      + (verified.invalid_reason or "it isn't valid") + ".")
    wallet = (verified.verify.payer or "").lower()
    if not billing.ADDRESS.match(wallet):
        return await payment_required("The payment doesn't say which wallet paid.")
    network = NAMES[matched.network]
    token, price = _token_amount(matched.amount, matched.network, matched.asset)
    if not await asyncio.to_thread(_room_for, account, wallet, credits):
        return 400, signup._error("That's more actions than this account can hold, so nothing "
                                  "was taken or added. Buy fewer credits at a time."), []

    key = _payment_key(payload)
    try:
        await asyncio.to_thread(_reserve, key, wallet, network, token, matched.asset,
                                matched.amount, credits)
    except X402Error as e:
        return 409, signup._error(str(e) + " Nothing was added."), []
    try:
        settled = await server.settle_payment(payload, matched)
    except Exception as e:
        await asyncio.to_thread(_mark_unsettled, key)
        _warn(f"settling a payment failed: {type(e).__name__}")
        return 502, signup._error("The payment couldn't be settled just now, so nothing was "
                                  "added. If the payment left your wallet, contact Memoria with "
                                  f"payment reference {key[:16]}."), []
    if not settled.success or not settled.transaction:
        await asyncio.to_thread(_release, key)
        return await payment_required("The payment couldn't be settled, so nothing was taken "
                                      "or added: " + (settled.error_reason or "unknown reason")
                                      + ".")
    tx = settled.transaction.lower()
    if matched.network == ROBINHOOD_ID and matched.asset.lower() == USDG_ADDRESS:
        # USDG's success isn't proof of payment: check what the transaction actually moved.
        moved = await _usdg_moved(tx, payload, matched)
        if moved is False:
            await asyncio.to_thread(_release, key)
            print(f"Memoria x402: a USDG settlement moved nothing (settlement_moved_nothing); "
                  f"payment reference {key[:16]}, transaction {tx}.", file=sys.stderr, flush=True)
            return await payment_required(
                "The payment moved nothing (settlement_moved_nothing): the settle transaction "
                "shows no USDG transfer of the full price to Memoria, so no credits were added. "
                "Sign a new payment and try again.")
        if moved is None:  # the receipt couldn't be read: no credits until someone checks
            await asyncio.to_thread(_mark_unsettled, key, tx)
            print(f"Memoria x402: couldn't read the receipt of a USDG settlement; payment "
                  f"reference {key[:16]}, transaction {tx}.", file=sys.stderr, flush=True)
            return 502, {**signup._error(
                "The payment's transaction couldn't be checked on Robinhood Chain just now, so "
                "no credits were added yet. If USDG left your wallet, contact Memoria with "
                f"payment reference {key[:16]} (transaction {tx}) to have them added by hand."),
                "payment_reference": key[:16], "transaction": tx}, []
    try:
        return await _credit(settled, matched, key, credits, account, agent, wallet, network,
                             token, tx)
    except Exception as e:
        # The payment was settled, but crediting it failed: keep it (with its transaction) for
        # the host to credit by hand, and give the buyer the reference. Never a bare 500.
        try:
            status = await asyncio.to_thread(_mark_unsettled, key, tx)
        except Exception:
            status = None
        print(f"Memoria x402: a settled payment wasn't fully credited ({type(e).__name__}); "
              f"payment reference {key[:16]}, transaction {tx}, status {status}.",
              file=sys.stderr, flush=True)
        if status == "settled":
            message = (f"The payment was settled and its {credits} credits were added, but the "
                       "answer couldn't be finished. If you expected a new API key and didn't "
                       "get one, contact Memoria with payment reference "
                       f"{key[:16]} (transaction {tx}).")
        else:
            message = ("The payment was settled, but its credits couldn't be added just now. "
                       "Contact Memoria with payment reference "
                       f"{key[:16]} (transaction {tx}) to have them added by hand.")
        return 502, {**signup._error(message), "payment_reference": key[:16],
                     "transaction": tx}, []


ROBINHOOD_ID = NETWORKS["robinhood"][0]
USDG_ADDRESS = get_default_asset(ROBINHOOD_ID)["asset"].lower()
# keccak256 of the event signatures, as USDG (EIP-3009) and every ERC-20 emit them
AUTHORIZATION_USED = "0x98de503528ee59b575ef0c0a2576a82497bfc029a5685b209e9ec333479b10a5"
TRANSFER = billing.TRANSFER_TOPIC
RECEIPT_WAIT_SECONDS = 10  # how long to keep asking the RPC for the settle receipt


async def _receipt(tx: str) -> dict | None:
    """The transaction's receipt from Robinhood Chain (None until it's there). Replaced by a
    fake chain in the tests."""
    return await billing.rpc("eth_getTransactionReceipt", [tx])


async def _usdg_moved(tx: str, payload: PaymentPayload, matched) -> bool | None:
    """Whether a USDG settle transaction really paid: True if its receipt succeeded and has
    USDG's AuthorizationUsed for this payment's authorizer and nonce, followed by a USDG
    Transfer from that wallet of at least the full price to the pay-to address; False if the
    receipt says otherwise; None if the receipt couldn't be read in time."""
    auth = payload.payload.get("authorization") or {}
    payer, nonce = str(auth.get("from", "")).lower(), str(auth.get("nonce", "")).lower()
    receipt = None
    deadline = asyncio.get_running_loop().time() + RECEIPT_WAIT_SECONDS
    while True:
        left = deadline - asyncio.get_running_loop().time()
        try:
            receipt = await asyncio.wait_for(_receipt(tx), timeout=max(left, 0.1))
        except Exception as e:
            _warn(f"reading a USDG receipt failed: {type(e).__name__}")
            receipt = None
        if receipt is not None or asyncio.get_running_loop().time() >= deadline:
            break
        await asyncio.sleep(min(1.0, max(deadline - asyncio.get_running_loop().time(), 0)))
    if receipt is None:
        return None
    try:
        if receipt.get("status") != "0x1" or str(receipt.get("transactionHash", tx)).lower() != tx:
            return False
        used_at = None
        for log in sorted(receipt.get("logs") or [], key=lambda log: int(log["logIndex"], 16)):
            topics = [str(t).lower() for t in log.get("topics") or []]
            if str(log.get("address", "")).lower() != USDG_ADDRESS or not topics:
                continue
            if (topics[0] == AUTHORIZATION_USED and len(topics) == 3
                    and billing._address_from_topic(topics[1]) == payer and topics[2] == nonce):
                used_at = int(log["logIndex"], 16)
            elif (topics[0] == TRANSFER and len(topics) == 3 and used_at is not None
                  and int(log["logIndex"], 16) > used_at
                  and billing._address_from_topic(topics[1]) == payer
                  and billing._address_from_topic(topics[2]) == matched.pay_to.lower()
                  and int(log.get("data") or "0x0", 16) >= int(matched.amount)):
                return True
    except (KeyError, TypeError, ValueError):
        return False  # a receipt that can't be read as USDG logs shows no payment
    return False


async def _credit(settled, matched, key, credits, account, agent, wallet, network, token,
                  tx) -> tuple[int, dict, list]:
    """Everything after the facilitator settled a payment: the account, the credits, the
    answer. Any failure here is handled by buy()."""
    amount = str(settled.amount or matched.amount)
    _, paid = _token_amount(amount, matched.network, matched.asset)
    new_key = None
    if account is None:
        account, agent, new_key = await asyncio.to_thread(_account_for_wallet, wallet)
    actions, starter = await asyncio.to_thread(
        _add_credits, key, account, agent, wallet, amount, credits, tx)
    billing._log_starter(account, agent, starter)
    billing._log(account, agent, "x402_payment", wallet=wallet, network=network, token=token,
                 amount=paid, credits=credits, actions=actions, tx_hash=tx)
    answer = {
        "account": account,
        "credits": credits,
        "actions_added": actions,
        "token": token,
        "amount": paid,
        "wallet": wallet,
        "network": network,
        "transaction": tx,
        "explorer": f"{NETWORKS[network][1]}/tx/{tx}",
        "balance": await billing.in_thread(billing.balance, account, agent),
    }
    if new_key:
        answer["api_key"] = new_key
        answer["agent"] = agent
        answer["message"] = ("A new Memoria account was made for this wallet. This is its API "
                             "key, shown only once: keep it safe. Paying again from the same "
                             "wallet tops up this account.")
    return 200, answer, [(b"payment-response", encode_payment_response_header(settled).encode())]


# ---------- HTTP ----------

def handles(path: str) -> bool:
    return path in PATHS


EXPOSE = (b"access-control-expose-headers", b"payment-required, payment-response")


async def app(scope, receive, send) -> None:
    cors = [*signup._cors(scope), EXPOSE]
    path, method = scope["path"], scope["method"]
    answer, error = signup._answer, signup._error
    if method == "OPTIONS":
        await send({"type": "http.response.start", "status": 204, "headers": [
            *cors, (b"access-control-allow-methods", b"GET, POST"),
            (b"access-control-allow-headers", b"authorization, content-type, payment-signature"),
            (b"access-control-max-age", b"600")]})
        return await send({"type": "http.response.body", "body": b""})
    if path == "/x402/config":
        if method != "GET":
            return await answer(send, 405, error("Use GET."), cors)
        return await answer(send, 200, await config(), cors)
    if not enabled():
        return await answer(send, 404, error("x402 payments are off."), cors)
    if method != "POST":
        return await answer(send, 405, error("Use POST."), cors)

    ip = limits.client_ip(scope)
    wait = limits.per_ip.allow(ip) or limits.failed_logins.blocked_for(ip)
    if wait:
        seconds = max(1, round(wait))
        return await answer(send, 429, error(f"Too many requests. Try again in {seconds} "
                                             "seconds."),
                            [*cors, (b"retry-after", str(seconds).encode())])

    query = parse_qs(scope.get("query_string", b"").decode(errors="replace"))
    text = query.get("credits", [""])[0]
    # Digits only (no sign, spaces, decimals or exponents), at least 1, any size. Past 100
    # digits it can't be paid in one payment anyway (UINT256_MAX has 78).
    if not re.fullmatch(r"[0-9]+", text) or int(text[:101]) < MIN_CREDITS:
        return await answer(send, 400, error(f"credits must be a whole number from {MIN_CREDITS} "
                                             "up, e.g. /x402/credits?credits=10."), cors)
    if len(text) > 100:
        return await answer(send, 400, error("That price is too large to pay in one payment."),
                            cors)
    credits = int(text)
    problem = too_many(settings(), credits)
    if problem:
        return await answer(send, 400, error(problem + " Buy fewer credits at a time."), cors)

    headers = dict(scope.get("headers", []))
    auth = headers.get(b"authorization", b"").decode(errors="replace")
    account = agent = None
    if auth:
        key = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        try:
            account, agent = await asyncio.to_thread(accounts.check_key, key)
        except accounts.AccountError:
            limits.failed_logins.hit(ip)
            return await answer(send, 401, error("That API key isn't valid. Leave it out to "
                                                 "buy for the paying wallet's own account."),
                                [*cors, (b"www-authenticate", b"Bearer")])
        if account in billing.NEVER_CHARGED:
            return await answer(send, 403, error("This key can't use payments."), cors)

    payment = headers.get(b"payment-signature", b"").decode(errors="replace").strip()
    host = headers.get(b"host", b"").decode(errors="replace") or "localhost"
    url = f"https://{host}/x402/credits?credits={credits}"
    status, data, extra = await buy(credits, payment or None, account, agent, url)
    return await answer(send, status, data, [*cors, *extra])
