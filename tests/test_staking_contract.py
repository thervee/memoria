"""The MemoriaStaking contract (contracts/MemoriaStaking.sol) on a local test chain (py-evm, in
this process), with a test token standing in for $MEMORIA (18 decimals). Nothing here
touches a real chain or a real wallet."""
import ast
import json
from hashlib import sha256
from pathlib import Path

import pytest
from eth_tester import EthereumTester, PyEVMBackend
from eth_utils import keccak
from web3 import Web3
from web3.logs import DISCARD
from web3.providers.eth_tester import EthereumTesterProvider

CONTRACTS = Path(__file__).resolve().parent.parent / "contracts"
E18 = 10 ** 18
DAY = 24 * 60 * 60
ZERO = "0x" + "00" * 20


def artifact(name):
    return json.loads((CONTRACTS / f"{name}.json").read_text(encoding="utf-8"))


class Chain:
    def __init__(self):
        self.tester = EthereumTester(PyEVMBackend())
        self.w3 = Web3(EthereumTesterProvider(self.tester))
        self.deployer, self.alice, self.bob, self.carol = self.w3.eth.accounts[:4]

    def deploy(self, name, *args):
        a = artifact(name)
        factory = self.w3.eth.contract(abi=a["abi"], bytecode=a["bytecode"])
        tx = factory.constructor(*args).transact({"from": self.deployer})
        address = self.w3.eth.get_transaction_receipt(tx)["contractAddress"]
        return self.w3.eth.contract(address=address, abi=a["abi"])

    def now(self):
        return self.w3.eth.get_block("latest")["timestamp"]

    def move_clock_to(self, timestamp):
        """Mine a block at `timestamp`: views see that time, and the next transaction
        comes just after it."""
        self.tester.time_travel(timestamp)
        self.tester.mine_blocks(1)

    def check_invariant(self):
        s = self.staking.functions
        held = self.token.functions.balanceOf(self.staking.address).call()
        assert held >= s.totalStaked().call() + s.totalPending().call()

    def send(self, fn, sender):
        tx = fn.transact({"from": sender})
        receipt = self.w3.eth.get_transaction_receipt(tx)
        self.check_invariant()
        return receipt


def reverts(fn, sender, error):
    """The call from `sender` reverts with the custom error `error` (its signature)."""
    selector = "0x" + keccak(text=error)[:4].hex()
    with pytest.raises(Exception) as failed:
        fn.transact({"from": sender})
    seen = [repr(failed.value)]
    for arg in failed.value.args:  # ("execution reverted: b'...'": the raw revert data)
        raw = str(arg).partition("execution reverted: ")[2]
        if raw.startswith(("b'", 'b"')):
            seen.append("0x" + ast.literal_eval(raw).hex())
    assert any(selector in s for s in seen), f"expected {error}, got {failed.value!r}"


@pytest.fixture
def c():
    chain = Chain()
    chain.token = chain.deploy("test/TestToken", "Memoria", "MEMORIA", 18)
    chain.staking = chain.deploy("MemoriaStaking", chain.token.address)
    for who in (chain.alice, chain.bob, chain.carol):
        chain.send(chain.token.functions.mint(who, 1_000_000 * E18), chain.deployer)
        chain.send(chain.token.functions.approve(chain.staking.address, 2 ** 256 - 1), who)
    return chain


def balance(c, who):
    return c.token.functions.balanceOf(who).call()


def events(c, name, receipt):
    return [dict(e["args"]) for e in
            getattr(c.staking.events, name)().process_receipt(receipt, errors=DISCARD)]


# ---------- the build ----------

@pytest.mark.parametrize("name", ["MemoriaStaking", "test/TestToken"])
def test_the_json_was_built_from_the_source_next_to_it(name):
    source = (CONTRACTS / f"{name}.sol").read_bytes().replace(b"\r\n", b"\n")
    a = artifact(name)
    assert a["source_sha256"] == sha256(source).hexdigest()
    assert a["compiler"].startswith("solc 0.8.28") and a["settings"]["evmVersion"] == "paris"
    assert a["openzeppelin"] == "@openzeppelin/contracts 5.0.2"


