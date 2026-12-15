"""Buying credits with USDC (Base) or USDG (Robinhood Chain) over x402 (x402pay.py),
against a fake facilitator.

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
import identity
import server
import x402pay

NETWORK = "eip155:84532"  # base-sepolia
ROBINHOOD = "eip155:4663"
PAY_TO = "0x" + "ab" * 20
USDC_BASE_SEPOLIA = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
USDG_ROBINHOOD = "0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168"


class FakeFacilitator:
    """Says yes to payments that match what was asked, and "settles" them with a made-up
    transaction. Memoria itself must stop a payment counting twice, so this one never does."""

    def __init__(self):
        self.verified, self.settled = [], []
        self.receipts = {}  # each settle transaction's receipt, as the chain would give it
        self.verify_ok = self.settle_ok = True
        self.networks = [NETWORK, ROBINHOOD]  # the networks this facilitator handles

    def get_supported(self):
        return SupportedResponse(kinds=[SupportedKind(x402_version=2, scheme="exact",
                                                      network=n) for n in self.networks])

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
        self.receipts[tx] = receipt(tx, requirements.asset, auth["from"], auth["nonce"],
                                    requirements.pay_to, int(requirements.amount))
        return SettleResponse(success=True, transaction=tx, network=requirements.network,
                              payer=auth["from"], amount=requirements.amount)


def topic(address):
    return "0x" + "0" * 24 + address.lower()[2:]


def receipt(tx, asset, payer, nonce, pay_to, amount, status="0x1"):
    """A settle transaction's receipt with the token's logs: EIP-3009's AuthorizationUsed
    (authorizer, nonce), then the Transfer from the payer to the pay-to address."""
    return {"transactionHash": tx, "status": status, "logs": [
        {"address": asset.lower(), "logIndex": "0x0",
         "topics": [x402pay.AUTHORIZATION_USED, topic(payer), nonce.lower()], "data": "0x"},
        {"address": asset.lower(), "logIndex": "0x1",
         "topics": [x402pay.TRANSFER, topic(payer), topic(pay_to)], "data": hex(amount)}]}


@pytest.fixture
def x402(store, devs, monkeypatch):
    """x402 on (test network, 0.15 USD a credit), with a fake facilitator. Billing stays off,
    so accounts get no starter credits and the numbers below are only what was bought."""
    monkeypatch.setenv("MEMORIA_X402", "on")
    monkeypatch.setenv("MEMORIA_X402_PAY_TO", PAY_TO)
    for name in ("MEMORIA_X402_NETWORKS", "MEMORIA_X402_USD_PER_CREDIT",
                 "MEMORIA_X402_FACILITATOR_URL", "MEMORIA_X402_FACILITATORS",
                 "MEMORIA_X402_FACILITATOR_KEYS"):
        monkeypatch.delenv(name, raising=False)
    fake = FakeFacilitator()
    monkeypatch.setattr(x402pay, "_facilitator", lambda url, key=None: fake)
    monkeypatch.setattr(x402pay, "_servers", {})

    async def chain_receipt(tx):  # (Robinhood Chain, as the fake facilitator settled it)
        return fake.receipts.get(tx)
    monkeypatch.setattr(x402pay, "_receipt", chain_receipt)
    monkeypatch.setattr(x402pay, "RECEIPT_WAIT_SECONDS", 1)
    return fake


def client():
    return TestClient(server.build_app(), base_url="https://memoria.example")


def ask(web, credits, key=None):
    headers = {"authorization": f"Bearer {key}"} if key else {}
    return web.post(f"/x402/credits?credits={credits}", headers=headers)


def sign(required_header: str, wallet, network=NETWORK) -> str:
    """The buyer's x402 client signs what the 402 answer asked for, on this network."""
    buyer = x402Client()
    buyer.set_spend_controls(False)  # (the client's own $1 cap: off, for the large purchases)
    buyer.register(network, ExactEvmClientScheme(wallet))
    payload = asyncio.run(buyer.create_payment_payload(
        decode_payment_required_header(required_header)))
    return encode_payment_signature_header(payload)


