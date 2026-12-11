"""Hourly anchors: every memory change, reduced to one Merkle root an hour, posted on chain.

Memoria signs memories with keys it holds, and an agent can sign with its own wallet too
(walletsig.py). Anchors add the last piece: proof of WHEN a version existed, and that none
was quietly dropped or rewritten afterwards. Off unless MEMORIA_ANCHORS is set:

  MEMORIA_ANCHORS             off (default): nothing is recorded, built or posted.
                              dry-run: changes are recorded and the hourly batches are built
                              and shown on /anchors, but nothing is posted on chain.
                              on: the batches are also posted on chain.
  MEMORIA_ANCHOR_NETWORKS     where to post: robinhood (default, Robinhood Chain), base, or
                              both ("robinhood,base").
  MEMORIA_ANCHOR_CONTRACTS    the deployed MemoriaAnchor contract on each, as network=address
                              pairs ("robinhood=0x...,base=0x..."), or just the address when
                              posting to one network.
  MEMORIA_ANCHOR_KEY          the posting wallet's private key: the only address the contracts
                              accept roots from. It only pays gas (keep a little ETH in it on
                              each chain). Never logged, printed or shown.
  MEMORIA_ANCHOR_RPCS         optional RPC addresses, as network=url pairs (default: the
                              public RPCs; Robinhood Chain also follows MEMORIA_RPC_URL).
  MEMORIA_ANCHOR_MAX_GWEI     the most gas price to pay, in gwei (default 1). Above it a post
                              waits for the next hour, so a gas spike can't run up a bill.

What is anchored. When anchoring starts, a "genesis" batch covers every memory that exists
then (its current version). After that, each new version (save or update), delete and
restore is recorded as it happens. Once an hour every change since the last batch becomes
one batch: each change gets the next sequence number and becomes a leaf,

  leaf = keccak256(0x00 || salt || canonical JSON of {"v": 1, "seq", "kind", "memory_id",
                   "version", "at", "content_sha256", "server_signature", "wallet_signature"})

where content_sha256 is the SHA-256 of the exact bytes Memoria signs for that version
(memoria._signed_content) and salt is 32 random bytes kept per change, so nobody can guess a
short memory from its public hash. The leaves make a Merkle tree (node = keccak256(0x01 ||
left || right); an odd node at the end of a level moves up unchanged), and its root is posted
to the MemoriaAnchor contract (contracts/MemoriaAnchor.sol) with the root before it and the
batch's first and last sequence numbers. The contract only takes a batch that follows on
exactly from the last one, so a posted batch can't be replaced, skipped or reordered.

/anchors lists every batch with its root and transaction, and /anchors/<batch>.json lists the
batch's leaf hashes in order, so anyone can check that the numbers run on without gaps and
that the leaves give the posted root. Memory IDs, accounts, content and salts are never shown.
"""
import asyncio
import html
import json
import os
import re
import secrets
import sys
import time
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

from eth_utils import keccak, to_checksum_address

import db

MODES = ("off", "dry-run", "on")
# name: (label, chain ID, public RPC, block explorer)
NETWORKS = {
    # (the same RPC and explorer as billing.py, which can't be imported here: it imports us)
    "robinhood": ("Robinhood Chain", 4663, "https://rpc.mainnet.chain.robinhood.com",
                  "https://robinhoodchain.blockscout.com"),
    "base": ("Base", 8453, "https://mainnet.base.org", "https://basescan.org"),
}
DEFAULT_NETWORKS = ("robinhood",)
DEFAULT_MAX_GWEI = 1
ZERO_ROOT = "0x" + "00" * 32
LEAF_KINDS = ("genesis", "version", "delete", "restore")
RECEIPT_WAIT_SECONDS = 60     # how long to wait for a post's receipt before the next hour
CHECK_EVERY_SECONDS = 2
EVERY_MINUTES_PAST = 2        # the hourly job runs at 2 minutes past each hour (UTC)

ARTIFACT = Path(__file__).resolve().parent / "contracts" / "MemoriaAnchor.json"
POST_SELECTOR = keccak(text="post(bytes32,bytes32,uint64,uint64,uint32)")[:4]
LAST_ROOT_SELECTOR = keccak(text="lastRoot()")[:4]
BATCHES_SELECTOR = keccak(text="batches()")[:4]
ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")

_warned: set[str] = set()


class AnchorError(RuntimeError):
    """Something stopped a post, explained in plain words (never holding the key)."""


