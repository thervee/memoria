"""A facilitator per network (MEMORIA_X402_FACILITATORS): each payment is verified and
settled by its own network's facilitator, /x402/config shows which, and a network whose
facilitator doesn't handle it, or can't be reached, is left out while the others keep
working. Against fake facilitators: nothing here touches a chain or a real facilitator."""
import pytest
from eth_account import Account

import x402pay
from test_x402 import (NETWORK, PAY_TO, ROBINHOOD, USDC_BASE_SEPOLIA,  # noqa: F401
                       USDG_ROBINHOOD, FakeFacilitator, actions, ask, both, client, pay, x402)

DEFAULT = "https://x402.org/facilitator"
PRIORS = "https://facilitator.priors.trade"
PAYAI = "https://facilitator.payai.network"


@pytest.fixture
def two(both, monkeypatch):
    """Base Sepolia on the default facilitator, Robinhood Chain on its own (Priors). Both
    fakes handle both networks, so only the setting decides which one is used."""
    monkeypatch.setenv("MEMORIA_X402_FACILITATORS", f"robinhood={PRIORS}")
    priors = FakeFacilitator()
    fakes = {DEFAULT: both, PRIORS: priors}
    asked = []

    def facilitator(url, key=None):
        asked.append(url)
        return fakes[url]
    monkeypatch.setattr(x402pay, "_facilitator", facilitator)

    async def chain_receipt(tx):  # (whichever fake settled it)
        return both.receipts.get(tx) or priors.receipts.get(tx)
    monkeypatch.setattr(x402pay, "_receipt", chain_receipt)
    return {"default": both, "priors": priors, "fakes": fakes, "asked": asked}


def test_each_payment_is_verified_and_settled_by_its_own_networks_facilitator(two):
    web = client()
    r, _ = pay(web, 4, Account.create(), network=ROBINHOOD)
    assert r.status_code == 200 and r.json()["network"] == "robinhood"
    assert len(two["priors"].verified) == len(two["priors"].settled) == 1
    assert two["default"].verified == two["default"].settled == []
    r, _ = pay(web, 5, Account.create(), network=NETWORK)
    assert r.status_code == 200 and r.json()["network"] == "base-sepolia"
    assert len(two["default"].verified) == len(two["default"].settled) == 1
    assert len(two["priors"].settled) == 1  # unchanged
    assert set(two["asked"]) == {DEFAULT, PRIORS}


def test_the_402_still_lists_every_network_to_the_same_address(two):
    accepts = {a["network"]: a for a in ask(client(), 5).json()["accepts"]}
    assert set(accepts) == {NETWORK, ROBINHOOD}
    assert accepts[ROBINHOOD]["asset"] == USDG_ROBINHOOD
    assert accepts[NETWORK]["asset"] == USDC_BASE_SEPOLIA
    assert {a["payTo"] for a in accepts.values()} == {PAY_TO}


def test_config_shows_each_networks_facilitator(two):
    data = client().get("/x402/config").json()
    assert {n["network"]: n["facilitator"] for n in data["networks"]} == {
        "base-sepolia": DEFAULT, "robinhood": PRIORS}
    assert data["facilitator"] == DEFAULT  # (the one for networks without their own)


def test_without_the_setting_every_network_uses_the_one_facilitator(both, monkeypatch):
    s = x402pay.settings()
    assert s["facilitators"] == {"base-sepolia": DEFAULT, "robinhood": DEFAULT}
    monkeypatch.setenv("MEMORIA_X402_FACILITATOR_URL", PAYAI)
    assert x402pay.settings()["facilitators"] == {"base-sepolia": PAYAI, "robinhood": PAYAI}
    r, _ = pay(client(), 5, Account.create(), network=NETWORK)  # works exactly as before
    assert r.status_code == 200 and len(both.settled) == 1


def test_the_base_setup_is_unchanged(x402, monkeypatch):
    monkeypatch.setenv("MEMORIA_X402_NETWORKS", "base")
    monkeypatch.setenv("MEMORIA_X402_FACILITATOR_URL", PAYAI)
    x402.networks = ["eip155:8453"]
    urls = []
    monkeypatch.setattr(x402pay, "_facilitator", lambda url, key=None: urls.append(url) or x402)
    data = client().get("/x402/config").json()
    assert [(n["network_id"], n["token"], n["facilitator"]) for n in data["networks"]] == [
        ("eip155:8453", "USDC", PAYAI)]
    assert data["facilitator"] == PAYAI and urls == [PAYAI]


def test_the_example_pairs_are_read(x402, monkeypatch):
    monkeypatch.setenv("MEMORIA_X402_NETWORKS", "base, robinhood")
    monkeypatch.setenv("MEMORIA_X402_FACILITATORS", f"base={PAYAI},robinhood={PRIORS}")
    assert x402pay.settings()["facilitators"] == {"base": PAYAI, "robinhood": PRIORS}
    monkeypatch.setenv("MEMORIA_X402_FACILITATORS", f" eip155:4663 = {PRIORS} ")
    assert x402pay.settings()["facilitators"]["robinhood"] == DEFAULT  # (spaces split the pair)
    monkeypatch.setenv("MEMORIA_X402_FACILITATORS", f"EIP155:4663={PRIORS}")
    assert x402pay.settings()["facilitators"]["robinhood"] == PRIORS


