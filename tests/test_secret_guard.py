"""The secret guard: save_memory and update_memory refuse text that holds a private key,
seed phrase or API key (MEMORIA_SECRET_GUARD=refuse, the default), or save it with the
secret replaced by [REDACTED] (MEMORIA_SECRET_GUARD=warn). Every "secret" here is an
obviously fake value made up for these tests."""
import asyncio
import json

import pytest

import billing
import memoria as m
from conftest import everything_stored
from test_billing import actions, chain, on, run_as  # noqa: F401 (fixtures)

# ---------- obviously fake secrets ----------
FAKE_EVM_KEY = "0x" + "deadbeef" * 8
FAKE_SEED = "abandon " * 11 + "about"  # the well-known all-"abandon" test phrase
FAKE = {
    "EVM private key": f"my wallet key is {FAKE_EVM_KEY} keep it",
    "seed phrase": f"Recovery words: {FAKE_SEED}.",
    "Solana private key": "solana " + "Fake" * 22,
    "Bitcoin WIF private key": "btc 5" + "Fake" * 12 + "Fa",
    "Memoria key": "use mem_FAKEFAKEFAKEFAKE0000 for the demo",
    "Resend key": "RESEND re_FAKE_00000000000000000000",
    "sk- API key": "OPENAI sk-FAKEFAKEFAKEFAKEFAKEFAKE",
    "GitHub token": "token ghp_FAKEFAKEFAKEFAKEFAKE0000",
    "AWS access key": "id AKIAFAKEFAKEFAKEFAKE",
    "JWT": "jwt eyJmYWtlZmFrZQ.eyJmYWtlZmFrZQ.ZmFrZWZha2Vz",
}
FAKE_SOLANA_BYTES = "keypair.json: " + json.dumps(list(range(64)))
FAKE_NAMED = "PRIVATE_KEY=FakeFakeFake0123456789abcdefghijkLMN"

TX_HASH = "0x" + "ab" * 32
ADDRESS = "0x" + "12" * 20


@pytest.fixture(autouse=True)
def default_guard(monkeypatch):
    monkeypatch.delenv("MEMORIA_SECRET_GUARD", raising=False)


def save(note, agent="alice", **extra):
    extra.setdefault("reason", "testing")
    extra.setdefault("topic", "project/demo")
    return asyncio.run(m.save_memory(agent, note, **extra))


def update(memory_id, new_note, agent="alice", **extra):
    return asyncio.run(m.update_memory(agent, memory_id, new_note, extra.pop("reason", "fix"),
                                       **extra))


# ---------- what counts as a secret ----------

@pytest.mark.parametrize("rule", sorted(FAKE))
def test_each_kind_of_secret_is_found(rule):
    assert [name for name, _, _ in m.find_secrets(FAKE[rule])] == [rule]


def test_a_solana_byte_array_and_a_random_secret_value_are_found():
    assert m.find_secrets(FAKE_SOLANA_BYTES)[0][0] == "Solana private key"
    assert m.find_secrets(FAKE_NAMED)[0][0] == "secret value"


def test_transaction_hashes_and_addresses_are_not_secrets():
    for text in [f"tx {TX_HASH}", f"Sent it, txn: {TX_HASH}", f"txHash={TX_HASH}",
                 f"transaction confirmed: {TX_HASH}", f"Paid {ADDRESS} from the treasury.",
                 "Fixed the login bug in src/auth.js and ran the tests.",
                 "Uses Bearer authentication.", "password: required", "see mem-1a2b3c4d"]:
        assert m.find_secrets(text) == [], text
    assert m.find_secrets(TX_HASH, tx_hashes_ok=True) == []  # (a source that is just a hash)


def test_fewer_than_12_words_or_capitals_are_not_a_seed_phrase():
    assert m.find_secrets("abandon " * 10 + "about") == []
    assert m.find_secrets(" ".join(["Abandon"] * 12)) == []


def test_the_word_list_is_the_full_bip39_english_list():
    words = m._bip39_words()
    assert len(words) == 2048 and "abandon" in words and "zoo" in words


# ---------- refuse (the default) ----------

@pytest.mark.parametrize("rule", sorted(FAKE))
def test_a_save_holding_a_secret_is_refused_by_rule_and_position(store, rule):
    text = FAKE[rule]
    with pytest.raises(m.MemoriaError) as e:
        save(text)
    message = str(e.value)
    start = m.find_secrets(text)[0][1]
    assert f"note holds what looks like a secret ({rule}, at character {start + 1})" in message
    secret = text[start:m.find_secrets(text)[0][2]]
    assert secret not in message and secret[:12] not in message  # never the value
    assert m.db.all_memories() == []


def test_every_field_is_checked(store):
    with pytest.raises(m.MemoriaError, match=r"^reason holds .*EVM private key"):
        save("A fine note.", reason=FAKE["EVM private key"])
    with pytest.raises(m.MemoriaError, match=r"^topic holds .*Memoria key"):
        save("A fine note.", topic="mem_FAKEFAKEFAKEFAKE0000")
    with pytest.raises(m.MemoriaError, match=r"^source holds .*seed phrase"):
        save("A fine note.", source=FAKE_SEED)
    assert m.db.all_memories() == []