def _warn(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        print(f"Memoria anchors: {message}", file=sys.stderr)


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# ---------- settings ----------

def mode() -> str:
    value = os.environ.get("MEMORIA_ANCHORS", "").strip().lower() or "off"
    if value not in MODES:
        _warn(f"MEMORIA_ANCHORS={value!r} isn't off, dry-run or on, so anchoring is off.")
        return "off"
    return value


def _pairs(name: str, networks) -> dict[str, str]:
    found = {}
    for part in os.environ.get(name, "").split(","):
        part = part.strip()
        if not part:
            continue
        network, _, value = part.partition("=")
        network = network.strip().lower()
        if not value or network not in NETWORKS:
            _warn(f"{name}: {part!r} isn't network=value (networks: {', '.join(NETWORKS)}).")
            continue
        found.setdefault(network, value.strip())
    return found


def settings() -> dict:
    """The anchor settings in force (never the key itself: only whether there is one, and its
    address)."""
    asked = [n.strip().lower() for n in
             os.environ.get("MEMORIA_ANCHOR_NETWORKS", "").split(",") if n.strip()]
    networks = []
    for name in asked or DEFAULT_NETWORKS:
        if name not in NETWORKS:
            _warn(f"MEMORIA_ANCHOR_NETWORKS: {name!r} isn't a network Memoria anchors on "
                  f"({', '.join(NETWORKS)}); left out.")
        elif name not in networks:
            networks.append(name)
    raw_contracts = os.environ.get("MEMORIA_ANCHOR_CONTRACTS", "").strip()
    if len(networks) == 1 and ADDRESS.match(raw_contracts):
        contracts = {networks[0]: raw_contracts}
    else:
        contracts = _pairs("MEMORIA_ANCHOR_CONTRACTS", networks)
    rpcs = _pairs("MEMORIA_ANCHOR_RPCS", networks)
    out = []
    for name in networks:
        label, chain_id, public_rpc, explorer = NETWORKS[name]
        contract = contracts.get(name)
        if contract and not ADDRESS.match(contract):
            _warn(f"MEMORIA_ANCHOR_CONTRACTS: the {name} contract isn't an address; left out.")
            contract = None
        rpc = rpcs.get(name) or (os.environ.get("MEMORIA_RPC_URL", "").strip()
                                 if name == "robinhood" else "") or public_rpc
        out.append({"network": name, "label": label, "chain_id": chain_id, "rpc_url": rpc,
                    "explorer": explorer, "contract": contract.lower() if contract else None})
    try:
        max_gwei = float(os.environ.get("MEMORIA_ANCHOR_MAX_GWEI", "") or DEFAULT_MAX_GWEI)
        if not max_gwei > 0:
            raise ValueError
    except ValueError:
        _warn(f"MEMORIA_ANCHOR_MAX_GWEI isn't a number above 0; using {DEFAULT_MAX_GWEI}.")
        max_gwei = DEFAULT_MAX_GWEI
    return {"mode": mode(), "networks": out, "poster": poster_address(),
            "max_gwei": max_gwei}


def _key() -> str | None:
    key = os.environ.get("MEMORIA_ANCHOR_KEY", "").strip()
    if not key:
        return None
    if not re.fullmatch(r"(0x)?[0-9a-fA-F]{64}", key):
        _warn("MEMORIA_ANCHOR_KEY isn't a private key (64 hex characters), so nothing can "
              "be posted.")
        return None
    return key if key.startswith("0x") else "0x" + key


def poster_address() -> str | None:
    key = _key()
    if not key:
        return None
    from eth_account import Account
    try:
        return Account.from_key(key).address.lower()
    except Exception:
        _warn("MEMORIA_ANCHOR_KEY isn't a usable private key, so nothing can be posted.")
        return None


# ---------- recording changes ----------

def _state(key: str) -> str | None:
    rows = db.query("SELECT value FROM anchor_state WHERE key = ?", (key,))
    return rows[0]["value"] if rows else None


def started() -> bool:
    """True once the genesis batch has been recorded (from then on every change is)."""
    return _state("genesis_at") is not None


def _signature(value) -> str:
    if isinstance(value, dict):
        value = value.get("signature")
    return value.lower() if isinstance(value, str) else ""


def _version(mem: dict) -> int:
    return len(mem.get("history") or []) + 1


def _insert(conn, kind: str, mem: dict, content: bytes, wallet_signature="",
            at: str | None = None) -> dict:
    leaf = {"kind": kind, "memory_id": mem["id"], "version": _version(mem),
            "content_sha256": sha256(content).hexdigest(),
            "server_signature": _signature(mem.get("signature")),
            "wallet_signature": _signature(wallet_signature),
            "salt": "0x" + secrets.token_hex(32), "recorded_at": at or _now()}
    conn.execute(
        "INSERT INTO anchor_leaves (kind, memory_id, version, content_sha256, server_signature,"
        " wallet_signature, salt, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        tuple(leaf.values()))
    return leaf


def record(kind: str, mem: dict, content: bytes, wallet_signature=None) -> dict | None:
    """Record one change for the next batch: a new version ("version", from a save or update),
    a "delete" (of this, the memory's last version) or a "restore". Does nothing while
    anchoring is off or before the genesis batch. Call it while holding Memoria's write lock,
    right after the change is written. Returns the change as recorded (its salt finds it
    again for a receipt), or None when nothing was recorded."""
    if kind not in LEAF_KINDS[1:]:
        raise ValueError(f"unknown change {kind!r}")
    if mode() == "off" or not started():
        return None
    if wallet_signature is None:
        wallet_signature = mem.get("wallet_signature")
    with db._lock:  # (one INSERT: part of the caller's transaction, if it has one open)
        return _insert(db.connection(), kind, mem, content, wallet_signature)


def genesis(memories: list[dict], content) -> int | None:
    """Start anchoring: record every memory that exists now (its current version) as the
    genesis batch. content(mem) gives a memory's signed bytes. Call it while holding Memoria's
    write lock, so no change slips in between. Returns how many memories, or None if it had
    already been done."""
    if started():
        return None
    now = _now()
    ordered = sorted(memories, key=lambda m: (m.get("created_at") or "", m["id"]))
    with db.transaction() as conn:
        for mem in ordered:
            _insert(conn, "genesis", mem, content(mem), mem.get("wallet_signature"), now)
        conn.execute("INSERT INTO anchor_state (key, value) VALUES ('genesis_at', ?)", (now,))
    build_batches(genesis_only=True)
    return len(ordered)


# ---------- the Merkle tree ----------

def leaf_data(row) -> dict:
    """What a leaf hashes (besides its salt), from an anchor_leaves row."""
    return {"v": 1, "seq": row["seq"], "kind": row["kind"], "memory_id": row["memory_id"],
            "version": row["version"], "at": row["recorded_at"],
            "content_sha256": row["content_sha256"],
            "server_signature": row["server_signature"],
            "wallet_signature": row["wallet_signature"]}


def leaf_hash(salt: str, data: dict) -> str:
    body = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "0x" + keccak(b"\x00" + bytes.fromhex(salt[2:]) + body.encode("utf-8")).hex()


def _node(left: bytes, right: bytes) -> bytes:
    return keccak(b"\x01" + left + right)


def merkle_root(leaves: list[str]) -> str:
    """The root of these leaf hashes (0x...), in order."""
    if not leaves:
        raise ValueError("a batch needs at least one change")
    level = [bytes.fromhex(h[2:]) for h in leaves]
    while len(level) > 1:
        level = [_node(level[i], level[i + 1]) if i + 1 < len(level) else level[i]
                 for i in range(0, len(level), 2)]
    return "0x" + level[0].hex()


def merkle_proof(leaves: list[str], index: int) -> list[dict]:
    """The sibling hashes from leaf `index` up to the root: [{"side": "left"|"right", "hash"}]."""
    level = [bytes.fromhex(h[2:]) for h in leaves]
    proof = []
    while len(level) > 1:
        sibling = index ^ 1
        if sibling < len(level):
            proof.append({"side": "left" if sibling < index else "right",
                          "hash": "0x" + level[sibling].hex()})
        level = [_node(level[i], level[i + 1]) if i + 1 < len(level) else level[i]
                 for i in range(0, len(level), 2)]
        index //= 2
    return proof


def root_from_proof(leaf: str, proof: list[dict]) -> str:
    node = bytes.fromhex(leaf[2:])
    for step in proof:
        other = bytes.fromhex(step["hash"][2:])
        node = _node(other, node) if step["side"] == "left" else _node(node, other)
    return "0x" + node.hex()


# ---------- building batches ----------

def _hour_start(now: datetime) -> str:
    return now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0).isoformat()


def build_batches(now: datetime | None = None, genesis_only: bool = False) -> list[int]:
    """Gather the changes waiting into batches: the genesis changes on their own, then every
    change recorded before the start of the current hour (UTC). Returns the new batch numbers.
    A batch's numbering, sequence numbers and roots follow on from the one before."""
    cutoff = _hour_start(now or datetime.now(timezone.utc))
    made = []
    with db.transaction() as conn:
        for kind in ("genesis",) if genesis_only else ("genesis", "changes"):
            if kind == "genesis":
                rows = conn.execute("SELECT * FROM anchor_leaves WHERE batch IS NULL AND "
                                    "kind = 'genesis' ORDER BY id").fetchall()
            else:
                rows = conn.execute("SELECT * FROM anchor_leaves WHERE batch IS NULL AND "
                                    "kind != 'genesis' AND recorded_at < ? ORDER BY id",
                                    (cutoff,)).fetchall()
            if not rows:
                continue
            last = conn.execute("SELECT batch, root, last_seq FROM anchor_batches "
                                "ORDER BY batch DESC LIMIT 1").fetchone()
            number = (last["batch"] if last else 0) + 1
            previous = last["root"] if last else ZERO_ROOT
            first_seq = (last["last_seq"] if last else 0) + 1
            hashes = []
            for i, row in enumerate(rows):
                seq = first_seq + i
                data = leaf_data({**dict(row), "seq": seq})
                h = leaf_hash(row["salt"], data)
                hashes.append(h)
                conn.execute("UPDATE anchor_leaves SET batch = ?, seq = ?, leaf_hash = ? "
                             "WHERE id = ?", (number, seq, h, row["id"]))
            conn.execute(
                "INSERT INTO anchor_batches (batch, kind, root, previous_root, first_seq, "
                "last_seq, count, first_at, last_at, built_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (number, "genesis" if kind == "genesis" else "hourly", merkle_root(hashes),
                 previous, first_seq, first_seq + len(rows) - 1, len(rows),
                 rows[0]["recorded_at"], rows[-1]["recorded_at"], _now()))
            made.append(number)
    return made


