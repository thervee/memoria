"""Staking levels: higher limits for accounts whose wallets have $MEMORIA locked.

Holders lock $MEMORIA in the MemoriaStaking contract (contracts/MemoriaStaking.sol) on
Robinhood Chain, at 0xb8EbF01a648e54F139633C1ec74c3f1D3fD40F0b. It has no owner, and its
cooldown is fixed at 7 days. An account's stake is what all its linked wallets (link_wallet,
billing.py) have staked together:

  Base (everyone)                 2,000 memories, 200 saves a day (accounts.DEFAULT_LIMITS)
  Level 1 (2,000,000 $MEMORIA)    4,000 memories, 400 saves a day, priority processing
  Level 2 (8,000,000 $MEMORIA)    10,000 memories, 1,000 saves a day, top priority, and the
                                  right to write to shared memory (only the check, is_level2,
                                  exists so far)

Settings:
  MEMORIA_STAKING_CONTRACT          the contract's address. Empty (the default): staking is
                                    off and everything works as it does without it.
  MEMORIA_STAKE_LEVEL1              whole $MEMORIA for level 1 (2000000)
  MEMORIA_STAKE_LEVEL2              whole $MEMORIA for level 2 (8000000)
  MEMORIA_L1_MAX_MEMORIES           4000
  MEMORIA_L1_WRITES_PER_DAY         400
  MEMORIA_L2_MAX_MEMORIES           10000
  MEMORIA_L2_WRITES_PER_DAY         1000
  MEMORIA_STAKING_REFRESH_SECONDS   how often the chain is read (120)

How it works:
  - A background task (start()) reads the stake of every linked wallet, 100 at a time.
    Requests only look at what was read last, kept in memory and in the database
    (stake_cache), so it survives a restart. The one request that reads the chain itself is
    POST /staking/refresh, for the caller's own wallets.
  - The contract lowers a stake as soon as an unstake is requested, so the limits drop at
    the next read, not 7 days later.
  - A read counts only if all of it worked; a failed one changes nothing. A stake not read
    for 6 hours stops counting until the next good read.
  - Raising a threshold doesn't take a level away from those who have it. The level an
    account reaches is kept in stake_grants with the threshold at that time (min_stake): it
    holds while the account's stake stays at or above that. Once the stake falls below, the
    grant is gone and the thresholds of the day apply.

The website's staking page asks the server (app()):
  GET  /staking/config             public: the contract, the levels and their limits
  GET  /staking/level/<address>    public: a wallet's stake as last read, and its level
  POST /staking/refresh            needs "Authorization: Bearer <API key>": reads the stake of
                                   that account's wallets now (at most every 30 seconds)

The server only reads the chain: there is no key here, and Memoria never holds anyone's
tokens. People stake, unstake and withdraw from their own wallet.
"""
import asyncio
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone

import db
import limits

# The contract's functions (the tests check these against contracts/MemoriaStaking.json).
STAKED_OF_MANY = "0x2d28df2c"  # stakedOfMany(address[]) -> uint256[]
COOLDOWN = "0x787a08a6"        # cooldown() -> uint256
TOTAL_STAKED = "0x817b1cd2"    # totalStaked() -> uint256
# The ones the staking page calls from the visitor's wallet (the last three: the token's).
PAGE_SELECTORS = {"stake": "0xa694fc3a", "requestUnstake": "0x23095721",
                  "withdraw": "0x3ccfd60b", "positionOf": "0xfd2d39c5",
                  "stakedOf": "0xaf500ba3", "approve": "0x095ea7b3",
                  "allowance": "0xdd62ed3e", "balanceOf": "0x70a08231"}

ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
DECIMALS = 18
UNITS = 10 ** DECIMALS    # the token's smallest units in 1 $MEMORIA
WALLETS_PER_CALL = 100
STALE_AFTER = 6 * 3600    # a stake not read for this long doesn't count
ACCOUNT_REFRESH_SECONDS = 30  # POST /staking/refresh reads the chain at most this often
LIMIT_NAMES = ("max_memories", "writes_per_day")
PRIORITY_NAMES = {0: "normal", 1: "priority", 2: "top priority"}


# ---------- settings ----------

_warned: set[str] = set()


