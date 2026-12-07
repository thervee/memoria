"""Facilitator API keys (MEMORIA_X402_FACILITATOR_KEYS) and the USDG receipt check.

- Each network's key goes to its own facilitator as "Authorization: Bearer <key>" on
  supported, verify and settle, through the official x402 facilitator client talking to a
  local fake facilitator. Keys are never logged, printed or shown in /x402/config.
- USDG on Robinhood Chain: credits only when the settle transaction's receipt has USDG's
  AuthorizationUsed for this payment followed by a Transfer of the full price to the pay-to
  address (USDG moves nothing on a used or cancelled authorization, yet succeeds).

Nothing here touches a chain or a real facilitator; the wallets are throwaway test keys.
"""
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from eth_account import Account

import db
import x402pay
from test_x402 import (NETWORK, PAY_TO, ROBINHOOD, USDG_ROBINHOOD, actions, ask,  # noqa: F401
                       both, client, pay, receipt, topic, x402)

KEY = "priors_test_key_" + "k3y" * 8  # a made-up key, only for these tests


# ---------- a local facilitator that records what it was sent ----------

class Recorder(BaseHTTPRequestHandler):
    calls: list  # (path, Authorization header)
    networks: list
    receipts: dict

    def log_message(self, *args):
        pass

    def answer(self, body: dict):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.calls.append((self.path, self.headers.get("Authorization")))
        self.answer({"kinds": [{"x402Version": 2, "scheme": "exact", "network": n}
                               for n in self.networks], "extensions": [], "signers": {}})

    def do_POST(self):
        self.calls.append((self.path, self.headers.get("Authorization")))
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        auth = body["paymentPayload"]["payload"]["authorization"]
        req = body["paymentRequirements"]
        if self.path == "/verify":
            return self.answer({"isValid": True, "payer": auth["from"]})
        tx = "0x" + hashlib.sha256(auth["nonce"].encode()).hexdigest()
        self.receipts[tx] = receipt(tx, req["asset"], auth["from"], auth["nonce"],
                                    req["payTo"], int(req["amount"]))
        self.answer({"success": True, "transaction": tx, "network": req["network"],
                     "payer": auth["from"], "amount": req["amount"]})


def facilitator_server(networks, receipts):
    handler = type("Handler", (Recorder,), {"calls": [], "networks": networks,
                                            "receipts": receipts})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, handler.calls, f"http://127.0.0.1:{httpd.server_address[1]}"


@pytest.fixture
def real_clients(both, monkeypatch):
    """Base Sepolia and Robinhood Chain on two local facilitators, through the official
    x402 facilitator client (the real _facilitator), with a key for Robinhood Chain only."""
    receipts = {}
    base_httpd, base_calls, base_url = facilitator_server([NETWORK], receipts)
    rh_httpd, rh_calls, rh_url = facilitator_server([ROBINHOOD], receipts)
    monkeypatch.setattr(x402pay, "_facilitator", REAL_FACILITATOR)
    monkeypatch.setenv("MEMORIA_X402_FACILITATOR_URL", base_url)
    monkeypatch.setenv("MEMORIA_X402_FACILITATORS", f"robinhood={rh_url}")
    monkeypatch.setenv("MEMORIA_X402_FACILITATOR_KEYS", f"robinhood={KEY}")

    async def chain_receipt(tx):
        return receipts.get(tx)
    monkeypatch.setattr(x402pay, "_receipt", chain_receipt)
    yield {"base": base_calls, "robinhood": rh_calls}
    base_httpd.shutdown()
    rh_httpd.shutdown()


REAL_FACILITATOR = x402pay._facilitator


# ---------- keys ----------

def test_each_networks_key_goes_to_its_own_facilitator_on_every_call(real_clients):
    web = client()
    r, _ = pay(web, 4, Account.create(), network=ROBINHOOD)
    assert r.status_code == 200 and r.json()["network"] == "robinhood"
    paths = [path for path, _ in real_clients["robinhood"]]
    assert {"/supported", "/verify", "/settle"} <= set(paths)
    assert {auth for _, auth in real_clients["robinhood"]} == {f"Bearer {KEY}"}
    r, _ = pay(web, 5, Account.create(), network=NETWORK)
    assert r.status_code == 200
    assert {path for path, _ in real_clients["base"]} >= {"/supported", "/verify", "/settle"}
    assert {auth for _, auth in real_clients["base"]} == {None}  # no key for Base: none sent