# ---------- posting on chain ----------

def _rpc_call(url: str, method: str, params: list):
    import billing  # (here: billing imports memoria, which imports this module)
    return billing._rpc_call(url, method, params)


async def _rpc(network: dict, method: str, params: list):
    """Ask the network's RPC (JSON-RPC). Replaced by a local test chain in the tests."""
    return await asyncio.to_thread(_rpc_call, network["rpc_url"], method, params)


def _word(value: int) -> bytes:
    return value.to_bytes(32, "big")


def post_calldata(batch: dict) -> str:
    return "0x" + (POST_SELECTOR + bytes.fromhex(batch["root"][2:]) +
                   bytes.fromhex(batch["previous_root"][2:]) + _word(batch["first_seq"]) +
                   _word(batch["last_seq"]) + _word(batch["count"])).hex()


async def _chain_state(network: dict) -> tuple[int, str]:
    """(batches posted, latest root) as the contract has them."""
    to = network["contract"]
    count = await _rpc(network, "eth_call", [{"to": to, "data": "0x" + BATCHES_SELECTOR.hex()},
                                              "latest"])
    root = await _rpc(network, "eth_call", [{"to": to, "data": "0x" + LAST_ROOT_SELECTOR.hex()},
                                             "latest"])
    if not count or count == "0x" or not root or root == "0x":
        raise AnchorError(f"there's no MemoriaAnchor contract at {to} on {network['label']}.")
    return int(count, 16), "0x" + root[2:].rjust(64, "0")[-64:].lower()


