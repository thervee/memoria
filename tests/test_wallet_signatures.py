"""Memories signed by the agent's own wallet (walletsig.py): EIP-712, stored unchanged, shown
with the memory and checkable by anyone against the wallet's address. Memoria's own
signature stays as the fallback, and memories saved without a wallet work as before.

The wallets are throwaway test keys made for each test; nothing touches a chain.
"""
import asyncio
import copy
import json
import secrets
import sqlite3
import time

import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data

import db
import memoria as m
import server
import walletsig
from conftest import settle
from test_export_restore import one_part
from test_viewer import browse


def run(coro):
    return asyncio.run(coro)


def link(wallet, agent="alice", account=m.LOCAL):
    """Link the wallet to the agent, as link_wallet does once its challenge is signed."""
    db.execute("INSERT INTO wallets (address, account, agent, linked_at) VALUES (?, ?, ?, ?)",
               (wallet.address.lower(), account, agent, "2026-12-08T00:00:00+00:00"))


def sign(wallet, message, kind="MemoriaMemory", **override):
    """The agent's side: sign the typed data with its own wallet (no Memoria code involved
    beyond the field list), and send {"address", "signature", "signed_at", "nonce"}."""
    data = walletsig.typed_data(kind, message)
    data["message"] = {**data["message"], "nonce": bytes.fromhex(message["nonce"][2:])}
    signed = Account.sign_message(encode_typed_data(full_message=data), wallet.key)
    return {"address": wallet.address, "signature": "0x" + signed.signature.hex().removeprefix("0x"),
            "signed_at": message["signedAt"], "nonce": message["nonce"], **override}


def content(agent="alice", account=m.LOCAL, memory_id="", note="ETH broke 3,000.",
            reason="price feed", topic="crypto/eth", confidence="medium", source="",
            project="default", valid_until="", signed_at=None, nonce=None):
    return {"account": account, "agentId": agent, "memoryId": memory_id, "topic": topic,
            "note": note, "reason": reason, "confidence": confidence, "source": source,
            "project": project, "validUntil": valid_until,
            "signedAt": int(time.time()) if signed_at is None else signed_at,
            "nonce": nonce or "0x" + secrets.token_hex(32)}


def save(wallet_signature=None, agent="alice", note="ETH broke 3,000.", **extra):
    return run(m.save_memory(agent, note, "price feed", "crypto/eth",
                             wallet_signature=wallet_signature, **extra))


@pytest.fixture
def wallet(store):
    w = Account.create()
    link(w)
    return w


# ---------- saving ----------

def test_a_wallet_signed_memory_is_stored_unchanged_and_shown(wallet):
    given = sign(wallet, content())
    saved = save(given)
    assert saved["signature_type"] == "wallet"
    assert saved["verification"] == "verified"  # Memoria's own signature is still there
    shown = saved["wallet_signature"]
    assert shown["verification"] == "verified" and shown["address"] == wallet.address.lower()
    assert shown["signature"] == given["signature"].lower()
    stored = db.get_memory(saved["memory_id"])["wallet_signature"]
    assert stored["signature"] == given["signature"].lower()
    assert stored["typed_data"]["message"]["note"] == "ETH broke 3,000."
    assert stored["typed_data"]["domain"] == {"name": "Memoria", "version": "1"}


def test_anyone_can_check_it_without_memoria(wallet):
    saved = save(sign(wallet, content()))
    shown = saved["wallet_signature"]
    data = copy.deepcopy(shown["typed_data"])  # exactly what the result shows
    data["message"]["nonce"] = bytes.fromhex(data["message"]["nonce"][2:])
    signer = Account.recover_message(encode_typed_data(full_message=data),
                                     signature=shown["signature"])
    assert signer == wallet.address
    assert data["message"]["note"] == saved["note"] and data["message"]["topic"] == saved["topic"]


def test_without_a_wallet_signature_nothing_changes(store):
    saved = save()
    assert saved["signature_type"] == "server" and "wallet_signature" not in saved
    assert saved["verification"] == "verified"
    assert db.get_memory(saved["memory_id"]).get("wallet_signature") is None