def test_an_update_holding_a_secret_is_refused_and_the_memory_is_unchanged(store):
    saved = save("Deploys go out on Fridays.")
    for kwargs in ({"new_note": FAKE["seed phrase"]},
                   {"new_note": "ok", "reason": FAKE["Resend key"]},
                   {"new_note": "ok", "topic": "mem_FAKEFAKEFAKEFAKE0000"}):
        with pytest.raises(m.MemoriaError, match="looks like a secret"):
            update(saved["memory_id"], kwargs.pop("new_note"), **kwargs)
    kept = m.db.get_memory(saved["memory_id"])
    assert kept["note"] == "Deploys go out on Fridays." and kept["history"] == []


def test_a_secret_never_reaches_the_activity_log(store):
    with pytest.raises(m.MemoriaError):
        save(FAKE["EVM private key"])
    log = m.ACTIVITY_FILE.read_text("utf-8") if m.ACTIVITY_FILE.exists() else ""
    assert "deadbeef" not in log


def test_an_unknown_mode_means_refuse(store, monkeypatch):
    monkeypatch.setenv("MEMORIA_SECRET_GUARD", "off")
    with pytest.raises(m.MemoriaError):
        save(FAKE["EVM private key"])


# ---------- transaction hashes and addresses still save ----------

def test_a_transaction_hash_and_an_address_still_save(store):
    note = f"Paid {ADDRESS}; tx {TX_HASH} confirmed."
    saved = save(note, source=TX_HASH)
    assert saved["note"] == note and saved["source"] == TX_HASH
    assert "secret_warning" not in saved
    updated = update(saved["memory_id"], f"Refunded to {ADDRESS}, transaction {TX_HASH}.")
    assert TX_HASH in updated["note"] and ADDRESS in updated["note"]


# ---------- warn ----------

def test_warn_saves_with_the_secret_redacted_and_tells_the_agent(store, monkeypatch):
    monkeypatch.setenv("MEMORIA_SECRET_GUARD", "warn")
    saved = save(f"Wallet {FAKE_EVM_KEY} paid {ADDRESS}; tx {TX_HASH}.",
                 reason=f"Written down - {FAKE_SEED}")  # ("seed" is a BIP-39 word)
    assert saved["note"] == f"Wallet [REDACTED] paid {ADDRESS}; tx {TX_HASH}."
    assert saved["reason"] == "Written down - [REDACTED]"
    assert saved["verification"] == "verified"  # signed as redacted
    warning = saved["secret_warning"]
    assert "note holds what looks like a secret (EVM private key, at character 8)" in warning
    assert "reason holds what looks like a secret (seed phrase" in warning
    assert "[REDACTED]" in warning and "deadbeef" not in warning and "abandon" not in warning
    stored = everything_stored()
    assert "deadbeef" not in stored and "abandon abandon" not in stored

    updated = update(saved["memory_id"], f"Now {FAKE['Memoria key']}")
    assert updated["note"] == "Now use [REDACTED] for the demo"
    assert "Memoria key" in updated["secret_warning"]
    assert "FAKEFAKE" not in everything_stored()


def test_warn_without_a_secret_adds_no_warning(store, monkeypatch):
    monkeypatch.setenv("MEMORIA_SECRET_GUARD", "warn")
    assert "secret_warning" not in save("Deploys go out on Fridays.")


# ---------- credits ----------

def test_a_refused_save_or_update_uses_no_credit(on, memoria_url, monkeypatch):
    charges = []
    real_charge = billing.charge
    monkeypatch.setattr(billing, "charge", lambda *a: charges.append(a) or real_charge(*a))

    async def work(mem):
        saved = await mem.save("Deploys go out on Fridays.", reason="r", topic="project/demo")
        with pytest.raises(Exception, match=r"EVM private key, at character 18"):
            await mem.save(FAKE["EVM private key"], reason="r", topic="project/demo")
        with pytest.raises(Exception, match="seed phrase"):
            await mem.update(saved["memory_id"], FAKE["seed phrase"], reason="r")
    run_as(on["acme/trader"], memoria_url, work)
    assert len(charges) == 1  # only the good save was charged: refusals never got that far
    assert actions() == 20 - 1


def test_a_refusal_inside_memoria_is_given_back_too(on, memoria_url, monkeypatch):
    # Even if the check before charging were skipped, the refusal gives the action back.
    async def skipped(**fields):
        return None
    import server
    monkeypatch.setattr(server, "_secrets_ok", skipped)

    async def work(mem):
        with pytest.raises(Exception, match="looks like a secret"):
            await mem.save(FAKE["Resend key"], reason="r", topic="project/demo")
    run_as(on["acme/trader"], memoria_url, work)
    assert actions() == 20


# ---------- restore_memories ----------

