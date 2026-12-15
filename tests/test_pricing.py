"""The new pricing: what each tool costs in actions (billing.py, server.py), the live
$MEMORIA price (tokenprice.py) and the rate a payment is credited at, and the x402 dollar
price. The price sources are always FAKE here (tokenprice._http_json is replaced): no test
reaches the network."""
import asyncio
import json
from decimal import Decimal, ROUND_CEILING, localcontext

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

import billing
import db
import memoria as m
import server
import tokenprice
from test_billing import actions, chain, claim, link, on, transfer, tx_hash  # noqa: F401
from test_x402 import ask, client, pay, x402  # noqa: F401 (fixtures)

TOKEN = billing.TOKEN_ADDRESS.lower()
DEX = tokenprice.DEXSCREENER_URL.format(token=TOKEN)
GECKO = tokenprice.GECKOTERMINAL_URL.format(token=TOKEN)
T0 = 1_800_000_000  # a time, in unix seconds


def run(coro):
    return asyncio.run(coro)


class Ctx:
    """What MCP hands a tool: the caller, as proven by its key (acme's trader)."""
    headers = {server.AGENT_HEADER: "trader", server.ACCOUNT_HEADER: "acme"}


def note(length: int) -> str:
    return ("Acme renews in March. " * 200)[:length]


def units(price: str) -> int:
    """The expected units per credit at this dollar price, worked out here on its own."""
    with localcontext() as ctx:
        ctx.prec = 80
        exact = Decimal("0.09375") / Decimal(price) * Decimal(10) ** 18
        return int(exact.to_integral_value(rounding=ROUND_CEILING))


def set_actions(count: int, account: str = "acme") -> None:
    billing.balance(account)  # (starter credits first, so they aren't added later)
    db.execute("UPDATE billing SET actions = ? WHERE account = ?", (count, account))


# ---------- what each tool costs ----------

def test_a_note_of_1000_characters_costs_1_and_1001_costs_2(on):
    start = billing.balance("acme")["actions"]
    run(server.save_memory(note(1000), "r", "customers", Ctx()))
    assert actions() == start - 1
    run(server.save_memory(note(1001), "r", "customers", Ctx()))
    assert actions() == start - 1 - 2


def test_an_update_costs_the_same_as_a_save(on):
    saved = run(server.save_memory("Short.", "r", "customers", Ctx()))
    start = actions()
    run(server.update_memory(saved["memory_id"], note(1000), "r", Ctx()))
    assert actions() == start - 1
    run(server.update_memory(saved["memory_id"], note(1001), "r", Ctx()))
    assert actions() == start - 1 - 2


def test_find_list_outcomes_and_export_cost_1_each(on):
    saved = run(server.save_memory("Acme renews in March.", "r", "customers", Ctx()))
    start = actions()
    run(server.find_memory("Acme", Ctx()))
    assert actions() == start - 1
    run(server.list_memories(Ctx()))
    assert actions() == start - 2
    run(server.get_outcomes(saved["memory_id"], Ctx()))
    assert actions() == start - 3
    run(server.export_memories(Ctx()))
    assert actions() == start - 4


def test_a_failed_save_gives_back_exactly_what_it_took(on):
    start = billing.balance("acme")["actions"]
    with pytest.raises(ToolError):  # (Memoria refuses the confidence, after the charge)
        run(server.save_memory(note(1500), "r", "customers", Ctx(), confidence="bogus"))
    assert actions() == start and db.count_memories("acme") == 0
    log = [json.loads(line) for line in m.ACTIVITY_FILE.read_text().splitlines()]
    charged = [e for e in log if e["action"] == "charge"][-1]
    refunded = [e for e in log if e["action"] == "refund"][-1]
    assert charged["actions"] == 2 and refunded["actions"] == 2


