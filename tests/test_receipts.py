"""Receipts: what save_memory and update_memory return so an agent can keep proof of a
memory version, get_receipt (free) and GET /receipts/<id>, and receipts.py, which checks a
receipt without Memoria: the content hash, the signatures, the leaf, the Merkle proof and
the root on a local test chain (py-evm, in this process). Nothing here touches a real
chain or uses a real wallet: every key is a throwaway made for the test."""
import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone

import pytest
from eth_account import Account
from starlette.testclient import TestClient

import anchors
import db
import memoria as m
import receipts
import server
from memoria_client import Memoria
from test_anchors import anchor_settings, begin, chain, deployed  # noqa: F401
from test_wallet_signatures import content, link, sign


def run(coro):
    return asyncio.run(coro)


def soon():
    """Past the current hour, worked out when the test runs (not when it's loaded), so a
    run that crosses the hour still puts this test's changes in the batch."""
    return datetime.now(timezone.utc) + timedelta(hours=1, minutes=1)


def save(note="ETH broke 3,000.", agent="alice", **extra):
    return run(m.save_memory(agent, note, "price feed", "crypto/eth", **extra))


def check(receipt, **options):
    return receipts.verify_receipt(json.loads(json.dumps(receipt)), **options)


def names(result, ok=True):
    return [c["check"] for c in result["checks"] if c["ok"] is ok]


@pytest.fixture
def dry(store, monkeypatch):
    monkeypatch.setenv("MEMORIA_ANCHORS", "dry-run")
    begin()
    return store


def rpc_for(local):
    """A JSON-RPC answer like a real node's (hex strings) from the local test chain."""
    def rpc(url, method, params):
        if method == "eth_chainId":
            return hex(local.chain_id)
        if method == "eth_getTransactionReceipt":
            r = local.t.get_transaction_receipt(params[0])
            return {"status": hex(r["status"]), "logs": [
                {"address": log["address"].lower(),
                 "topics": ["0x" + (t.hex() if isinstance(t, bytes) else t[2:]) for t in
                            log["topics"]]} for log in r["logs"]]}
        raise AssertionError(f"unexpected RPC call {method}")
    return rpc


# ---------- the receipt a save or update returns ----------

def test_with_anchoring_off_a_save_still_returns_a_checkable_receipt(store):
    saved = save()
    r = saved["receipt"]
    assert r["type"] == "memoria-receipt" and r["status"] == "anchoring_off"
    assert r["memory_id"] == saved["memory_id"] and r["version"] == 1
    assert r["signed_content"].encode() == m._signed_content(db.get_memory(saved["memory_id"]))
    assert r["leaf"] is None and r["anchor"] is None and r["wallet_signature"] is None
    result = check(r)
    assert result["ok"] and names(result) == ["content", "memoria"]
    assert "Not checked: the leaf" in result["summary"]


def test_the_rest_of_the_answer_is_unchanged(store):
    saved = save()
    assert set(saved) - {"receipt"} == set(m._public(db.get_memory(saved["memory_id"])))


def test_a_save_receipt_holds_the_leaf_waiting_for_its_batch(dry):
    saved = save()
    r = saved["receipt"]
    row = dict(db.query("SELECT * FROM anchor_leaves WHERE memory_id = ?",
                        (saved["memory_id"],))[0])
    assert r["status"] == "waiting_for_batch"
    assert r["leaf"]["salt"] == row["salt"] and r["leaf"]["hash"] is None
    assert r["leaf"]["data"] == anchors.leaf_data(row) and r["leaf"]["data"]["seq"] is None
    assert r["content_sha256"] == row["content_sha256"]
    result = check(r)
    assert result["ok"] and "waiting for the hourly batch" in result["summary"]


def test_after_the_batch_get_receipt_adds_the_proof(dry):
    saves = [save(f"Note {i}.") for i in range(5)]
    anchors.build_batches(soon())
    for saved in saves:
        r = run(m.get_receipt("alice", saved["memory_id"]))
        assert r["status"] == "batched" and "dry run" in r["status_detail"]
        assert r["leaf"]["salt"] == saved["receipt"]["leaf"]["salt"]
        row = db.query("SELECT * FROM anchor_leaves WHERE memory_id = ?",
                       (saved["memory_id"],))[0]
        assert r["leaf"]["hash"] == row["leaf_hash"]
        assert r["anchor"]["root"] == db.query("SELECT root FROM anchor_batches WHERE batch = ?",
                                               (row["batch"],))[0]["root"]
        result = check(r)
        assert result["ok"] and names(result) == ["content", "memoria", "leaf", "proof"]
        assert "the batch isn't posted yet" in result["summary"]


