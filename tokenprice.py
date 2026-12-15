"""The live $MEMORIA price in dollars, and how many $MEMORIA make 1 credit.

Paying with $MEMORIA, 1 credit is worth MEMORIA_TOKEN_USD_PER_CREDIT dollars (default
$0.09375: the $0.15 stablecoin price with 25% off plus 20% extra credits). This file keeps
the live $MEMORIA price and turns that dollar price into a number of $MEMORIA, so the
dollar price stays the same whatever the token does.

How it works:
  - A background task (start(), only with billing on and the feed on) asks two free price
    sources every MEMORIA_PRICE_REFRESH_SECONDS: DexScreener (first choice) and
    GeckoTerminal (the backup). Only pools of the $MEMORIA contract on Robinhood Chain with
    at least MEMORIA_MIN_LIQUIDITY_USD of liquidity count. If both answer and they are more
    than 20% apart, both are thrown away for that refresh. If only one answers, it is used.
  - Each good price is stored in the price_quotes table (kept for 7 days) with the plain
    average of every price stored in the last MEMORIA_PRICE_AVERAGE_MINUTES minutes. The
    average is what sets the rate. A new price more than 50% away from the average is
    ignored (and logged), unless the last good price is more than 6 hours old, so the feed
    can't stay stuck after an outage. A failed refresh never raises and changes nothing.
  - The rate is kept in exact token units (18 decimals): units_per_credit =
    ceil(MEMORIA_TOKEN_USD_PER_CREDIT / average price x 10^18). tokens_per_credit (whole
    $MEMORIA, rounded up) is only for showing.
  - With no price at all (none stored and the feed never worked), the manual fallback
    MEMORIA_TOKENS_PER_CREDIT is used.
  - A payment is credited at the best rate (the highest average price, so the fewest
    $MEMORIA per credit) among the quotes from MEMORIA_QUOTE_GRACE_MINUTES before its
    block's time up to that time, and the last quote before that window.

current() never calls the network: the /billing/config answer and balances only read what
the background task stored. The token contract is billing's (MEMORIA_TOKEN_ADDRESS).

Settings (environment variables):
  MEMORIA_TOKEN_USD_PER_CREDIT   0.09375 (dollars of $MEMORIA per credit)
  MEMORIA_PRICE_FEED             "on" (default) or "off"
  MEMORIA_TOKENS_PER_CREDIT      8600 (the manual fallback, in whole $MEMORIA)
  MEMORIA_PRICE_REFRESH_SECONDS  300
  MEMORIA_PRICE_AVERAGE_MINUTES  30
  MEMORIA_QUOTE_GRACE_MINUTES    15
  MEMORIA_MIN_LIQUIDITY_USD      1000
"""
import asyncio
import json
import os
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, localcontext

import billing
import db
import signup

DEFAULT_TOKEN_USD_PER_CREDIT = Decimal("0.09375")
DEFAULT_TOKENS_PER_CREDIT = 8600
DECIMALS = 18
DEXSCREENER_URL = "https://api.dexscreener.com/tokens/v1/robinhood/{token}"
GECKOTERMINAL_URL = "https://api.geckoterminal.com/api/v2/networks/robinhood/tokens/{token}"
CHAIN = "robinhood"
MAX_ANSWER_BYTES = 1_000_000
TIMEOUT_SECONDS = 10
SOURCES_APART = Decimal("0.20")   # two sources further apart than this: both thrown away
JUMP_LIMIT = Decimal("0.50")      # a new price further than this from the average: ignored
JUMP_ACCEPTED_AFTER = 6 * 3600    # ... unless the last good price is this old
STALE_AFTER = 3600                # current() says "stale" when the last price is this old
KEEP_SECONDS = 7 * 24 * 3600      # quotes older than this are deleted


# ---------- settings ----------

def _decimal(name: str, default: Decimal) -> Decimal:
    text = os.environ.get(name, "").strip()
    try:
        value = Decimal(text) if text else default
        if not value.is_finite() or value <= 0:
            raise InvalidOperation
    except InvalidOperation:
        _warn(f"{name} isn't a number above 0; using {default}.")
        return default
    return value


