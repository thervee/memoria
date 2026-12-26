"""Decisions linked to a signed policy: save_memory's optional policy_id.

A policy is an ordinary memory signed by a linked wallet, with an end date. A decision saved
with its ID keeps which version it followed (inside its own signed content) and that version's
receipt, so the decision's receipt proves both, also once the policy is changed or deleted.
Every wallet is a throwaway made for the test; nothing touches a real chain.
"""
import asyncio
import copy
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from hashlib import sha256

import pytest
from eth_account import Account

import anchors
import db
import memoria as m
import receipts
import walletsig
from conftest import settle
from memoria_client import Memoria
from test_anchors import anchor_settings, begin, chain, deployed  # noqa: F401 (fixtures)
from test_export_restore import one_part
from test_receipts import (  # noqa: F401 (fixtures)
    actions, check, dry, names, on_billing, rpc_for, soon, tampered)
from test_wallet_signatures import content, link, sign

ENDS = (datetime.now(timezone.utc) + timedelta(days=30)).date().isoformat()
ENDS_STORED = ENDS + "T23:59:59+00:00"
RULES = {"note": "Trade at most 100 USDG a day.", "reason": "The owner's rules.",
         "topic": "policy/spending"}
BASE = ["content", "memoria"]
POLICY = ["policy link", "policy", "policy in date"]


def run(coro):
    return asyncio.run(coro)


def save(agent="alice", note="Bought 50 USDG of ETH.", wallet=None, account=m.LOCAL, **extra):
    """A decision (wallet-signed when a wallet is given)."""
    if wallet:
        extra["wallet_signature"] = sign(wallet, content(
            agent, account, note=note, source=extra.get("source") or ""))
    return run(m.save_memory(agent, note, "price feed", "crypto/eth", account=account, **extra))


def save_policy(wallet, agent="alice", account=m.LOCAL, **extra):
    return run(m.save_memory(
        agent, **RULES, account=account, valid_until=ENDS, wallet_signature=sign(wallet, content(
            agent, account, valid_until=ENDS_STORED, **RULES)), **extra))["memory_id"]


def rewrite(memory_id, wallet, **changes):
    """Store the memory as if it had been saved like this, signed by its agent and wallet."""
    mem = {**db.get_memory(memory_id), **changes}
    message = content(mem["agent_id"], m.account_of(mem), note=mem["note"], reason=mem["reason"],
                      topic=mem["topic"], valid_until=mem.get("valid_until") or "")
    signed = sign(wallet, message)
    mem["wallet_signature"] = {"address": wallet.address.lower(), "signature": signed["signature"],
                               "typed_data": walletsig.typed_data("MemoriaMemory", message)}
    resign(mem)


def resign(mem):
    m._sign(mem, m.identity.principal(m.account_of(mem), mem["agent_id"]))
    db.put_memory(mem)


def signed_fields(mem):
    return json.loads(m._signed_content(mem).split(b"|", 1)[1])


def receipt_of(saved, agent="alice", **kw):
    return run(m.get_receipt(agent, saved["memory_id"], **kw))


def nonces():
    return db.query("SELECT COUNT(*) FROM wallet_signature_nonces")[0][0]


@pytest.fixture
def wallet(store):
    w = Account.create()
    link(w)
    return w


@pytest.fixture
def policy(wallet):
    return save_policy(wallet)


# ---------- saving a linked decision ----------