def pay(web, credits, wallet, key=None, network=NETWORK):
    """Ask, sign, pay. Returns (answer, the payment header, so it can be sent again)."""
    required = ask(web, credits, key)
    assert required.status_code == 402
    payment = sign(required.headers["payment-required"], wallet, network)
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
    assert accept["amount"] == "750000"  # 5 credits x 0.15 USD = 0.75 USDC (6 decimals)
    assert accept["asset"] == USDC_BASE_SEPOLIA and accept["payTo"] == PAY_TO
    assert decode_payment_required_header(r.headers["payment-required"]).accepts[0].amount == \
        "750000"
    assert x402.settled == [] and db.query("SELECT * FROM x402_payments") == []


def test_the_price_follows_the_setting(x402, monkeypatch):
    monkeypatch.setenv("MEMORIA_X402_USD_PER_CREDIT", "0.25")
    assert ask(client(), 4).json()["accepts"][0]["amount"] == "1000000"  # 1 USDC


@pytest.mark.parametrize("credits", ["0", "000", "abc", "", "1.5", "-3", "%2B5", "1e3", "1_000",
                                     "%205", "10.0"])
def test_credits_must_be_a_whole_number_from_1(x402, credits):
    r = client().post(f"/x402/credits?credits={credits}")
    assert r.status_code == 400 and "whole number from 1 up" in r.json()["message"]


@pytest.mark.parametrize("credits", [1001, 50_000, 10 ** 12])
def test_there_is_no_1000_credit_maximum(x402, credits):
    r = ask(client(), credits)
    assert r.status_code == 402
    assert r.json()["accepts"][0]["amount"] == str(credits * 150_000)  # 0.15 USD = 150,000 units


def test_very_large_amounts_are_priced_exactly(x402, monkeypatch):
    # Whole-number maths: no rounding and no overflow, even past 28 digits (where ordinary
    # decimal maths would start rounding) and with an awkward price.
    monkeypatch.setenv("MEMORIA_X402_USD_PER_CREDIT", "0.123457")
    credits = 4_000_000_000_000_000_000  # 4 x 10^18 credits: 8 x 10^18 actions (just fits)
    r = ask(client(), credits)
    assert r.status_code == 402, r.text
    assert r.json()["accepts"][0]["amount"] == str(credits * 123_457)
    assert r.json()["accepts"][0]["amount"] == "493828000000000000000000"


def test_a_very_large_purchase_is_paid_and_credited_exactly(x402, devs):
    credits = 123_456_789_012_345  # about 18.5 trillion dollars at 0.15 each
    r, _ = pay(client(), credits, Account.create(), key=devs["acme/trader"])
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["credits"] == credits and data["actions_added"] == credits * 2
    assert data["amount"] == "18518518351851.75"  # exact, not 1.851851835185175e13
    assert actions("acme") == credits * 2
    (paid,) = billing.payments_of("acme")
    assert paid["amount"] == "18518518351851.75" and paid["credits"] == credits


@pytest.mark.parametrize("credits", [str(5 * 10 ** 18), str(10 ** 80), "9" * 5000])
def test_more_than_can_be_paid_or_held_is_refused_before_any_payment(x402, credits):
    r = client().post(f"/x402/credits?credits={credits}")
    assert r.status_code == 400
    assert "Buy fewer credits" in r.json()["message"] or "too large" in r.json()["message"]
    assert x402.verified == [] and db.query("SELECT * FROM x402_payments") == []


