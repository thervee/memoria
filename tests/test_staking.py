"""Staking levels (staking.py): what an account's wallets have locked in the MemoriaStaking
contract raises its limits and its place in the queue. The chain is always FAKE here
(billing.rpc is replaced): no test reaches the network."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from eth_abi import decode, encode
from eth_utils import keccak
from starlette.testclient import TestClient

import accounts
import billing
import db
import demo
import limits as rate_limits
import memoria as m
import server
import staking

CONTRACT = "0xb8EbF01a648e54F139633C1ec74c3f1D3fD40F0b"
ABI = Path(__file__).resolve().parent.parent / "contracts" / "MemoriaStaking.json"
E18 = 10 ** 18
L1, L2 = 2_000_000 * E18, 8_000_000 * E18
A, B, C = ("0x" + pair * 20 for pair in ("a1", "b2", "c3"))
BASE = {"max_memories": 2000, "writes_per_day": 200}
LEVEL1 = {"max_memories": 4000, "writes_per_day": 400}
LEVEL2 = {"max_memories": 10_000, "writes_per_day": 1000}


def run(coro):
    return asyncio.run(coro)


class FakeStaking:
    """Answers billing.rpc() like the MemoriaStaking contract on Robinhood Chain."""

    def __init__(self):
        self.stakes, self.batches, self.calls = {}, [], 0
        self.fail_batch = None  # the number (from 0) of the stakes call that fails
        self.cooldown_down = False

    async def rpc(self, method, params=None):
        self.calls += 1
        assert method == "eth_call" and params[0]["to"] == CONTRACT.lower()
        data = params[0]["data"]
        if data == staking.COOLDOWN:
            if self.cooldown_down:
                raise OSError("pretend the RPC is down")
            return "0x" + encode(["uint256"], [604800]).hex()
        assert data.startswith(staking.STAKED_OF_MANY)
        asked = decode(["address[]"], bytes.fromhex(data[10:]))[0]
        self.batches.append(len(asked))
        if self.fail_batch is not None and len(self.batches) - 1 == self.fail_batch:
            raise OSError("pretend the RPC is down")
        return "0x" + encode(["uint256[]"], [[self.stakes.get(a, 0) for a in asked]]).hex()


@pytest.fixture
def chain(monkeypatch):
    fake = FakeStaking()
    monkeypatch.setattr(billing, "rpc", fake.rpc)
    return fake


@pytest.fixture
def on(store, devs, chain, monkeypatch):
    """Staking on, with a clock the test moves (chain.now)."""
    monkeypatch.setenv("MEMORIA_STAKING_CONTRACT", CONTRACT)
    chain.now = 1_800_000_000
    monkeypatch.setattr(staking, "_time", lambda: chain.now)
    return chain


def link(address, account="acme"):
    db.execute("INSERT INTO wallets (address, account, agent, linked_at) VALUES (?, ?, ?, ?)",
               (address, account, "trader", "2026-12-16T00:00:00+00:00"))


def staked(chain, amount, address=A):
    """This wallet's stake becomes `amount`, and the background task reads it."""
    chain.stakes[address] = amount
    chain.batches.clear()
    assert run(staking.refresh())


def level(account="acme"):
    return staking.level_of(account)


def limits(account="acme"):
    return {name: accounts.limits(account)[name] for name in BASE}


def grants():
    return {r["account"]: (r["level"], int(r["min_stake"]))
            for r in db.query("SELECT * FROM stake_grants")}


# ---------- the contract ----------