def test_the_standard_input_is_the_source_and_settings_of_the_build():
    a = artifact("MemoriaStaking")
    standard = json.loads((CONTRACTS / "MemoriaStaking.standard-input.json")
                          .read_text(encoding="utf-8"))
    assert standard["language"] == "Solidity"
    ours = standard["sources"]["MemoriaStaking.sol"]["content"].replace("\r\n", "\n")
    assert sha256(ours.encode()).hexdigest() == a["source_sha256"]
    settings = {k: v for k, v in standard["settings"].items() if k != "outputSelection"}
    assert settings == a["settings"]
    imports = set(standard["sources"]) - {"MemoriaStaking.sol"}
    assert imports and all(f.startswith("@openzeppelin/contracts/") for f in imports)
    assert all(standard["sources"][f]["content"] for f in imports)  # (inlined, not URLs)


# ---------- setup ----------

def test_the_constructor(c):
    s = c.staking.functions
    assert s.token().call() == c.token.address
    assert s.cooldown().call() == 7 * DAY == 604800
    assert s.MAX_REQUESTS().call() == 20
    assert s.totalStaked().call() == 0 and s.totalPending().call() == 0


def test_the_constructor_refuses_the_zero_address(c):
    a = artifact("MemoriaStaking")
    factory = c.w3.eth.contract(abi=a["abi"], bytecode=a["bytecode"])
    reverts(factory.constructor(ZERO), c.deployer, "ZeroAddress()")


# ---------- staking ----------

def test_stake_and_stakedOf(c):
    s = c.staking.functions
    receipt = c.send(s.stake(100 * E18), c.alice)
    assert events(c, "Staked", receipt) == [{"user": c.alice, "amount": 100 * E18}]
    c.send(s.stake(50 * E18), c.alice)
    assert s.stakedOf(c.alice).call() == 150 * E18 == s.staked(c.alice).call()
    assert s.totalStaked().call() == 150 * E18
    assert balance(c, c.staking.address) == 150 * E18
    assert balance(c, c.alice) == (1_000_000 - 150) * E18
    assert s.stakedOf(c.bob).call() == 0


def test_zero_and_over_amounts_are_refused(c):
    s = c.staking.functions
    reverts(s.stake(0), c.alice, "ZeroAmount()")
    with pytest.raises(Exception):  # (more than alice holds)
        c.send(s.stake(1_000_001 * E18), c.alice)
    c.send(s.stake(10 * E18), c.alice)
    reverts(s.requestUnstake(0), c.alice, "ZeroAmount()")
    reverts(s.requestUnstake(10 * E18 + 1), c.alice, "NotEnoughStaked(uint256)")
    reverts(s.requestUnstake(1), c.bob, "NotEnoughStaked(uint256)")
    assert s.stakedOf(c.alice).call() == 10 * E18


def test_stake_needs_an_approval(c):
    c.send(c.token.functions.approve(c.staking.address, 0), c.alice)
    with pytest.raises(Exception):
        c.send(c.staking.functions.stake(E18), c.alice)
    assert c.staking.functions.totalStaked().call() == 0


def test_stakedOfMany(c):
    s = c.staking.functions
    c.send(s.stake(1 * E18), c.alice)
    c.send(s.stake(2 * E18), c.bob)
    assert s.stakedOfMany([c.bob, c.carol, c.alice, c.bob]).call() == [2 * E18, 0, E18, 2 * E18]
    assert s.stakedOfMany([]).call() == []


# ---------- unstaking ----------

def test_requestUnstake_lowers_the_stake_at_once_and_makes_a_request(c):
    s = c.staking.functions
    c.send(s.stake(100 * E18), c.alice)
    receipt = c.send(s.requestUnstake(40 * E18), c.alice)
    unlock = c.now() + 7 * DAY
    assert events(c, "UnstakeRequested", receipt) == [
        {"user": c.alice, "amount": 40 * E18, "unlockAt": unlock}]
    assert s.stakedOf(c.alice).call() == 60 * E18
    assert s.totalStaked().call() == 60 * E18 and s.totalPending().call() == 40 * E18
    assert s.requestsOf(c.alice).call() == [(40 * E18, unlock)]
    assert balance(c, c.staking.address) == 100 * E18  # (still held until withdrawn)