def test_restore_costs_1_per_memory(on):
    for text in ("One.", "Two.", "Three."):
        run(m.save_memory("trader", text, "r", "customers", account="acme"))
    export = run(m.export_memories("trader", account="acme"))["parts"][0]

    class Globex:
        headers = {server.AGENT_HEADER: "analyst", server.ACCOUNT_HEADER: "globex"}
    start = billing.balance("globex")["actions"]
    run(server.restore_memories(export, Globex()))
    assert actions("globex") == start - 3


def test_an_account_with_1_action_cannot_make_a_long_save(on):
    set_actions(1)
    with pytest.raises(ToolError, match=r"out of Memoria actions \(balance: 1; this call needs 2\)"):
        run(server.save_memory(note(1001), "r", "customers", Ctx()))
    assert actions() == 1 and db.count_memories("acme") == 0
    run(server.save_memory(note(1000), "r", "customers", Ctx()))  # a short one still fits
    assert actions() == 0 and db.count_memories("acme") == 1


def test_the_out_of_actions_message_has_the_new_price(on):
    message = billing.out_of_actions(0, 2)
    assert "1 credit = 2 actions, $0.09375 in $MEMORIA" in message
    assert "about 8,600 $MEMORIA at the live price" in message
    assert "10,000" not in message


def test_existing_balances_are_not_changed(on, monkeypatch):
    billing.balance("acme")
    db.execute("UPDATE billing SET actions = 7, leftover = ? WHERE account = 'acme'",
               (str(5_000 * 10 ** 18),))
    tokenprice._store(Decimal("0.00001093"), "dexscreener", T0)  # a live price arrives
    balance = billing.balance("acme")
    assert balance["actions"] == 7 and balance["credits"] == 3.5
    assert balance["leftover_tokens"] == "5000"
    assert tuple(db.query("SELECT actions, leftover FROM billing WHERE account = 'acme'")[0]) \
        == (7, str(5_000 * 10 ** 18))


# ---------- x402: $0.15 a credit ----------

def test_x402_buying_n_credits_adds_n_x_2_actions_at_15_cents_each(x402, devs):
    from eth_account import Account
    from test_x402 import actions as x402_actions
    assert ask(client(), 3).json()["accepts"][0]["amount"] == "450000"  # 0.45 USDC
    r, _ = pay(client(), 3, Account.create(), key=devs["acme/trader"])
    assert r.status_code == 200, r.text
    assert r.json()["actions_added"] == 6 and r.json()["amount"] == "0.45"
    assert x402_actions("acme") == 6


def test_x402_config_shows_the_price_per_action_and_the_costs(x402):
    data = client().get("/x402/config").json()
    assert data["usd_per_credit"] == "0.15" and data["usd_per_action"] == "0.075"
    assert data["actions_per_credit"] == 2
    assert data["costs"] == {"character_limit": 1000, "save_or_update": "0.075",
                             "save_or_update_above_limit": "0.15",
                             "search_list_outcomes_export": "0.075",
                             "restore_per_memory": "0.075"}


# ---------- the live $MEMORIA price ----------

class Sources:
    """Fake DexScreener and GeckoTerminal answers (a value, or an error to raise)."""

    def __init__(self, monkeypatch):
        self.answers, self.asked = {DEX: OSError("down"), GECKO: OSError("down")}, []
        monkeypatch.setattr(tokenprice, "_http_json", self.get)

    def get(self, url):
        self.asked.append(url)
        answer = self.answers[url]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def dex(self, price, liquidity=50_000, base=TOKEN, chain_id="robinhood"):
        self.answers[DEX] = [pair(price, liquidity, base, chain_id)]

    def gecko(self, price, reserve=50_000):
        self.answers[GECKO] = {"data": {"attributes": {"price_usd": str(price),
                                                       "total_reserve_in_usd": str(reserve)}}}


def pair(price, liquidity=50_000, base=TOKEN, chain_id="robinhood") -> dict:
    return {"chainId": chain_id, "baseToken": {"address": base.upper().replace("0X", "0x")},
            "priceUsd": str(price), "liquidity": {"usd": liquidity}}