def test_an_update_returns_the_new_versions_receipt_and_old_versions_keep_theirs(dry):
    saved = save()
    updated = run(m.update_memory("alice", saved["memory_id"], "ETH broke 3,100.", "newer"))
    assert updated["receipt"]["version"] == 2
    assert check(updated["receipt"])["ok"]
    anchors.build_batches(soon())
    old = run(m.get_receipt("alice", saved["memory_id"], 1))
    assert old["version"] == 1 and old["signed_content"] is None
    assert old["leaf"]["salt"] == saved["receipt"]["leaf"]["salt"]
    result = check(old)
    assert result["ok"] and names(result) == ["leaf", "proof"]
    assert "use the receipt saved when this version was written" in result["summary"]
    # the receipt kept at save time, with the proof from get_receipt added, checks in full
    kept = {**saved["receipt"], "leaf": old["leaf"], "anchor": old["anchor"],
            "status": old["status"]}
    assert names(check(kept)) == ["content", "memoria", "leaf", "proof"]
    current = run(m.get_receipt("alice", saved["memory_id"]))
    assert current["version"] == 2 and check(current)["ok"]


def test_a_wallet_signed_memory_has_the_wallet_signature_in_its_receipt(dry):
    w = Account.create()
    link(w)
    saved = save(wallet_signature=sign(w, content()))
    r = saved["receipt"]
    assert r["wallet_signature"]["address"] == w.address.lower()
    assert r["leaf"]["data"]["wallet_signature"] == r["wallet_signature"]["signature"].lower()
    anchors.build_batches(soon())
    result = check(run(m.get_receipt("alice", saved["memory_id"])))
    assert result["ok"] and names(result) == ["content", "memoria", "wallet", "leaf", "proof"]
    assert w.address.lower() in result["checks"][2]["detail"]


def test_only_agents_who_can_read_the_memory_get_its_receipt(dry):
    saved = save()
    with pytest.raises(m.MemoriaError, match="not allowed to get a receipt"):
        run(m.get_receipt("bob", saved["memory_id"]))
    run(m.share_memory("alice", saved["memory_id"], "shared", ["bob"]))
    assert run(m.get_receipt("bob", saved["memory_id"]))["memory_id"] == saved["memory_id"]
    for version in (0, 2, True, "1"):
        with pytest.raises(m.MemoriaError, match="version must be a whole number from 1 to 1"):
            run(m.get_receipt("alice", saved["memory_id"], version))


def test_a_receipt_that_cant_be_made_never_fails_the_save(store, monkeypatch, capsys):
    def broken(*args, **kwargs):
        raise RuntimeError("database busy")
    monkeypatch.setattr(anchors, "receipt", broken)
    saved = save()
    assert saved["receipt"] is None and db.get_memory(saved["memory_id"]) is not None
    assert "no receipt" in capsys.readouterr().err


# ---------- checking a receipt: anything changed is caught ----------

@pytest.fixture
def batched(dry):
    w = Account.create()
    link(w)
    saves = [save(f"Note {i}.") for i in range(3)]
    saved = save(wallet_signature=sign(w, content()))
    anchors.build_batches(soon())
    assert saves
    return run(m.get_receipt("alice", saved["memory_id"]))


def tampered(receipt, change):
    r = copy.deepcopy(receipt)
    change(r)
    return check(r)


@pytest.mark.parametrize("change, fails", [
    (lambda r: r.update(signed_content=r["signed_content"].replace("ETH", "BTC")), "content"),
    (lambda r: r.update(content_sha256="0" * 64), "content"),
    (lambda r: r.update(memory_id="m_other"), "content"),
    (lambda r: r["server_signature"].update(signature="A" * 86), "memoria"),
    (lambda r: r["wallet_signature"]["typed_data"]["message"].update(note="BTC"), "wallet"),
    (lambda r: r["wallet_signature"].update(address="0x" + "11" * 20), "wallet"),
    (lambda r: r["leaf"]["data"].update(at="2020-01-01T00:00:00+00:00"), "leaf"),
    (lambda r: r["leaf"].update(salt="0x" + "00" * 32), "leaf"),
    (lambda r: r["leaf"]["data"].update(content_sha256="0" * 64), "leaf"),
    (lambda r: r["anchor"].update(root="0x" + "22" * 32), "proof"),
    (lambda r: r["anchor"]["proof"][0].update(side="left" if r["anchor"]["proof"][0]["side"]
                                              == "right" else "right"), "proof"),
])
def test_any_change_to_a_receipt_fails_its_check(batched, change, fails):
    assert check(batched)["ok"]
    result = tampered(batched, change)
    assert not result["ok"] and fails in names(result, ok=False)


def test_the_wallet_check_compares_what_it_signed_with_the_content(batched):
    def other_note(r):  # signed by the same wallet, but for a different note
        w = Account.create()
        r["wallet_signature"] = {"address": w.address.lower(), "typed_data": {},
                                 "signature": "0x"}
    assert "wallet" in names(tampered(batched, other_note), ok=False)


def test_not_a_receipt():
    result = receipts.verify_receipt({"note": "hi"})
    assert not result["ok"] and result["checks"][0]["check"] == "receipt"


# ---------- on chain ----------

