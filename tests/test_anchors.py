"""Hourly anchors (anchors.py): off by default, the genesis batch, recording each change,
hourly batches and their Merkle roots, the public /anchors pages, and posting to the real
MemoriaAnchor contract on a local test chain (py-evm, in this process). Nothing here
touches a real chain, deploys anything real or uses a real wallet: every key is a
throwaway made for the test."""
import ast
import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

import pytest
from eth_abi import decode, encode
from eth_account import Account
from eth_tester import EthereumTester, PyEVMBackend
from eth_tester.exceptions import TransactionFailed, TransactionNotFound
from eth_utils import keccak
from starlette.testclient import TestClient

import anchors
import db
import memoria as m
import server
import walletsig
from test_wallet_signatures import content, link, sign

ROOT = Path(__file__).resolve().parent.parent
ARTIFACT = json.loads((ROOT / "contracts" / "MemoriaAnchor.json").read_text(encoding="utf-8"))
SOON = datetime.now(timezone.utc) + timedelta(hours=1, minutes=1)  # (past the current hour)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def anchor_settings(monkeypatch):
    for name in ("MEMORIA_ANCHORS", "MEMORIA_ANCHOR_NETWORKS", "MEMORIA_ANCHOR_CONTRACTS",
                 "MEMORIA_ANCHOR_KEY", "MEMORIA_ANCHOR_RPCS", "MEMORIA_ANCHOR_MAX_GWEI"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(anchors, "_warned", set())
    monkeypatch.setattr(anchors, "_task", None)


def save(note="ETH broke 3,000.", agent="alice", **extra):
    return run(m.save_memory(agent, note, "price feed", "crypto/eth", **extra))


def leaves():
    return [dict(r) for r in db.query("SELECT * FROM anchor_leaves ORDER BY id")]


def batches():
    return [dict(r) for r in db.query("SELECT * FROM anchor_batches ORDER BY batch")]


def begin():
    """What Memoria does when it starts with anchoring on (memoria.start_anchoring)."""
    return run(m._locked(lambda: anchors.genesis(db.all_memories(), m._signed_content)))


@pytest.fixture
def dry(store, monkeypatch):
    monkeypatch.setenv("MEMORIA_ANCHORS", "dry-run")
    return store


# ---------- off by default ----------

def test_off_by_default_nothing_is_recorded_built_or_started(store):
    assert anchors.settings()["mode"] == "off"
    mem = save()
    run(m.update_memory("alice", mem["memory_id"], "ETH broke 3,100.", "newer"))
    run(m.delete_memory("alice", mem["memory_id"]))

    async def started():
        m.start_anchoring()
        return anchors._task
    assert run(started()) is None  # (no hourly job at all)
    assert leaves() == [] and batches() == []
    assert anchors.build_batches(SOON) == []
    page = TestClient(server.build_app()).get("/anchors")
    assert page.status_code == 200 and "Anchoring is off" in page.text


@pytest.mark.parametrize("value", ["yes", "ON!", "true"])
def test_an_unknown_setting_means_off(store, monkeypatch, capsys, value):
    monkeypatch.setenv("MEMORIA_ANCHORS", value)
    assert anchors.mode() == "off"
    assert "isn't off, dry-run or on" in capsys.readouterr().err


def test_dry_run_records_nothing_before_the_genesis_batch(dry):
    save()
    assert leaves() == []


# ---------- the genesis batch ----------

def test_genesis_records_every_existing_memory_once(dry):
    first, second = save("one"), save("two", agent="bob")
    run(m.update_memory("alice", first["memory_id"], "one, edited", "newer"))
    assert begin() == 2
    assert begin() is None  # (only ever once)
    rows = leaves()
    assert [r["kind"] for r in rows] == ["genesis", "genesis"]
    assert {r["memory_id"] for r in rows} == {first["memory_id"], second["memory_id"]}
    edited = next(r for r in rows if r["memory_id"] == first["memory_id"])
    stored = db.get_memory(first["memory_id"])
    assert edited["version"] == 2  # (its current version)
    assert edited["content_sha256"] == sha256(m._signed_content(stored)).hexdigest()
    assert edited["server_signature"] == stored["signature"]["signature"].lower()
    (genesis,) = batches()  # built straight away, on its own
    assert genesis["kind"] == "genesis" and genesis["batch"] == 1
    assert (genesis["first_seq"], genesis["last_seq"], genesis["count"]) == (1, 2, 2)
    assert genesis["previous_root"] == anchors.ZERO_ROOT


def test_genesis_with_no_memories_yet_makes_no_batch(dry):
    assert begin() == 0
    assert batches() == [] and anchors.started()
    save()
    assert [r["kind"] for r in leaves()] == ["version"]


def test_start_anchoring_records_genesis_and_runs_hourly(dry, monkeypatch):
    save()
    rounds = []

    async def go():
        async def fake_round(now=None):
            rounds.append(now)
            raise asyncio.CancelledError  # (stop the loop after its first round)
        monkeypatch.setattr(anchors, "run_once", fake_round)
        m.start_anchoring()
        try:
            await anchors._task
        except asyncio.CancelledError:
            pass
    run(go())
    assert len(rounds) == 1 and [b["kind"] for b in batches()] == ["genesis"]


# ---------- recording changes ----------

def test_every_change_is_recorded_with_its_signatures(dry, monkeypatch):
    begin()
    wallet = Account.create()
    link(wallet)
    signed = sign(wallet, content(note="signed note"))
    mem = save("signed note", wallet_signature=signed)
    plain = save("plain note")
    run(m.update_memory("alice", plain["memory_id"], "plain note, edited", "newer"))
    delete = sign(wallet, walletsig.delete_message(m.LOCAL, "alice", mem["memory_id"],
                                                   signed["signed_at"], "0x" + "77" * 32),
                  kind="MemoriaDelete")
    run(m.delete_memory("alice", mem["memory_id"], wallet_signature=delete))
    export = run(m.export_memories("alice"))
    run(m.delete_memory("alice", plain["memory_id"]))
    run(m.restore_memories("alice", export))
    rows = leaves()
    assert [r["kind"] for r in rows] == ["version", "version", "version", "delete", "delete",
                                         "restore"]
    assert rows[0]["wallet_signature"] == signed["signature"].lower()
    assert rows[1]["wallet_signature"] == ""
    assert rows[2]["version"] == 2 and rows[2]["memory_id"] == plain["memory_id"]
    assert rows[3]["wallet_signature"] == delete["signature"].lower()  # the delete's own
    assert rows[4]["wallet_signature"] == ""
    assert rows[5]["memory_id"] == plain["memory_id"]
    for r in rows:
        assert re.fullmatch(r"0x[0-9a-f]{64}", r["salt"])
    assert len({r["salt"] for r in rows}) == len(rows)  # (a new salt each time)


def test_a_refused_change_records_nothing(dry):
    begin()
    with pytest.raises(m.MemoriaError):
        run(m.update_memory("alice", "mem-nope", "x", "y"))
    with pytest.raises(m.MemoriaError):
        save("my key is 0x" + "ab12" * 16)
    assert leaves() == []


# ---------- batches and roots ----------

def recompute(batch: dict) -> str:
    """The batch's root, worked out again from scratch: the stored leaf data and salts."""
    rows = db.query("SELECT * FROM anchor_leaves WHERE batch = ? ORDER BY seq", (batch["batch"],))
    hashes = []
    for r in rows:
        data = {"v": 1, "seq": r["seq"], "kind": r["kind"], "memory_id": r["memory_id"],
                "version": r["version"], "at": r["recorded_at"],
                "content_sha256": r["content_sha256"], "server_signature": r["server_signature"],
                "wallet_signature": r["wallet_signature"]}
        body = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        h = keccak(b"\x00" + bytes.fromhex(r["salt"][2:]) + body.encode())
        assert "0x" + h.hex() == r["leaf_hash"]
        hashes.append(h)
    while len(hashes) > 1:
        hashes = [keccak(b"\x01" + hashes[i] + hashes[i + 1]) if i + 1 < len(hashes)
                  else hashes[i] for i in range(0, len(hashes), 2)]
    return "0x" + hashes[0].hex()


def test_hourly_batches_follow_on_from_each_other(dry):
    save("before")
    begin()
    for i in range(5):
        save(f"note {i}")
    assert anchors.build_batches() == []  # (this hour isn't over yet)
    assert anchors.build_batches(SOON) == [2]
    for i in range(3):
        save(f"later {i}")
    assert anchors.build_batches(SOON + timedelta(hours=1)) == [3]
    assert anchors.build_batches(SOON + timedelta(hours=2)) == []  # (nothing new: no batch)
    one, two, three = batches()
    assert [(b["first_seq"], b["last_seq"], b["count"]) for b in (one, two, three)] == [
        (1, 1, 1), (2, 6, 5), (7, 9, 3)]
    assert two["previous_root"] == one["root"] and three["previous_root"] == two["root"]
    assert [b["kind"] for b in (one, two, three)] == ["genesis", "hourly", "hourly"]
    for b in (one, two, three):
        assert recompute(b) == b["root"]
    assert [r["seq"] for r in leaves()] == list(range(1, 10))


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5, 7, 8, 9, 16, 33])
def test_merkle_proofs_lead_to_the_root(n):
    hashes = ["0x" + keccak(text=str(i)).hex() for i in range(n)]
    root = anchors.merkle_root(hashes)
    for i, h in enumerate(hashes):
        assert anchors.root_from_proof(h, anchors.merkle_proof(hashes, i)) == root
    if n > 1:
        forged = "0x" + keccak(text="forged").hex()
        assert anchors.root_from_proof(forged, anchors.merkle_proof(hashes, 0)) != root
    with pytest.raises(ValueError):
        anchors.merkle_root([])