def test_without_keys_nothing_extra_is_sent(real_clients, monkeypatch):
    monkeypatch.delenv("MEMORIA_X402_FACILITATOR_KEYS")
    assert pay(client(), 4, Account.create(), network=ROBINHOOD)[0].status_code == 200
    assert {auth for _, auth in real_clients["robinhood"]} == {None}


def test_keys_are_never_logged_printed_or_shown(real_clients, monkeypatch, capsys):
    monkeypatch.setattr(x402pay, "_warned", set())
    monkeypatch.setenv("MEMORIA_X402_FACILITATOR_KEYS",
                       f"robinhood={KEY},mars={KEY}x,base-sepolia=,robinhood={KEY}y,{KEY}z")
    web = client()
    config = web.get("/x402/config")
    assert pay(web, 4, Account.create(), network=ROBINHOOD)[0].status_code == 200
    assert {auth for _, auth in real_clients["robinhood"]} == {f"Bearer {KEY}"}  # the first
    out = capsys.readouterr()
    assert "MEMORIA_X402_FACILITATOR_KEYS" in out.err  # the bad entries were warned about...
    for shown in (out.out, out.err, config.text, json.dumps(x402pay.settings(), default=str)):
        assert "k3y" not in shown  # ...but no key, or any part of one, appears anywhere
    made = x402pay._facilitator("https://f.example", KEY)
    assert "k3y" not in repr(made._auth_provider)


def test_a_facilitator_that_fails_shows_no_key(real_clients, monkeypatch, capsys):
    monkeypatch.setattr(x402pay, "_warned", set())
    monkeypatch.setenv("MEMORIA_X402_FACILITATORS", "robinhood=http://127.0.0.1:9")  # nobody
    r = ask(client(), 5)
    assert [a["network"] for a in r.json()["accepts"]] == [NETWORK]
    err = capsys.readouterr().err
    assert "the facilitator for robinhood isn't ready" in err and "k3y" not in err


@pytest.mark.parametrize("setting, expected", [
    (f"robinhood={KEY}", {"robinhood": KEY}),
    (f"eip155:4663={KEY}", {"robinhood": KEY}),
    (f"base={KEY}", {}),  # base isn't in MEMORIA_X402_NETWORKS here
    (f"robinhood={KEY}, base-sepolia=other", {"robinhood": KEY, "base-sepolia": "other"}),
    ("robinhood=", {}),
    (f"={KEY}", {}),
    ("", {}),
])
def test_key_pairs_are_read(both, setting, expected, monkeypatch):
    monkeypatch.setenv("MEMORIA_X402_FACILITATOR_KEYS", setting)
    assert x402pay._facilitator_keys(x402pay.settings()["networks"]) == expected


def test_the_client_sends_the_key_on_supported_verify_and_settle():
    made = REAL_FACILITATOR("https://f.example", KEY)
    for headers in (made._get_supported_headers(), made._get_verify_headers(),
                    made._get_settle_headers()):
        assert headers["Authorization"] == f"Bearer {KEY}"
    plain = REAL_FACILITATOR("https://f.example")
    assert "Authorization" not in plain._get_settle_headers()


# ---------- the USDG receipt check ----------

def settled_receipt(both, change):
    """Make the chain answer with the fake facilitator's receipt, changed by `change`."""
    async def chain_receipt(tx):
        found = both.receipts.get(tx)
        return change(json.loads(json.dumps(found))) if found else None
    return chain_receipt


def pay_usdg(web, credits=4):
    return pay(web, credits, Account.create(), network=ROBINHOOD)[0]


def moved_nothing(r):
    assert r.status_code == 402
    assert "moved nothing" in r.json()["error"] and "settlement_moved_nothing" in r.json()["error"]
    assert db.query("SELECT * FROM x402_payments") == []  # nothing counted, no credits
    assert db.query("SELECT * FROM billing WHERE actions > 0") == []


def test_a_usdg_payment_whose_receipt_shows_it_is_credited(both):
    r = pay_usdg(client())
    assert r.status_code == 200 and r.json()["token"] == "USDG"
    assert actions(r.json()["account"]) == 8