def test_an_anchored_receipt_is_checked_against_the_chain(store, chain, monkeypatch):
    _, nets = deployed(chain, monkeypatch)
    begin()
    saved = save()
    assert saved["receipt"]["status"] == "waiting_for_batch"
    anchors.build_batches(soon())
    run(anchors.post_pending())
    r = run(m.get_receipt("alice", saved["memory_id"]))
    assert r["status"] == "anchored"
    post = r["anchor"]["posts"][0]
    assert post["network"] == "robinhood" and post["status"] == "posted"
    assert post["contract"] == nets["robinhood"]["contract"].lower()
    assert post["tx"] and post["explorer"].endswith(post["tx"])
    rpc = rpc_for(chain("robinhood"))
    result = check(r, rpc=rpc, rpc_url="local")
    assert result["ok"], result
    assert names(result) == ["content", "memoria", "leaf", "proof", "chain (Robinhood Chain)"]
    assert "Every check passed." == result["summary"]
    assert "chain" in check(r, check_chain=False)["summary"]

    # another contract, or another batch number: refused
    for change in (
            lambda x: x["anchor"]["posts"][0].update(contract="0x" + "33" * 20),
            lambda x: x["anchor"].update(batch=x["anchor"]["batch"] + 5)):
        bad = copy.deepcopy(r)
        change(bad)
        assert "chain (Robinhood Chain)" in names(check(bad, rpc=rpc, rpc_url="local"), ok=False)

    def wrong_chain(url, method, params):
        return hex(1) if method == "eth_chainId" else rpc(url, method, params)
    assert "is on chain 1" in check(r, rpc=wrong_chain, rpc_url="local")["checks"][-1]["detail"]

    def failed(url, method, params):
        out = rpc(url, method, params)
        return {**out, "status": "0x0"} if method == "eth_getTransactionReceipt" else out
    assert "the transaction failed" in check(r, rpc=failed, rpc_url="local")["checks"][-1]["detail"]


# ---------- the tool and the web address ----------

def test_get_receipt_is_a_free_tool(on_billing, memoria_url):
    key = on_billing["acme/trader"]

    async def work():
        async with Memoria(api_key=key, url=memoria_url) as mem:
            saved = await mem.save("Acme renews March 1.", reason="email", topic="customers")
            before = actions()
            got = await mem._call("get_receipt", memory_id=saved["memory_id"])
            return saved, got, before
    saved, got, before = run(work())
    assert saved["receipt"]["memory_id"] == got["memory_id"] == saved["memory_id"]
    assert actions() == before  # no action used


def test_get_receipt_over_http_needs_a_key_and_is_free(on_billing):
    key = on_billing["acme/trader"]
    saved = run(m.save_memory("trader", "Acme renews.", "email", "customers", account="acme"))
    client = TestClient(server.build_app(), base_url="https://memoria.example",
                        client=("203.0.113.80", 5000))
    url = f"/receipts/{saved['memory_id']}"
    assert client.get(url).status_code == 401
    before = actions()
    r = client.get(url, headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 200 and r.json()["memory_id"] == saved["memory_id"]
    assert check(r.json())["ok"] and actions() == before
    assert client.get(url + "?version=1", headers={
        "Authorization": f"Bearer {key}"}).json()["version"] == 1
    other = on_billing["globex/trader"]
    assert client.get(url, headers={"Authorization": f"Bearer {other}"}).status_code == 404
    assert client.get(url + "?v=x", headers={
        "Authorization": f"Bearer {key}"}).status_code == 400


def test_the_command_line_checks_a_saved_answer(store, tmp_path, capsys):
    saved = save()
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(saved), encoding="utf-8")  # (the whole answer, as saved)
    assert receipts._main(["verify", str(path), "--no-chain"]) == 0
    out = capsys.readouterr().out
    assert "ok    content" in out and "Every check passed." in out
    saved["receipt"]["signed_content"] += " "
    path.write_text(json.dumps(saved), encoding="utf-8")
    assert receipts._main(["verify", str(path)]) == 1
    assert receipts._main(["check"]) == 2


@pytest.fixture
def on_billing(store, devs, monkeypatch):
    monkeypatch.setenv("MEMORIA_BILLING", "on")
    return devs


def actions(account="acme") -> int:
    rows = db.query("SELECT actions FROM billing WHERE account = ?", (account,))
    return rows[0][0] if rows else 0



def test_a_post_without_its_transaction_is_found_by_its_event(store, chain, monkeypatch):
    deployed(chain, monkeypatch)
    begin()
    saved = save()
    anchors.build_batches(soon())
    run(anchors.post_pending())
    r = run(m.get_receipt("alice", saved["memory_id"]))
    tx = r["anchor"]["posts"][0].pop("tx")
    r["anchor"]["posts"][0]["tx"] = None
    plain = rpc_for(chain("robinhood"))

    def rpc(url, method, params):
        if method == "eth_getLogs":
            wanted = params[0]["topics"]
            logs = plain(url, "eth_getTransactionReceipt", [tx])["logs"]
            return [log for log in logs if log["topics"][:2] == wanted]
        return plain(url, method, params)
    result = check(r, rpc=rpc, rpc_url="local")
    assert result["ok"] and "Anchored events" in result["checks"][-1]["detail"]