@pytest.fixture
def sources(store, monkeypatch):
    fake = Sources(monkeypatch)
    clock = {"now": T0}
    monkeypatch.setattr(tokenprice, "_time", lambda: clock["now"])
    fake.clock = clock
    return fake


def refresh(sources, at=None) -> bool:
    if at is not None:
        sources.clock["now"] = at
    return run(tokenprice.refresh())


def test_a_dexscreener_price_becomes_units_per_credit(sources):
    sources.dex("0.00001093")
    assert refresh(sources) is True
    rate = tokenprice.current()
    assert rate["units_per_credit"] == units("0.00001093")
    assert rate["tokens_per_credit"] == 8578  # 0.09375 / 0.00001093 = 8577.3..., rounded up
    assert rate["price_usd"] == "0.00001093" and rate["spot_usd"] == "0.00001093"
    assert rate["source"] == "dexscreener" and rate["stale"] is False
    assert rate["updated_at"] == "2027-01-15T08:00:00+00:00"


def test_the_rate_uses_the_30_minute_average(sources):
    for at, price in ((T0, "0.000010"), (T0 + 600, "0.000011"), (T0 + 1200, "0.000012")):
        sources.dex(price)
        refresh(sources, at)
    assert tokenprice.current()["price_usd"] == "0.000011"  # (10 + 11 + 12) / 3
    sources.dex("0.000013")
    refresh(sources, T0 + 2400)  # 40 minutes on: the first one is no longer in the average
    rate = tokenprice.current()
    assert rate["price_usd"] == "0.000012" and rate["spot_usd"] == "0.000013"
    assert rate["units_per_credit"] == units("0.000012")


def test_the_matching_pair_with_the_most_liquidity_is_chosen(sources):
    sources.answers[DEX] = [
        pair("0.000099", 9_000_000, base="0x" + "ab" * 20),  # another token: ignored
        pair("0.000098", 999),                                # under $1,000: ignored
        pair("0.000097", 9_000_000, chain_id="base"),         # another chain: ignored
        pair("0.000020", 5_000),
        pair("0.000021", 20_000),                             # the most liquidity
        pair("0", 90_000),                                    # no price: ignored
    ]
    assert refresh(sources) is True
    assert tokenprice.current()["price_usd"] == "0.000021"


def test_geckoterminal_is_used_when_dexscreener_fails(sources):
    sources.gecko("0.000015")
    assert refresh(sources) is True
    assert tokenprice.current()["source"] == "geckoterminal"
    assert tokenprice.current()["price_usd"] == "0.000015"
    sources.answers[DEX] = [pair("0.000015", 500)]  # no good pair either: GeckoTerminal again
    assert refresh(sources, T0 + 60) is True and tokenprice.current()["source"] == "geckoterminal"


def test_a_geckoterminal_pool_under_1000_dollars_is_not_used(sources):
    sources.gecko("0.000015", reserve=999)
    assert refresh(sources) is False
    assert tokenprice.current()["source"] == "manual"


def test_sources_more_than_20_percent_apart_are_both_rejected(sources):
    sources.dex("0.000010")
    sources.gecko("0.0000105")  # 5% apart: DexScreener's price is used
    assert refresh(sources) is True
    assert tokenprice.current()["price_usd"] == "0.00001"
    sources.dex("0.000010")
    sources.gecko("0.000013")  # 30% apart: both left out, the last good price stays
    assert refresh(sources, T0 + 300) is False
    assert tokenprice.current()["price_usd"] == "0.00001"
    assert db.query("SELECT count(*) FROM price_quotes")[0][0] == 1


def test_a_60_percent_jump_is_ignored_but_accepted_after_6_hours(sources, capsys):
    sources.dex("0.000010")
    refresh(sources)
    sources.dex("0.000016")
    assert refresh(sources, T0 + 300) is False
    assert "more than 50% away from the average" in capsys.readouterr().err
    assert tokenprice.current()["price_usd"] == "0.00001"
    assert refresh(sources, T0 + 6 * 3600 + 1) is True  # the last good price is 6 hours old
    assert tokenprice.current()["price_usd"] == "0.000016"


