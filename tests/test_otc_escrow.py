"""The MemoriaOTCEscrow contract (contracts/MemoriaOTCEscrow.sol) on a local test chain
(py-evm, in this process), with two test tokens standing in for $MEMORIA (18 decimals) and
USDG (6 decimals). Nothing here touches a real chain or a real wallet."""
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
MILLION = 1_000_000 * E18
USDG = 10 ** 6


def artifact(name):
    return json.loads((CONTRACTS / f"{name}.json").read_text(encoding="utf-8"))


class Chain:
    def __init__(self):
        self.w3 = Web3(EthereumTesterProvider(EthereumTester(PyEVMBackend())))
        self.owner, self.alice, self.bob, self.carol, self.treasury = self.w3.eth.accounts[:5]

    def deploy(self, name, *args):
        a = artifact(name)
        factory = self.w3.eth.contract(abi=a["abi"], bytecode=a["bytecode"])
        tx = factory.constructor(*args).transact({"from": self.owner})
        address = self.w3.eth.get_transaction_receipt(tx)["contractAddress"]
        return self.w3.eth.contract(address=address, abi=a["abi"])


def send(fn, sender):
    tx = fn.transact({"from": sender})
    return fn.w3.eth.get_transaction_receipt(tx)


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
def otc():
    c = Chain()
    c.memoria = c.deploy("test/TestToken", "Memoria", "MEMORIA", 18)
    c.usdg = c.deploy("test/TestToken", "Global Dollar", "USDG", 6)
    c.escrow = c.deploy("MemoriaOTCEscrow", c.memoria.address, c.usdg.address)
    for who in (c.alice, c.bob, c.carol):
        send(c.memoria.functions.mint(who, 100 * MILLION), c.owner)
        send(c.memoria.functions.approve(c.escrow.address, 2 ** 256 - 1), who)
    send(c.usdg.functions.mint(c.owner, 10_000 * USDG), c.owner)
    send(c.usdg.functions.transfer(c.escrow.address, 600 * USDG), c.owner)  # (the deposit)
    return c


def balance(token, who):
    return token.functions.balanceOf(who).call()


# ---------- the build ----------

@pytest.mark.parametrize("name", ["MemoriaOTCEscrow", "test/TestToken"])
def test_the_json_was_built_from_the_source_next_to_it(name):
    source = (CONTRACTS / f"{name}.sol").read_bytes().replace(b"\r\n", b"\n")
    a = artifact(name)
    assert a["source_sha256"] == sha256(source).hexdigest()
    assert a["compiler"].startswith("solc 0.8.28") and a["settings"]["evmVersion"] == "paris"
    assert a["openzeppelin"] == "@openzeppelin/contracts 5.0.2"


def test_the_defaults(otc):
    e = otc.escrow.functions
    assert e.totalCap().call() == 50_000_000 * E18
    assert e.usdgPerMillionMemoria().call() == 12_000_000
    assert e.treasury().call() == otc.owner and e.owner().call() == otc.owner
    assert e.memoria().call() == otc.memoria.address and e.usdg().call() == otc.usdg.address
    assert e.totalSold().call() == 0 and e.paused().call() is False
    assert e.allocation(otc.alice).call() == 0


# ---------- the payout ----------