def test_every_stored_field_is_signed(wallet):
    message = content(source="https://example.com/eth", project="trading-bot",
                      valid_until="2027-01-01T23:59:59+00:00", confidence="high")
    saved = save(sign(wallet, message), source="https://example.com/eth", project="trading-bot",
                 valid_until="2027-01-01", confidence="High")
    assert saved["wallet_signature"]["verification"] == "verified"


def test_find_list_and_the_viewer_show_it(store, devs):
    w = Account.create()
    link(w, agent="trader", account="acme")
    saved = run(m.save_memory("trader", "ETH broke 3,000.", "price feed", "crypto/eth",
                              account="acme", wallet_signature=sign(
                                  w, content(agent="trader", account="acme"))))

    async def find_and_list():
        await settle()
        return (await m.find_memory("trader", "ETH", topic="crypto", account="acme"),
                await m.list_memories("trader", account="acme"))
    found, listed = run(find_and_list())
    for results in (found, listed):
        (one,) = [r for r in results if r["memory_id"] == saved["memory_id"]]
        assert one["signature_type"] == "wallet"
        assert one["wallet_signature"]["verification"] == "verified"
    (shown,) = [x for x in browse(devs["acme/trader"]).json()["memories"]
                if x["memory_id"] == saved["memory_id"]]
    assert shown["wallet_signature"]["address"] == w.address.lower()


def test_the_wallet_is_the_signer_shown_at_the_top(wallet):
    address = wallet.address.lower()
    saved = save(sign(wallet, content()))
    found = run(m.list_memories("alice"))
    for shown in (saved, *found, m._public(db.get_memory(saved["memory_id"]))):
        assert shown["signed_by"] == address and shown["public_key"] is None
        assert shown["verification"] == "verified" and shown["signed_by_author"] is True
        assert shown["verification_detail"].startswith(f"signed by wallet {address}")
        server_sig = shown["server_signature"]  # Memoria's own, kept second
        assert server_sig["verification"] == "verified" and server_sig["signed_by"] == "alice"
        assert server_sig["public_key"]


def test_a_server_signed_memory_shows_memoria_as_the_signer(store):
    saved = save()
    assert saved["signed_by"] == "alice" and saved["public_key"]
    assert "server_signature" not in saved


def test_a_wallet_signature_that_no_longer_matches_falls_back_to_memoria(wallet):
    mid = save(sign(wallet, content()))["memory_id"]
    db.execute("UPDATE memories SET note = 'ETH broke 9,000.' WHERE id = ?", (mid,))
    shown = m._public(db.get_memory(mid))
    assert shown["signed_by"] == "alice" and "server_signature" not in shown
    assert shown["verification"] == "NOT verified"
    assert shown["wallet_signature"]["verification"] == "NOT verified"


def test_a_failing_server_signature_is_still_reported_beside_the_wallet(wallet):
    mid = save(sign(wallet, content()))["memory_id"]
    db.execute("UPDATE memories SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?",
               (mid,))
    shown = m._public(db.get_memory(mid))
    assert shown["signed_by"] == wallet.address.lower() and shown["verification"] == "verified"
    assert shown["server_signature"]["verification"] == "NOT verified"
    assert "Memoria's own signature is NOT verified" in shown["verification_detail"]


# ---------- refused, before anything is saved ----------

def nothing_saved():
    assert db.query("SELECT id FROM memories") == []


@pytest.mark.parametrize("change, said", [
    (dict(note="Something else."), "doesn't match this memory"),
    (dict(topic="crypto/btc"), "doesn't match this memory"),
    (dict(agent="bob"), "doesn't match this memory"),
    (dict(account="acme"), "doesn't match this memory"),
    (dict(memory_id="mem-123"), "doesn't match this memory"),
    (dict(source=" spaced  out "), "doesn't match this memory"),
])
def test_a_signature_over_anything_else_is_refused(wallet, change, said):
    with pytest.raises(m.MemoriaError, match=said):
        save(sign(wallet, content(**change)))
    nothing_saved()