def settings() -> dict:
    feed = os.environ.get("MEMORIA_PRICE_FEED", "on").strip().lower()
    return {
        "token_usd_per_credit": _decimal("MEMORIA_TOKEN_USD_PER_CREDIT",
                                         DEFAULT_TOKEN_USD_PER_CREDIT),
        "feed": feed not in ("off", "0", "false", "no"),
        "tokens_per_credit": billing._number("MEMORIA_TOKENS_PER_CREDIT",
                                             DEFAULT_TOKENS_PER_CREDIT),
        "refresh_seconds": billing._number("MEMORIA_PRICE_REFRESH_SECONDS", 300),
        "average_minutes": billing._number("MEMORIA_PRICE_AVERAGE_MINUTES", 30),
        "grace_minutes": billing._number("MEMORIA_QUOTE_GRACE_MINUTES", 15, least=0),
        "min_liquidity_usd": _decimal("MEMORIA_MIN_LIQUIDITY_USD", Decimal(1000)),
    }


_warned: set[str] = set()


def _warn(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        _say(message)


def _say(message: str) -> None:
    print(f"Memoria price: {message}", file=sys.stderr, flush=True)


def _time() -> int:
    """Now, in unix seconds (replaced in the tests)."""
    return int(time.time())


# ---------- the quotes kept in memory (loaded from the database on first use) ----------

_lock = threading.Lock()
_cache: dict = {"loaded": False, "last": None}  # last: the newest good quote, or None


def clear_cache() -> None:
    """Forget what's in memory (the tests start each one fresh)."""
    with _lock:
        _cache.update(loaded=False, last=None)


def _row_quote(row) -> dict:
    return {"at": int(row["at"]), "spot": Decimal(row["spot"]),
            "average": Decimal(row["average"]), "source": row["source"]}


def _last() -> dict | None:
    with _lock:
        if not _cache["loaded"]:
            try:
                rows = db.query("SELECT * FROM price_quotes ORDER BY at DESC, rowid DESC LIMIT 1")
            except Exception as e:  # never let the price stop a balance or a payment
                _warn(f"couldn't read the stored prices: {type(e).__name__}")
                rows = []
            _cache.update(loaded=True, last=_row_quote(rows[0]) if rows else None)
        return _cache["last"]


# ---------- the rate ----------

def units_for(price_usd: Decimal) -> int:
    """$MEMORIA units (18 decimals) for 1 credit at this dollar price, rounded up."""
    with localcontext() as ctx:
        ctx.prec = 80
        exact = settings()["token_usd_per_credit"] / price_usd * (Decimal(10) ** DECIMALS)
        return int(exact.to_integral_value(rounding=ROUND_CEILING))


def _iso(at: int) -> str:
    return datetime.fromtimestamp(at, timezone.utc).replace(microsecond=0).isoformat()


def _plain(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _rate(quote: dict | None) -> dict:
    if quote is None:  # no price at all: the manual fallback
        units = settings()["tokens_per_credit"] * 10 ** DECIMALS
        return {"units_per_credit": units, "tokens_per_credit": settings()["tokens_per_credit"],
                "price_usd": None, "spot_usd": None, "updated_at": None, "source": "manual",
                "stale": False}
    units = units_for(quote["average"])
    return {"units_per_credit": units,
            "tokens_per_credit": -(-units // 10 ** DECIMALS),
            "price_usd": _plain(quote["average"]), "spot_usd": _plain(quote["spot"]),
            "updated_at": _iso(quote["at"]), "source": quote["source"],
            "stale": _time() - quote["at"] > STALE_AFTER}


def current() -> dict:
    """The rate now, from the last good quote (no network call): units_per_credit,
    tokens_per_credit, price_usd (the average), spot_usd, updated_at, source and stale."""
    return _rate(_last())


def rate_for_transfer(timestamp: int) -> dict:
    """The rate for a payment made at this time (its block's, in unix seconds): the best
    of the quotes from the grace window before it up to it, and the last quote before
    that window. With no quote at or before it, the current rate. Reads the database, so
    run it in a worker thread."""
    start = int(timestamp) - settings()["grace_minutes"] * 60
    rows = db.query("SELECT * FROM price_quotes WHERE at >= ? AND at <= ?",
                    (start, int(timestamp)))
    rows += db.query("SELECT * FROM price_quotes WHERE at < ? ORDER BY at DESC, rowid DESC "
                     "LIMIT 1", (start,))
    if not rows:
        return current()
    best = max((_row_quote(r) for r in rows), key=lambda q: q["average"])
    return _rate(best)


# ---------- asking the price sources ----------

def _http_json(url: str):
    """GET a JSON answer (at most 1 MB). Replaced by a fake in the tests."""
    request = urllib.request.Request(url, headers={"User-Agent": signup.USER_AGENT,
                                                   "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as r:
        body = r.read(MAX_ANSWER_BYTES + 1)
    if len(body) > MAX_ANSWER_BYTES:
        raise ValueError("the answer is too big")
    return json.loads(body)


def _number(value) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() else None


def _from_dexscreener(answer, token: str, least: Decimal) -> Decimal | None:
    pairs = answer if isinstance(answer, list) else (answer or {}).get("pairs") or []
    best = None
    for pair in pairs:
        if not isinstance(pair, dict) or pair.get("chainId") != CHAIN:
            continue
        if str((pair.get("baseToken") or {}).get("address", "")).lower() != token:
            continue
        liquidity = _number((pair.get("liquidity") or {}).get("usd"))
        price = _number(pair.get("priceUsd"))
        if liquidity is None or price is None or liquidity < least or price <= 0:
            continue
        if best is None or liquidity > best[0]:
            best = (liquidity, price)
    return best[1] if best else None


def _from_geckoterminal(answer, least: Decimal) -> Decimal | None:
    attributes = ((answer or {}).get("data") or {}).get("attributes") or {}
    price = _number(attributes.get("price_usd"))
    reserve = _number(attributes.get("total_reserve_in_usd"))
    if price is None or reserve is None or reserve < least or price <= 0:
        return None
    return price


async def _ask(name: str, url: str, read) -> Decimal | None:
    try:
        return read(await asyncio.to_thread(_http_json, url))
    except Exception as e:
        _say(f"{name} didn't answer: {type(e).__name__}")
        return None


async def _spot() -> tuple[Decimal, str] | None:
    """The price now from the sources, with its source; None if there isn't a good one."""
    token = billing.settings()["token"]
    least = settings()["min_liquidity_usd"]
    dex, gecko = await asyncio.gather(
        _ask("DexScreener", DEXSCREENER_URL.format(token=token),
             lambda a: _from_dexscreener(a, token, least)),
        _ask("GeckoTerminal", GECKOTERMINAL_URL.format(token=token),
             lambda a: _from_geckoterminal(a, least)))
    if dex is not None and gecko is not None:
        if abs(dex - gecko) / min(dex, gecko) > SOURCES_APART:
            _say(f"DexScreener (${_plain(dex)}) and GeckoTerminal (${_plain(gecko)}) are more "
                 "than 20% apart, so both were left out this time.")
            return None
        return dex, "dexscreener"
    if dex is not None:
        return dex, "dexscreener"
    if gecko is not None:
        return gecko, "geckoterminal"
    return None


def _store(spot: Decimal, source: str, now: int) -> bool:
    """Keep a new price, unless it jumps too far from the average. True if kept."""
    last = _last()
    if (last is not None and now - last["at"] <= JUMP_ACCEPTED_AFTER
            and abs(spot - last["average"]) / last["average"] > JUMP_LIMIT):
        _say(f"ignored ${_plain(spot)} from {source}: more than 50% away from the average "
             f"${_plain(last['average'])}.")
        return False
    since = now - settings()["average_minutes"] * 60
    with db.transaction() as conn:
        spots = [Decimal(r["spot"]) for r in conn.execute(
            "SELECT spot FROM price_quotes WHERE at >= ?", (since,))]
        spots.append(spot)
        with localcontext() as ctx:
            ctx.prec = 40
            average = sum(spots) / len(spots)
        conn.execute("INSERT INTO price_quotes (at, spot, average, source) VALUES (?, ?, ?, ?)",
                     (now, _plain(spot), _plain(average), source))
        conn.execute("DELETE FROM price_quotes WHERE at < ?", (now - KEEP_SECONDS,))
    with _lock:
        _cache.update(loaded=True, last={"at": now, "spot": spot, "average": average,
                                         "source": source})
    return True


async def refresh() -> bool:
    """Ask the sources once and keep a good price. True if one was kept. Never raises."""
    try:
        found = await _spot()
        if found is None:
            return False
        return await asyncio.to_thread(_store, found[0], found[1], _time())
    except Exception as e:
        _say(f"refresh failed: {type(e).__name__}")
        return False


# ---------- the background task ----------

_task: asyncio.Task | None = None


async def _refresh_loop() -> None:
    while True:
        try:
            await refresh()
        except Exception:
            pass
        await asyncio.sleep(settings()["refresh_seconds"])


def start() -> None:
    """Keep the price fresh in the background (only with billing on and the feed on)."""
    global _task
    if not billing.enabled() or not settings()["feed"]:
        return
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(_refresh_loop())