def _set_post(batch: int, network: str, status: str, tx: str | None = None,
              block: int | None = None, error: str | None = None) -> None:
    db.execute("INSERT INTO anchor_posts (batch, network, status, tx_hash, block, error, "
               "updated_at) VALUES (?,?,?,?,?,?,?) ON CONFLICT(batch, network) DO UPDATE SET "
               "status = excluded.status, tx_hash = coalesce(excluded.tx_hash, tx_hash), "
               "block = coalesce(excluded.block, block), error = excluded.error, "
               "updated_at = excluded.updated_at",
               (batch, network, status, tx, block, error, _now()))


async def _send(network: dict, data: str, key: str, max_gwei: float,
                to: str | None = None) -> str:
    """Sign and send one transaction (EIP-1559) from the posting wallet; returns its hash."""
    from eth_account import Account
    sender = Account.from_key(key).address
    call = {"from": sender, "data": data, **({"to": to} if to else {})}
    gas_price = int(await _rpc(network, "eth_gasPrice", []), 16)
    if gas_price > max_gwei * 10 ** 9:
        raise AnchorError(f"gas on {network['label']} is {gas_price / 1e9:.4g} gwei, above "
                          f"MEMORIA_ANCHOR_MAX_GWEI ({max_gwei:g}); trying again next hour.")
    try:
        tip = int(await _rpc(network, "eth_maxPriorityFeePerGas", []), 16)
    except Exception:
        tip = 0
    tip = min(tip, gas_price)
    gas = int(await _rpc(network, "eth_estimateGas", [call]), 16)
    nonce = int(await _rpc(network, "eth_getTransactionCount", [sender, "latest"]), 16)
    tx = {"type": 2, "chainId": network["chain_id"], "nonce": nonce, "value": 0, "data": data,
          "gas": gas * 5 // 4 + 10_000, "maxFeePerGas": gas_price * 2 + tip,
          "maxPriorityFeePerGas": tip, **({"to": to_checksum_address(to)} if to else {})}
    signed = Account.sign_transaction(tx, key)
    raw = "0x" + signed.raw_transaction.hex().removeprefix("0x")
    return (await _rpc(network, "eth_sendRawTransaction", [raw])).lower()


async def _wait(network: dict, tx: str) -> dict | None:
    deadline = time.monotonic() + RECEIPT_WAIT_SECONDS
    while True:
        receipt = await _rpc(network, "eth_getTransactionReceipt", [tx])
        if receipt or time.monotonic() >= deadline:
            return receipt
        await asyncio.sleep(CHECK_EVERY_SECONDS)


async def post_network(network: dict, key: str, max_gwei: float) -> list[int]:
    """Post this network's waiting batches, in order. Returns the batches posted. Stops at the
    first that can't be posted (it's tried again next hour)."""
    posted = []
    rows = db.query("SELECT b.* FROM anchor_batches b LEFT JOIN anchor_posts p ON "
                    "p.batch = b.batch AND p.network = ? WHERE p.status IS NULL OR "
                    "p.status != 'posted' ORDER BY b.batch", (network["network"],))
    for row in rows:
        batch = dict(row)
        count, root = await _chain_state(network)
        if count >= batch["batch"]:
            if count == batch["batch"] and root != batch["root"]:
                raise AnchorError(f"{network['label']}'s contract has a different root for "
                                  f"batch {batch['batch']}; posting stopped. Check it by hand.")
            _set_post(batch["batch"], network["network"], "posted")  # (a post sent earlier)
            posted.append(batch["batch"])
            continue
        if count != batch["batch"] - 1 or root != batch["previous_root"]:
            raise AnchorError(f"{network['label']}'s contract is at batch {count}, which doesn't "
                              f"lead to batch {batch['batch']}; posting stopped. Check it by hand.")
        tx = await _send(network, post_calldata(batch), key, max_gwei, network["contract"])
        _set_post(batch["batch"], network["network"], "sent", tx)
        receipt = await _wait(network, tx)
        if receipt is None:
            return posted  # (still on its way: checked again next hour)
        if int(receipt.get("status", "0x0"), 16) != 1:
            _set_post(batch["batch"], network["network"], "failed", tx,
                      error="the transaction was reverted")
            raise AnchorError(f"batch {batch['batch']}'s post on {network['label']} was "
                              "reverted.")
        _set_post(batch["batch"], network["network"], "posted", tx,
                  int(receipt["blockNumber"], 16))
        posted.append(batch["batch"])
    return posted


