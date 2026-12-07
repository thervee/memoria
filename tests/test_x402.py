"""Buying credits with USDC over x402 (x402pay.py), against a fake facilitator.

The buyer's side is the official x402 client, signing with a wallet made up at random for
each test (a throwaway test key that never holds anything). Nothing here touches a chain.
"""
import asyncio
import hashlib

import pytest
from eth_account import Account
from starlette.testclient import TestClient
from x402 import x402Client
from x402.http.utils import (decode_payment_required_header, decode_payment_response_header,
                             encode_payment_signature_header)
from x402.mechanisms.evm.exact import ExactEvmClientScheme
from x402.schemas import SettleResponse, SupportedKind, SupportedResponse, VerifyResponse

import accounts
import billing
import db
import server
import x402pay

NETWORK = "eip155:84532"  # base-sepolia
PAY_TO = "0x" + "ab" * 20
USDC_BASE_SEPOLIA = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"


class FakeFacilitator:
    """Says yes to payments that match what was asked, and "settles" them with a made-up
    transaction. Memoria itself must stop a payment counting twice, so this one never does."""

    def __init__(self):
        self.verified, self.settled = [], []
        self.verify_ok = self.settle_ok = True

    def get_supported(self):
        return SupportedResponse(kinds=[SupportedKind(x402_version=2, scheme="exact",
                                                      network=NETWORK)])

    async def verify(self, payload, requirements):
        auth = payload.payload["authorization"]
        ok = (self.verify_ok and auth["to"].lower() == requirements.pay_to.lower()
              and int(auth["value"]) == int(requirements.amount))
        self.verified.append(auth["nonce"])
        return VerifyResponse(is_valid=ok, invalid_reason=None if ok else "invalid_signature",
                              payer=auth["from"])

    async def settle(self, payload, requirements):
        auth = payload.payload["authorization"]
        if not self.settle_ok:
            return SettleResponse(success=False, error_reason="insufficient_funds",
                                  transaction="", network=requirements.network)
        tx = "0x" + hashlib.sha256(auth["nonce"].encode()).hexdigest()
        self.settled.append(tx)
        return SettleResponse(success=True, transaction=tx, network=requirements.network,
                              payer=auth["from"], amount=requirements.amount)


@pytest.fixture
def x402(store, devs, monkeypatch):
    """x402 on (test network, 0.01 USD a credit), with a fake facilitator. Billing stays off,
    so accounts get no starter credits and the numbers below are only what was bought."""
    monkeypatch.setenv("MEMORIA_X402", "on")
    monkeypatch.setenv("MEMORIA_X402_PAY_TO", PAY_TO)
    for name in ("MEMORIA_X402_NETWORK", "MEMORIA_X402_USD_PER_CREDIT",
                 "MEMORIA_X402_FACILITATOR_URL"):
        monkeypatch.delenv(name, raising=False)
    fake = FakeFacilitator()
    monkeypatch.setattr(x402pay, "_facilitator", lambda url: fake)
    monkeypatch.setattr(x402pay, "_servers", {})
    return fake


def client():
    return TestClient(server.build_app(), base_url="https://memoria.example")


def ask(web, credits, key=None):
    headers = {"authorization": f"Bearer {key}"} if key else {}
    return web.post(f"/x402/credits?credits={credits}", headers=headers)


def sign(required_header: str, wallet) -> str:
    """The buyer's x402 client signs what the 402 answer asked for."""
    buyer = x402Client()
    buyer.register(NETWORK, ExactEvmClientScheme(wallet))
    payload = asyncio.run(buyer.create_payment_payload(
        decode_payment_required_header(required_header)))
    return encode_payment_signature_header(payload)


def pay(web, credits, wallet, key=None):
    """Ask, sign, pay. Returns (answer, the payment header, so it can be sent again)."""
    required = ask(web, credits, key)
    assert required.status_code == 402
    payment = sign(required.headers["payment-required"], wallet)
    headers = {"payment-signature": payment, **({"authorization": f"Bearer {key}"} if key else {})}
    return web.post(f"/x402/credits?credits={credits}", headers=headers), payment


def actions(account) -> int:
    rows = db.query("SELECT actions FROM billing WHERE account = ?", (account,))
    return rows[0][0] if rows else 0


# ---------- the price ----------