def test_a_leaf_cant_pass_as_a_node():
    a, b = "0x" + "11" * 32, "0x" + "22" * 32
    # A two-leaf root is keccak(0x01 || a || b); a leaf is keccak(0x00 || ...), never equal.
    node = "0x" + keccak(b"\x01" + bytes.fromhex(a[2:]) + bytes.fromhex(b[2:])).hex()
    assert anchors.merkle_root([a, b]) == node
    assert anchors.leaf_hash("0x" + "00" * 32, {"x": 1}) != node


# ---------- the public pages ----------

def test_the_pages_list_batches_and_leaves_but_nothing_private(dry):
    mem = save("a private note about my strategy")
    begin()
    save("another private note")
    anchors.build_batches(SOON)
    web = TestClient(server.build_app())
    data = web.get("/anchors.json").json()
    assert data["mode"] == "dry-run" and data["started_at"]
    assert [b["batch"] for b in data["batches"]] == [2, 1]  # newest first
    assert all(b["posts"] == {} for b in data["batches"])
    detail = web.get("/anchors/2.json").json()
    assert [x["seq"] for x in detail["leaves"]] == [2]
    assert anchors.merkle_root([x["leaf"] for x in detail["leaves"]]) == detail["root"]
    page = web.get("/anchors")
    assert "dry-run" in page.text and detail["root"] in page.text
    shown = page.text + json.dumps(data) + json.dumps(detail) + web.get("/anchors/1.json").text
    for row in leaves():
        assert row["salt"] not in shown and row["memory_id"] not in shown
    assert mem["memory_id"] not in shown and "private note" not in shown
    assert web.get("/anchors/9.json").status_code == 404
    assert web.post("/anchors.json").status_code == 405