def test_a_decision_keeps_signs_and_shows_the_policy_it_follows(wallet, policy):
    kept = db.get_memory(policy)
    saved = save(policy_id=policy)
    expected = {"policy_id": policy, "policy_version": 1,
                "policy_sha256": sha256(m._signed_content(kept)).hexdigest(),
                "policy_signer": wallet.address.lower(), "policy_valid_until": ENDS_STORED}
    assert saved["policy"] == {**expected, "policy_status": "active"}
    assert saved["verification"] == "verified" and saved["signature_type"] == "server"
    mem = db.get_memory(saved["memory_id"])
    stored = dict(mem["policy_link"])
    assert stored.pop("policy_receipt") == anchors.receipt(
        policy, 1, m._signed_content(kept), kept["signature"], kept["wallet_signature"])
    assert stored == expected
    assert signed_fields(mem)["policy"] == {k.removeprefix("policy_"): v
                                            for k, v in expected.items()}
    receipt = saved["receipt"]
    assert receipt["policy"] == {**expected, "receipt": mem["policy_link"]["policy_receipt"]}
    assert receipt == receipt_of(saved)
    result = check(receipt)
    assert result["ok"] and names(result) == BASE + POLICY
    assert "for the policy, the leaf, proof and chain" in result["summary"]
    listed = run(m.list_memories("alice"))
    assert [x["policy"] for x in listed if "policy" in x] == [saved["policy"]]


def test_the_policy_shows_as_expired_once_its_end_date_passes(policy):
    saved = save(policy_id=policy)
    mem = db.get_memory(saved["memory_id"])
    mem["policy_link"]["policy_valid_until"] = "2020-01-01T00:00:00+00:00"
    assert m._public(mem)["policy"]["policy_status"] == "expired"


def test_an_updated_policy_links_its_current_version(wallet, policy):
    run(m.update_memory("alice", policy, "Trade at most 200 USDG a day.", "raised",
                        wallet_signature=sign(wallet, content(
                            memory_id=policy, note="Trade at most 200 USDG a day.",
                            reason="raised", topic=RULES["topic"], valid_until=ENDS_STORED))))
    saved = save(policy_id=policy)
    assert saved["policy"]["policy_version"] == 2 and check(saved["receipt"])["ok"]


# ---------- refusals: nothing saved, nothing used ----------

def refuse(match, account=m.LOCAL, agent="alice", **kw):
    before = (len(db.all_memories()), db.writes_today(account, m._now()[:10]), nonces())
    with pytest.raises(m.MemoriaError, match=match):
        save(agent, account=account, **kw)
    assert (len(db.all_memories()), db.writes_today(account, m._now()[:10]), nonces()) == before


@pytest.mark.parametrize("change, match", [
    (dict(wallet_signature=None), "isn't signed by a wallet"),
    (dict(note="Trade anything."), "wallet signature is NOT verified"),
    (dict(unverified_origin={"signed_by": "x/y"}), "unverified origin"),
])
def test_a_policy_without_a_good_wallet_signature_is_refused(store, devs, change, match):
    w = Account.create()
    link(w, "trader", "acme")
    policy = save_policy(w, "trader", "acme")
    assert db.writes_today("acme", m._now()[:10]) == 1
    resign({**db.get_memory(policy), **change})
    refuse(match, "acme", "trader", policy_id=policy)


@pytest.mark.parametrize("change, match", [
    (dict(valid_until=None), "no valid_until"),
    (dict(valid_until="2020-01-01T00:00:00+00:00"), "expired at 2020-01-01"),
])
def test_a_policy_without_an_end_date_or_past_it_is_refused(store, devs, change, match):
    w = Account.create()
    link(w, "trader", "acme")
    policy = save_policy(w, "trader", "acme")
    rewrite(policy, w, **change)
    assert walletsig.verification(db.get_memory(policy))["verification"] == "verified"
    refuse(match, "acme", "trader", policy_id=policy)


def test_a_policy_that_follows_a_policy_is_refused(wallet, policy):
    source = f"memoria-policy:{policy}"
    linked = run(m.save_memory("alice", **RULES, valid_until=ENDS, source=source,
                               policy_id=policy, wallet_signature=sign(wallet, content(
                                   valid_until=ENDS_STORED, source=source, **RULES))))
    refuse("follows a policy itself", policy_id=linked["memory_id"])