def test_no_payment_answers_402_with_the_x402_price(x402):
    r = ask(client(), 5)
    assert r.status_code == 402
    body = r.json()
    assert body["x402Version"] == 2
    (accept,) = body["accepts"]
    assert accept["scheme"] == "exact" and accept["network"] == NETWORK
    assert accept["amount"] == "50000"  # 5 credits x 0.01 USD = 0.05 USDC (6 decimals)
    assert accept["asset"] == USDC_BASE_SEPOLIA and accept["payTo"] == PAY_TO
    assert decode_payment_required_header(r.headers["payment-required"]).accepts[0].amount == \
        "50000"
    assert x402.settled == [] and db.query("SELECT * FROM x402_payments") == []


def test_the_price_follows_the_setting(x402, monkeypatch):
    monkeypatch.setenv("MEMORIA_X402_USD_PER_CREDIT", "0.25")
    assert ask(client(), 4).json()["accepts"][0]["amount"] == "1000000"  # 1 USDC


@pytest.mark.parametrize("credits", ["0", "1001", "abc", ""])
def test_credits_must_be_1_to_1000(x402, credits):
    r = client().post(f"/x402/credits?credits={credits}")
    assert r.status_code == 400 and "from 1 to 1000" in r.json()["message"]


def test_config_shows_it_is_on_the_network_price_and_pay_to(x402):
    r = client().get("/x402/config")
    assert r.status_code == 200
    data = r.json()
    assert data["x402"] is True and data["network"] == "base-sepolia"
    assert data["network_id"] == NETWORK and data["usd_per_credit"] == "0.01"
    assert data["pay_to"] == PAY_TO and data["asset"] == "USDC"


# ---------- paying ----------

def test_credits_are_added_once_to_the_keys_account(x402, devs):
    web = client()
    r, _ = pay(web, 5, Account.create(), key=devs["acme/trader"])
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["account"] == "acme" and data["credits"] == 5 and data["actions_added"] == 10
    assert data["usdc"] == "0.05" and data["transaction"] == x402.settled[0]
    assert "api_key" not in data  # it already has one
    assert decode_payment_response_header(r.headers["payment-response"]).success
    assert actions("acme") == 10 and len(x402.settled) == 1
    # In the payments history, like $MEMORIA payments (and public when the account says so).
    (paid,) = billing.payments_of("acme")
    assert paid["paid_with"] == "USDC (x402)" and paid["usdc"] == "0.05"
    assert paid["credits"] == 5 and paid["actions"] == 10 and paid["tx_hash"] == x402.settled[0]
    assert paid["explorer"] == f"https://sepolia.basescan.org/tx/{x402.settled[0]}"
    billing.set_public_purchases("acme", True)
    (public,) = web.get("/purchases/acme").json()["purchases"]
    assert public["paid_with"] == "USDC (x402)" and public["usdc"] == "0.05"
    assert "wallet" not in public


def test_a_replayed_payment_is_refused(x402, devs):
    web = client()
    first, payment = pay(web, 5, Account.create(), key=devs["acme/trader"])
    assert first.status_code == 200
    again = web.post("/x402/credits?credits=5", headers={
        "payment-signature": payment, "authorization": f"Bearer {devs['acme/trader']}"})
    assert again.status_code == 409 and "already used" in again.json()["message"]
    assert actions("acme") == 10 and len(x402.settled) == 1  # never settled twice
    # ...and without the key, it can't make an account either.
    assert web.post("/x402/credits?credits=5",
                    headers={"payment-signature": payment}).status_code == 409
    assert len(billing.payments_of("acme")) == 1


def test_the_same_payment_twice_at_the_same_moment_counts_once(x402, devs):
    web = client()
    required = ask(web, 3, devs["acme/trader"])
    payment = sign(required.headers["payment-required"], Account.create())
    account = ("acme", "trader")

    async def both():
        return await asyncio.gather(*[x402pay.buy(3, payment, *account, "https://m/x")
                                      for _ in range(2)])
    statuses = sorted(status for status, _, _ in asyncio.run(both()))
    assert statuses == [200, 409]
    assert actions("acme") == 6 and len(x402.settled) == 1


