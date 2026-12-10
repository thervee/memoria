"""The /otc endpoints (otc.py): the pool stats read from the escrow, approval requests signed
by the asking wallet, and the owner-only list. The escrow runs on a local test chain
(py-evm); every wallet is a throwaway made for the test."""
import time

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct
from starlette.testclient import TestClient

import limits
import otc
import server
from test_otc_escrow import MILLION, USDG, otc as escrow_chain, send  # noqa: F401

SITE = {"origin": "https://www.memoriaagent.site"}


@pytest.fixture
def live(store, escrow_chain, monkeypatch):
    """The server pointed at the local escrow, with the owner moved to a wallet we can sign
    with."""
    c = escrow_chain
    owner = Account.create()
    send(c.escrow.functions.transferOwnership(owner.address), c.owner)
    c.signing_owner = owner

    def rpc_call(method, params):
        assert method == "eth_call"
        call = {**params[0], "to": c.w3.to_checksum_address(params[0]["to"])}
        return "0x" + bytes(c.w3.eth.call(call)).hex()
    monkeypatch.setattr(otc, "_rpc_call", rpc_call)
    monkeypatch.setattr(otc, "_stats_cache", {})
    monkeypatch.setenv("MEMORIA_OTC_CONTRACT", c.escrow.address)
    limits.otc_per_ip.reset()
    c.web = TestClient(server.build_app())
    return c


def signed(wallet, message):
    return "0x" + wallet.sign_message(encode_defunct(text=message)).signature.hex() \
        .removeprefix("0x")


def ask(c, who, amount=5_000_000, signed_at=None, signer=None, **override):
    t = int(time.time()) if signed_at is None else signed_at
    message = otc.request_message(who.address, amount, c.escrow.address, t)
    body = {"wallet": who.address, "amount": str(amount), "signed_at": t,
            "signature": signed(signer or who, message), **override}
    return c.web.post("/otc/requests", json=body, headers=SITE)


def admin(c, wallet, signed_at=None):
    t = int(time.time()) if signed_at is None else signed_at
    body = {"wallet": wallet.address, "signed_at": t,
            "signature": signed(wallet, otc.admin_message(wallet.address, c.escrow.address, t))}
    return c.web.post("/otc/admin/requests", json=body, headers=SITE)


# ---------- config and stats ----------

def test_not_open_until_the_contract_is_set(store, monkeypatch):
    monkeypatch.delenv("MEMORIA_OTC_CONTRACT", raising=False)
    web = TestClient(server.build_app())
    got = web.get("/otc/config").json()
    assert got["open"] is False and got["stats"] is None and got["chain_id"] == 4663
    assert got["memoria_token"] == "0xc84b411cae3b86eec20e9699256be7c43b17bd35"
    assert got["usdg_token"] == "0x5fc5360d0400a0fd4f2af552add042d716f1d168"
    assert web.post("/otc/requests", json={}).status_code == 404


def test_the_pool_stats_come_from_the_chain(live):
    c = live
    got = c.web.get("/otc/config", headers=SITE)
    assert got.headers["access-control-allow-origin"] == SITE["origin"]
    s = got.json()["stats"]
    assert s["usdg_in_escrow"] == str(600 * USDG) and s["total_sold"] == "0"
    assert s["total_cap"] == str(50 * MILLION) and s["usdg_per_million_memoria"] == "12000000"
    assert s["paused"] is False and s["owner"] == c.signing_owner.address.lower()
    assert s["usdg_token"] == c.usdg.address.lower()
    assert s["memoria_token"] == c.memoria.address.lower()


# ---------- requests ----------

def test_a_wallet_asks_to_be_whitelisted(live):
    c = live
    wallet = Account.create()
    got = ask(c, wallet)
    assert got.status_code == 200 and got.json()["status"] == "pending"
    again = ask(c, wallet, amount=7_000_000)  # (asking again replaces the first ask)
    assert again.status_code == 200
    listed = admin(c, c.signing_owner).json()
    assert listed["total"] == 1
    (row,) = listed["requests"]
    assert row["wallet"] == wallet.address.lower() and row["amount"] == "7000000"
    assert row["status"] == "pending" and row["allocation"] == "0"