def test_a_purchase_that_would_overflow_the_balance_is_refused_before_paying(x402, devs):
    db.execute("INSERT INTO billing (account, actions, updated_at) VALUES ('acme', ?, 'now')",
               (x402pay.SQLITE_MAX - 10,))
    r, _ = pay(client(), 6, Account.create(), key=devs["acme/trader"])  # 12 more: too many
    assert r.status_code == 400 and "more actions than this account can hold" in r.json()["message"]
    assert x402.settled == [] and actions("acme") == x402pay.SQLITE_MAX - 10
    r, _ = pay(client(), 5, Account.create(), key=devs["acme/trader"])  # 10 more: just fits
    assert r.status_code == 200 and actions("acme") == x402pay.SQLITE_MAX


def test_a_price_with_more_decimals_than_the_token_falls_back_to_the_default(x402, monkeypatch):
    monkeypatch.setenv("MEMORIA_X402_USD_PER_CREDIT", "0.0000001")
    assert ask(client(), 5).json()["accepts"][0]["amount"] == "750000"  # 0.15 each


def test_config_shows_it_is_on_the_network_price_and_pay_to(x402):
    r = client().get("/x402/config")
    assert r.status_code == 200
    data = r.json()
    assert data["x402"] is True and data["usd_per_credit"] == "0.15"
    assert data["networks"] == [{"network": "base-sepolia", "network_id": NETWORK,
                                 "token": "USDC", "token_address": USDC_BASE_SEPOLIA,
                                 "facilitator": "https://x402.org/facilitator"}]
    assert data["pay_to"] == PAY_TO


# ---------- paying ----------

def test_credits_are_added_once_to_the_keys_account(x402, devs):
    web = client()
    r, _ = pay(web, 5, Account.create(), key=devs["acme/trader"])
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["account"] == "acme" and data["credits"] == 5 and data["actions_added"] == 10
    assert data["token"] == "USDC" and data["amount"] == "0.75"
    assert data["network"] == "base-sepolia" and data["transaction"] == x402.settled[0]
    assert "api_key" not in data  # it already has one
    assert decode_payment_response_header(r.headers["payment-response"]).success
    assert actions("acme") == 10 and len(x402.settled) == 1
    # In the payments history, like $MEMORIA payments (and public when the account says so).
    (paid,) = billing.payments_of("acme")
    assert paid["paid_with"] == "USDC (x402)" and paid["amount"] == "0.75"
    assert paid["network"] == "base-sepolia" and paid["token"] == "USDC"
    assert paid["credits"] == 5 and paid["actions"] == 10 and paid["tx_hash"] == x402.settled[0]
    assert paid["explorer"] == f"https://sepolia.basescan.org/tx/{x402.settled[0]}"
    billing.set_public_purchases("acme", True)
    (public,) = web.get("/purchases/acme").json()["purchases"]
    assert public["paid_with"] == "USDC (x402)" and public["amount"] == "0.75"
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


# ---------- USDG on Robinhood Chain, next to USDC on Base ----------

@pytest.fixture
def both(x402, monkeypatch):
    monkeypatch.setenv("MEMORIA_X402_NETWORKS", "base-sepolia, robinhood")
    return x402


def test_every_402_lists_usdc_on_base_and_usdg_on_robinhood_to_the_same_address(both):
    r = ask(client(), 5)
    assert r.status_code == 402
    accepts = {a["network"]: a for a in r.json()["accepts"]}
    assert set(accepts) == {NETWORK, ROBINHOOD}
    assert accepts[NETWORK]["asset"] == USDC_BASE_SEPOLIA
    assert accepts[ROBINHOOD]["asset"] == USDG_ROBINHOOD
    assert accepts[ROBINHOOD]["extra"]["name"] == "Global Dollar"  # (USDG's EIP-712 name)
    for option in accepts.values():
        assert option["scheme"] == "exact" and option["payTo"] == PAY_TO
        assert option["amount"] == "750000"  # 0.75 in both (6 decimals each)
    header = decode_payment_required_header(r.headers["payment-required"])
    assert {a.network for a in header.accepts} == {NETWORK, ROBINHOOD}
    assert [n["token"] for n in client().get("/x402/config").json()["networks"]] ==         ["USDC", "USDG"]


