"""Stuntman trust (stuntman.py): the witness's signed answers are checked exactly like the
stuntman npm package does, find_memory puts graduated and ready agents' memories first,
and shared trading memories need a graduated agent. A fake witness stands in for
stuntmanhq.xyz; nothing reaches the real one."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils import keccak

import db
import memoria as m
import paths
import stuntman

VECTORS = json.loads((Path(__file__).parent / "stuntman_vectors.json").read_text("utf-8"))
WITNESS = Account.from_key("0x" + "22" * 32)  # this test file's stand-in witness key
GOOD = "0x" + "a1" * 20  # graduated
READY = "0x" + "b2" * 20  # ready, not graduated
NEW = "0x" + "c3" * 20  # practiced, not ready yet
NONE = "0x" + "d4" * 20  # never practiced on Stuntman


def run(coro):
    return asyncio.run(coro)


def now():
    return datetime.now(timezone.utc)


def iso(when):
    return when.isoformat().replace("+00:00", "Z")


def signed(fields, key=WITNESS):
    digest = keccak(stuntman.canonical_json(fields).encode("utf-8"))
    sig = Account.sign_message(encode_defunct(primitive=digest), key.key).signature
    return {**fields, "signature": "0x" + sig.hex().removeprefix("0x"), "signer": key.address}


def ready_answer(address, ready=True, at=None, **extra):
    return signed({
        "v": 1, "kind": "stuntman-ready", "chainId": 4663, "address": address,
        "at": iso(at or now()), "ready": ready, "takes": 30, "badTakeRate": 3.3,
        "worstDrawdown": 12.5, "pnl": 0.01, "lastTakeAt": None,
        "thresholds": {"maxBadRate": 10, "maxDrawdown": 20, "minTakes": 25, "minPnl": None},
        "checks": [{"name": "takes", "value": 30, "limit": 25, "pass": ready}],
        "record": f"https://stuntmanhq.xyz/a/{address}", **extra})


def graduation_answer(address, valid=True, expires=None, **extra):
    statement = signed({
        "v": 1, "kind": "stuntman-graduation", "chainId": 4663, "address": address,
        "takes": 40, "badTakeRate": 0, "worstDrawdown": 8.25,
        "thresholds": {"maxBadRate": 10, "maxDrawdown": 20, "minTakes": 25, "minPnl": None},
        "limitsDigest": None, "gauntlet": None, "lastTakeId": 40, "issuedAt": iso(now()),
        "expiresAt": iso(expires or now() + timedelta(days=30)), **extra})
    return {"valid": valid, **({} if valid else {"reason": "bad take after graduation"}),
            "statement": statement}


class FakeWitness:
    """Answers like stuntmanhq.xyz for a few addresses, and counts the calls."""

    def __init__(self):
        self.calls = []
        self.down = False
        self.answers = {
            ("graduation", GOOD): (200, graduation_answer(GOOD)),
            ("ready", GOOD): (200, ready_answer(GOOD)),
            ("ready", READY): (200, ready_answer(READY)),
            ("ready", NEW): (200, ready_answer(NEW, ready=False)),
        }

    def __call__(self, url):
        self.calls.append(url)
        if self.down:
            raise OSError("down")
        kind = "graduation" if "/api/witness/graduation?" in url else "ready"
        address = url.split("address=")[1].lower()
        return self.answers.get((kind, address), (404, {"error": "none"}))


@pytest.fixture
def witness(monkeypatch):
    fake = FakeWitness()
    monkeypatch.setattr(stuntman, "_fetch", fake)
    monkeypatch.setenv("MEMORIA_STUNTMAN_SIGNER", WITNESS.address)
    return fake


def link(account, agent, address):
    db.execute("INSERT INTO wallets (address, account, agent, linked_at) VALUES (?, ?, ?, ?)",
               (address.lower(), account, agent, iso(now())))


# ---------- the signed answers ----------

def test_answers_signed_by_the_stuntman_package_are_accepted(monkeypatch):
    # Signed in JavaScript by the stuntman npm package's own code: proves Memoria rebuilds
    # exactly the text the witness signs (sorted keys, JavaScript's way of writing numbers).
    monkeypatch.setenv("MEMORIA_STUNTMAN_SIGNER", VECTORS["signer"])
    ready, grad = VECTORS["ready"], VECTORS["graduation"]
    fields = {k: v for k, v in ready.items() if k not in ("signature", "signer")}
    assert "0x" + keccak(stuntman.canonical_json(fields).encode()).hex().removeprefix("0x") \
        == VECTORS["ready_digest"]
    at = datetime.fromisoformat(ready["at"].replace("Z", "+00:00"))
    assert stuntman.check_ready(ready, ready["address"], now=at + timedelta(minutes=5)) \
        == (True, "ready")
    ok, _, until = stuntman.check_graduation(grad, ready["address"],
                                             now=at + timedelta(minutes=5))
    assert ok and until == grad["statement"]["expiresAt"]


@pytest.mark.parametrize("number,text", [
    (0.1, "0.1"), (100.0, "100"), (1e-7, "1e-7"), (1e-6, "0.000001"), (1.234e-6, "0.000001234"),
    (1e21, "1e+21"), (1.5e21, "1.5e+21"), (123456789012345680000.0, "123456789012345680000"),
    (-0.0, "0"), (-2.5, "-2.5"), (3.2258064516129035, "3.2258064516129035"), (7, "7")])
def test_numbers_are_written_like_javascript(number, text):
    assert stuntman.canonical_json(number) == text


def test_the_stuntman_witness_is_trusted_by_default():
    assert stuntman.signer() == stuntman.WITNESS_SIGNER.lower()


def test_changed_or_misdirected_answers_dont_count(witness):
    good = ready_answer(READY)
    assert stuntman.check_ready(good, READY) == (True, "ready")
    assert not stuntman.check_ready({**good, "takes": 99}, READY)[0]  # changed after signing
    fields = {k: v for k, v in good.items() if k not in ("signature", "signer")}
    assert not stuntman.check_ready(signed(fields, Account.create()), READY)[0]  # not the witness
    assert not stuntman.check_ready(good, NEW)[0]  # for another agent
    old = ready_answer(READY, at=now() - timedelta(hours=2))
    assert stuntman.check_ready(old, READY) == (False, "the answer is too old")
    assert not stuntman.check_ready(ready_answer(NEW, ready=False), NEW)[0]

    grad = graduation_answer(GOOD)
    assert stuntman.check_graduation(grad, GOOD)[0]
    assert not stuntman.check_graduation(grad, READY)[0]
    assert not stuntman.check_graduation(graduation_answer(GOOD, valid=False), GOOD)[0]
    assert not stuntman.check_graduation(
        graduation_answer(GOOD, expires=now() - timedelta(minutes=1)), GOOD)[0]
    changed = {**grad, "statement": {**grad["statement"], "lastTakeId": 1}}
    assert not stuntman.check_graduation(changed, GOOD)[0]
    assert not stuntman.check_graduation({"valid": True}, GOOD)[0]


# ---------- the agent behind a memory ----------

def test_an_agent_is_judged_by_its_own_wallets_only(store, devs, witness):
    link("acme", "trader", NEW)
    link("acme", "trader", GOOD)
    link("acme", "admin", READY)  # linked by the host: not any one agent's
    trust = run(stuntman.agent_trust("acme", "trader"))
    assert trust["level"] == "graduated" and trust["address"] == GOOD
    assert run(stuntman.agent_trust("acme", "analyst")) is None  # no wallet: not asked
    assert run(stuntman.agent_trust("globex", "trader")) is None
    shown = stuntman.public_trust(trust)
    assert shown["stuntman"] == "graduated" and shown["record"].endswith(f"/a/{GOOD}")
    assert shown["graduated_until"]


def test_answers_are_kept_for_a_while(store, devs, witness):
    link("acme", "trader", READY)
    for _ in range(3):
        assert run(stuntman.agent_trust("acme", "trader"))["level"] == "ready"
    assert len(witness.calls) == 2  # graduation (none), then ready, asked once


def test_turned_off_never_asks(store, devs, witness, monkeypatch):
    monkeypatch.setenv("MEMORIA_STUNTMAN", "off")
    link("acme", "trader", GOOD)
    assert run(stuntman.agent_trust("acme", "trader")) is None
    assert witness.calls == []


# ---------- find_memory ----------

def save(agent, note, topic="markets/eth", account="acme", **kw):
    return run(m.save_memory(agent, note, "seen in practice", topic, account=account, **kw))


def test_find_puts_graduated_then_ready_agents_first(store, devs, witness):
    import accounts
    accounts.create_key("acme", "scout")
    link("acme", "trader", GOOD)
    link("acme", "scout", READY)
    mine = save("analyst", "ETH slippage on thin pools: ETH swaps over 1 ETH slip a lot")
    ready = save("scout", "ETH swaps slip on thin pools", visibility="shared",
                 shared_with=["analyst"])
    grad = save("trader", "ETH thin pools: split the swap", visibility="shared",
                shared_with=["analyst"])
    found = run(m.find_memory("analyst", "ETH swaps thin pools slip", account="acme",
                              limit=10))
    ids = [r["memory_id"] for r in found]
    assert ids == [grad["memory_id"], ready["memory_id"], mine["memory_id"]]
    assert found[0]["agent_trust"]["stuntman"] == "graduated"
    assert found[1]["agent_trust"]["stuntman"] == "ready"
    assert "agent_trust" not in found[2]


def test_find_keeps_its_order_when_stuntman_is_down(store, devs, witness):
    witness.down = True
    link("acme", "trader", GOOD)
    save("analyst", "ETH slippage on thin pools")
    save("trader", "ETH thin pools", visibility="shared", shared_with=["analyst"])
    before = run(m.find_memory("analyst", "ETH thin pools slippage", account="acme"))
    assert before and all("agent_trust" not in r for r in before)


def test_find_does_not_wait_long_for_stuntman(store, devs, witness, monkeypatch):
    import time as real_time
    link("acme", "trader", GOOD)
    save("trader", "ETH thin pools", visibility="shared", shared_with=["analyst"])
    monkeypatch.setattr(stuntman, "FIND_WAIT", 0.2)
    slow = witness.__call__
    monkeypatch.setattr(stuntman, "_fetch", lambda url: (real_time.sleep(1), slow(url))[1])
    async def timed():  # (timed inside the loop: the slow threads may finish later)
        started = real_time.monotonic()
        found = await m.find_memory("analyst", "ETH thin pools", account="acme")
        return found, real_time.monotonic() - started
    found, took = run(timed())
    assert found and "agent_trust" not in found[0]
    assert took < 0.9


# ---------- shared trading memories need a graduation ----------

@pytest.fixture
def required(monkeypatch):
    monkeypatch.setenv("MEMORIA_STUNTMAN_REQUIRE_GRADUATION", "on")


def shared_trade(agent="trader", topic="trading/eth"):
    return save(agent, "Split ETH swaps over 1 ETH.", topic=topic, visibility="shared",
                shared_with=["analyst" if agent != "analyst" else "trader"])


def test_required_online_by_default_only(monkeypatch):
    monkeypatch.setattr(paths, "ONLINE", False)
    assert not stuntman.graduation_required()
    monkeypatch.setattr(paths, "ONLINE", True)
    assert stuntman.graduation_required()
    monkeypatch.setenv("MEMORIA_STUNTMAN_REQUIRE_GRADUATION", "off")
    assert not stuntman.graduation_required()
    monkeypatch.setenv("MEMORIA_STUNTMAN_REQUIRE_GRADUATION", "on")
    monkeypatch.setenv("MEMORIA_STUNTMAN", "off")
    assert not stuntman.graduation_required()


@pytest.mark.parametrize("topic,trading", [
    ("trading", True), ("Trading/ETH", True), ("trading/eth/swaps", True),
    ("tradingdesk", False), ("markets/trading", False), ("", False)])
def test_trading_topics(topic, trading):
    assert stuntman.is_trading_topic(topic) is trading


def test_a_graduated_agent_can_share_trading_memories(store, devs, witness, required):
    link("acme", "trader", GOOD)
    saved = shared_trade()
    assert saved["visibility"] == "shared"


def test_no_wallet_is_refused_with_how_to_fix_it(store, devs, witness, required):
    with pytest.raises(m.MemoriaError, match="no wallet linked.*link_wallet"):
        shared_trade()
    assert db.count_memories("acme") == 0
    assert witness.calls == []


def test_ready_is_not_enough(store, devs, witness, required):
    link("acme", "trader", READY)
    with pytest.raises(m.MemoriaError, match="is ready but hasn't graduated"):
        shared_trade()
    link("acme", "analyst", NEW)
    with pytest.raises(m.MemoriaError, match="hasn't graduated"):
        shared_trade("analyst")


def test_a_void_graduation_is_refused(store, devs, witness, required):
    witness.answers[("graduation", GOOD)] = (200, graduation_answer(GOOD, valid=False))
    link("acme", "trader", GOOD)
    with pytest.raises(m.MemoriaError, match="hasn't graduated"):
        shared_trade()


def test_private_and_other_topics_need_nothing(store, devs, witness, required):
    save("trader", "Split ETH swaps.", topic="trading/eth")  # private
    shared_trade(topic="markets/eth")  # shared, not a trading topic
    assert db.count_memories("acme") == 2 and witness.calls == []


def test_stuntman_down_refuses_without_saving(store, devs, witness, required):
    witness.down = True
    link("acme", "trader", GOOD)
    with pytest.raises(m.MemoriaError, match="Couldn't check"):
        shared_trade()
    assert db.count_memories("acme") == 0


def test_sharing_and_updating_are_checked_too(store, devs, witness, required):
    link("acme", "analyst", READY)
    private = save("analyst", "Split ETH swaps.", topic="trading/eth")
    with pytest.raises(m.MemoriaError, match="hasn't graduated"):
        run(m.share_memory("analyst", private["memory_id"], "shared", ["trader"],
                           account="acme"))
    assert db.get_memory(private["memory_id"])["visibility"] == "private"
    run(m.share_memory("analyst", private["memory_id"], "private", account="acme"))  # fine

    other = save("analyst", "Check pool depth.", topic="markets/eth", visibility="shared",
                 shared_with=["trader"])
    with pytest.raises(m.MemoriaError, match="hasn't graduated"):
        run(m.update_memory("analyst", other["memory_id"], "Check pool depth first.",
                            "more practice", topic="trading/eth", account="acme"))
    assert db.get_memory(other["memory_id"])["topic"] == "markets/eth"

    link("acme", "trader", GOOD)
    mine = shared_trade()
    run(m.update_memory("trader", mine["memory_id"], "Split ETH swaps over 0.5 ETH.",
                        "more practice", account="acme"))