def test_withdraw_fails_before_the_unlock_time_and_works_after_it(c):
    s = c.staking.functions
    c.send(s.stake(100 * E18), c.alice)
    c.send(s.requestUnstake(100 * E18), c.alice)
    unlock = s.requestsOf(c.alice).call()[0][1]
    reverts(s.withdraw(), c.alice, "NothingToWithdraw()")
    c.move_clock_to(unlock - 2)  # (the next transaction is one second before the unlock)
    reverts(s.withdraw(), c.alice, "NothingToWithdraw()")
    c.move_clock_to(unlock)
    receipt = c.send(s.withdraw(), c.alice)
    assert events(c, "Withdrawn", receipt) == [{"user": c.alice, "amount": 100 * E18}]
    assert balance(c, c.alice) == 1_000_000 * E18
    assert s.requestsOf(c.alice).call() == [] and s.totalPending().call() == 0
    assert balance(c, c.staking.address) == 0
    reverts(s.withdraw(), c.alice, "NothingToWithdraw()")  # (only once)


def test_partial_and_several_requests_and_withdraw_pays_only_unlocked_ones(c):
    s = c.staking.functions
    c.send(s.stake(100 * E18), c.alice)
    c.send(s.requestUnstake(10 * E18), c.alice)
    first = c.now() + 7 * DAY
    c.move_clock_to(c.now() + 2 * DAY)
    c.send(s.requestUnstake(20 * E18), c.alice)
    second = c.now() + 7 * DAY
    c.move_clock_to(c.now() + 2 * DAY)
    c.send(s.requestUnstake(30 * E18), c.alice)
    third = c.now() + 7 * DAY
    assert s.stakedOf(c.alice).call() == 40 * E18 and s.totalPending().call() == 60 * E18

    c.move_clock_to(second)  # the first two are unlocked, not the third
    before = balance(c, c.alice)
    receipt = c.send(s.withdraw(), c.alice)
    assert events(c, "Withdrawn", receipt)[0]["amount"] == 30 * E18
    assert balance(c, c.alice) == before + 30 * E18
    assert s.requestsOf(c.alice).call() == [(30 * E18, third)]
    assert s.totalPending().call() == 30 * E18
    assert first < second < third

    c.move_clock_to(third)
    c.send(s.withdraw(), c.alice)
    assert balance(c, c.alice) == (1_000_000 - 40) * E18
    assert s.stakedOf(c.alice).call() == 40 * E18 and s.totalStaked().call() == 40 * E18


def test_each_wallet_withdraws_only_its_own(c):
    s = c.staking.functions
    c.send(s.stake(5 * E18), c.alice)
    c.send(s.stake(7 * E18), c.bob)
    c.send(s.requestUnstake(5 * E18), c.alice)
    c.move_clock_to(c.now() + 8 * DAY)
    reverts(s.withdraw(), c.bob, "NothingToWithdraw()")
    c.send(s.withdraw(), c.alice)
    assert s.stakedOf(c.bob).call() == 7 * E18 and balance(c, c.staking.address) == 7 * E18


def test_the_20_request_limit(c):
    s = c.staking.functions
    c.send(s.stake(100 * E18), c.alice)
    for _ in range(20):
        c.send(s.requestUnstake(E18), c.alice)
    reverts(s.requestUnstake(E18), c.alice, "TooManyRequests()")
    assert len(s.requestsOf(c.alice).call()) == 20
    c.move_clock_to(c.now() + 7 * DAY)
    receipt = c.send(s.withdraw(), c.alice)  # (all 20 in one go)
    assert events(c, "Withdrawn", receipt)[0]["amount"] == 20 * E18
    c.send(s.requestUnstake(E18), c.alice)  # room again
    assert len(s.requestsOf(c.alice).call()) == 1