def test_nobody_can_ask_in_someone_elses_name(live):
    wallet, other = Account.create(), Account.create()
    got = ask(live, wallet, signer=other)
    assert got.status_code == 401 and "doesn't match" in got.json()["message"]


@pytest.mark.parametrize("override, said", [
    ({"amount": "0"}, "amount"),
    ({"amount": "1.5"}, "amount"),
    ({"amount": str(10 ** 10)}, "amount"),
    ({"wallet": "0x123"}, "wallet"),
    ({"signature": "0x12"}, "signature"),
    ({"signed_at": "now"}, "signed_at"),
])
def test_bad_requests_are_refused(live, override, said):
    got = ask(live, Account.create(), **override)
    assert got.status_code == 400 and said in got.json()["message"]


def test_old_signatures_are_refused(live):
    got = ask(live, Account.create(), signed_at=int(time.time()) - 3600)
    assert got.status_code == 400 and "too old" in got.json()["message"]


def test_the_signed_amount_is_the_one_kept(live):
    c = live
    wallet = Account.create()
    t = int(time.time())
    message = otc.request_message(wallet.address, 1_000, c.escrow.address, t)
    got = c.web.post("/otc/requests", json={  # signed for 1,000 but asking 50,000,000
        "wallet": wallet.address, "amount": "50000000", "signed_at": t,
        "signature": signed(wallet, message)})
    assert got.status_code == 401


# ---------- the owner's list ----------

def test_only_the_owner_sees_the_requests(live):
    ask(live, Account.create())
    stranger = Account.create()
    got = admin(live, stranger)
    assert got.status_code == 403 and "owner" in got.json()["message"]
    assert "requests" not in got.json()


def test_the_list_shows_which_wallets_are_approved_on_chain(live):
    c = live
    asking = Account.create()
    ask(c, asking, amount=3_000_000)
    # The owner approves with their own wallet (here: hand ownership to a funded test
    # account for the transaction, as the page would send it from the owner's wallet).
    owner_with_gas = c.w3.eth.accounts[0]
    c.w3.eth.send_transaction({"from": owner_with_gas, "to": c.signing_owner.address,
                               "value": 10 ** 18})
    tx = c.escrow.functions.setWhitelist(asking.address, 3 * MILLION).build_transaction({
        "from": c.signing_owner.address, "nonce": 0, "gas": 200_000,
        "maxFeePerGas": 10 ** 10, "maxPriorityFeePerGas": 10 ** 9,
        "chainId": c.w3.eth.chain_id})
    raw = c.signing_owner.sign_transaction(tx).raw_transaction
    c.w3.eth.wait_for_transaction_receipt(c.w3.eth.send_raw_transaction(raw))
    (row,) = admin(c, c.signing_owner).json()["requests"]
    assert row["status"] == "approved" and row["allocation"] == str(3 * MILLION)


def test_an_old_admin_signature_is_refused(live):
    got = admin(live, live.signing_owner, signed_at=int(time.time()) - 3600)
    assert got.status_code == 400


def test_the_website_may_ask_first(live):
    got = live.web.options("/otc/requests", headers={
        **SITE, "access-control-request-method": "POST"})
    assert got.status_code == 204
    assert got.headers["access-control-allow-origin"] == SITE["origin"]


def test_too_many_requests_from_one_address_are_slowed(live, monkeypatch):
    monkeypatch.setattr(limits, "is_this_computer", lambda ip: False)
    monkeypatch.setattr(limits, "otc_per_ip", limits.Window(2, 60))
    codes = [live.web.get("/otc/config").status_code for _ in range(3)]
    assert codes == [200, 200, 429]