@pytest.mark.parametrize("bad", ["policy", "mem-XYZ", "mem-" + "a" * 32 + "\n", 7, False,
                                 ["mem-" + "a" * 32]])
def test_a_policy_id_that_isnt_a_memory_id_is_refused(store, bad):
    refuse("policy_id must be a memory ID", policy_id=bad)


def test_a_policy_you_cant_read_looks_the_same_as_one_that_doesnt_exist(store, devs):
    w = Account.create()
    link(w, "trader", "acme")
    policy = save_policy(w, "trader", "acme", visibility="shared", shared_with=["analyst"])
    private = save_policy(w, "trader", "acme")
    missing = "mem-" + "0" * 32
    for account, agent, policy_id in (("acme", "trader", missing), ("acme", "analyst", private),
                                      ("globex", "trader", policy),
                                      ("globex", "analyst", policy)):
        refuse(f"^No policy with ID '{policy_id}' that you can read.$", account, agent,
               policy_id=policy_id)
    # shared with another agent of the same account: that agent's decisions can follow it
    saved = save("analyst", account="acme", policy_id=policy)
    assert saved["policy"]["policy_signer"] == w.address.lower()
    assert check(saved["receipt"])["ok"]


def test_a_policy_whose_own_receipt_wouldnt_check_out_is_refused(wallet, policy):
    mem = db.get_memory(policy)
    mem["created_at"] = "2020-01-01T00:00:00+00:00"  # (Memoria's signature no longer fits)
    db.put_memory(mem)
    refuse("its receipt doesn't check out", policy_id=policy)


def test_the_tool_takes_policy_id_and_a_refusal_costs_nothing(on_billing, memoria_url):
    w = Account.create()
    link(w, "trader", "acme")
    policy = save_policy(w, "trader", "acme")
    fields = {"note": "Bought ETH.", "reason": "price feed", "topic": "crypto/eth"}

    async def work():
        async with Memoria(api_key=on_billing["acme/trader"], url=memoria_url) as mem:
            await mem._call("save_memory", **fields)  # (starts the account's balance)
            before = actions()
            with pytest.raises(Exception, match="No policy with ID"):
                await mem._call("save_memory", policy_id="mem-" + "0" * 32, **fields)
            assert actions() == before
            return await mem._call("save_memory", policy_id=policy, **fields)
    assert run(work())["policy"]["policy_id"] == policy


# ---------- wallet-signed decisions name their policy in source ----------

def test_a_wallet_signed_decision_must_name_its_policy_as_its_source(wallet, policy):
    for source in (None, "https://example.com", f"memoria-policy:{policy} ok",
                   f"memoria-policy:mem-{'0' * 32}"):
        refuse(f"source exactly 'memoria-policy:{policy}'", wallet=wallet, source=source,
               policy_id=policy)
    saved = save(wallet=wallet, source=f"memoria-policy:{policy}", policy_id=policy)
    assert saved["signature_type"] == "wallet" and saved["signed_by"] == wallet.address.lower()
    result = check(saved["receipt"])
    assert result["ok"] and names(result) == BASE + ["wallet"] + POLICY
    assert save(source="https://example.com", policy_id=policy)["source"] == "https://example.com"


def test_a_wallet_signed_update_needs_that_source_too(wallet, policy):
    def update(saved, source):
        return run(m.update_memory("alice", saved["memory_id"], "Sold.", "price feed",
                                   wallet_signature=sign(wallet, content(
                                       memory_id=saved["memory_id"], note="Sold.",
                                       source=source))))
    plain = save(source="feed", policy_id=policy)
    used = nonces()
    with pytest.raises(m.MemoriaError, match="must have source exactly"):
        update(plain, "feed")
    assert nonces() == used and not db.get_memory(plain["memory_id"]).get("history")
    named = f"memoria-policy:{policy}"
    assert check(update(save(source=named, policy_id=policy), named)["receipt"])["ok"]