def test_the_refusal_says_exactly_what_to_sign(wallet):
    with pytest.raises(m.MemoriaError) as refused:
        save(sign(wallet, content(note="Something else.")))
    assert '"note": "ETH broke 3,000."' in str(refused.value)


def test_a_wallet_not_linked_to_this_agent_is_refused(wallet):
    stranger = Account.create()
    with pytest.raises(m.MemoriaError, match="isn't linked to agent 'alice'"):
        save(sign(stranger, content()))
    other = Account.create()
    link(other, agent="bob")
    with pytest.raises(m.MemoriaError, match="isn't linked to agent 'alice'"):
        save(sign(other, content()))
    nothing_saved()


def test_old_or_future_signatures_are_refused(wallet):
    for skew in (-3600, 3600):
        with pytest.raises(m.MemoriaError, match="within 10 minutes"):
            save(sign(wallet, content(signed_at=int(time.time()) + skew)))
    nothing_saved()


def test_a_signature_works_once(wallet):
    given = sign(wallet, content())
    save(given)
    with pytest.raises(m.MemoriaError, match="nonce was already used"):
        save(given)
    assert len(db.query("SELECT id FROM memories")) == 1


@pytest.mark.parametrize("given", [
    "not json", 42, [], {"address": "0x12"},
    {"address": "0x" + "a" * 40, "signature": "0x12", "signed_at": 1, "nonce": "0x" + "0" * 64},
    {"address": "0x" + "a" * 40, "signature": "0x" + "1" * 130, "signed_at": "now",
     "nonce": "0x" + "0" * 64},
    {"address": "0x" + "a" * 40, "signature": "0x" + "1" * 130, "signed_at": True,
     "nonce": "0x" + "0" * 64},
    {"address": "0x" + "a" * 40, "signature": "0x" + "1" * 130, "signed_at": 1,
     "nonce": "0x12"},
])
def test_malformed_signatures_are_refused(wallet, given):
    with pytest.raises(m.MemoriaError, match="wallet_signature"):
        save(given)
    nothing_saved()


def test_a_secret_is_refused_even_in_warn_mode(wallet, monkeypatch):
    monkeypatch.setenv("MEMORIA_SECRET_GUARD", "warn")
    key = "0x" + "4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318"
    note = f"Deployer key {key}"
    with pytest.raises(m.MemoriaError, match="can't have it replaced by"):
        save(sign(wallet, content(note=note)), note=note)
    nothing_saved()


def test_a_refused_signature_uses_no_daily_write(wallet):
    with pytest.raises(m.MemoriaError):
        save(sign(wallet, content(note="Something else.")))
    assert db.query("SELECT writes FROM usage") == []


def test_the_tools_take_a_wallet_signature():
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    for name in ("save_memory", "update_memory", "delete_memory"):
        assert "wallet_signature" in tools[name].input_schema["properties"]
        assert "wallet_signature" not in tools[name].input_schema.get("required", [])


# ---------- updates and tampering ----------

def test_an_update_signed_by_the_wallet_keeps_the_old_signature_in_history(wallet):
    first = sign(wallet, content())
    saved = save(first)
    mid = saved["memory_id"]
    updated = run(m.update_memory("alice", mid, "ETH broke 3,100.", "new high",
                                  wallet_signature=sign(wallet, content(
                                      memory_id=mid, note="ETH broke 3,100.",
                                      reason="new high"))))
    assert updated["signature_type"] == "wallet"
    assert updated["wallet_signature"]["verification"] == "verified"
    history = db.get_memory(mid)["history"]
    assert history[0]["wallet_signature"]["signature"] == first["signature"].lower()


def test_an_update_must_sign_its_memory_id_and_the_whole_new_version(wallet):
    mid = save(sign(wallet, content()))["memory_id"]
    for wrong in (content(note="ETH broke 3,100.", reason="new high"),  # no memoryId
                  content(memory_id=mid, note="ETH broke 3,100.", reason="old reason")):
        with pytest.raises(m.MemoriaError, match="doesn't match this memory"):
            run(m.update_memory("alice", mid, "ETH broke 3,100.", "new high",
                                wallet_signature=sign(wallet, wrong)))
    assert db.get_memory(mid)["note"] == "ETH broke 3,000." and db.get_memory(mid)["history"] == []