def test_the_page_shows_times_for_the_visitors_time_zone_and_the_json_stays_utc(dry):
    begin()
    save("a note")
    anchors.build_batches(SOON)
    web = TestClient(server.build_app())
    data = web.get("/anchors.json").json()
    page = web.get("/anchors").text
    for b in data["batches"]:
        at = b["last_at"]
        assert at.endswith("+00:00")  # the JSON is unchanged: UTC
        # (UTC in the tag and on hover; the script turns the text into local time)
        assert f'<time datetime="{at}" title="{at} (UTC)">{at}</time>' in page
    assert web.get("/anchors/1.json").json()["last_at"].endswith("+00:00")
    assert page.count("<script>") == 1 and 'querySelectorAll("time[datetime]")' in page
    assert 'timeZoneName: "short"' in page and 'Last change (<span id="tz">UTC</span>)' in page


def test_the_pages_go_back_page_by_page(dry, monkeypatch):
    monkeypatch.setattr(anchors, "PAGE_SIZE", 2)
    begin()
    for hour in range(1, 6):
        save(f"note {hour}")
        anchors.build_batches(SOON + timedelta(hours=hour))
    web = TestClient(server.build_app())
    first = web.get("/anchors.json").json()
    assert [b["batch"] for b in first["batches"]] == [5, 4]
    second = web.get(first["next_page"]).json()
    assert [b["batch"] for b in second["batches"]] == [3, 2]
    assert web.get(second["next_page"]).json()["batches"][0]["batch"] == 1