async def post_pending() -> dict[str, list[int]]:
    """Post every waiting batch on every network (when MEMORIA_ANCHORS=on). Returns the
    batches posted per network; problems are logged, never raised."""
    s = settings()
    if s["mode"] != "on":
        return {}
    key = _key()
    if not key or not s["poster"]:
        _warn("MEMORIA_ANCHORS=on, but MEMORIA_ANCHOR_KEY isn't set, so batches are built "
              "but not posted.")
        return {}
    done = {}
    for network in s["networks"]:
        if not network["contract"]:
            _warn(f"no MemoriaAnchor contract set for {network['network']} "
                  "(MEMORIA_ANCHOR_CONTRACTS), so nothing is posted there.")
            continue
        try:
            done[network["network"]] = await post_network(network, key, s["max_gwei"])
        except Exception as e:
            # (an RPC's own error text, or just the kind of error: never the key)
            message = str(e) if isinstance(e, (AnchorError, RuntimeError))                 else type(e).__name__
            print(f"Memoria anchors: posting on {network['label']} stopped: {message}",
                  file=sys.stderr)
            rows = db.query("SELECT batch FROM anchor_batches b WHERE NOT EXISTS (SELECT 1 "
                            "FROM anchor_posts p WHERE p.batch = b.batch AND p.network = ? "
                            "AND p.status = 'posted') ORDER BY batch LIMIT 1",
                            (network["network"],))
            if rows and not message.startswith("gas on "):  # (high gas just waits)
                _set_post(rows[0]["batch"], network["network"], "failed", error=message[:300])
    return done


async def deploy(network: dict, key: str, max_gwei: float = DEFAULT_MAX_GWEI) -> dict:
    """Deploy MemoriaAnchor with the posting wallet as its poster. Returns {"contract", "tx"}.
    (For the owner to run once per chain: python anchors.py deploy robinhood.)"""
    from eth_abi import encode
    from eth_account import Account
    artifact = json.loads(ARTIFACT.read_text(encoding="utf-8"))
    poster = Account.from_key(key).address
    data = artifact["bytecode"] + encode(["address"], [poster]).hex()
    tx = await _send(network, data, key, max_gwei)
    receipt = await _wait(network, tx)
    if not receipt or int(receipt.get("status", "0x0"), 16) != 1:
        raise AnchorError(f"the deploy on {network['label']} didn't go through (tx {tx}).")
    return {"contract": receipt["contractAddress"].lower(), "tx": tx}


# ---------- the hourly job ----------

async def run_once(now: datetime | None = None) -> dict:
    """One hourly round: build the batches due, then post them (when on)."""
    made = await asyncio.to_thread(build_batches, now)
    posted = await post_pending()
    return {"built": made, "posted": posted}