def test_a_failed_refresh_changes_nothing_and_never_raises(sources):
    sources.dex("0.000010")
    refresh(sources)
    sources.answers[DEX] = {"unexpected": "shape"}
    sources.answers[GECKO] = ValueError("not JSON")
    assert refresh(sources, T0 + 60) is False
    assert tokenprice.current()["price_usd"] == "0.00001"


def test_the_price_says_stale_after_an_hour(sources):
    sources.dex("0.000010")
    refresh(sources)
    sources.clock["now"] = T0 + 3601
    assert tokenprice.current()["stale"] is True


def test_quotes_older_than_7_days_are_deleted(sources):
    sources.dex("0.000010")
    refresh(sources)
    refresh(sources, T0 + 8 * 24 * 3600)
    assert [r[0] for r in db.query("SELECT at FROM price_quotes")] == [T0 + 8 * 24 * 3600]


def test_with_no_feed_and_no_stored_price_the_manual_fallback_is_used(store):
    rate = tokenprice.current()
    assert rate["source"] == "manual" and rate["tokens_per_credit"] == 8600
    assert rate["units_per_credit"] == 8600 * 10 ** 18
    assert rate["price_usd"] is None and rate["updated_at"] is None


def test_the_manual_fallback_follows_its_setting(store, monkeypatch):
    monkeypatch.setenv("MEMORIA_TOKENS_PER_CREDIT", "9000")
    assert tokenprice.current()["tokens_per_credit"] == 9000


def test_after_a_restart_the_stored_price_is_loaded(sources):
    sources.dex("0.00001093")
    refresh(sources)
    tokenprice.clear_cache()  # (as after a restart: nothing in memory)
    sources.answers[DEX] = OSError("down")
    rate = tokenprice.current()
    assert rate["source"] == "dexscreener" and rate["tokens_per_credit"] == 8578


def test_the_feed_only_starts_with_billing_on_and_the_feed_on(store, monkeypatch):
    started = []

    async def pretend_loop():
        started.append("refreshing")

    async def check():
        monkeypatch.setattr(tokenprice, "_task", None)
        tokenprice.start()
        if tokenprice._task is not None:
            await tokenprice._task
        return tokenprice._task is not None
    monkeypatch.setattr(tokenprice, "_refresh_loop", pretend_loop)
    assert run(check()) is False  # billing off
    monkeypatch.setenv("MEMORIA_BILLING", "on")
    assert run(check()) is False  # the feed off (as in every test)
    monkeypatch.setenv("MEMORIA_PRICE_FEED", "on")
    assert run(check()) is True and started == ["refreshing"]


def test_config_and_balance_show_the_price_without_asking_the_network(on, sources):
    tokenprice._store(Decimal("0.00001093"), "dexscreener", T0)
    sources.answers = {}  # any request would fail the test (and is recorded)
    config = TestClient(billing.app).get("/billing/config").json()
    assert sources.asked == []
    assert config["tokens_per_credit"] == 8578
    assert config["units_per_credit"] == str(units("0.00001093"))
    assert config["token_usd_per_credit"] == "0.09375"
    assert config["price_usd"] == "0.00001093" and config["price_source"] == "dexscreener"
    assert config["price_updated_at"] == "2027-01-15T08:00:00+00:00"
    assert config["price_stale"] is False
    assert config["actions_per_credit"] == 2 and config["starter_credits"] == 10
    assert config["costs"]["character_limit"] == 1000
    assert config["costs"]["save_or_update_above_limit"] == {"actions": 2, "credits": 1}
    for field in ("billing", "chain_id", "chain_name", "public_rpc", "explorer", "token",
                  "decimals", "treasury", "min_confirmations"):  # (the fields it had)
        assert field in config
    price = billing.balance("acme")["price"]
    assert sources.asked == []
    assert price["tokens_per_credit"] == 8578 and price["price_source"] == "dexscreener"
    assert price["units_per_credit"] == str(units("0.00001093"))


