"""practice_payment.py, the agent-side $MEMORIA payment that CI rehearses on Stuntman's
practice RPC: it must pay exactly what Memoria's claim_payment counts, and fail loudly
when a payment would go wrong. A fake chain stands in for the RPC here."""
import json

import pytest

import billing
import tokenprice
import practice_payment as pp

PAYER = "0x" + "ab" * 20
OTHER = "0x" + "cd" * 20


class FakeChain:
    """Just enough of an RPC with one ERC-20 ($MEMORIA) to rehearse a payment."""

    def __init__(self, held=50_000, chain=pp.CHAIN_ID):
        self.chain = chain
        self.balances = {PAYER: held * 10 ** pp.DECIMALS}
        self.receipts = {}
        self.fail = False  # the transfer reverts
        self.send_to = None  # a broken token that pays someone else

    def __call__(self, url, method, params):
        if method == "eth_chainId":
            return hex(self.chain)
        if method == "eth_accounts":
            return [PAYER]
        if method == "eth_call":
            assert params[0]["to"] == pp.TOKEN_ADDRESS and params[0]["data"][:10] == pp.BALANCE_OF
            return hex(self.balances.get("0x" + params[0]["data"][-40:], 0))
        if method == "eth_sendTransaction":
            tx = params[0]
            assert tx["to"] == pp.TOKEN_ADDRESS and tx["data"][:10] == pp.TRANSFER
            to = "0x" + tx["data"][10:74][-40:]
            amount = int(tx["data"][74:], 16)
            to = self.send_to or to
            tx_hash = "0x" + f"{len(self.receipts) + 1:064x}"
            if self.fail:
                self.receipts[tx_hash] = {"status": "0x0", "logs": []}
                return tx_hash
            self.balances[tx["from"]] -= amount
            self.balances[to] = self.balances.get(to, 0) + amount
            self.receipts[tx_hash] = {"status": "0x1", "logs": [{
                "address": pp.TOKEN_ADDRESS, "logIndex": "0x0", "data": hex(amount),
                "topics": [pp.TRANSFER_TOPIC, "0x" + tx["from"][2:].rjust(64, "0"),
                           "0x" + to[2:].rjust(64, "0")]}]}
            return tx_hash
        if method == "eth_getTransactionReceipt":
            return self.receipts.get(params[0])
        raise AssertionError(method)


@pytest.fixture
def chain(monkeypatch):
    fake = FakeChain()
    monkeypatch.setattr(pp, "rpc", fake)
    return fake


def test_same_token_treasury_chain_and_price_as_billing():
    assert pp.TOKEN_ADDRESS == billing.TOKEN_ADDRESS.lower()
    assert pp.TREASURY_ADDRESS == billing.TREASURY_ADDRESS.lower()
    assert pp.CHAIN_ID == billing.CHAIN_ID
    assert pp.DECIMALS == billing.DECIMALS
    assert pp.TRANSFER_TOPIC == billing.TRANSFER_TOPIC
    assert pp.TOKENS_PER_CREDIT == tokenprice.settings()["tokens_per_credit"]


def test_a_payment_is_counted_in_full(chain, tmp_path):
    ok = tmp_path / "ok.json"
    assert pp.main(["--credits", "2", "--rpc", "http://fake", "--ok-file", str(ok)]) == 0
    done = json.loads(ok.read_text())
    assert done["credits"] == 2 and done["tokens"] == "17200"
    receipt = chain.receipts[done["tx_hash"]]
    # Memoria's own reading of the receipt agrees.
    mine = [t for t in billing._transfers(receipt) if t["token"] == pp.TOKEN_ADDRESS
            and t["to"] == pp.TREASURY_ADDRESS and t["from"] == PAYER]
    assert sum(t["amount"] for t in mine) == 2 * pp.UNIT
    assert chain.balances[pp.TREASURY_ADDRESS] == 2 * pp.UNIT


@pytest.mark.parametrize("break_it,message", [
    (lambda c: setattr(c, "chain", 1), "not Robinhood Chain"),
    (lambda c: c.balances.update({PAYER: 5 * 10 ** pp.DECIMALS}), "less than"),
    (lambda c: setattr(c, "fail", True), "status 0"),
    (lambda c: setattr(c, "send_to", OTHER), "would count 0"),
])
def test_a_payment_that_would_go_wrong_fails(chain, tmp_path, capsys, break_it, message):
    break_it(chain)
    ok = tmp_path / "ok.json"
    assert pp.main(["--credits", "2", "--rpc", "http://fake", "--ok-file", str(ok)]) == 1
    assert message in capsys.readouterr().err
    assert not ok.exists()


def test_receipts_are_read_like_billing():
    amount = 3 * pp.UNIT
    log = {"address": pp.TOKEN_ADDRESS.upper().replace("0X", "0x"), "logIndex": "0x1",
           "data": hex(amount), "topics": [pp.TRANSFER_TOPIC, "0x" + PAYER[2:].rjust(64, "0"),
                                           "0x" + pp.TREASURY_ADDRESS[2:].rjust(64, "0")]}
    other_token = {**log, "address": OTHER}
    approval = {**log, "topics": ["0x" + "8c" * 32] + log["topics"][1:]}
    receipt = {"status": "0x1", "logs": [log, other_token, approval]}
    assert pp.counted(receipt, PAYER) == amount
    pp.check_receipt(receipt, PAYER, amount)
    with pytest.raises(pp.PaymentError):
        pp.check_receipt(receipt, PAYER, amount + 1)