# ---------- settings ----------

def test_robinhood_chain_is_the_default_and_base_an_option(monkeypatch):
    assert [n["network"] for n in anchors.settings()["networks"]] == ["robinhood"]
    (rh,) = anchors.settings()["networks"]
    assert rh["chain_id"] == 4663 and rh["rpc_url"] == "https://rpc.mainnet.chain.robinhood.com"
    monkeypatch.setenv("MEMORIA_ANCHOR_NETWORKS", "base")
    assert [(n["network"], n["chain_id"]) for n in anchors.settings()["networks"]] == [
        ("base", 8453)]
    monkeypatch.setenv("MEMORIA_ANCHOR_NETWORKS", "robinhood, base")
    a, b = "0x" + "aa" * 20, "0x" + "bb" * 20
    monkeypatch.setenv("MEMORIA_ANCHOR_CONTRACTS", f"robinhood={a},base={b}")
    monkeypatch.setenv("MEMORIA_ANCHOR_RPCS", "base=https://base.example/rpc")
    monkeypatch.setenv("MEMORIA_RPC_URL", "https://robinhood.example/rpc")
    got = {n["network"]: n for n in anchors.settings()["networks"]}
    assert (got["robinhood"]["contract"], got["base"]["contract"]) == (a, b)
    assert got["base"]["rpc_url"] == "https://base.example/rpc"
    assert got["robinhood"]["rpc_url"] == "https://robinhood.example/rpc"


def test_settings_that_cant_be_read_are_left_out_with_a_warning(monkeypatch, capsys):
    monkeypatch.setenv("MEMORIA_ANCHOR_NETWORKS", "robinhood,mars")
    monkeypatch.setenv("MEMORIA_ANCHOR_CONTRACTS", "robinhood=not-an-address")
    monkeypatch.setenv("MEMORIA_ANCHOR_MAX_GWEI", "-3")
    monkeypatch.setenv("MEMORIA_ANCHOR_KEY", "not a key")
    s = anchors.settings()
    assert [n["network"] for n in s["networks"]] == ["robinhood"]
    assert s["networks"][0]["contract"] is None
    assert s["max_gwei"] == anchors.DEFAULT_MAX_GWEI and s["poster"] is None
    err = capsys.readouterr().err
    for said in ("'mars'", "isn't an address", "MEMORIA_ANCHOR_MAX_GWEI", "isn't a private key"):
        assert said in err


def test_a_bare_contract_address_is_for_the_one_network(monkeypatch):
    monkeypatch.setenv("MEMORIA_ANCHOR_CONTRACTS", "0x" + "Ab" * 20)
    assert anchors.settings()["networks"][0]["contract"] == "0x" + "ab" * 20


def test_the_key_is_never_shown(dry, monkeypatch, capsys):
    poster = Account.create()
    key = poster.key.hex().removeprefix("0x")
    monkeypatch.setenv("MEMORIA_ANCHOR_KEY", key)
    s = anchors.settings()
    assert s["poster"] == poster.address.lower()
    begin()
    web = TestClient(server.build_app())
    shown = json.dumps(s) + web.get("/anchors").text + web.get("/anchors.json").text
    assert poster.address.lower() in shown
    assert key not in shown.lower() and key not in capsys.readouterr().err.lower()


# ---------- the contract on a local test chain ----------

def test_the_contract_json_was_built_from_the_source():
    source = (ROOT / "contracts" / "MemoriaAnchor.sol").read_bytes().replace(b"\r\n", b"\n")
    assert ARTIFACT["source_sha256"] == sha256(source).hexdigest()
    assert ARTIFACT["compiler"].startswith("solc 0.8.28") and "pragma solidity 0.8.28;" in \
        source.decode()
    assert {f["name"] for f in ARTIFACT["abi"] if f["type"] == "function"} == {
        "post", "poster", "lastRoot", "lastSeq", "batches"}