def _seconds_to_next_round(now: datetime | None = None) -> float:
    now = now or datetime.now(timezone.utc)
    nxt = now.replace(minute=EVERY_MINUTES_PAST, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(hours=1)
    return (nxt - now).total_seconds()


async def anchor_loop(start) -> None:
    """Start anchoring (the genesis batch, once), then build and post every hour."""
    try:
        count = await start()
        if count is not None:
            print(f"Memoria anchors: genesis batch of {count} memories recorded.",
                  file=sys.stderr)
    except Exception as e:
        print(f"Memoria anchors: couldn't start: {type(e).__name__}: {e}", file=sys.stderr)
        return
    while True:
        try:
            await run_once()
        except Exception as e:  # never let anchoring stop Memoria
            print(f"Memoria anchors: hourly round failed: {type(e).__name__}", file=sys.stderr)
        await asyncio.sleep(_seconds_to_next_round())


_task: asyncio.Task | None = None


def start(begin) -> None:
    """Called when Memoria starts. begin() records the genesis batch (under the write lock).
    Does nothing while MEMORIA_ANCHORS is off."""
    global _task
    s = settings()
    if s["mode"] == "off":
        return
    if s["mode"] == "on" and not s["poster"]:
        _warn("MEMORIA_ANCHORS=on, but MEMORIA_ANCHOR_KEY isn't set, so batches are built "
              "but not posted.")
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(anchor_loop(begin))


# ---------- the public /anchors page ----------

PAGE_SIZE = 50


def _explorer(network: str, tx: str | None) -> str | None:
    return f"{NETWORKS[network][3]}/tx/{tx}" if tx and network in NETWORKS else None


def overview(before: int | None = None) -> dict:
    """What /anchors.json shows: the settings (never the key) and the batches, newest first."""
    s = settings()
    sql, params = "SELECT * FROM anchor_batches", []
    if before:
        sql, params = sql + " WHERE batch < ?", [before]
    batches = [dict(r) for r in db.query(sql + " ORDER BY batch DESC LIMIT ?",
                                         (*params, PAGE_SIZE))]
    posts = {}
    if batches:
        marks = ",".join("?" * len(batches))
        for p in db.query(f"SELECT * FROM anchor_posts WHERE batch IN ({marks})",
                          [b["batch"] for b in batches]):
            posts.setdefault(p["batch"], {})[p["network"]] = {
                "status": p["status"], "tx": p["tx_hash"], "block": p["block"],
                "explorer": _explorer(p["network"], p["tx_hash"])}
    waiting = db.query("SELECT count(*) AS n FROM anchor_leaves WHERE batch IS NULL")[0]["n"]
    return {
        "mode": s["mode"],
        "poster": s["poster"],
        "networks": [{k: n[k] for k in ("network", "label", "chain_id", "contract", "explorer")}
                     for n in s["networks"]],
        "started_at": _state("genesis_at"),
        "waiting_changes": waiting,
        "batches": [{**{k: b[k] for k in ("batch", "kind", "root", "previous_root",
                                          "first_seq", "last_seq", "count", "first_at",
                                          "last_at", "built_at")},
                     "leaves": f"/anchors/{b['batch']}.json",
                     "posts": posts.get(b["batch"], {})} for b in batches],
        "next_page": (f"/anchors.json?before={batches[-1]['batch']}"
                      if len(batches) == PAGE_SIZE and batches[-1]["batch"] > 1 else None),
        "how_to_check": "Each batch's leaves, in sequence order, give its root: node = "
                        "keccak256(0x01 || left || right), an odd node at the end of a level "
                        "moves up unchanged. Each batch's previous_root is the root before it, "
                        "and its sequence numbers carry on from the last batch's.",
    }


def batch_detail(number: int) -> dict | None:
    rows = db.query("SELECT * FROM anchor_batches WHERE batch = ?", (number,))
    if not rows:
        return None
    b = dict(rows[0])
    leaves = [{"seq": r["seq"], "leaf": r["leaf_hash"]} for r in db.query(
        "SELECT seq, leaf_hash FROM anchor_leaves WHERE batch = ? ORDER BY seq", (number,))]
    posts = {p["network"]: {"status": p["status"], "tx": p["tx_hash"], "block": p["block"],
                            "explorer": _explorer(p["network"], p["tx_hash"])}
             for p in db.query("SELECT * FROM anchor_posts WHERE batch = ?", (number,))}
    return {**{k: b[k] for k in ("batch", "kind", "root", "previous_root", "first_seq",
                                 "last_seq", "count", "first_at", "last_at", "built_at")},
            "posts": posts, "leaves": leaves}


def _page(data: dict) -> str:
    e = html.escape
    rows = []
    for b in data["batches"]:
        posts = []
        for n in data["networks"]:
            p = b["posts"].get(n["network"])
            if p and p["status"] == "posted" and p["explorer"]:
                posts.append(f'<a href="{e(p["explorer"])}">{e(n["label"])}</a>')
            elif p:
                posts.append(f"{e(n['label'])}: {e(p['status'])}")
            else:
                posts.append(f"{e(n['label'])}: not posted")
        rows.append(
            f"<tr><td>{b['batch']}</td><td>{e(b['kind'])}</td>"
            f"<td><code>{e(b['root'])}</code></td><td>{b['first_seq']}–{b['last_seq']} "
            f"({b['count']})</td><td>{_time(b['last_at'])}</td><td>{'<br>'.join(posts)}</td>"
            f'<td><a href="{e(b["leaves"])}">leaves</a></td></tr>')
    if data["mode"] == "off":
        status = "Anchoring is off: nothing is recorded or posted yet."
    elif data["mode"] == "dry-run":
        status = "Anchoring is in dry-run: batches are built here, but not posted on chain."
    else:
        status = "Anchoring is on: each batch's root is posted on chain."
    chains = ", ".join(
        f"{e(n['label'])} (contract {('<code>' + e(n['contract']) + '</code>') if n['contract'] else 'not set'})"
        for n in data["networks"]) or "none"
    more = (f'<p><a href="{e(data["next_page"].replace(".json", ""))}">Older batches</a></p>'
            if data["next_page"] else "")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Memoria anchors</title>
<style>body{{font-family:system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;color:#1a1a1a}}
table{{border-collapse:collapse;width:100%;font-size:.9rem}}th,td{{border-bottom:1px solid #ddd;padding:.4rem;text-align:left;vertical-align:top}}
code{{font-size:.8rem;word-break:break-all}}.muted{{color:#666}}</style></head><body>
<h1>Memoria anchors</h1>
<p>Every new memory version, delete and restore is gathered into a batch once an hour (UTC), and the
batch's Merkle root is posted on chain. Each root names the one before it, so a posted batch can't be
replaced, skipped or reordered. Only salted hashes are listed here: never memory content, IDs or accounts.</p>
<p><strong>{status}</strong> Chains: {chains}.{(' Posting wallet: <code>' + e(data['poster']) + '</code>.') if data['poster'] else ''}
{f" Changes waiting for the next batch: {data['waiting_changes']}." if data['mode'] != 'off' else ''}</p>
<table><thead><tr><th>Batch</th><th>Kind</th><th>Root</th><th>Changes (seq)</th><th>Last change (<span id="tz">UTC</span>)</th><th>On chain</th><th></th></tr></thead>
<tbody>{''.join(rows) or '<tr><td colspan="7" class="muted">No batches yet.</td></tr>'}</tbody></table>
{more}
<p class="muted">Machine-readable: <a href="/anchors.json">/anchors.json</a>. {e(data['how_to_check'])}</p>
{LOCAL_TIME_SCRIPT}
</body></html>"""


def _time(at: str | None) -> str:
    """A UTC time as the page shows it: in UTC, until LOCAL_TIME_SCRIPT turns it into the
    visitor's own time (the UTC value stays in datetime, and on hover)."""
    if not at:
        return ""
    return f'<time datetime="{html.escape(at)}" title="{html.escape(at)} (UTC)">{html.escape(at)}</time>'


# Shows each <time datetime="..."> in the visitor's local time zone, e.g. "9 Dec 2026,
# 10:28 AM WAT" (with scripts off, the page keeps showing UTC).
LOCAL_TIME_SCRIPT = """<script>
(function () {
  var date = new Intl.DateTimeFormat("en-GB", {day: "numeric", month: "short", year: "numeric",
                                               hour: "numeric", minute: "2-digit", hour12: true});
  function zone(d) {
    try {
      var z = new Intl.DateTimeFormat(navigator.language, {timeZoneName: "short"}).formatToParts(d)
        .filter(function (p) { return p.type === "timeZoneName"; })[0];
      return z ? " " + z.value : "";
    } catch (e) { return ""; }
  }
  document.querySelectorAll("time[datetime]").forEach(function (t) {
    var d = new Date(t.getAttribute("datetime"));
    if (isNaN(d)) return;
    var p = {};
    date.formatToParts(d).forEach(function (x) { p[x.type] = x.value; });
    t.textContent = p.day + " " + p.month + " " + p.year + ", " + p.hour + ":" + p.minute + " "
      + (p.dayPeriod || "").toUpperCase() + zone(d);
  });
  var label = document.getElementById("tz");
  if (label) label.textContent = "your time";
})();
</script>"""


def handles(path: str) -> bool:
    return path in ("/anchors", "/anchors.json") or re.fullmatch(r"/anchors/\d+\.json", path) \
        is not None


async def app(scope, receive, send) -> None:
    import signup
    path, method = scope["path"], scope["method"]
    cors = signup._cors(scope)
    if method != "GET":
        return await signup._answer(send, 405, signup._error("Use GET."), cors)
    query = scope.get("query_string", b"").decode(errors="replace")
    match = re.fullmatch(r"before=(\d{1,12})", query)
    before = int(match.group(1)) if match else None
    if path == "/anchors.json":
        return await signup._answer(send, 200, await asyncio.to_thread(overview, before), cors)
    if path == "/anchors":
        body = _page(await asyncio.to_thread(overview, before)).encode("utf-8")
        await send({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", b"text/html; charset=utf-8"), (b"cache-control", b"no-store"),
            *cors]})
        return await send({"type": "http.response.body", "body": body})
    number = int(path.removeprefix("/anchors/").removesuffix(".json"))
    detail = await asyncio.to_thread(batch_detail, number)
    if detail is None:
        return await signup._answer(send, 404, signup._error(f"No batch {number}."), cors)
    return await signup._answer(send, 200, detail, cors)


# ---------- receipts (checked by receipts.py, without Memoria) ----------

RECEIPT_TYPE = "memoria-receipt"
RECEIPT_VERSION = 1
STATUS_DETAIL = {
    "anchoring_off": "Anchoring is off on this Memoria, so this version isn't put on chain. "
                     "The signatures can still be checked.",
    "not_recorded": "This version was written before anchoring started, so it has no leaf. "
                    "The signatures can still be checked.",
    "waiting_for_batch": "Recorded. It goes into the next hourly batch (built a few minutes "
                         "past each hour, UTC); call get_receipt after that for its proof.",
    "batched": "In a batch with its Merkle proof, but the batch's root isn't on chain yet. "
               "Call get_receipt again later for the transaction.",
    "anchored": "On chain: the batch's Merkle root is posted in the transaction below.",
}


def _leaf_row(memory_id: str, version: int, salt: str | None = None,
              content_sha256: str | None = None):
    """The change recorded for this version of a memory (never its delete): by salt when
    given, else the first one with this content, else the first for this version."""
    if salt:
        rows = db.query("SELECT * FROM anchor_leaves WHERE salt = ?", (salt,))
        return rows[0] if rows else None
    rows = db.query("SELECT * FROM anchor_leaves WHERE memory_id = ? AND version = ? AND "
                    "kind != 'delete' ORDER BY id", (memory_id, version))
    for row in rows:
        if content_sha256 is None or row["content_sha256"] == content_sha256:
            return row
    return None


def _anchor_part(row) -> dict:
    """The batch, Merkle proof and on-chain posts for a leaf that's in a batch."""
    b = dict(db.query("SELECT * FROM anchor_batches WHERE batch = ?", (row["batch"],))[0])
    leaves = [r["leaf_hash"] for r in db.query(
        "SELECT leaf_hash FROM anchor_leaves WHERE batch = ? ORDER BY seq", (row["batch"],))]
    index = row["seq"] - b["first_seq"]
    networks = {n["network"]: n for n in settings()["networks"]}
    posts = []
    for p in db.query("SELECT * FROM anchor_posts WHERE batch = ? ORDER BY network",
                      (row["batch"],)):
        label, chain_id, _rpc, _explorer_url = NETWORKS.get(p["network"], (p["network"], None,
                                                                            None, None))
        posts.append({"network": p["network"], "label": label, "chain_id": chain_id,
                      "contract": (networks.get(p["network"]) or {}).get("contract"),
                      "status": p["status"], "tx": p["tx_hash"], "block": p["block"],
                      "explorer": _explorer(p["network"], p["tx_hash"])})
    return {"batch": b["batch"], "root": b["root"], "previous_root": b["previous_root"],
            "first_seq": b["first_seq"], "last_seq": b["last_seq"], "count": b["count"],
            "index": index, "proof": merkle_proof(leaves, index), "posts": posts}


def receipt(memory_id: str, version: int, content: bytes | None, server_signature,
            wallet_signature, salt: str | None = None) -> dict:
    """A receipt for one version of a memory: everything needed to check it later without
    Memoria (see receipts.py). content is the exact signed bytes (None when they can't be
    rebuilt, for an older version); server_signature is Memoria's signature dict and
    wallet_signature the stored wallet signature, if any."""
    content_sha = sha256(content).hexdigest() if content is not None else None
    row = _leaf_row(memory_id, version, salt, content_sha)
    leaf, anchor = None, None
    if row is None:
        status = "anchoring_off" if mode() == "off" else "not_recorded"
    else:
        data = leaf_data(row)
        leaf = {"salt": row["salt"], "data": data, "hash": row["leaf_hash"]}
        if row["batch"] is None:
            status = "waiting_for_batch"
        else:
            anchor = _anchor_part(row)
            status = ("anchored" if any(p["status"] == "posted" for p in anchor["posts"])
                      else "batched")
    wallet = wallet_signature if isinstance(wallet_signature, dict) else None
    return {
        "type": RECEIPT_TYPE,
        "receipt_version": RECEIPT_VERSION,
        "memory_id": memory_id,
        "version": version,
        "status": status,
        "status_detail": STATUS_DETAIL[status] + (
            " Posting on chain is off here (dry run)." if status == "batched"
            and mode() == "dry-run" else ""),
        # The exact bytes Memoria signed, as UTF-8 text. None: not kept for older versions
        # (use the receipt saved when that version was written).
        "signed_content": content.decode("utf-8") if content is not None else None,
        "content_sha256": content_sha or (row["content_sha256"] if row is not None else None),
        "server_signature": ({k: server_signature.get(k) for k in
                              ("algorithm", "signed_by", "public_key", "signature",
                               "signed_at")} if isinstance(server_signature, dict) else None),
        "wallet_signature": ({k: wallet.get(k) for k in ("address", "signature",
                                                          "typed_data")} if wallet else None),
        # The leaf's inputs (salt and data) and its hash, once it has its sequence number.
        "leaf": leaf,
        # The batch, the Merkle proof from the leaf to its root and the root's on-chain posts.
        "anchor": anchor,
        "how_to_verify": "Keep this receipt. Check it without Memoria with "
                         "`python receipts.py verify <file>` or `memoria-agent receipt verify "
                         "<file>`: the content hash, the signatures, the leaf, the Merkle "
                         "proof and the root on chain.",
    }


# ---------- for the owner, by hand ----------

def _main(argv: list[str]) -> int:
    """python anchors.py deploy <network>: deploy MemoriaAnchor with the posting wallet
    (MEMORIA_ANCHOR_KEY) as its poster, then print the contract address to set as
    MEMORIA_ANCHOR_CONTRACTS. The posting wallet pays the gas."""
    if len(argv) != 2 or argv[0] != "deploy" or argv[1] not in NETWORKS:
        print(f"Use: python anchors.py deploy <{'|'.join(NETWORKS)}>", file=sys.stderr)
        return 2
    key = _key()
    if not key:
        print("Set MEMORIA_ANCHOR_KEY (the posting wallet's private key) first.",
              file=sys.stderr)
        return 1
    os.environ.setdefault("MEMORIA_ANCHOR_NETWORKS", argv[1])
    network = next((n for n in settings()["networks"] if n["network"] == argv[1]), None)
    if network is None:
        print(f"{argv[1]} isn't in MEMORIA_ANCHOR_NETWORKS.", file=sys.stderr)
        return 1
    try:
        result = asyncio.run(deploy(network, key, settings()["max_gwei"]))
    except AnchorError as e:
        print(str(e), file=sys.stderr)
        return 1
    print(f"MemoriaAnchor deployed on {network['label']}: {result['contract']} "
          f"(tx {result['tx']}).\nSet MEMORIA_ANCHOR_CONTRACTS={argv[1]}={result['contract']}.")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