def test_a_new_wallet_gets_an_account_and_its_key_once(x402):
    wallet = Account.create()
    r, _ = pay(client(), 10, wallet)
    assert r.status_code == 200, r.text
    data = r.json()
    account = data["account"]
    assert account == "x402-" + wallet.address.lower()[2:10]
    assert data["agent"] == "main" and data["actions_added"] == 20
    assert data["api_key"].startswith("mem_") and "shown only once" in data["message"]
    assert accounts.check_key(data["api_key"]) == (account, "main")  # the key works
    assert billing.wallets_of(account) == [wallet.address.lower()]
    assert actions(account) == 20


def test_the_same_wallet_tops_up_the_same_account_with_no_new_key(x402):
    wallet = Account.create()
    web = client()
    first = pay(web, 10, wallet)[0].json()
    second, _ = pay(web, 3, wallet)
    assert second.status_code == 200
    data = second.json()
    assert data["account"] == first["account"] and "api_key" not in data
    assert actions(first["account"]) == 26
    assert len(accounts.keys_of(first["account"])) == 1  # still just the one key
    assert len(billing.payments_of(first["account"])) == 2
    assert len([a for a in accounts.list_accounts() if a["id"].startswith("x402-")]) == 1


def test_a_wallet_already_linked_to_an_account_tops_that_account_up(x402, devs):
    wallet = Account.create()
    db.execute("INSERT INTO wallets (address, account, agent, linked_at) VALUES (?, ?, ?, ?)",
               (wallet.address.lower(), "globex", "analyst", "2026-12-01T00:00:00+00:00"))
    r, _ = pay(client(), 2, wallet)
    assert r.json()["account"] == "globex" and "api_key" not in r.json()
    assert actions("globex") == 4


# ---------- failed or unsettled payments add nothing ----------

def test_a_refused_payment_adds_nothing(x402, devs):
    x402.verify_ok = False
    r, _ = pay(client(), 5, Account.create(), key=devs["acme/trader"])
    assert r.status_code == 402 and "refused" in r.json()["error"]
    assert actions("acme") == 0 and x402.settled == []
    assert db.query("SELECT * FROM x402_payments") == []


def test_an_unsettled_payment_adds_nothing_and_no_account(x402):
    x402.settle_ok = False
    r, payment = pay(client(), 5, Account.create())
    assert r.status_code == 402 and "couldn't be settled" in r.json()["error"]
    assert [a for a in accounts.list_accounts() if a["id"].startswith("x402-")] == []
    assert db.query("SELECT * FROM x402_payments") == []  # not used up: it may be tried again
    x402.settle_ok = True
    again = client().post("/x402/credits?credits=5", headers={"payment-signature": payment})
    assert again.status_code == 200 and again.json()["actions_added"] == 10


def test_a_payment_for_another_price_is_refused(x402, devs):
    web = client()
    payment = sign(ask(web, 5).headers["payment-required"], Account.create())
    r = web.post("/x402/credits?credits=50", headers={"payment-signature": payment})
    assert r.status_code == 402 and "doesn't match" in r.json()["error"]
    assert x402.verified == [] and x402.settled == []


def test_a_wrong_api_key_is_refused_before_any_payment(x402):
    r = ask(client(), 5, key="mem_nope_nope")
    assert r.status_code == 401 and x402.settled == []


def test_unreadable_payments_are_refused(x402):
    r = client().post("/x402/credits?credits=5", headers={"payment-signature": "not base64!"})
    assert r.status_code == 402 and "couldn't be read" in r.json()["error"]


# ---------- off ----------

def test_everything_is_off_when_memoria_x402_is_off(x402, monkeypatch):
    monkeypatch.delenv("MEMORIA_X402")
    web = client()
    r = ask(web, 5)
    assert r.status_code == 404 and "off" in r.json()["message"]
    assert web.post("/x402/credits?credits=5",
                    headers={"payment-signature": "anything"}).status_code == 404
    data = web.get("/x402/config").json()
    assert data["x402"] is False and data["pay_to"] is None
    assert x402.verified == [] and x402.settled == []


def test_on_without_a_valid_pay_to_address_stays_off(x402, monkeypatch):
    monkeypatch.setenv("MEMORIA_X402_PAY_TO", "not-an-address")
    assert ask(client(), 5).status_code == 404
    assert client().get("/x402/config").json()["x402"] is False


def test_memoria_billing_is_unchanged_by_x402(x402, devs):
    # The $MEMORIA config and payments history look exactly as before.
    assert "x402" not in client().get("/billing/config").json()
    assert billing.payments_of("acme") == []