class LocalChain:
    """A local Ethereum chain (py-evm) answering the JSON-RPC calls anchors.py makes."""

    def __init__(self):
        self.t = EthereumTester(PyEVMBackend())
        self.chain_id = self.t.backend.chain.chain_id
        self.funder = self.t.get_accounts()[0]
        self.sent = []

    def fund(self, address, eth=1):
        self.t.send_transaction({"from": self.funder, "to": address, "value": eth * 10 ** 18,
                                 "gas": 21000, "max_fee_per_gas": 10 ** 10,
                                 "max_priority_fee_per_gas": 10 ** 9})

    def network(self, name="robinhood", contract=None):
        label, _, _, explorer = anchors.NETWORKS[name]
        return {"network": name, "label": label, "chain_id": self.chain_id,
                "rpc_url": f"local:{name}", "explorer": explorer, "contract": contract}

    def rpc(self, method, params):
        t = self.t
        if method == "eth_gasPrice":
            return hex(t.get_block_by_number("pending")["base_fee_per_gas"])
        if method == "eth_maxPriorityFeePerGas":
            return hex(10 ** 9)
        if method == "eth_estimateGas":
            return hex(t.estimate_gas(params[0]))
        if method == "eth_getTransactionCount":
            return hex(t.get_nonce(params[0]))
        if method == "eth_sendRawTransaction":
            self.sent.append(params[0])
            return t.send_raw_transaction(params[0])
        if method == "eth_getTransactionReceipt":
            try:
                r = t.get_transaction_receipt(params[0])
            except TransactionNotFound:
                return None
            return {"status": hex(r["status"]), "blockNumber": hex(r["block_number"]),
                    "contractAddress": r["contract_address"], "logs": r["logs"]}
        if method == "eth_call":
            try:
                out = t.call({"from": self.funder, **params[0]}, params[1])
            except TransactionFailed:
                return "0x"
            return out if isinstance(out, str) else "0x" + out.hex()
        raise AssertionError(f"unexpected RPC call {method}")

    def read(self, contract, signature, types):
        out = self.t.call({"from": self.funder, "to": contract,
                           "data": "0x" + keccak(text=signature)[:4].hex()}, "latest")
        return decode(types, bytes.fromhex(out[2:]))[0]

    def revert(self, sender, contract, args):
        """The custom error a post() call from `sender` reverts with (its selector)."""
        data = "0x" + (anchors.POST_SELECTOR + encode(
            ["bytes32", "bytes32", "uint64", "uint64", "uint32"], args)).hex()
        try:
            self.t.call({"from": sender, "to": contract, "data": data}, "latest")
        except TransactionFailed as e:
            raw = ast.literal_eval(e.args[0]) if isinstance(e.args[0], str) else e.args[0]
            return raw[:4].hex()
        return None


@pytest.fixture
def chain(monkeypatch):
    """One local chain per network name, answering anchors.py's RPC calls."""
    chains = {}

    def chain_for(name="robinhood"):
        return chains.setdefault(name, LocalChain())

    def rpc_call(url, method, params):
        return chain_for(url.removeprefix("local:")).rpc(method, params)
    monkeypatch.setattr(anchors, "_rpc_call", rpc_call)
    monkeypatch.setattr(anchors, "RECEIPT_WAIT_SECONDS", 0)
    return chain_for


def deployed(chain, monkeypatch, networks=("robinhood",)):
    """Deploy MemoriaAnchor on each local chain with a fresh posting wallet, and turn
    anchoring on with it. Returns the poster and the networks as anchors.py sees them."""
    poster = Account.create()
    key = "0x" + poster.key.hex().removeprefix("0x")
    contracts, nets = {}, {}
    for name in networks:
        local = chain(name)
        local.fund(poster.address)
        nets[name] = local.network(name)
        contracts[name] = run(anchors.deploy(nets[name], key))["contract"]
        nets[name]["contract"] = contracts[name]
    monkeypatch.setenv("MEMORIA_ANCHORS", "on")
    monkeypatch.setenv("MEMORIA_ANCHOR_KEY", key)
    monkeypatch.setenv("MEMORIA_ANCHOR_NETWORKS", ",".join(networks))
    monkeypatch.setenv("MEMORIA_ANCHOR_CONTRACTS",
                       ",".join(f"{n}={c}" for n, c in contracts.items()))
    monkeypatch.setenv("MEMORIA_ANCHOR_RPCS", ",".join(f"{n}=local:{n}" for n in networks))
    for name in networks:  # (the local chains' ID, not the real one)
        label, _, rpc, explorer = anchors.NETWORKS[name]
        monkeypatch.setitem(anchors.NETWORKS, name, (label, chain(name).chain_id, rpc,
                                                     explorer))
    return poster, nets