def test_an_update_without_a_wallet_signature_is_server_signed(wallet):
    first = sign(wallet, content())
    mid = save(first)["memory_id"]
    updated = run(m.update_memory("alice", mid, "ETH broke 3,100.", "new high"))
    assert updated["signature_type"] == "server" and "wallet_signature" not in updated
    assert db.get_memory(mid)["history"][0]["wallet_signature"]["signature"] == \
        first["signature"].lower()


def test_changing_a_wallet_signed_memory_shows_it(wallet):
    mid = save(sign(wallet, content()))["memory_id"]
    db.execute("UPDATE memories SET note = 'ETH broke 9,000.' WHERE id = ?", (mid,))
    shown = m._public(db.get_memory(mid))["wallet_signature"]
    assert shown["verification"] == "NOT verified" and "note" in shown["verification_detail"]
    db.execute("UPDATE memories SET note = 'ETH broke 3,000.' WHERE id = ?", (mid,))
    stored = db.get_memory(mid)["wallet_signature"]
    stored["signature"] = stored["signature"][:-4] + "1b1b"
    db.execute("UPDATE memories SET wallet_signature = ? WHERE id = ?", (json.dumps(stored), mid))
    shown = m._public(db.get_memory(mid))["wallet_signature"]
    assert shown["verification"] == "NOT verified"


# ---------- deleting ----------

def test_a_wallet_signed_delete_is_checked_and_logged(wallet):
    mid = save(sign(wallet, content()))["memory_id"]
    message = {"account": m.LOCAL, "agentId": "alice", "memoryId": mid,
               "signedAt": int(time.time()), "nonce": "0x" + secrets.token_hex(32)}
    wrong = sign(wallet, {**message, "memoryId": "mem-other"}, kind="MemoriaDelete")
    with pytest.raises(m.MemoriaError, match="doesn't match this delete"):
        run(m.delete_memory("alice", mid, wallet_signature=wrong))
    assert db.get_memory(mid) is not None
    done = run(m.delete_memory("alice", mid, wallet_signature=sign(wallet, message,
                                                                    kind="MemoriaDelete")))
    assert done == {"deleted": mid, "signature_type": "wallet",
                    "signed_by_wallet": wallet.address.lower()}
    log = [json.loads(line) for line in m.ACTIVITY_FILE.read_text("utf-8").splitlines()]
    (entry,) = [e for e in log if e["action"] == "delete"]
    assert entry["wallet_signature"]["typed_data"]["primaryType"] == "MemoriaDelete"


def test_a_delete_without_a_wallet_signature_works_as_before(wallet):
    mid = save(sign(wallet, content()))["memory_id"]
    assert run(m.delete_memory("alice", mid)) == {"deleted": mid}


# ---------- export, restore and older databases ----------

def test_export_and_restore_keep_the_wallet_signature(wallet):
    given = sign(wallet, content())
    mid = save(given)["memory_id"]
    export = one_part(m.export_memories("alice"))
    assert export["memories"][0]["wallet_signature"]["signature"] == given["signature"].lower()
    run(m.delete_memory("alice", mid))
    assert run(m.restore_memories("alice", export))["restored_count"] == 1
    (row,) = db.query("SELECT id FROM memories")
    shown = m._public(db.get_memory(row["id"]))
    assert shown["signature_type"] == "wallet"
    assert shown["wallet_signature"]["verification"] == "verified"


def test_older_databases_get_the_column(wallet):
    plain = save()["memory_id"]
    path = db.DB_FILE
    db.close()
    raw = sqlite3.connect(path)
    raw.execute("ALTER TABLE memories DROP COLUMN wallet_signature")
    raw.execute("DROP TABLE wallet_signature_nonces")
    raw.commit()
    raw.close()
    assert m._public(db.get_memory(plain))["signature_type"] == "server"
    assert save(sign(wallet, content()))["signature_type"] == "wallet"