def test_the_selectors_are_the_contracts():
    abi = json.loads(ABI.read_text(encoding="utf-8"))["abi"]
    selectors = {f["name"]: "0x" + keccak(text=f"{f['name']}("
                 f"{','.join(i['type'] for i in f['inputs'])})")[:4].hex()
                 for f in abi if f["type"] == "function"}
    assert staking.STAKED_OF_MANY == selectors["stakedOfMany"]
    assert staking.COOLDOWN == selectors["cooldown"]
    assert staking.TOTAL_STAKED == selectors["totalStaked"]
    token = json.loads((ABI.parent / "test" / "TestToken.json").read_text(encoding="utf-8"))["abi"]
    selectors |= {f["name"]: "0x" + keccak(text=f"{f['name']}("
                  f"{','.join(i['type'] for i in f['inputs'])})")[:4].hex()
                  for f in token if f["type"] == "function"}
    assert len(staking.PAGE_SELECTORS) == 8
    assert staking.PAGE_SELECTORS == {name: selectors[name] for name in staking.PAGE_SELECTORS}


def test_every_linked_wallet_is_read_100_at_a_time(on):
    wallets = [f"0x{n:040x}" for n in range(1, 251)]
    for address in wallets:
        link(address)
    on.stakes = {address: 10_000 * E18 for address in wallets}
    assert run(staking.refresh())
    assert on.batches == [100, 100, 50]
    assert staking.stake_of("acme") == 2_500_000 * E18 and level() == 1
    assert staking.cooldown() == 604800


# ---------- levels ----------

@pytest.mark.parametrize("stake, expected", [
    (0, 0), (L1 - 1, 0), (L1, 1), (L1 + 1, 1), (L2 - 1, 1), (L2, 2), (L2 + 1, 2)])
def test_the_level_thresholds(on, stake, expected):
    link(A)
    staked(on, stake)
    assert staking.level_for(stake) == expected == level() == staking.priority_of("acme")
    assert staking.is_level2("acme") is (expected == 2)
    assert staking.limits_for("acme") == [BASE, LEVEL1, LEVEL2][expected] == limits()
    assert level("globex") == 0 and limits("globex") == BASE