@pytest.mark.parametrize("bad, said", [
    (f"mars={PRIORS}", "isn't network=url"),
    ("robinhood", "isn't network=url"),
    (f"={PRIORS}", "isn't network=url"),
    ("robinhood=ftp://facilitator.priors.trade", "isn't a web address"),
    ("robinhood=", "isn't a web address"),
    ("robinhood=facilitator.priors.trade", "isn't a web address"),
])
def test_pairs_that_cant_be_read_are_left_out_with_a_warning(both, monkeypatch, capsys, bad,
                                                             said):
    monkeypatch.setattr(x402pay, "_warned", set())
    monkeypatch.setenv("MEMORIA_X402_FACILITATORS", f"{bad},base-sepolia={PAYAI}")
    assert x402pay.settings()["facilitators"] == {"base-sepolia": PAYAI, "robinhood": DEFAULT}
    assert said in capsys.readouterr().err


def test_a_network_given_twice_uses_the_first(both, monkeypatch, capsys):
    monkeypatch.setattr(x402pay, "_warned", set())
    monkeypatch.setenv("MEMORIA_X402_FACILITATORS", f"robinhood={PRIORS},robinhood={PAYAI}")
    assert x402pay.settings()["facilitators"]["robinhood"] == PRIORS
    assert "robinhood is given twice" in capsys.readouterr().err


def test_a_network_its_facilitator_doesnt_handle_is_left_out_with_a_warning(two, monkeypatch,
                                                                            capsys):
    monkeypatch.setattr(x402pay, "_warned", set())
    two["priors"].networks = [NETWORK]  # Priors set for Robinhood Chain, but doesn't take it
    web = client()
    assert [a["network"] for a in ask(web, 5).json()["accepts"]] == [NETWORK]
    assert [n["network"] for n in web.get("/x402/config").json()["networks"]] == ["base-sepolia"]
    assert "doesn't take payments on robinhood" in capsys.readouterr().err
    assert pay(web, 5, Account.create(), network=NETWORK)[0].status_code == 200


def test_a_facilitator_that_cant_be_reached_leaves_out_only_its_networks(two, monkeypatch,
                                                                         capsys):
    monkeypatch.setattr(x402pay, "_warned", set())

    def unreachable():
        raise ConnectionError("no answer")
    two["priors"].get_supported = unreachable
    web = client()
    assert [a["network"] for a in ask(web, 5).json()["accepts"]] == [NETWORK]
    assert [n["network"] for n in web.get("/x402/config").json()["networks"]] == ["base-sepolia"]
    assert "the facilitator for robinhood isn't ready: ConnectionError" in capsys.readouterr().err
    r, _ = pay(web, 5, Account.create(), network=NETWORK)
    assert r.status_code == 200 and actions(r.json()["account"]) == 10


def test_when_no_facilitator_can_be_reached_payments_wait(two):
    def unreachable():
        raise ConnectionError("no answer")
    for fake in two["fakes"].values():
        fake.get_supported = unreachable
    assert ask(client(), 5).status_code == 503
    assert client().get("/x402/config").json()["networks"] == []


# What https://facilitator.priors.trade/supported answered (checked 2026-12-07 UTC), and the
# asset its /health named for Robinhood Chain (chain 4663).
PRIORS_SUPPORTED = [{"x402Version": 1, "scheme": "exact", "network": "robinhood"},
                    {"x402Version": 1, "scheme": "exact", "network": "eip155:4663"},
                    {"x402Version": 2, "scheme": "exact", "network": "eip155:4663"}]
PRIORS_ASSET = "0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168"


def test_the_usdg_payment_details_match_what_priors_takes(two):
    body = ask(client(), 5).json()
    (usdg,) = [a for a in body["accepts"] if a["network"] == ROBINHOOD]
    # x402 version 2, the "exact" scheme on eip155:4663: a kind Priors lists.
    assert {"x402Version": body["x402Version"], "scheme": usdg["scheme"],
            "network": usdg["network"]} in PRIORS_SUPPORTED
    # USDG, the asset Priors settles, with the token's own EIP-712 name and version (its
    # on-chain DOMAIN_SEPARATOR is for "Global Dollar", "1", chain 4663) and 6 decimals.
    assert usdg["asset"] == PRIORS_ASSET
    assert usdg["extra"] == {"name": "Global Dollar", "version": "1"}
    assert usdg["amount"] == "750000"  # 5 credits x 0.15 USD, in USDG's 6 decimals
    assert usdg["payTo"] == PAY_TO