ANCHORED = "0x" + keccak(text="Anchored(uint64,bytes32,bytes32,uint64,uint64,uint32)").hex()


def events(local, contract):
    found = []
    for block in range(local.t.get_block_by_number("latest")["number"] + 1):
        for tx in local.t.get_block_by_number(block)["transactions"]:
            for log in local.t.get_transaction_receipt(tx)["logs"]:
                topics = ["0x" + (t.hex() if isinstance(t, bytes) else t[2:]) for t in
                          log["topics"]]
                if log["address"].lower() == contract and topics[0] == ANCHORED:
                    data = log["data"] if isinstance(log["data"], bytes) else bytes.fromhex(
                        log["data"][2:])
                    prev, first, last, count = decode(["bytes32", "uint64", "uint64", "uint32"],
                                                      data)
                    found.append({"batch": int(topics[1], 16), "root": topics[2],
                                  "previous_root": "0x" + prev.hex(), "first_seq": first,
                                  "last_seq": last, "count": count})
    return found


def test_batches_are_posted_on_chain_in_order(store, chain, monkeypatch):
    poster, nets = deployed(chain, monkeypatch)
    contract = nets["robinhood"]["contract"]
    save("existing")
    begin()
    for i in range(3):
        save(f"note {i}")
    result = run(anchors.run_once(SOON))
    assert result == {"built": [2], "posted": {"robinhood": [1, 2]}}
    local = chain("robinhood")
    built = batches()
    assert events(local, contract) == [
        {k: b[k] for k in ("batch", "root", "previous_root", "first_seq", "last_seq", "count")}
        for b in built]
    assert local.read(contract, "lastRoot()", ["bytes32"]) == bytes.fromhex(built[-1]["root"][2:])
    assert local.read(contract, "batches()", ["uint64"]) == 2
    assert local.read(contract, "lastSeq()", ["uint64"]) == 4
    assert local.read(contract, "poster()", ["address"]).lower() == poster.address.lower()
    posts = db.query("SELECT * FROM anchor_posts ORDER BY batch")
    assert [(p["batch"], p["status"]) for p in posts] == [(1, "posted"), (2, "posted")]
    page = TestClient(server.build_app()).get("/anchors.json").json()
    assert page["batches"][0]["posts"]["robinhood"]["explorer"] == (
        f"https://robinhoodchain.blockscout.com/tx/{posts[1]['tx_hash']}")
    assert run(anchors.run_once(SOON)) == {"built": [], "posted": {"robinhood": []}}
    assert len(local.sent) == 3  # (the deploy and two posts: nothing sent twice)


def test_base_can_be_turned_on_alongside(store, chain, monkeypatch):
    _, nets = deployed(chain, monkeypatch, networks=("robinhood", "base"))
    save("existing")
    begin()
    assert run(anchors.run_once(SOON))["posted"] == {"robinhood": [1], "base": [1]}
    for name in ("robinhood", "base"):
        (event,) = events(chain(name), nets[name]["contract"])
        assert event["root"] == batches()[0]["root"]


def test_the_contract_refuses_anything_but_the_next_batch_from_its_poster(store, chain,
                                                                           monkeypatch):
    poster, nets = deployed(chain, monkeypatch)
    contract, local = nets["robinhood"]["contract"], chain("robinhood")
    zero, root = b"\x00" * 32, b"\x11" * 32
    selector = {name: keccak(text=f"{name}")[:4].hex() for name in (
        "NotPoster()", "WrongPreviousRoot(bytes32)", "WrongFirstSeq(uint64)", "BadBatch()")}
    stranger = local.t.get_accounts()[1]
    assert local.revert(stranger, contract, [root, zero, 1, 1, 1]) == selector["NotPoster()"]
    me = poster.address
    assert local.revert(me, contract, [root, b"\x22" * 32, 1, 1, 1]) == \
        selector["WrongPreviousRoot(bytes32)"]
    assert local.revert(me, contract, [root, zero, 2, 2, 1]) == selector["WrongFirstSeq(uint64)"]
    assert local.revert(me, contract, [root, zero, 1, 3, 2]) == selector["BadBatch()"]
    assert local.revert(me, contract, [root, zero, 1, 0, 0]) == selector["BadBatch()"]
    assert local.revert(me, contract, [zero, zero, 1, 1, 1]) == selector["BadBatch()"]
    assert local.revert(me, contract, [root, zero, 1, 2, 2]) is None  # (the right one is fine)