def export_with_secrets(monkeypatch, agent="alice", account=m.LOCAL):
    """A signed export holding obviously fake secrets, as if its memories were saved before
    the guard existed. Returns (export, {name: memory ID})."""
    real_guard = m._guard_secrets
    monkeypatch.setattr(m, "_guard_secrets", lambda fields: (fields, None))
    ids = {
        "clean": save(f"Paid {ADDRESS}; tx {TX_HASH}.", agent=agent, account=account,
                      source=TX_HASH)["memory_id"],
        "evm": save(FAKE["EVM private key"], agent=agent, account=account)["memory_id"],
        "seed": save("Fine note.", agent=agent, account=account,
                     reason=FAKE["seed phrase"])["memory_id"],
        "old": save("Fine for now.", agent=agent, account=account)["memory_id"],
    }
    update(ids["old"], "Rotated: nothing secret here now.", agent=agent, account=account)
    mem = m.db.get_memory(ids["old"])  # (an earlier version that held a key)
    mem["history"][0]["note"] = FAKE["Memoria key"]
    m.db.put_memory(mem)
    monkeypatch.setattr(m, "_guard_secrets", real_guard)  # (the guard is back on)
    export = asyncio.run(m.export_memories(agent, account=account))
    assert export["part_count"] == 1
    for mid in ids.values():
        asyncio.run(m.delete_memory(agent, mid, account=account))
    return export["parts"][0], ids


def test_a_restore_holding_secrets_is_refused_whole_listing_memories_and_rules(store, monkeypatch):
    part, ids = export_with_secrets(monkeypatch)
    with pytest.raises(m.MemoriaError) as e:
        asyncio.run(m.restore_memories("alice", part))
    message = str(e.value)
    assert message.startswith("Nothing was restored, and no actions were used:")
    assert f"{ids['evm']}: note holds what looks like a secret (EVM private key, at character 18)" \
        in message
    assert f"{ids['seed']}: reason holds what looks like a secret (seed phrase" in message
    assert f"{ids['old']}: history 1 note holds what looks like a secret (Memoria key" in message
    assert ids["clean"] not in message  # a tx hash and an address are fine
    for value in ("deadbeef", "abandon", "FAKEFAKE"):
        assert value not in message
    assert m.db.all_memories() == []  # nothing restored, not even the clean memory


def test_a_whole_export_is_checked_part_by_part_before_any_part_is_restored(store, monkeypatch):
    part, ids = export_with_secrets(monkeypatch)
    clean = {**part, "memories": [mem for mem in part["memories"] if mem["id"] == ids["clean"]]}
    with pytest.raises(m.MemoriaError, match=rf"part 2, {ids['evm']}: note holds"):
        asyncio.run(m.restore_memories("alice", {"parts": [clean, part]}))
    assert m.db.all_memories() == []  # not even part 1


def test_a_strange_memory_id_is_never_shown(store, monkeypatch):
    part, ids = export_with_secrets(monkeypatch)
    for mem in part["memories"]:
        if mem["id"] == ids["evm"]:
            mem["id"] = "re_FAKE_00000000000000000000"  # (it isn't shown, so it can't leak)
    with pytest.raises(m.MemoriaError) as e:
        asyncio.run(m.restore_memories("alice", part))
    assert "re_FAKE" not in str(e.value) and "memory " in str(e.value)


def test_a_refused_restore_uses_no_action(on, monkeypatch):
    import server
    part, _ = export_with_secrets(monkeypatch, agent="trader", account="acme")
    start = actions("globex")

    class Ctx:  # what MCP hands the tool: the caller, as proven by its key
        headers = {server.AGENT_HEADER: "analyst", server.ACCOUNT_HEADER: "globex"}
    with pytest.raises(Exception, match="Nothing was restored, and no actions were used"):
        asyncio.run(server.restore_memories(part, Ctx()))
    assert actions("globex") == start and m.db.count_memories("globex") == 0


def test_warn_restores_with_secrets_redacted_and_says_which(store, monkeypatch):
    part, ids = export_with_secrets(monkeypatch)
    monkeypatch.setenv("MEMORIA_SECRET_GUARD", "warn")
    result = asyncio.run(m.restore_memories("alice", part))
    assert result["restored_count"] == 4
    by_origin = {r["restored_from"]: m.db.get_memory(r["memory_id"]) for r in result["restored"]}
    assert by_origin[ids["clean"]]["id"] == ids["clean"]  # untouched: back as it was
    assert by_origin[ids["evm"]]["note"] == "my wallet key is [REDACTED] keep it"
    assert by_origin[ids["seed"]]["reason"] == "Recovery words: [REDACTED]."
    assert by_origin[ids["old"]]["history"][0]["note"] == "use [REDACTED] for the demo"
    for name in ("evm", "seed", "old"):  # a re-signed copy, since the old signature can't fit
        copy_ = by_origin[ids[name]]
        assert copy_["restored_from"] == ids[name] and m._public(copy_)["verification"] == "verified"
    warning = result["secret_warning"]
    assert f"{ids['evm']}: note holds what looks like a secret (EVM private key" in warning
    assert ids["clean"] not in warning and "[REDACTED]" in warning
    stored = everything_stored()
    for value in ("deadbeef", "abandon abandon", "FAKEFAKE"):
        assert value not in stored and value not in warning