# ---------- later changes ----------

def test_updating_a_decision_keeps_its_policy(dry, policy_dry):
    saved = save(policy_id=policy_dry)
    link_before = db.get_memory(saved["memory_id"])["policy_link"]
    updated = run(m.update_memory("alice", saved["memory_id"], "Sold it.", "price feed"))
    assert updated["policy"] == saved["policy"] and updated["verification"] == "verified"
    mem = db.get_memory(saved["memory_id"])
    assert mem["policy_link"] == link_before
    assert signed_fields(mem)["policy"]["id"] == policy_dry
    assert names(check(updated["receipt"])) == BASE + POLICY
    # the old version's content isn't kept: what needs it is named as not checked
    old = check(receipt_of(saved, version=1))
    assert old["ok"] and names(old) == ["policy"]
    assert "that the decision's content names this policy" in old["summary"]


@pytest.fixture
def policy_dry(dry):
    w = Account.create()
    link(w)
    return save_policy(w)


@pytest.mark.parametrize("change", ["update", "delete", "delete and lose its leaf"])
def test_the_receipt_still_proves_a_policy_changed_or_deleted_later(dry, policy_dry, change):
    saved = save(policy_id=policy_dry)
    if change == "update":
        run(m.update_memory("alice", policy_dry, "No trading.", "stop"))
    else:
        run(m.delete_memory("alice", policy_dry))
    anchors.build_batches(soon())
    snapshot = db.get_memory(saved["memory_id"])["policy_link"]["policy_receipt"]
    if change == "delete and lose its leaf":
        db.execute("UPDATE anchor_leaves SET memory_id = 'gone' WHERE memory_id = ?",
                   (policy_dry,))
    receipt = receipt_of(saved)
    own = receipt["policy"]["receipt"]
    assert RULES["note"] in own["signed_content"]
    if change == "delete and lose its leaf":
        assert own == snapshot and own["status"] == "waiting_for_batch"
    else:
        assert own["status"] == "batched" and own["anchor"]["proof"]
    assert check(receipt)["ok"]


def test_after_the_batch_both_receipts_have_their_proof(dry, policy_dry):
    saved = save(policy_id=policy_dry)
    assert saved["receipt"]["policy"]["receipt"]["status"] == "waiting_for_batch"
    anchors.build_batches(soon())
    receipt = receipt_of(saved)
    leaf = receipt["leaf"]["data"]
    assert leaf["content_sha256"] == sha256(receipt["signed_content"].encode()).hexdigest()
    result = check(receipt)
    assert result["ok"] and names(result) == BASE + ["leaf", "proof"] + POLICY
    own = check(receipt["policy"]["receipt"])
    assert own["ok"] and names(own) == BASE + ["wallet", "leaf", "proof"]
    assert "content, memoria, wallet, leaf, proof" in result["checks"][-2]["detail"]
    assert receipt["policy"]["receipt"] == {
        **run(m.get_receipt("alice", policy_dry))}


def test_the_policys_transaction_is_checked_on_chain_too(store, chain, monkeypatch):  # noqa: F811
    deployed(chain, monkeypatch)
    begin()
    w = Account.create()
    link(w)
    saved = save(policy_id=save_policy(w))
    anchors.build_batches(soon())
    run(anchors.post_pending())
    receipt, rpc = receipt_of(saved), rpc_for(chain("robinhood"))
    assert receipt["policy"]["receipt"]["status"] == "anchored"
    assert check(receipt, rpc=rpc, rpc_url="local")["summary"] == "Every check passed."
    receipt["policy"]["receipt"]["anchor"]["posts"][0]["contract"] = "0x" + "33" * 20
    assert names(check(receipt, rpc=rpc, rpc_url="local"), ok=False) == ["policy"]


# ---------- offline: anything changed is caught ----------