@pytest.mark.parametrize("change", [
    lambda rc: {**rc, "logs": []},                                    # moved nothing at all
    lambda rc: {**rc, "logs": rc["logs"][:1]},                        # authorization, no transfer
    lambda rc: {**rc, "logs": rc["logs"][1:]},                        # transfer, no authorization
    lambda rc: {**rc, "logs": [{**rc["logs"][1], "logIndex": "0x0"},  # transfer BEFORE it
                               {**rc["logs"][0], "logIndex": "0x1"}]},
    lambda rc: {**rc, "status": "0x0"},                               # the transaction failed
    lambda rc: {**rc, "transactionHash": "0x" + "0" * 64},            # another transaction
], ids=["no-logs", "no-transfer", "no-authorization", "wrong-order", "failed", "other-tx"])
def test_a_usdg_settlement_that_moved_nothing_adds_nothing(both, monkeypatch, change):
    monkeypatch.setattr(x402pay, "_receipt", settled_receipt(both, change))
    moved_nothing(pay_usdg(client()))


def test_a_transfer_to_someone_else_or_short_of_the_price_adds_nothing(both, monkeypatch):
    stranger = "0x" + "cd" * 20
    cases = [
        lambda rc: (rc["logs"][1]["topics"].__setitem__(2, topic(stranger)), rc)[1],
        lambda rc: (rc["logs"][1].__setitem__("data", hex(int(rc["logs"][1]["data"], 16) - 1)),
                    rc)[1],
        lambda rc: (rc["logs"][1]["topics"].__setitem__(1, topic(stranger)), rc)[1],  # not payer
        lambda rc: (rc["logs"][0]["topics"].__setitem__(2, "0x" + "11" * 32), rc)[1],  # nonce
        lambda rc: (rc["logs"][0]["topics"].__setitem__(1, topic(stranger)), rc)[1],  # authorizer
        lambda rc: (rc["logs"][1].__setitem__("address", stranger), rc)[1],  # another token
        lambda rc: (rc["logs"][0].__setitem__("address", stranger), rc)[1],
    ]
    for change in cases:
        monkeypatch.setattr(x402pay, "_receipt", settled_receipt(both, change))
        moved_nothing(pay_usdg(client()))


def test_more_than_the_price_still_counts(both, monkeypatch):
    def more(rc):
        rc["logs"][1]["data"] = hex(int(rc["logs"][1]["data"], 16) + 1)
        return rc
    monkeypatch.setattr(x402pay, "_receipt", settled_receipt(both, more))
    assert pay_usdg(client()).status_code == 200


def test_a_receipt_that_comes_a_moment_later_still_counts(both, monkeypatch):
    tries = []

    async def late(tx):
        tries.append(tx)
        return both.receipts.get(tx) if len(tries) >= 2 else None
    monkeypatch.setattr(x402pay, "RECEIPT_WAIT_SECONDS", 5)
    monkeypatch.setattr(x402pay, "_receipt", late)
    assert pay_usdg(client()).status_code == 200 and len(tries) == 2


@pytest.mark.parametrize("broken", ["none", "error"])
def test_an_unreadable_receipt_adds_nothing_and_keeps_the_payment_for_a_check(both, monkeypatch,
                                                                              broken):
    async def unreadable(tx):
        if broken == "error":
            raise ConnectionError("no RPC")
        return None
    monkeypatch.setattr(x402pay, "_receipt", unreadable)
    r = pay_usdg(client())
    assert r.status_code == 502
    body = r.json()
    assert body["payment_reference"] and body["transaction"] == both.settled[0]
    assert "no credits were added" in body["message"]
    (row,) = db.query("SELECT status, tx_hash FROM x402_payments")
    assert (row["status"], row["tx_hash"]) == ("unsettled", both.settled[0])
    assert db.query("SELECT * FROM billing WHERE actions > 0") == []


def test_base_payments_dont_read_receipts(both, monkeypatch):
    async def never(tx):
        raise AssertionError("Base payments are taken as before, without a receipt check")
    monkeypatch.setattr(x402pay, "_receipt", never)
    r, _ = pay(client(), 5, Account.create(), network=NETWORK)
    assert r.status_code == 200


def test_the_event_topics_are_usdgs():
    from eth_utils import keccak
    assert x402pay.AUTHORIZATION_USED == "0x" + keccak(
        text="AuthorizationUsed(address,bytes32)").hex()
    assert x402pay.TRANSFER == "0x" + keccak(text="Transfer(address,address,uint256)").hex()
    assert x402pay.USDG_ADDRESS == USDG_ROBINHOOD.lower()