def _warn(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        _say(message)


def _say(message: str) -> None:
    print(f"Memoria staking: {message}", file=sys.stderr, flush=True)


def _number(name: str, default: int) -> int:
    text = os.environ.get(name, "").strip()
    try:
        value = int(text or default)
    except ValueError:
        value = 0
    if value < 1:
        _warn(f"{name} isn't a whole number above 0; using {default}.")
        return default
    return value


def contract() -> str:
    """The staking contract's address, or "" when staking is off."""
    address = os.environ.get("MEMORIA_STAKING_CONTRACT", "").strip()
    if address and not ADDRESS.fullmatch(address):
        _warn("MEMORIA_STAKING_CONTRACT isn't an address (0x and 40 hex characters), so "
              "staking is off.")
        return ""
    return address.lower()


def enabled() -> bool:
    return bool(contract())


def thresholds() -> dict[int, int]:
    """The stake each level needs now, in token units."""
    return {1: _number("MEMORIA_STAKE_LEVEL1", 2_000_000) * UNITS,
            2: _number("MEMORIA_STAKE_LEVEL2", 8_000_000) * UNITS}


def refresh_seconds() -> int:
    return _number("MEMORIA_STAKING_REFRESH_SECONDS", 120)


def _time() -> int:
    """Now, in unix seconds (replaced in the tests)."""
    return int(time.time())


# ---------- the last good read, kept in memory (loaded from the database on first use) ----------

# {"stakes": {address: (units, read_at)}, "grants": {account: {"level", "min_stake", "since"}}}
# Replaced whole, never changed in place, so it can be read without a lock. The database is
# never used while holding the lock (limits are also looked up inside database transactions).
_copy: dict | None = None
_lock = threading.Lock()
_cooldown: int | None = None
_account_reads = limits.Window(1, ACCOUNT_REFRESH_SECONDS)


def clear_cache() -> None:
    """Forget what's in memory (the tests start each one fresh, as after a restart)."""
    global _copy, _cooldown
    with _lock:
        _copy, _cooldown = None, None
    _account_reads.reset()


def _from_database() -> dict:
    return {"stakes": {r["address"]: (int(r["staked"]), r["read_at"])
                       for r in db.query("SELECT * FROM stake_cache")},
            "grants": {r["account"]: {"level": r["level"], "min_stake": int(r["min_stake"]),
                                      "since": r["since"]}
                       for r in db.query("SELECT * FROM stake_grants")}}


def _last() -> dict:
    global _copy
    if _copy is not None:
        return _copy
    loaded = _from_database()
    with _lock:
        if _copy is None:  # (a refresh may have finished meanwhile: keep its newer copy)
            _copy = loaded
        return _copy


def cooldown() -> int | None:
    """The contract's unstaking wait in seconds, once read; None before that."""
    return _cooldown


# ---------- levels ----------

def level_for(stake: int) -> int:
    """The level this stake (in token units) reaches with today's thresholds."""
    needed = thresholds()
    return 2 if stake >= needed[2] else 1 if stake >= needed[1] else 0


def _holds(grant: dict | None, stake: int) -> bool:
    return grant is not None and stake >= grant["min_stake"]


def _linked_wallets(account: str | None = None) -> list[tuple[str, str]]:
    """(address, account) of every linked wallet, or of one account's."""
    where, params = ("WHERE account = ? ", (account,)) if account is not None else ("", ())
    return [(r["address"], r["account"]) for r in db.query(
        f"SELECT address, account FROM wallets {where}ORDER BY address", params)]


def stake_of(account: str) -> int:
    """What the account's linked wallets have staked together, as last read (token units).
    A stake not read for 6 hours doesn't count."""
    stakes, oldest = _last()["stakes"], _time() - STALE_AFTER
    found = [stakes.get(address, (0, 0)) for address, _ in _linked_wallets(account)]
    return sum(staked for staked, read_at in found if read_at > oldest)


def level_of(account: str) -> int:
    """The account's level now: 0 (base), 1 or 2. Never uses the network."""
    if not enabled():
        return 0
    stake = stake_of(account)
    grant = _last()["grants"].get(account)
    return max(level_for(stake), grant["level"] if _holds(grant, stake) else 0)


def limits_of_level(level: int) -> dict:
    """max_memories and writes_per_day at this level."""
    if level == 2:
        return {"max_memories": _number("MEMORIA_L2_MAX_MEMORIES", 10_000),
                "writes_per_day": _number("MEMORIA_L2_WRITES_PER_DAY", 1_000)}
    if level == 1:
        return {"max_memories": _number("MEMORIA_L1_MAX_MEMORIES", 4_000),
                "writes_per_day": _number("MEMORIA_L1_WRITES_PER_DAY", 400)}
    import accounts  # (here: accounts imports this module)
    return {name: accounts.DEFAULT_LIMITS[name] for name in LIMIT_NAMES}


def limits_for(account: str) -> dict:
    """max_memories and writes_per_day for the account's level."""
    return limits_of_level(level_of(account))


def priority_of(account: str) -> int:
    """How early the account's memories are processed: higher goes first."""
    return level_of(account)


def is_level2(account: str) -> bool:
    """True if the account may write to shared memory (for when that exists)."""
    return level_of(account) == 2


def summary(account: str) -> dict:
    """The account's staking, for get_balance and POST /staking/refresh (no network call).
    The limits are the ones in force, so a higher one set by the host shows."""
    import accounts  # (here: accounts imports this module)
    level, own = level_of(account), accounts.limits(account) or {}
    return {"level": level, "staked": _whole(stake_of(account)),
            "limits": {name: own.get(name) for name in LIMIT_NAMES},
            "priority": PRIORITY_NAMES[level]}


def _whole(units: int) -> str:
    """Token units as whole $MEMORIA (rounded down)."""
    return str(units // UNITS)


def _iso(at: int) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


# ---------- reading the chain (the background task and POST /staking/refresh) ----------

async def _call(data: str, kind: str):
    """Call one of the contract's view functions."""
    import billing  # (here: billing imports accounts, which imports this module)
    from eth_abi import decode
    answer = await billing.rpc("eth_call", [{"to": contract(), "data": data}, "latest"])
    return decode([kind], bytes.fromhex(answer.removeprefix("0x")))[0]


async def _read_stakes(addresses: list[str]) -> dict[str, int]:
    from eth_abi import encode
    stakes = {}
    for start in range(0, len(addresses), WALLETS_PER_CALL):
        some = addresses[start:start + WALLETS_PER_CALL]
        amounts = await _call(STAKED_OF_MANY + encode(["address[]"], [some]).hex(), "uint256[]")
        if len(amounts) != len(some):
            raise ValueError("the contract answered for a different number of wallets")
        stakes.update(zip(some, amounts))
    return stakes


def _next_grant(grant: dict | None, stake: int) -> dict | None:
    """The grant an account has after a read: kept while its stake holds it, replaced when a
    higher level is reached, and gone (or today's level) once the stake falls below it."""
    level = level_for(stake)
    if _holds(grant, stake) and grant["level"] >= level:
        return grant
    if level == 0:
        return None
    return {"level": level, "min_stake": thresholds()[level],
            "since": _iso(_time())}


def _store(stakes: dict[str, int], read_at: int, account: str | None = None) -> None:
    """Keep a complete read (of every linked wallet, or of one account's), and the levels it
    gives. A stake read later than this one, by another read meanwhile, is kept."""
    global _copy
    with db.transaction() as conn:
        if account is None:  # (wallets unlinked since the last read are left out)
            conn.execute("DELETE FROM stake_cache WHERE read_at <= ?", (read_at,))
        conn.executemany(
            "INSERT INTO stake_cache (address, staked, read_at) VALUES (?, ?, ?) "
            "ON CONFLICT(address) DO UPDATE SET staked = excluded.staked, "
            "read_at = excluded.read_at WHERE excluded.read_at >= stake_cache.read_at",
            [(address, str(staked), read_at) for address, staked in stakes.items()])
        now = _from_database()
        totals = {account: 0} if account is not None else dict.fromkeys(now["grants"], 0)
        unread = set()  # accounts that linked a wallet during this read: left for the next
        for address, owner in _linked_wallets(account):
            if address not in now["stakes"]:
                unread.add(owner)
            else:
                totals[owner] = totals.get(owner, 0) + now["stakes"][address][0]
        for owner in totals.keys() - unread:
            before = now["grants"].pop(owner, None)
            grant = _next_grant(before, totals[owner])
            if grant is not None:
                now["grants"][owner] = grant
            if grant != before:
                conn.execute("DELETE FROM stake_grants WHERE account = ?", (owner,))
                if grant is not None:
                    conn.execute("INSERT INTO stake_grants (account, level, min_stake, since) "
                                 "VALUES (?, ?, ?, ?)", (owner, grant["level"],
                                                         str(grant["min_stake"]), grant["since"]))
        with _lock:  # (still in the transaction, so reads land here in the order they're kept)
            _copy = now


async def _read_and_store(account: str | None = None) -> bool:
    try:
        read_at = _time()
        wallets = await asyncio.to_thread(_linked_wallets, account)
        stakes = await _read_stakes([address for address, _ in wallets])
        await asyncio.to_thread(_store, stakes, read_at, account)
        return True
    except Exception as e:  # (the type only: an RPC address can hold a key)
        _say(f"couldn't read the stakes: {type(e).__name__}")
        return False


async def refresh() -> bool:
    """Read every linked wallet's stake once. True if it worked. Never raises, and a read
    that fails, even partly, changes nothing."""
    global _cooldown
    if not enabled():
        return False
    try:  # (on its own: levels don't need it)
        _cooldown = await _call(COOLDOWN, "uint256")
    except Exception as e:
        _say(f"couldn't read the cooldown: {type(e).__name__}")
    return await _read_and_store()


async def refresh_account(account: str) -> bool:
    """Read the stakes of one account's wallets now, unless that was done in the last 30
    seconds. False only if the chain couldn't be read."""
    if not enabled() or _account_reads.allow(account):
        return True
    return await _read_and_store(account)


# ---------- the background task ----------

_task: asyncio.Task | None = None


async def _refresh_loop() -> None:
    while True:
        await refresh()
        await asyncio.sleep(refresh_seconds())


def start() -> None:
    """Keep the stakes fresh in the background (only with a staking contract set)."""
    global _task
    if not enabled():
        return
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(_refresh_loop())


# ---------- the web side ----------

LEVEL_PATH = "/staking/level/"


def handles(path: str) -> bool:
    return path.startswith("/staking/")


def config() -> dict:
    """What the staking page needs. No network call."""
    import billing
    needed = thresholds()
    return {"staking": enabled(), "contract": contract() or None,
            "token": billing.settings()["token"], "chain_id": billing.CHAIN_ID,
            "chain_name": "Robinhood Chain", "public_rpc": billing.PUBLIC_RPC_URL,
            "explorer": billing.EXPLORER_URL, "decimals": DECIMALS,
            "cooldown_seconds": cooldown(), "refresh_seconds": refresh_seconds(),
            "base": limits_of_level(0),
            "levels": [{"level": level, "stake": _whole(needed[level]),
                        "stake_units": str(needed[level]), **limits_of_level(level),
                        "priority": PRIORITY_NAMES[level], "shared_memory": level == 2}
                       for level in (1, 2)],
            "selectors": PAGE_SELECTORS}


def wallet_level(address: str) -> dict:
    """A wallet's stake as last read, and the level of the account it's linked to (from all
    of that account's wallets). Never says which account. Only linked wallets are read, so
    the stake of any other is unknown: null, not 0."""
    address = address.lower()
    rows = db.query("SELECT account FROM wallets WHERE address = ?", (address,))
    staked, read_at = _last()["stakes"].get(address, (None, None)) if rows else (None, None)
    return {"address": address, "staked": None if staked is None else _whole(staked),
            "staked_units": None if staked is None else str(staked), "linked": bool(rows),
            "level": level_of(rows[0]["account"]) if rows else 0,
            "updated_at": None if read_at is None else _iso(read_at)}


async def app(scope, receive, send) -> None:
    import accounts  # (here: these import this module)
    import billing
    import signup
    answer, error, cors = signup._answer, signup._error, signup._cors(scope)
    path, method = scope["path"], scope["method"]
    if method == "OPTIONS":
        return await billing._preflight(send, cors)
    ip = limits.client_ip(scope)
    wait = limits.staking_per_ip.allow(ip) if not limits.is_this_computer(ip) else 0
    if path == "/staking/refresh":  # (too many wrong keys from this address)
        wait = wait or limits.failed_logins.blocked_for(ip)
    if wait:
        seconds = max(1, round(wait))
        return await answer(send, 429, error(f"Too many requests. Try again in {seconds} "
                                             "seconds."),
                            [*cors, (b"retry-after", str(seconds).encode())])
    uses = ("GET" if path == "/staking/config" or path.startswith(LEVEL_PATH) else
            "POST" if path == "/staking/refresh" else None)
    if uses is None:
        return await answer(send, 404, error("Not found."), cors)
    if method != uses:
        return await answer(send, 405, error(f"Use {uses}."), cors)
    if path == "/staking/config":
        return await answer(send, 200, config(), cors)
    if not enabled():
        return await answer(send, 404, error("Staking isn't open yet."), cors)
    if uses == "GET":
        address = path[len(LEVEL_PATH):]
        if not ADDRESS.fullmatch(address):
            return await answer(send, 400, error("That isn't a wallet address (0x and 40 hex "
                                                 "characters)."), cors)
        # (database work: in a worker thread, so other requests aren't held up)
        return await answer(send, 200, await asyncio.to_thread(wallet_level, address), cors)

    auth = dict(scope.get("headers", [])).get(b"authorization", b"").decode(errors="replace")
    key = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    try:
        account, _ = await asyncio.to_thread(accounts.check_key, key)
    except accounts.AccountError:
        limits.failed_logins.hit(ip)
        return await answer(send, 401, error("That API key isn't valid. Check you copied all "
                                             "of it (it starts with mem_)."),
                            [*cors, (b"www-authenticate", b"Bearer")])
    if account in billing.NEVER_CHARGED:
        return await answer(send, 403, error("This key can't use staking."), cors)
    if not await refresh_account(account):
        return await answer(send, 502, error("Couldn't read the chain just now. Try again in "
                                             f"{ACCOUNT_REFRESH_SECONDS} seconds."), cors)
    return await answer(send, 200, await asyncio.to_thread(summary, account), cors)