@pytest.fixture
def linked(dry):
    w = Account.create()
    link(w)
    policy = save_policy(w)
    saved = save(wallet=w, source=f"memoria-policy:{policy}", policy_id=policy)
    anchors.build_batches(soon())
    return receipt_of(saved)


@pytest.mark.parametrize("change, fails", [
    (lambda r: r["policy"].update(policy_sha256="0" * 64), ["policy link", "policy"]),
    (lambda r: r["policy"].update(policy_signer="0x" + "11" * 20), ["policy link", "policy"]),
    (lambda r: r["policy"].update(policy_version=2), ["policy link", "policy"]),
    (lambda r: r["policy"].update(policy_id="mem-" + "0" * 32), ["policy link", "policy"]),
    (lambda r: r["policy"].update(policy_valid_until="2099-01-01T00:00:00+00:00"),
     ["policy link", "policy"]),
    (lambda r: r["policy"].pop("receipt"), ["policy"]),
    (lambda r: r["policy"]["receipt"].update(policy={}), ["policy"]),
    (lambda r: r["policy"]["receipt"].update(wallet_signature=None, leaf=None), ["policy"]),
    (lambda r: r["policy"]["receipt"].update(signed_content=None), ["policy"]),
    (lambda r: r["policy"]["receipt"].update(signed_content=r["policy"]["receipt"][
        "signed_content"].replace("100", "900")), ["policy"]),
    (lambda r: r["policy"]["receipt"]["leaf"].update(salt="0x" + "00" * 32), ["policy"]),
    (lambda r: r["policy"]["receipt"]["anchor"].update(root="0x" + "22" * 32), ["policy"]),
    (lambda r: r.update(signed_content=r["signed_content"].replace("50 USDG", "90 USDG")),
     ["content", "memoria", "policy link", "policy in date"]),
    (lambda r: r["wallet_signature"]["typed_data"]["message"].update(source="feed"),
     ["wallet", "policy link"]),
    (lambda r: r.update(policy=None), ["policy link", "policy", "policy in date"]),
])
def test_any_change_to_the_policy_part_fails(linked, change, fails):
    result = check(linked)
    assert result["ok"] and names(result) == BASE + ["wallet", "leaf", "proof"] + POLICY
    result = tampered(linked, change)
    assert not result["ok"] and names(result, ok=False) == fails


def test_a_decision_dated_after_the_policys_end_fails_only_that_check(policy):
    saved = save(policy_id=policy)
    mem = db.get_memory(saved["memory_id"])
    mem["created_at"] = (datetime.fromisoformat(ENDS_STORED) + timedelta(seconds=1)).isoformat()
    resign(mem)
    assert names(check(receipt_of(saved)), ok=False) == ["policy in date"]
    mem["created_at"] = ENDS_STORED
    resign(mem)
    assert check(receipt_of(saved))["ok"]


def test_the_command_line_prints_the_policy_checks(policy, tmp_path, capsys):
    path = tmp_path / "decision.json"
    path.write_text(json.dumps(save(policy_id=policy)), encoding="utf-8")
    assert receipts._main(["verify", str(path), "--no-chain"]) == 0
    out = capsys.readouterr().out
    assert all(f"ok    {name}" in out for name in POLICY)


# ---------- everything else is as before ----------

RESULT_KEYS = {
    "verification", "verification_detail", "signed_by_author", "memory_id", "account", "topic",
    "note", "reason", "source", "has_source", "signature_type", "confidence", "saved_by",
    "saved_at", "updated_by", "updated_at", "times_updated", "visibility", "shared_with",
    "share_expires_at", "valid_until", "project", "word_search_only", "stale", "processing",
    "signed_by", "public_key", "receipt"}
RECEIPT_KEYS = ["type", "receipt_version", "memory_id", "version", "status", "status_detail",
                "signed_content", "content_sha256", "server_signature", "wallet_signature",
                "leaf", "anchor", "how_to_verify"]