def test_a_post_sent_before_a_crash_is_not_sent_again(store, chain, monkeypatch):
    _, nets = deployed(chain, monkeypatch)
    save("existing")
    begin()
    assert run(anchors.run_once(SOON))["posted"] == {"robinhood": [1]}
    db.execute("DELETE FROM anchor_posts")  # (as if Memoria stopped before noting it)
    sent = len(chain("robinhood").sent)
    assert run(anchors.run_once(SOON))["posted"] == {"robinhood": [1]}
    assert len(chain("robinhood").sent) == sent


def test_high_gas_waits_for_the_next_hour(store, chain, monkeypatch, capsys):
    deployed(chain, monkeypatch)
    monkeypatch.setenv("MEMORIA_ANCHOR_MAX_GWEI", "0.5")  # (the local chain is at ~1 gwei)
    save("existing")
    begin()
    sent = len(chain("robinhood").sent)
    assert run(anchors.run_once(SOON))["posted"] == {}
    assert "above MEMORIA_ANCHOR_MAX_GWEI" in capsys.readouterr().err
    assert len(chain("robinhood").sent) == sent and db.query("SELECT * FROM anchor_posts") == []
    monkeypatch.setenv("MEMORIA_ANCHOR_MAX_GWEI", "5")
    assert run(anchors.run_once(SOON))["posted"] == {"robinhood": [1]}


def test_a_contract_that_doesnt_match_stops_posting(store, chain, monkeypatch, capsys):
    _, nets = deployed(chain, monkeypatch)
    save("existing")
    begin()
    run(anchors.run_once(SOON))
    # The database loses its batches (say, an old backup was restored) and builds new ones:
    db.execute("DELETE FROM anchor_posts")
    db.execute("DELETE FROM anchor_batches")
    db.execute("UPDATE anchor_leaves SET batch = NULL, seq = NULL, leaf_hash = NULL")
    db.execute("UPDATE anchor_leaves SET salt = ?", ("0x" + "99" * 32,))
    anchors.build_batches(SOON)
    sent = len(chain("robinhood").sent)
    assert run(anchors.run_once(SOON))["posted"] == {}
    assert "different root for batch 1" in capsys.readouterr().err
    assert len(chain("robinhood").sent) == sent
    (post,) = db.query("SELECT * FROM anchor_posts")
    assert post["status"] == "failed" and "different root" in post["error"]


def test_dry_run_and_on_without_a_key_never_send(store, chain, monkeypatch, capsys):
    _, nets = deployed(chain, monkeypatch)
    sent = len(chain("robinhood").sent)
    monkeypatch.setenv("MEMORIA_ANCHORS", "dry-run")
    save("existing")
    begin()
    assert run(anchors.run_once(SOON)) == {"built": [], "posted": {}}
    monkeypatch.setenv("MEMORIA_ANCHORS", "on")
    monkeypatch.delenv("MEMORIA_ANCHOR_KEY")
    assert run(anchors.run_once(SOON))["posted"] == {}
    assert "MEMORIA_ANCHOR_KEY isn't set" in capsys.readouterr().err
    monkeypatch.setenv("MEMORIA_ANCHOR_KEY", "0x" + Account.create().key.hex()[-64:])
    monkeypatch.setenv("MEMORIA_ANCHOR_CONTRACTS", "")
    assert run(anchors.run_once(SOON))["posted"] == {}
    assert len(chain("robinhood").sent) == sent


def test_another_wallet_cant_post_even_through_memoria(store, chain, monkeypatch, capsys):
    deployed(chain, monkeypatch)
    other = Account.create()
    chain("robinhood").fund(other.address)
    monkeypatch.setenv("MEMORIA_ANCHOR_KEY", "0x" + other.key.hex()[-64:])
    save("existing")
    begin()
    assert run(anchors.run_once(SOON))["posted"] == {}
    assert "posting on Robinhood Chain stopped" in capsys.readouterr().err
    assert db.query("SELECT status FROM anchor_posts")[0]["status"] == "failed"