@pytest.mark.parametrize("memoria, usdg_out", [
    (MILLION, 12 * USDG),                       # 12 USDG per 1,000,000
    (50_000_000 * E18, 600 * USDG),             # 600 USDG for the whole 50M
    (1 * E18, 12),                              # 1 $MEMORIA = 0.000012 USDG
    (123_456_789 * E18 // 1000, 1_481_481),     # 123,456.789 -> 1.481481 USDG (rounded down)
    (E18 // 12 + 1, 1),                         # just over 1/12 $MEMORIA -> the smallest unit
])
def test_the_payout_is_exact(otc, memoria, usdg_out):
    e = otc.escrow.functions
    assert e.quote(memoria).call() == usdg_out == memoria * 12_000_000 // 10 ** 24
    send(e.setWhitelist(otc.alice, memoria), otc.owner)
    before = (balance(otc.usdg, otc.alice), balance(otc.memoria, otc.alice),
              balance(otc.memoria, otc.owner), balance(otc.usdg, otc.escrow.address))
    receipt = send(e.sell(memoria), otc.alice)
    assert balance(otc.usdg, otc.alice) == before[0] + usdg_out
    assert balance(otc.memoria, otc.alice) == before[1] - memoria
    assert balance(otc.memoria, otc.owner) == before[2] + memoria  # (the treasury)
    assert balance(otc.usdg, otc.escrow.address) == before[3] - usdg_out
    (event,) = otc.escrow.events.Sold().process_receipt(receipt, errors=DISCARD)
    assert dict(event["args"]) == {"seller": otc.alice, "memoriaAmount": memoria,
                                   "usdgOut": usdg_out}
    assert e.sold(otc.alice).call() == memoria and e.totalSold().call() == memoria


def test_a_payout_that_rounds_to_zero_is_refused(otc):
    send(otc.escrow.functions.setWhitelist(otc.alice, MILLION), otc.owner)
    reverts(otc.escrow.functions.sell(E18 // 12), otc.alice, "PayoutTooSmall()")
    reverts(otc.escrow.functions.sell(0), otc.alice, "ZeroAmount()")


def test_the_memoria_goes_to_the_treasury_set(otc):
    e = otc.escrow.functions
    send(e.setTreasury(otc.treasury), otc.owner)
    send(e.setWhitelist(otc.alice, MILLION), otc.owner)
    send(e.sell(MILLION), otc.alice)
    assert balance(otc.memoria, otc.treasury) == MILLION
    reverts(e.setTreasury("0x" + "00" * 20), otc.owner, "ZeroAddress()")


def test_not_enough_usdg_in_escrow_is_refused(otc):
    e = otc.escrow.functions
    send(e.withdrawUSDG(595 * USDG, otc.owner), otc.owner)  # 5 USDG left
    send(e.setWhitelist(otc.alice, MILLION), otc.owner)
    reverts(e.sell(MILLION), otc.alice, "NotEnoughUSDG(uint256)")
    assert balance(otc.memoria, otc.alice) == 100 * MILLION  # (nothing moved)


# ---------- caps ----------

def test_not_whitelisted_wallets_cant_sell(otc):
    reverts(otc.escrow.functions.sell(MILLION), otc.alice, "OverAllocation(uint256)")


def test_each_wallet_sells_up_to_its_allocation(otc):
    e = otc.escrow.functions
    send(e.setWhitelist(otc.alice, 3 * MILLION), otc.owner)
    assert e.remaining(otc.alice).call() == 3 * MILLION
    send(e.sell(2 * MILLION), otc.alice)
    assert e.remaining(otc.alice).call() == MILLION
    reverts(e.sell(MILLION + 1), otc.alice, "OverAllocation(uint256)")
    send(e.sell(MILLION), otc.alice)
    reverts(e.sell(E18), otc.alice, "OverAllocation(uint256)")
    assert e.sold(otc.alice).call() == 3 * MILLION and e.remaining(otc.alice).call() == 0
    reverts(e.sell(MILLION), otc.bob, "OverAllocation(uint256)")  # (bob isn't whitelisted)


def test_the_allocation_is_a_total_and_can_be_raised_lowered_or_removed(otc):
    e = otc.escrow.functions
    send(e.setWhitelist(otc.alice, 2 * MILLION), otc.owner)
    send(e.sell(MILLION), otc.alice)
    send(e.setWhitelist(otc.alice, 5 * MILLION), otc.owner)  # raised: 4M left
    assert e.remaining(otc.alice).call() == 4 * MILLION
    send(e.setWhitelist(otc.alice, MILLION // 2), otc.owner)  # below what's sold: none left
    assert e.remaining(otc.alice).call() == 0
    reverts(e.sell(E18), otc.alice, "OverAllocation(uint256)")
    send(e.setWhitelist(otc.alice, 0), otc.owner)  # removed
    assert e.allocation(otc.alice).call() == 0


def test_the_50m_total_cap_holds_across_wallets(otc):
    e = otc.escrow.functions
    send(e.setWhitelistBatch([otc.alice, otc.bob, otc.carol],
                             [30_000_000 * E18, 30_000_000 * E18, 30_000_000 * E18]), otc.owner)
    send(e.sell(30_000_000 * E18), otc.alice)
    assert e.remaining(otc.bob).call() == 20_000_000 * E18  # (the total cap, not bob's 30M)
    reverts(e.sell(20_000_000 * E18 + 1), otc.bob, "OverTotalCap(uint256)")
    send(e.sell(20_000_000 * E18), otc.bob)
    assert e.totalSold().call() == 50_000_000 * E18
    reverts(e.sell(E18), otc.carol, "OverTotalCap(uint256)")
    assert balance(otc.usdg, otc.escrow.address) == 0  # 600 USDG paid out for 50M exactly
    assert balance(otc.usdg, otc.alice) == 360 * USDG and balance(otc.usdg, otc.bob) == 240 * USDG


def test_the_total_cap_can_change_but_never_below_whats_sold(otc):
    e = otc.escrow.functions
    send(e.setWhitelist(otc.alice, 10 * MILLION), otc.owner)
    send(e.sell(4 * MILLION), otc.alice)
    reverts(e.setTotalCap(3 * MILLION), otc.owner, "CapBelowSold(uint256)")
    send(e.setTotalCap(5 * MILLION), otc.owner)
    reverts(e.sell(MILLION + 1), otc.alice, "OverTotalCap(uint256)")
    send(e.sell(MILLION), otc.alice)


def test_a_batch_must_have_one_cap_per_wallet(otc):
    e = otc.escrow.functions
    reverts(e.setWhitelistBatch([otc.alice, otc.bob], [MILLION]), otc.owner, "LengthMismatch()")
    receipt = send(e.setWhitelistBatch([otc.alice, otc.bob], [MILLION, 2 * MILLION]), otc.owner)
    assert len(otc.escrow.events.WhitelistSet().process_receipt(receipt, errors=DISCARD)) == 2
    assert e.allocation(otc.bob).call() == 2 * MILLION


# ---------- pausing and the price ----------

def test_pause_stops_sales_and_unpause_starts_them(otc):
    e = otc.escrow.functions
    send(e.setWhitelist(otc.alice, MILLION), otc.owner)
    send(e.pause(), otc.owner)
    reverts(e.sell(MILLION), otc.alice, "EnforcedPause()")
    send(e.unpause(), otc.owner)
    send(e.sell(MILLION), otc.alice)
    assert e.sold(otc.alice).call() == MILLION


def test_the_price_changes_only_while_paused(otc):
    e = otc.escrow.functions
    reverts(e.setPrice(24_000_000), otc.owner, "ExpectedPause()")
    send(e.pause(), otc.owner)
    reverts(e.setPrice(0), otc.owner, "ZeroAmount()")
    send(e.setPrice(24_000_000), otc.owner)
    send(e.unpause(), otc.owner)
    send(e.setWhitelist(otc.alice, MILLION), otc.owner)
    send(e.sell(MILLION), otc.alice)
    assert balance(otc.usdg, otc.alice) == 24 * USDG


# ---------- the owner ----------

def test_the_owner_withdraws_usdg(otc):
    e = otc.escrow.functions
    receipt = send(e.withdrawUSDG(100 * USDG, otc.treasury), otc.owner)
    assert balance(otc.usdg, otc.treasury) == 100 * USDG
    assert balance(otc.usdg, otc.escrow.address) == 500 * USDG
    (event,) = otc.escrow.events.USDGWithdrawn().process_receipt(receipt, errors=DISCARD)
    assert event["args"]["amount"] == 100 * USDG
    with pytest.raises(Exception):  # (more than is there)
        send(e.withdrawUSDG(501 * USDG, otc.owner), otc.owner)
    reverts(e.withdrawUSDG(0, otc.owner), otc.owner, "ZeroAmount()")


@pytest.mark.parametrize("call", [
    lambda e, c: e.setWhitelist(c.alice, MILLION),
    lambda e, c: e.setWhitelistBatch([c.alice], [MILLION]),
    lambda e, c: e.setPrice(1),
    lambda e, c: e.setTreasury(c.alice),
    lambda e, c: e.setTotalCap(1),
    lambda e, c: e.pause(),
    lambda e, c: e.unpause(),
    lambda e, c: e.withdrawUSDG(1, c.alice),
])
def test_only_the_owner_can_manage_it(otc, call):
    reverts(call(otc.escrow.functions, otc), otc.alice, "OwnableUnauthorizedAccount(address)")