@pytest.mark.parametrize("extra", [{}, {"policy_id": None}, {"policy_id": ""},
                                   {"policy_id": "  "}])
def test_a_memory_without_a_policy_is_exactly_as_before(store, extra):
    saved = save(**extra)
    mem = db.get_memory(saved["memory_id"])
    assert set(saved) == RESULT_KEYS and "policy_link" not in mem
    assert m._signed_content(mem) == ("memoria-memory-v1|" + json.dumps(
        {f: mem.get(f) for f in m.SIGNED_FIELDS}, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"))).encode()
    assert list(saved["receipt"]) == RECEIPT_KEYS
    result = check(saved["receipt"])
    assert result["ok"] and names(result) == BASE and len(result["checks"]) == 2


def test_a_schema_13_database_gets_the_column_and_its_memories_still_verify(store):
    saved = save()
    db.close()
    raw = sqlite3.connect(db.DB_FILE)
    raw.execute("ALTER TABLE memories DROP COLUMN policy_link")
    raw.execute("PRAGMA user_version=13")
    raw.commit()
    raw.close()
    mem = db.get_memory(saved["memory_id"])  # (opening it adds the column)
    assert "policy_link" in {r[1] for r in db.query("PRAGMA table_info(memories)")}
    assert db.query("PRAGMA user_version")[0][0] == db.SCHEMA_VERSION == 14
    assert m._public(mem)["verification"] == "verified" and "policy" not in m._public(mem)
    assert receipt_of(saved) == saved["receipt"] and check(saved["receipt"])["ok"]


# ---------- export and restore ----------

def test_export_and_restore_keep_the_policy(store, devs, wallet, policy):
    saved = save(wallet=wallet, source=f"memoria-policy:{policy}", policy_id=policy)
    plain = save(note="Held.", policy_id=policy)
    before = {i: db.get_memory(i) for i in (saved["memory_id"], plain["memory_id"])}
    export = one_part(m.export_memories("alice"))
    for memory_id in (*before, policy):
        run(m.delete_memory("alice", memory_id))
    run(settle())
    assert run(m.restore_memories("alice", export))["restored_count"] == 3
    for memory_id, mem in before.items():
        back = db.get_memory(memory_id)
        assert back["policy_link"] == mem["policy_link"]
        assert back["signature"] == mem["signature"]
        assert m._public(back)["verification"] == "verified"
        assert check(run(m.get_receipt("alice", memory_id)))["ok"]
    # into another account: a copy signed again by its new owner, still following the policy
    out = run(m.restore_memories("trader", export, account="acme"))
    copy_id = next(r["memory_id"] for r in out["restored"]
                   if r["restored_from"] == plain["memory_id"])
    mem = db.get_memory(copy_id)
    assert mem["policy_link"] == before[plain["memory_id"]]["policy_link"]
    assert signed_fields(mem)["policy"]["id"] == policy
    assert m._public(mem)["verification"] == "verified"
    assert check(run(m.get_receipt("trader", copy_id, account="acme")))["ok"]


@pytest.mark.parametrize("change", [
    lambda p: p.pop("policy_signer"),
    lambda p: p.update(extra=1),
    lambda p: p.update(policy_id=5),
    lambda p: p.update(policy_version=True),
    lambda p: p.update(policy_valid_until="soon"),
    lambda p: p.update(policy_receipt=None),
    lambda p: p["policy_receipt"].update(signed_content="other"),
])
def test_a_malformed_policy_in_an_export_is_refused(policy, change):
    save(policy_id=policy)
    export = one_part(m.export_memories("alice"))
    (mem,) = [x for x in export["memories"] if x.get("policy_link")]
    assert m._check_exported_memory(mem, m.LOCAL, "alice") is None
    bad = copy.deepcopy(mem)
    change(bad["policy_link"])
    assert m._check_exported_memory(bad, m.LOCAL, "alice") == "its policy_link isn't valid"