def test_positionOf(c):
    s = c.staking.functions
    assert s.positionOf(c.alice).call() == [0, 0, 0, 0]
    c.send(s.stake(100 * E18), c.alice)
    c.send(s.requestUnstake(10 * E18), c.alice)
    first = c.now() + 7 * DAY
    c.move_clock_to(c.now() + DAY)
    c.send(s.requestUnstake(15 * E18), c.alice)
    second = c.now() + 7 * DAY
    assert s.positionOf(c.alice).call() == [75 * E18, 25 * E18, 0, first]
    c.move_clock_to(first)  # (a view at the block just mined)
    assert s.positionOf(c.alice).call() == [75 * E18, 25 * E18, 10 * E18, second]
    c.move_clock_to(second)
    assert s.positionOf(c.alice).call() == [75 * E18, 25 * E18, 25 * E18, 0]
    c.send(s.withdraw(), c.alice)
    assert s.positionOf(c.alice).call() == [75 * E18, 0, 0, 0]


# ---------- no admin ----------

def test_no_function_changes_the_cooldown_or_moves_another_persons_tokens(c):
    """The only functions that change anything are a holder's own three, none of them takes
    another wallet's address, and calling them all (as the deployer, and as another holder)
    changes neither the cooldown nor anything of alice's."""
    s = c.staking
    functions = {f["name"]: f for f in s.abi if f["type"] == "function"}
    writes = {name: [i["type"] for i in f["inputs"]] for name, f in functions.items()
              if f["stateMutability"] not in ("view", "pure")}
    assert writes == {"stake": ["uint256"], "requestUnstake": ["uint256"], "withdraw": []}
    assert not any(f["type"] in ("fallback", "receive") for f in s.abi)
    for gone in ("owner", "pendingOwner", "transferOwnership", "acceptOwnership",
                 "renounceOwnership", "setCooldown"):
        assert gone not in functions

    # Alice has an active stake, an unlocked request and one still waiting.
    c.send(s.functions.stake(100 * E18), c.alice)
    c.send(s.functions.requestUnstake(10 * E18), c.alice)
    c.move_clock_to(c.now() + 7 * DAY)
    c.send(s.functions.requestUnstake(20 * E18), c.alice)

    def alices():
        return (s.functions.stakedOf(c.alice).call(), s.functions.requestsOf(c.alice).call(),
                s.functions.positionOf(c.alice).call(), balance(c, c.alice))
    before = alices()
    assert before[2][:3] == [70 * E18, 30 * E18, 10 * E18]

    c.send(c.token.functions.mint(c.deployer, 10 * E18), c.deployer)
    c.send(c.token.functions.approve(s.address, 2 ** 256 - 1), c.deployer)
    for who in (c.deployer, c.bob):
        had = balance(c, who)
        reverts(s.functions.requestUnstake(1), who, "NotEnoughStaked(uint256)")
        reverts(s.functions.withdraw(), who, "NothingToWithdraw()")
        c.send(s.functions.stake(5 * E18), who)
        reverts(s.functions.requestUnstake(5 * E18 + 1), who, "NotEnoughStaked(uint256)")
        c.send(s.functions.requestUnstake(5 * E18), who)
        c.move_clock_to(c.now() + 7 * DAY)
        c.send(s.functions.withdraw(), who)
        assert balance(c, who) == had  # (their own back, and nothing more)
        assert s.functions.cooldown().call() == 7 * DAY
    after = alices()
    assert (after[0], after[1], after[3]) == (before[0], before[1], before[3])
    assert balance(c, s.address) == 100 * E18


# ---------- the balance ----------

def test_tokens_sent_straight_to_the_contract_count_for_no_one(c):
    s = c.staking.functions
    c.send(s.stake(10 * E18), c.alice)
    c.send(c.token.functions.transfer(c.staking.address, 5 * E18), c.bob)
    assert s.totalStaked().call() == 10 * E18 and s.stakedOf(c.bob).call() == 0
    assert balance(c, c.staking.address) == 15 * E18
    reverts(s.requestUnstake(E18), c.bob, "NotEnoughStaked(uint256)")