def test_a_usdg_payment_on_robinhood_adds_credits_and_records_network_and_token(both, devs):
    r, _ = pay(client(), 5, Account.create(), key=devs["acme/trader"], network=ROBINHOOD)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["network"] == "robinhood" and data["token"] == "USDG"
    assert data["amount"] == "0.75" and data["actions_added"] == 10
    assert data["explorer"] == f"{billing.EXPLORER_URL}/tx/{data['transaction']}"
    assert actions("acme") == 10
    (row,) = db.query("SELECT network, token, token_address, amount FROM x402_payments")
    assert tuple(row) == ("robinhood", "USDG", USDG_ROBINHOOD.lower(), "750000")
    (paid,) = billing.payments_of("acme")
    assert paid["paid_with"] == "USDG (x402)" and paid["network"] == "robinhood"


def test_the_same_wallet_paying_on_both_chains_tops_up_one_account(both):
    wallet = Account.create()
    web = client()
    on_base = pay(web, 10, wallet, network=NETWORK)[0].json()
    on_robinhood, _ = pay(web, 4, wallet, network=ROBINHOOD)
    assert on_robinhood.status_code == 200, on_robinhood.text
    data = on_robinhood.json()
    assert data["account"] == on_base["account"] and "api_key" not in data
    assert "api_key" in on_base  # the key came once, with the first payment
    assert actions(on_base["account"]) == 28
    assert len(accounts.keys_of(on_base["account"])) == 1
    history = {p["network"]: p for p in billing.payments_of(on_base["account"])}
    assert history["base-sepolia"]["token"] == "USDC" and history["base-sepolia"]["credits"] == 10
    assert history["robinhood"]["token"] == "USDG" and history["robinhood"]["credits"] == 4


def test_a_network_the_facilitator_doesnt_handle_is_left_out_with_a_warning(both, capsys,
                                                                             monkeypatch):
    monkeypatch.setattr(x402pay, "_warned", set())
    both.networks = [NETWORK]  # no Robinhood Chain here
    web = client()
    r = ask(web, 5)
    assert r.status_code == 402
    assert [a["network"] for a in r.json()["accepts"]] == [NETWORK]  # Base keeps working
    assert "doesn't take payments on robinhood" in capsys.readouterr().err
    assert pay(web, 5, Account.create(), network=NETWORK)[0].status_code == 200


def test_unknown_network_names_are_left_out_and_the_default_is_base_sepolia(x402, monkeypatch):
    monkeypatch.setenv("MEMORIA_X402_NETWORKS", "mars, eip155:4663")
    assert x402pay.settings()["networks"] == ["robinhood"]
    monkeypatch.setenv("MEMORIA_X402_NETWORKS", "nowhere")
    assert x402pay.settings()["networks"] == ["base-sepolia"]


def test_config_lists_only_the_networks_the_facilitator_takes_like_the_402(both):
    both.networks = [ROBINHOOD]  # this facilitator takes Robinhood Chain, not Base
    web = client()
    listed = [n["network_id"] for n in web.get("/x402/config").json()["networks"]]
    offered = [a["network"] for a in ask(web, 5).json()["accepts"]]
    assert listed == offered == [ROBINHOOD]
    both.networks = [NETWORK, ROBINHOOD]
    x402pay._servers.clear()  # (a new setup asks the facilitator again)
    assert [n["network"] for n in web.get("/x402/config").json()["networks"]] ==         ["base-sepolia", "robinhood"]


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


# ---------- when something fails after the payment was settled ----------

