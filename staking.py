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
  - A background task (start()) reads the stake of every linked wallet, 100 at a time. Only
    this task uses the network: a request only looks at what was read last, kept in memory
    and in the database (stake_cache), so it survives a restart.
  - The contract lowers a stake as soon as an unstake is requested, so the limits drop at
    the next read, not 7 days later.
  - A read counts only if all of it worked; a failed one changes nothing. With no good read
    for 6 hours, everyone is at the base level until the next one.
  - Raising a threshold doesn't take a level away from those who have it. The level an
    account reaches is kept in stake_grants with the threshold at that time (min_stake): it
    holds while the account's stake stays at or above that. Once the stake falls below, the
    grant is gone and the thresholds of the day apply.

The server only reads the chain: there is no key here.
"""
import asyncio
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone

import db

# The contract's functions (the tests check these against contracts/MemoriaStaking.json).
STAKED_OF_MANY = "0x2d28df2c"  # stakedOfMany(address[]) -> uint256[]
COOLDOWN = "0x787a08a6"        # cooldown() -> uint256
TOTAL_STAKED = "0x817b1cd2"    # totalStaked() -> uint256

ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
UNITS = 10 ** 18          # the token's smallest units in 1 $MEMORIA
WALLETS_PER_CALL = 100
STALE_AFTER = 6 * 3600    # with no good read for this long, everyone is at the base level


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


def _time() -> int:
    """Now, in unix seconds (replaced in the tests)."""
    return int(time.time())


# ---------- the last good read, kept in memory (loaded from the database on first use) ----------

# {"stakes": {address: units}, "read_at": unix seconds or None,
#  "grants": {account: {"level", "min_stake", "since"}}}
# Replaced whole, never changed in place, so it can be read without a lock. The lock is never
# held while using the database (limits are also looked up inside database transactions).
_copy: dict | None = None
_lock = threading.Lock()
_cooldown: int | None = None


def clear_cache() -> None:
    """Forget what's in memory (the tests start each one fresh, as after a restart)."""
    global _copy, _cooldown
    with _lock:
        _copy, _cooldown = None, None


def _read_grants(rows) -> dict:
    return {r["account"]: {"level": r["level"], "min_stake": int(r["min_stake"]),
                           "since": r["since"]} for r in rows}


def _last() -> dict:
    global _copy
    if _copy is not None:
        return _copy
    rows = db.query("SELECT address, staked, read_at FROM stake_cache")
    loaded = {"stakes": {r["address"]: int(r["staked"]) for r in rows},
              "read_at": max((r["read_at"] for r in rows), default=None),
              "grants": _read_grants(db.query("SELECT * FROM stake_grants"))}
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


def stake_of(account: str) -> int:
    """What the account's linked wallets have staked together, as last read (token units)."""
    stakes = _last()["stakes"]
    return sum(stakes.get(r["address"], 0) for r in db.query(
        "SELECT address FROM wallets WHERE account = ?", (account,)))


def level_of(account: str) -> int:
    """The account's level now: 0 (base), 1 or 2. Never uses the network."""
    if not enabled():
        return 0
    last = _last()
    if last["read_at"] is None or _time() - last["read_at"] >= STALE_AFTER:
        return 0
    stake = stake_of(account)
    grant = last["grants"].get(account)
    return max(level_for(stake), grant["level"] if _holds(grant, stake) else 0)


def limits_for(account: str) -> dict:
    """max_memories and writes_per_day for the account's level."""
    level = level_of(account)
    if level == 2:
        return {"max_memories": _number("MEMORIA_L2_MAX_MEMORIES", 10_000),
                "writes_per_day": _number("MEMORIA_L2_WRITES_PER_DAY", 1_000)}
    if level == 1:
        return {"max_memories": _number("MEMORIA_L1_MAX_MEMORIES", 4_000),
                "writes_per_day": _number("MEMORIA_L1_WRITES_PER_DAY", 400)}
    import accounts  # (here: accounts imports this module)
    return {name: accounts.DEFAULT_LIMITS[name] for name in ("max_memories", "writes_per_day")}


def priority_of(account: str) -> int:
    """How early the account's memories are processed: higher goes first."""
    return level_of(account)


def is_level2(account: str) -> bool:
    """True if the account may write to shared memory (for when that exists)."""
    return level_of(account) == 2


# ---------- reading the chain (only in the background task) ----------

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
            "since": datetime.fromtimestamp(_time(), timezone.utc).isoformat()}


def _store(wallets: list[tuple[str, str]], stakes: dict[str, int], read_at: int) -> None:
    """Keep a complete read, and the levels it gives."""
    global _copy
    totals: dict[str, int] = {}
    for address, account in wallets:
        totals[account] = totals.get(account, 0) + stakes[address]
    with db.transaction() as conn:
        before = _read_grants(conn.execute("SELECT * FROM stake_grants").fetchall())
        grants = {}
        for account in totals.keys() | before.keys():
            grant = _next_grant(before.get(account), totals.get(account, 0))
            if grant is not None:
                grants[account] = grant
        conn.execute("DELETE FROM stake_cache")  # (wallets unlinked since are left out)
        conn.executemany("INSERT INTO stake_cache (address, staked, read_at) VALUES (?, ?, ?)",
                         [(address, str(staked), read_at) for address, staked in stakes.items()])
        conn.execute("DELETE FROM stake_grants")
        conn.executemany("INSERT INTO stake_grants (account, level, min_stake, since) "
                         "VALUES (?, ?, ?, ?)",
                         [(account, g["level"], str(g["min_stake"]), g["since"])
                          for account, g in grants.items()])
    with _lock:
        _copy = {"stakes": stakes, "read_at": read_at if stakes else None, "grants": grants}


def _linked_wallets() -> list[tuple[str, str]]:
    return [(r["address"], r["account"])
            for r in db.query("SELECT address, account FROM wallets ORDER BY address")]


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
    try:
        read_at = _time()
        wallets = await asyncio.to_thread(_linked_wallets)
        stakes = await _read_stakes([address for address, _ in wallets])
        await asyncio.to_thread(_store, wallets, stakes, read_at)
        return True
    except Exception as e:  # (the type only: an RPC address can hold a key)
        _say(f"couldn't read the stakes: {type(e).__name__}")
        return False


# ---------- the background task ----------

_task: asyncio.Task | None = None


async def _refresh_loop() -> None:
    while True:
        await refresh()
        await asyncio.sleep(_number("MEMORIA_STAKING_REFRESH_SECONDS", 120))


def start() -> None:
    """Keep the stakes fresh in the background (only with a staking contract set)."""
    global _task
    if not enabled():
        return
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(_refresh_loop())