# ---------- the rate a payment is credited at ----------

BLOCK_TIME = T0 + 10_000


def quote(at: int, average: str) -> None:
    db.execute("INSERT INTO price_quotes (at, spot, average, source) VALUES (?, ?, ?, ?)",
               (at, average, average, "dexscreener"))


def paid_at(chain, wallet, amount: int, n: int, readable: bool = True):
    tx = chain.add(tx_hash(n), [transfer(wallet.address, amount=amount)])
    if readable:
        chain.block_times[chain.latest - 100] = BLOCK_TIME
    return claim(tx)


def test_a_claim_uses_the_best_quote_in_the_15_minutes_before_the_block(on, chain):
    quote(BLOCK_TIME - 5000, "0.000015")   # older than the last one before the window
    quote(BLOCK_TIME - 1200, "0.000010")   # the last one before the window
    quote(BLOCK_TIME - 600, "0.000012")    # the best: the most dollars per $MEMORIA
    quote(BLOCK_TIME - 300, "0.000011")
    quote(BLOCK_TIME + 60, "0.000020")     # after the block: not used
    wallet = link()
    done = paid_at(chain, wallet, 2 * units("0.000012"), 1)
    assert units("0.000012") == 7_812_500_000_000_000_000_000  # 7,812.5 $MEMORIA
    assert done["credits"] == 2 and done["leftover_tokens"] == "0"


def test_the_last_quote_before_the_window_counts_when_it_is_best(on, chain):
    quote(BLOCK_TIME - 1200, "0.000015")
    quote(BLOCK_TIME - 600, "0.000012")
    wallet = link()
    done = paid_at(chain, wallet, units("0.000015"), 2)
    assert done["credits"] == 1 and done["leftover_tokens"] == "0"


def test_a_claim_with_no_price_history_uses_the_current_rate(on, chain):
    quote(BLOCK_TIME + 600, "0.000015")  # only after the block: the current price
    tokenprice.clear_cache()
    wallet = link()
    done = paid_at(chain, wallet, 2 * 6250 * 10 ** 18, 3)  # 0.09375 / 0.000015 = 6,250
    assert done["credits"] == 2 and done["leftover_tokens"] == "0"


def test_a_claim_whose_block_time_cant_be_read_uses_the_current_rate(on, chain):
    quote(BLOCK_TIME - 300, "0.000012")
    quote(BLOCK_TIME + 100_000, "0.000015")  # the newest: the current price
    tokenprice.clear_cache()
    wallet = link()
    done = paid_at(chain, wallet, 2 * 6250 * 10 ** 18, 4, readable=False)
    assert done["credits"] == 2  # (at 0.000012 it would be 1 credit)


def test_credits_for_exact_units_leave_the_right_leftover(on, chain):
    quote(BLOCK_TIME - 60, "0.00001093")
    unit = units("0.00001093")
    wallet = link()
    first = paid_at(chain, wallet, 3 * unit + 12_345, 5)
    assert first["credits"] == 3 and first["actions_added"] == 6
    assert first["leftover_tokens"] == billing._tokens(12_345)
    assert f"{billing._tokens(unit - 12_345)} more makes 1 credit" in first["message"]
    second = paid_at(chain, wallet, unit - 12_345, 6)
    assert second["credits"] == 1 and second["leftover_tokens"] == "0"
    assert db.query("SELECT leftover FROM billing WHERE account = 'acme'")[0][0] == "0"
    log = [json.loads(line) for line in m.ACTIVITY_FILE.read_text().splitlines()]
    payment = [e for e in log if e["action"] == "payment"][0]
    assert payment["units_per_credit"] == str(unit) and payment["price_source"] == "dexscreener"