def test_an_accounts_wallets_count_together(on):
    link(A)
    link(B)
    link(C, "globex")
    on.stakes[B] = L1 // 2
    on.stakes[C] = L2
    staked(on, L1 // 2 - 1)
    assert level() == 0 and level("globex") == 2
    staked(on, L1 // 2)
    assert staking.stake_of("acme") == L1 and level() == 1
    # A wallet that's no longer linked stops counting at once.
    db.execute("DELETE FROM wallets WHERE address = ?", (B,))
    assert level() == 0


def test_the_thresholds_and_limits_are_settings(on, monkeypatch):
    link(A)
    for name, value in (("MEMORIA_STAKE_LEVEL1", "10"), ("MEMORIA_STAKE_LEVEL2", "20"),
                        ("MEMORIA_L1_MAX_MEMORIES", "3000"), ("MEMORIA_L1_WRITES_PER_DAY", "300"),
                        ("MEMORIA_L2_MAX_MEMORIES", "5000"),
                        ("MEMORIA_L2_WRITES_PER_DAY", "500")):
        monkeypatch.setenv(name, value)
    staked(on, 10 * E18)
    assert limits() == {"max_memories": 3000, "writes_per_day": 300}
    staked(on, 20 * E18)
    assert limits() == {"max_memories": 5000, "writes_per_day": 500}


# ---------- keeping a level when the thresholds go up ----------

def raise_thresholds(monkeypatch, level1="3000000", level2="12000000"):
    monkeypatch.setenv("MEMORIA_STAKE_LEVEL1", level1)
    monkeypatch.setenv("MEMORIA_STAKE_LEVEL2", level2)


def test_stakers_keep_their_level_when_thresholds_are_raised(on, monkeypatch):
    link(A)
    link(B, "globex")
    on.stakes[B] = L2
    staked(on, L1 + 5)
    assert grants() == {"acme": (1, L1), "globex": (2, L2)}
    raise_thresholds(monkeypatch)
    assert (level(), level("globex")) == (1, 2)  # (before the next read...)
    staked(on, L1)  # (... and after it, down to exactly what the level needed then)
    assert (level(), level("globex")) == (1, 2)
    assert limits() == LEVEL1 and limits("globex") == LEVEL2
    assert grants() == {"acme": (1, L1), "globex": (2, L2)}


def test_a_stake_below_the_grant_loses_it_for_good(on, monkeypatch):
    link(A)
    staked(on, L1)
    raise_thresholds(monkeypatch)
    staked(on, L1 - 1)
    assert level() == 0 and grants() == {}
    staked(on, L1)  # (back to the old threshold: today's is 3,000,000)
    assert level() == 0 and grants() == {}
    staked(on, 3_000_000 * E18)
    assert level() == 1 and grants() == {"acme": (1, 3_000_000 * E18)}


def test_falling_from_level_2_uses_todays_thresholds(on, monkeypatch):
    link(A)
    staked(on, L2)
    raise_thresholds(monkeypatch)
    staked(on, L2 - 1)
    assert level() == 1 and grants() == {"acme": (1, 3_000_000 * E18)}


def test_reaching_level_2_replaces_the_level_1_grant(on):
    link(A)
    staked(on, L1)
    staked(on, L2)
    assert level() == 2 and grants() == {"acme": (2, L2)}


def test_unlinking_the_wallets_ends_the_grant(on):
    link(A)
    staked(on, L1)
    db.execute("DELETE FROM wallets")
    assert level() == 0
    assert run(staking.refresh())
    assert grants() == {} and db.query("SELECT * FROM stake_cache") == []


# ---------- limits ----------

def test_a_higher_limit_set_by_the_host_still_wins(on):
    link(A)
    accounts.set_limit("acme", "writes_per_day", 700)
    accounts.set_limit("acme", "max_memories", 50)
    staked(on, 0)
    assert limits() == {"max_memories": 50, "writes_per_day": 700}  # (base: as the host set)
    staked(on, L1)
    assert limits() == {"max_memories": 4000, "writes_per_day": 700}
    staked(on, L2)
    assert limits() == LEVEL2
    # Only those two limits follow the level.
    rest = {k: v for k, v in accounts.limits("acme").items() if k not in BASE}
    assert rest == {k: v for k, v in accounts.DEFAULT_LIMITS.items() if k not in BASE}


def test_the_level_limits_are_the_ones_enforced(on, monkeypatch):
    link(A)
    monkeypatch.setitem(accounts.DEFAULT_LIMITS, "writes_per_day", 1)
    monkeypatch.setenv("MEMORIA_L1_WRITES_PER_DAY", "2")
    staked(on, L1)

    async def save():
        return await m.save_memory("trader", "Acme renews in March.", "r", "customers",
                                   account="acme")
    run(save())
    run(save())
    with pytest.raises(m.MemoriaError, match="used its 2 saves"):
        run(save())


def test_an_unstake_lowers_the_limits_at_the_next_read(on):
    link(A)
    staked(on, L2)
    assert limits() == LEVEL2
    on.stakes[A] = L1  # (requestUnstake: stakedOf drops at once)
    assert limits() == LEVEL2
    assert run(staking.refresh())
    assert limits() == LEVEL1
    staked(on, 0)
    assert limits() == BASE and grants() == {}


def test_local_and_demo_accounts_are_unchanged(on):
    link(A, "local")
    accounts.create_account("demo")
    for name, value in demo.LIMITS.items():
        accounts.set_limit("demo", name, value)
    staked(on, L2)
    assert accounts.limits("local") is None
    assert accounts.limits("demo") == {**accounts.DEFAULT_LIMITS, **demo.LIMITS}


@pytest.mark.parametrize("setting", [None, "", "not-an-address"])
def test_staking_off_changes_nothing(on, monkeypatch, setting):
    link(A)
    staked(on, L2)
    if setting is None:
        monkeypatch.delenv("MEMORIA_STAKING_CONTRACT")
    else:
        monkeypatch.setenv("MEMORIA_STAKING_CONTRACT", setting)
    calls = on.calls
    assert not staking.enabled() and level() == 0 and not staking.is_level2("acme")
    assert accounts.limits("acme") == accounts.DEFAULT_LIMITS
    assert run(staking.refresh()) is False and on.calls == calls

    async def start():
        staking.start()
        return staking._task
    monkeypatch.setattr(staking, "_task", None)
    assert run(start()) is None
    assert grants() == {"acme": (2, L2)}  # (kept for when it's turned back on)


# ---------- failed, old and restarted reads ----------

def test_a_failed_read_changes_nothing(on):
    for n in range(1, 151):
        link(f"0x{n:040x}")
    first, last = f"0x{1:040x}", f"0x{150:040x}"
    on.stakes[last] = L1
    staked(on, L1, first)
    before = [tuple(r) for r in db.query("SELECT * FROM stake_cache ORDER BY address")]
    on.stakes = {first: L2}
    on.now += 60
    for failing in (0, 1):  # (the second: the first 100 wallets were read, the rest weren't)
        on.batches.clear()
        on.fail_batch = failing
        assert run(staking.refresh()) is False
        assert staking.stake_of("acme") == 2 * L1 and level() == 1
        assert [tuple(r) for r in db.query("SELECT * FROM stake_cache ORDER BY address")] == before
        assert grants() == {"acme": (1, L1)}


@pytest.mark.parametrize("answer", ["0x", None, "0x" + encode(["uint256[]"], [[1, 2]]).hex()])
def test_a_wrong_answer_is_a_failed_read(on, monkeypatch, answer):
    link(A)
    staked(on, L1)

    async def wrong(method, params=None):
        return answer
    monkeypatch.setattr(billing, "rpc", wrong)
    assert run(staking.refresh()) is False
    assert level() == 1


def test_a_failed_cooldown_read_doesnt_stop_the_stakes(on):
    link(A)
    on.cooldown_down = True
    staked(on, L1)
    assert level() == 1 and staking.cooldown() is None


def test_after_6_hours_without_a_read_everyone_is_at_the_base_level(on, monkeypatch):
    link(A)
    staked(on, L2)
    raise_thresholds(monkeypatch)
    on.now += 6 * 3600 - 1
    assert level() == 2
    on.now += 1
    assert level() == 0 and limits() == BASE and staking.priority_of("acme") == 0
    staked(on, L2)  # (the chain answers again: the level it had is still its own)
    assert level() == 2 and limits() == LEVEL2


def test_the_levels_survive_a_restart(on, monkeypatch):
    link(A)
    staked(on, L1)
    raise_thresholds(monkeypatch)
    calls = on.calls
    staking.clear_cache()
    db.close()
    assert level() == 1 and limits() == LEVEL1 and on.calls == calls
    staking.clear_cache()
    on.now += 6 * 3600  # (how old the read is survives too)
    assert level() == 0


def test_the_background_task_reads_the_chain(on, monkeypatch):
    link(A)
    on.stakes[A] = L1
    monkeypatch.setattr(staking, "_task", None)

    async def start():
        staking.start()
        task = staking._task
        staking.start()
        assert staking._task is task  # (only ever one)
        for _ in range(1000):
            if staking._copy and staking._copy["stakes"]:
                break
            await asyncio.to_thread(lambda: None)
        task.cancel()
    run(start())
    assert level() == 1


def test_requests_never_use_the_network(on, monkeypatch):
    link(A)
    staked(on, L1)
    staking.clear_cache()  # (even for the first request after a restart)

    async def no_network(method, params=None):
        raise AssertionError("a request used the network")
    monkeypatch.setattr(billing, "rpc", no_network)
    monkeypatch.setattr(billing, "_rpc_call", no_network)

    class Ctx:
        headers = {server.AGENT_HEADER: "trader", server.ACCOUNT_HEADER: "acme"}

    async def requests():
        saved = await server.save_memory("Acme renews in March.", "r", "customers", Ctx())
        await server.update_memory(saved["memory_id"], "Acme renews in May.", "r", Ctx())
        await server.find_memory("Acme", Ctx())
    run(requests())
    assert limits() == LEVEL1
    assert staking.priority_of("acme") == 1 and not staking.is_level2("acme")


# ---------- the queue ----------

def waiting(memory_id, account, minutes_ago, attempts=0, updated_minutes_ago=None):
    def at(minutes):
        return (datetime.now(timezone.utc) - timedelta(minutes=minutes)) \
            .replace(microsecond=0).isoformat()
    db.put_memory({"id": memory_id, "account": account, "agent_id": "trader",
                   "created_at": at(minutes_ago), "topic": "t", "confidence": "high",
                   "note": "n", "reason": "r", "needs_sync": True, "sync_version": 1,
                   "updated_at": None if updated_minutes_ago is None else at(updated_minutes_ago)})
    db.execute("UPDATE memories SET attempts = ? WHERE id = ?", (attempts, memory_id))


def queue(*priority):
    return [mem["id"] for mem in db.waiting_memories(*priority)]


def test_the_queue_order(store, devs):
    levels = {"acme": 1, "globex": 2, "base": 0}.get
    waiting("failed-l2", "globex", 60, attempts=1)
    waiting("base-5", "base", 5)
    waiting("l1-3", "acme", 3)
    waiting("l2-1", "globex", 1)
    waiting("l2-2", "globex", 2)
    waiting("base-11", "base", 11)
    waiting("base-12", "base", 12)
    waiting("l1-11", "acme", 11)
    waiting("changed", "base", 600, updated_minutes_ago=4)  # (waiting for 4 minutes)
    # Fewest failed tries, then waiting over 10 minutes, then the level, then the oldest.
    assert queue(levels) == ["l1-11", "base-12", "base-11", "l2-2", "l2-1", "l1-3",
                             "changed", "base-5", "failed-l2"]
    # Without priorities: as before.
    assert queue() == ["changed", "base-12", "base-11", "l1-11", "base-5", "l1-3", "l2-2",
                       "l2-1", "failed-l2"]
    assert queue(lambda account: 0)[:2] == ["base-12", "base-11"]


def test_memories_of_stakers_are_processed_first(on, monkeypatch):
    link(A, "globex")
    staked(on, L1)
    monkeypatch.setattr(m, "RUN_SIZE", 1)
    waiting("base", "acme", 5)
    waiting("staker", "globex", 1)
    assert run(m._work_once())
    assert queue() == ["base"]


# ---------- the endpoints ----------

def http(key=None, ip="203.0.113.80"):
    """The whole server, as the website sees it (the lifespan, and so the task, isn't run)."""
    client = TestClient(server.build_app(), client=(ip, 5000))
    client.headers.update({"Origin": "https://www.memoriaagent.site"})
    if key:
        client.headers.update({"Authorization": f"Bearer {key}"})
    return client


def test_config_with_staking_on(on, monkeypatch):
    monkeypatch.setenv("MEMORIA_RPC_URL", "https://example.alchemy.example/v2/SECRET-KEY")
    answer = http().get("/staking/config")
    assert answer.status_code == 200 and on.calls == 0
    assert answer.headers["access-control-allow-origin"] == "https://www.memoriaagent.site"
    assert answer.json() == {
        "staking": True, "contract": CONTRACT.lower(),
        "token": "0xc84b411cae3b86eec20e9699256be7c43b17bd35", "chain_id": 4663,
        "chain_name": "Robinhood Chain",
        "public_rpc": "https://rpc.mainnet.chain.robinhood.com",
        "explorer": "https://robinhoodchain.blockscout.com", "decimals": 18,
        "cooldown_seconds": None, "refresh_seconds": 120, "base": BASE,
        "levels": [{"level": 1, "stake": "2000000", "stake_units": str(L1), **LEVEL1,
                    "priority": "priority", "shared_memory": False},
                   {"level": 2, "stake": "8000000", "stake_units": str(L2), **LEVEL2,
                    "priority": "top priority", "shared_memory": True}],
        "selectors": staking.PAGE_SELECTORS}
    assert run(staking.refresh())
    raise_thresholds(monkeypatch)
    config = http().get("/staking/config").json()
    assert config["cooldown_seconds"] == 604800
    assert [item["stake"] for item in config["levels"]] == ["3000000", "12000000"]


def test_the_endpoints_with_staking_off(store, devs, chain):
    config = http().get("/staking/config").json()
    assert config["staking"] is False and config["contract"] is None
    assert len(config["levels"]) == 2
    for answer in (http().get(f"/staking/level/{A}"),
                   http(devs["acme/trader"]).post("/staking/refresh")):
        assert answer.status_code == 404 and answer.json()["message"] == "Staking isn't open yet."
    assert "staking" not in billing.balance("acme") and chain.calls == 0


def test_the_level_of_a_wallet(on):
    link(A)
    link(B)
    link(C, "globex")
    on.stakes[B] = L2
    staked(on, L1 + 5)
    link("0x" + "d4" * 20)  # (linked since the last read)
    calls = on.calls

    def get(address):
        answer = http().get(f"/staking/level/{address}")
        assert answer.status_code == 200
        assert not any(name in answer.text for name in ("acme", "globex", "trader"))
        return answer.json()
    # The wallet's own stake, and the level its account has from all its wallets.
    assert get("0x" + "A1" * 20) == {
        "address": A, "staked": "2000000", "staked_units": str(L1 + 5), "linked": True,
        "level": 2, "updated_at": "2027-01-15T08:00:00+00:00"}
    assert get(C) == {"address": C, "staked": "0", "staked_units": "0", "linked": True,
                      "level": 0, "updated_at": "2027-01-15T08:00:00+00:00"}
    not_read = {"staked": None, "staked_units": None, "updated_at": None}
    assert get("0x" + "d4" * 20) == {"address": "0x" + "d4" * 20, "linked": True, "level": 2,
                                     **not_read}
    assert get("0x" + "e5" * 20) == {"address": "0x" + "e5" * 20, "linked": False, "level": 0,
                                     **not_read}  # (unknown to Memoria)
    db.execute("DELETE FROM wallets WHERE address = ?", (A,))
    assert get(A) == {"address": A, "linked": False, "level": 0, **not_read}  # (unlinked)
    assert on.calls == calls
    for bad in ("", "0x12", "acme", A + "00"):
        assert http().get(f"/staking/level/{bad}").status_code == 400


def test_refresh_reads_only_the_callers_wallets_at_most_every_30_seconds(on, devs, monkeypatch):
    link(A)
    link(B, "globex")
    staked(on, 0)
    clock = [1000.0]
    monkeypatch.setattr(rate_limits.time, "monotonic", lambda: clock[0])
    on.stakes = {A: L1, B: L2}
    on.batches.clear()
    level1 = {"level": 1, "staked": "2000000", "limits": LEVEL1, "priority": "priority"}
    client = http(devs["acme/trader"])
    answer = client.post("/staking/refresh")
    assert answer.status_code == 200 and answer.json() == level1
    assert on.batches == [1] and level() == 1 and level("globex") == 0
    assert grants() == {"acme": (1, L1)}

    on.stakes[A] = L2
    clock[0] += 29  # (another agent of the same account, and still too soon)
    assert http(devs["acme/analyst"]).post("/staking/refresh").json() == level1
    assert on.batches == [1]
    assert http(devs["globex/trader"]).post("/staking/refresh").json()["level"] == 2
    assert on.batches == [1, 1]  # (each account has its own 30 seconds)
    clock[0] += 1
    assert client.post("/staking/refresh").json() == {
        "level": 2, "staked": "8000000", "limits": LEVEL2, "priority": "top priority"}
    assert on.batches == [1, 1, 1]


def test_refresh_needs_a_good_key(on, devs):
    link(A)
    for key in (None, "mem_000000000000_wrong"):
        answer = http(key).post("/staking/refresh")
        assert answer.status_code == 401 and "API key isn't valid" in answer.json()["message"]
    assert http(devs["acme/trader"]).get("/staking/refresh").status_code == 405
    accounts.create_account(demo.ACCOUNT)
    assert http(accounts.create_key(demo.ACCOUNT, "visitor")) \
        .post("/staking/refresh").status_code == 403
    assert on.calls == 0
    for _ in range(rate_limits.failed_logins.limit):
        rate_limits.failed_logins.hit("203.0.113.81")
    assert http(devs["acme/trader"], ip="203.0.113.81").post("/staking/refresh") \
        .status_code == 429


def test_a_refresh_that_fails_says_so_and_changes_nothing(on, devs):
    link(A)
    staked(on, L1)
    on.batches.clear()
    on.fail_batch = 0
    on.stakes[A] = 0
    answer = http(devs["acme/trader"]).post("/staking/refresh")
    assert answer.status_code == 502 and "Couldn't read the chain" in answer.json()["message"]
    assert level() == 1


def test_one_accounts_refresh_doesnt_make_anothers_old_stake_count(on, devs):
    link(A)
    link(B, "globex")
    on.stakes[B] = L2
    staked(on, L1)
    on.now += 6 * 3600
    assert http(devs["acme/trader"]).post("/staking/refresh").json()["level"] == 1
    assert level("globex") == 0
    staking.clear_cache()  # (nor after a restart)
    assert (level(), level("globex")) == (1, 0)


def test_a_slow_background_read_never_replaces_a_newer_one(on):
    link(A)
    staked(on, L2)
    old = on.now
    on.now += 60
    on.stakes[A] = 0
    assert run(staking.refresh_account("acme")) and level() == 0
    staking._store({A: L2}, old + 30)  # (read before it, finished after it)
    assert level() == 0 and grants() == {}


def test_a_wallet_linked_during_a_read_doesnt_end_the_grant(on, monkeypatch):
    link(A)
    staked(on, L1)
    raise_thresholds(monkeypatch)
    db.execute("UPDATE wallets SET address = ?", (B,))  # (swapped while the chain was read)
    staking._store({A: L1}, on.now + 1)
    assert grants() == {"acme": (1, L1)}
    staked(on, L1, B)
    assert level() == 1


def test_the_staking_page_has_its_own_rate_limit(on):
    client = http()
    codes = [client.get("/staking/config").status_code for _ in range(31)]
    assert codes == [200] * 30 + [429]
    assert http(ip="203.0.113.82").get("/staking/config").status_code == 200


def test_preflight_wrong_methods_and_unknown_paths(on):
    pre = http().options("/staking/refresh", headers={"Access-Control-Request-Method": "POST"})
    assert pre.status_code == 204
    assert "authorization" in pre.headers["access-control-allow-headers"]
    assert http().post("/staking/config").status_code == 405
    assert http().get("/staking/other").status_code == 404


def test_get_balance_shows_the_staking(on, devs, monkeypatch):
    monkeypatch.setenv("MEMORIA_BILLING", "on")
    link(A)
    staked(on, L1)
    calls = on.calls

    class Ctx:
        headers = {server.AGENT_HEADER: "trader", server.ACCOUNT_HEADER: "acme"}
    expected = {"level": 1, "staked": "2000000", "limits": LEVEL1, "priority": "priority"}
    assert run(server.get_balance(Ctx()))["staking"] == expected
    assert http(devs["acme/trader"]).get("/billing/balance").json()["staking"] == expected
    accounts.set_limit("globex", "writes_per_day", 700)
    assert billing.balance("globex")["staking"] == {
        "level": 0, "staked": "0", "limits": {**BASE, "writes_per_day": 700},
        "priority": "normal"}
    assert on.calls == calls
