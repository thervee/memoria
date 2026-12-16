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

import accounts
import billing
import db
import demo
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