def test_a_failure_after_settling_keeps_the_payment_for_crediting_by_hand(x402, devs,
                                                                           monkeypatch):
    def broken(*args):
        raise RuntimeError("disk full")
    working = x402pay._add_credits
    monkeypatch.setattr(x402pay, "_add_credits", broken)
    r, payment = pay(client(), 5, Account.create(), key=devs["acme/trader"])
    assert r.status_code == 502  # a clear answer, never a bare 500
    data = r.json()
    assert data["transaction"] == x402.settled[0]
    assert "credited" not in data and "by hand" in data["message"]
    (row,) = db.query("SELECT payment_key, status, tx_hash FROM x402_payments")
    assert row["status"] == "unsettled" and row["tx_hash"] == x402.settled[0]
    assert row["payment_key"].startswith(data["payment_reference"])
    assert data["payment_reference"] in data["message"]
    assert actions("acme") == 0
    # The same payment can't be used again (it was paid once).
    monkeypatch.setattr(x402pay, "_add_credits", working)
    again = client().post("/x402/credits?credits=5", headers={
        "payment-signature": payment, "authorization": f"Bearer {devs['acme/trader']}"})
    assert again.status_code == 409 and len(x402.settled) == 1


def test_a_failure_making_the_new_account_leaves_no_half_made_account(x402, monkeypatch):
    def broken(*args):
        raise identity.IdentityError("can't write the key file")
    monkeypatch.setattr(identity, "register_agent", broken)
    r, _ = pay(client(), 5, Account.create())
    assert r.status_code == 502 and "payment_reference" in r.json()
    assert db.query("SELECT * FROM accounts WHERE id LIKE 'x402-%'") == []
    assert db.query("SELECT status FROM x402_payments")[0]["status"] == "unsettled"


def test_the_account_its_key_and_the_wallet_link_are_made_all_together(x402):
    # A database failure on the last of the three (the wallet link) undoes the other two.
    db.execute("CREATE TRIGGER no_wallets BEFORE INSERT ON wallets "
               "BEGIN SELECT RAISE(ABORT, 'no wallets today'); END")
    r, _ = pay(client(), 5, Account.create())
    assert r.status_code == 502
    assert db.query("SELECT * FROM accounts WHERE id LIKE 'x402-%'") == []
    assert db.query("SELECT * FROM api_keys WHERE account LIKE 'x402-%'") == []
    assert db.query("SELECT * FROM wallets") == []
    db.execute("DROP TRIGGER no_wallets")
    # With the database working again, the same wallet's next payment makes it whole.
    r, _ = pay(client(), 5, Account.create())
    assert r.status_code == 200 and r.json()["api_key"].startswith("mem_")


def test_a_failure_after_the_credits_were_added_says_so(x402, devs, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("balance unavailable")
    monkeypatch.setattr(billing, "balance", broken)
    r, _ = pay(client(), 5, Account.create(), key=devs["acme/trader"])
    assert r.status_code == 502 and "were added" in r.json()["message"]
    assert db.query("SELECT status FROM x402_payments")[0]["status"] == "settled"
    assert actions("acme") == 10  # added once, not taken away or added again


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


def test_on_without_memoria_secret_key_stays_off_with_a_clear_message(x402, monkeypatch,
                                                                       capsys):
    monkeypatch.setattr(x402pay, "_warned", set())
    monkeypatch.delenv("MEMORIA_SECRET_KEY")
    web = client()
    assert ask(web, 5).status_code == 404
    data = web.get("/x402/config").json()
    assert data["x402"] is False and data["networks"] == []
    log = capsys.readouterr().err
    assert "MEMORIA_X402 is on, but MEMORIA_SECRET_KEY is missing" in log
    assert "x402 stays OFF" in log
    assert x402.verified == [] and x402.settled == []
    monkeypatch.setenv("MEMORIA_SECRET_KEY", "not a real secret")  # not a valid one either
    assert ask(web, 5).status_code == 404


def test_on_without_a_valid_pay_to_address_stays_off(x402, monkeypatch):
    monkeypatch.setenv("MEMORIA_X402_PAY_TO", "not-an-address")
    assert ask(client(), 5).status_code == 404
    assert client().get("/x402/config").json()["x402"] is False


def test_memoria_billing_is_unchanged_by_x402(x402, devs):
    # The $MEMORIA config and payments history look exactly as before.
    assert "x402" not in client().get("/billing/config").json()
    assert billing.payments_of("acme") == []
