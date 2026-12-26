"""Check a Memoria receipt without trusting or calling Memoria.

save_memory and update_memory return a receipt, and get_receipt returns the same receipt
with its Merkle proof and on-chain transaction once the memory's hourly batch is built and
posted (anchors.py). Keep it, then check it any time:

  python receipts.py verify receipt.json            (asks a public Robinhood Chain RPC)
  python receipts.py verify receipt.json --rpc URL  (your own RPC)
  python receipts.py verify receipt.json --no-chain (no network at all: skips the chain)

or from Python: receipts.verify_receipt(receipt). What is checked:

  content     the signed bytes hash to content_sha256, and are this memory's
  memoria     Memoria's Ed25519 signature of those bytes, with the public key in the
              receipt. This shows the bytes weren't changed since; it can't show who holds
              that key (the wallet signature and the chain can).
  wallet      the wallet's EIP-712 signature: the address it recovers to, and that what it
              signed is this content.
  leaf        the leaf's inputs match the content and signatures, and give its hash:
              keccak256(0x00 || salt || canonical JSON of the leaf data).
  proof       the Merkle proof leads from the leaf to the batch's root (node =
              keccak256(0x01 || left || right)).
  chain       for each post, the transaction succeeded, was sent to the anchor contract and
              logged Anchored(batch, root) for this batch and root (the chain's own record,
              read from an RPC you choose).

A decision that follows a wallet-signed policy also has "policy" in its receipt, and then:

  policy link     the decision's signed content names this policy: its ID, version, hash,
                  signer and end date. If a wallet signed the decision, the source it signed
                  is "memoria-policy:<policy_id>".
  policy          the policy's own receipt, kept inside this one, passes the checks above, and
                  the policy's wallet signed that version.
  policy in date  the decision was made (its created_at) before the policy's end date.

Only this file's imports are needed (eth_utils, eth_account and cryptography), not the rest
of Memoria.
"""
import base64
import json
import sys
import urllib.request
from datetime import datetime
from hashlib import sha256

from eth_utils import keccak

RECEIPT_TYPE = "memoria-receipt"
CONTENT_PREFIX = "memoria-memory-v1|"
ANCHORED_TOPIC = "0x" + keccak(
    text="Anchored(uint64,bytes32,bytes32,uint64,uint64,uint32)").hex()
# chain ID: public RPC (the same as anchors.NETWORKS)
PUBLIC_RPCS = {4663: "https://rpc.mainnet.chain.robinhood.com", 8453: "https://mainnet.base.org"}
# What the wallet signs (walletsig.memory_message) against the signed content's fields.
WALLET_FIELDS = (("topic", "topic"), ("note", "note"), ("reason", "reason"),
                 ("confidence", "confidence"))
POLICY_SOURCE = "memoria-policy:"  # + the policy's ID: a wallet-signed decision's source


def _check(checks: list, name: str, ok: bool, detail: str) -> bool:
    checks.append({"check": name, "ok": bool(ok), "detail": detail})
    return bool(ok)


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _node(left: bytes, right: bytes) -> bytes:
    return keccak(b"\x01" + left + right)


def leaf_hash(salt: str, data: dict) -> str:
    body = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "0x" + keccak(b"\x00" + bytes.fromhex(salt[2:]) + body.encode("utf-8")).hex()


def root_from_proof(leaf: str, proof: list) -> str:
    node = bytes.fromhex(leaf[2:])
    for step in proof:
        other = bytes.fromhex(step["hash"][2:])
        node = _node(other, node) if step["side"] == "left" else _node(node, other)
    return "0x" + node.hex()


def _recover_wallet(typed_data: dict, signature: str) -> str | None:
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    message = dict(typed_data["message"])
    message["nonce"] = bytes.fromhex(message["nonce"][2:])
    try:
        return Account.recover_message(
            encode_typed_data(full_message={**typed_data, "message": message}),
            signature=bytes.fromhex(signature[2:])).lower()
    except Exception:
        return None


def _rpc(url: str, method: str, params: list):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    request = urllib.request.Request(url, data=body, headers={
        "content-type": "application/json", "user-agent": "memoria-receipt-check/1"})
    with urllib.request.urlopen(request, timeout=20) as response:
        answer = json.loads(response.read())
    if answer.get("error"):
        raise RuntimeError(answer["error"].get("message", "RPC error"))
    return answer.get("result")


def _word(n: int) -> str:
    return "0x" + n.to_bytes(32, "big").hex()


def _chain_post(checks: list, post: dict, anchor: dict, rpc_url: str | None, rpc) -> bool:
    name = f"chain ({post.get('label') or post.get('network')})"
    contract = (post.get("contract") or "").lower()
    url = rpc_url or PUBLIC_RPCS.get(post.get("chain_id"))
    if not contract or not url:
        return _check(checks, name, False, "the receipt doesn't name the contract or chain")
    try:
        chain = int(rpc(url, "eth_chainId", []), 16)
        if chain != post.get("chain_id"):
            return _check(checks, name, False, f"the RPC is on chain {chain}, not "
                                               f"{post.get('chain_id')}")
        batch_topic, root = _word(anchor["batch"]), anchor["root"].lower()
        if post.get("tx"):
            got = rpc(url, "eth_getTransactionReceipt", [post["tx"]])
            if not got:
                return _check(checks, name, False, f"transaction {post['tx']} not found")
            if int(got.get("status", "0x0"), 16) != 1:
                return _check(checks, name, False, "the transaction failed")
            logs = got.get("logs") or []
            where = f"transaction {post['tx']}"
        else:  # (a post found on chain without its transaction: look for the event)
            logs = rpc(url, "eth_getLogs", [{"address": contract, "fromBlock": "0x0",
                                              "toBlock": "latest",
                                              "topics": [ANCHORED_TOPIC, batch_topic]}]) or []
            where = "the contract's Anchored events"
        for log in logs:
            topics = [t.lower() for t in log.get("topics") or []]
            if (log.get("address", "").lower() == contract and len(topics) >= 3
                    and topics[0] == ANCHORED_TOPIC and topics[1] == batch_topic
                    and topics[2] == root):
                return _check(checks, name, True, f"{where} posted batch {anchor['batch']} "
                                                  f"with this root to {contract}")
        return _check(checks, name, False, f"{where} has no Anchored(batch "
                                           f"{anchor['batch']}, {root}) from {contract}")
    except Exception as e:
        return _check(checks, name, False, f"couldn't ask the chain: {e}")


def verify_receipt(receipt: dict, rpc_url: str | None = None, check_chain: bool = True,
                   rpc=_rpc) -> dict:
    """Check a receipt. Returns {"ok", "status", "checks": [{"check", "ok", "detail"}],
    "summary"}. ok is True only when every check that could be made passed; checks that
    can't be made yet (e.g. no batch) are left out and named in the summary."""
    if not isinstance(receipt, dict) or receipt.get("type") != RECEIPT_TYPE:
        checks = []
        _check(checks, "receipt", False, "this isn't a Memoria receipt")
        return {"ok": False, "status": None, "checks": checks, "summary": "not a receipt"}
    checks, skipped, fields = _check_version(receipt, rpc_url, check_chain, rpc)
    if "policy" in receipt:  # (only a decision that follows a policy)
        _check_policy(checks, skipped, receipt, fields, rpc_url, check_chain, rpc)

    ok = bool(checks) and all(c["ok"] for c in checks)
    failed = [c["check"] for c in checks if not c["ok"]]
    summary = ("Every check passed." if ok else "FAILED: " + ", ".join(failed) + ".") if checks \
        else "Nothing could be checked."
    if skipped:
        summary += " Not checked: " + "; ".join(skipped) + "."
    return {"ok": ok, "status": receipt.get("status"), "checks": checks, "summary": summary}


def _check_version(receipt: dict, rpc_url, check_chain: bool, rpc) -> tuple:
    """The checks every receipt gets: (checks, what couldn't be checked, the signed content's
    fields or None)."""
    checks, skipped = [], []
    memory_id, version = receipt.get("memory_id"), receipt.get("version")
    content_sha = receipt.get("content_sha256")
    text = receipt.get("signed_content")
    fields = None

    # content: the exact signed bytes, their hash, and that they are this memory's
    if text is None:
        skipped.append("content and Memoria's signature (this receipt has no signed content: "
                       "use the receipt saved when this version was written)")
    else:
        content = text.encode("utf-8")
        ok = sha256(content).hexdigest() == content_sha
        if ok and text.startswith(CONTENT_PREFIX):
            try:
                fields = json.loads(text[len(CONTENT_PREFIX):])
            except ValueError:
                fields = None
        if not ok:
            _check(checks, "content", False, "the signed content doesn't hash to content_sha256")
        elif not fields or fields.get("id") != memory_id:
            _check(checks, "content", False, "the signed content isn't this memory's")
        else:
            _check(checks, "content", True, f"sha256 {content_sha}, memory {memory_id}")

        # memoria: Memoria's Ed25519 signature of those bytes
        sig = receipt.get("server_signature") or {}
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
            if sig.get("algorithm") != "ed25519":
                raise ValueError
            Ed25519PublicKey.from_public_bytes(_unb64(sig.get("public_key", ""))).verify(
                _unb64(sig.get("signature", "")), content)
            _check(checks, "memoria", True, f"signed for {sig.get('signed_by')} with public key "
                                            f"{sig.get('public_key')}")
        except Exception:
            _check(checks, "memoria", False, "Memoria's signature doesn't match the content")

    # wallet: the EIP-712 signature, and that it signed this content
    wallet = receipt.get("wallet_signature")
    if wallet:
        data = wallet.get("typed_data") or {}
        message = data.get("message") or {}
        signer = None
        try:
            signer = _recover_wallet(data, wallet.get("signature", ""))
        except Exception:
            pass
        address = (wallet.get("address") or "").lower()
        if signer is None or signer != address or data.get("primaryType") != "MemoriaMemory":
            _check(checks, "wallet", False, "the wallet signature doesn't match its typed data")
        elif message.get("memoryId") not in ("", memory_id):
            _check(checks, "wallet", False, "the wallet signed a different memory")
        elif fields is not None and (
                any(message.get(m) != fields.get(f) for m, f in WALLET_FIELDS)
                or message.get("source") != (fields.get("source") or "")
                or message.get("project") != (fields.get("project") or "default")
                or message.get("validUntil") != (fields.get("valid_until") or "")
                or message.get("agentId") != fields.get("agent_id")
                or message.get("account") != (fields.get("account") or "local")):
            _check(checks, "wallet", False, "the wallet signed different content")
        else:
            _check(checks, "wallet", True, f"signed by wallet {address}" + (
                "" if fields is not None else " (its content not compared: no signed content)"))

    # leaf: its inputs match, and give its hash
    leaf = receipt.get("leaf")
    anchor = receipt.get("anchor")
    if not leaf:
        skipped.append("the leaf, proof and chain (" + str(receipt.get("status")) + ")")
    else:
        data = leaf.get("data") or {}
        expected_wallet = ((wallet or {}).get("signature") or "").lower()
        server = (receipt.get("server_signature") or {}).get("signature")
        problems = [name for name, ok in (
            ("memory", data.get("memory_id") == memory_id and data.get("version") == version),
            ("content hash", data.get("content_sha256") == content_sha),
            ("Memoria's signature", server is None or data.get("server_signature")
             == server.lower()),
            ("wallet signature", wallet is None or data.get("wallet_signature")
             == expected_wallet)) if not ok]
        if problems:
            _check(checks, "leaf", False, "the leaf's " + ", ".join(problems)
                   + " don't match this receipt")
        elif data.get("seq") is None or not leaf.get("hash"):
            skipped.append("the leaf hash, proof and chain (waiting for the hourly batch: "
                           "fetch the receipt again with get_receipt)")
        elif leaf_hash(leaf.get("salt", "0x"), data) != leaf["hash"]:
            _check(checks, "leaf", False, "the leaf's data doesn't give its hash")
        else:
            _check(checks, "leaf", True, f"leaf {leaf['hash']} (sequence {data['seq']})")
            # proof: from the leaf to the batch's root
            if not anchor:
                skipped.append("the proof and chain (no batch yet)")
            elif root_from_proof(leaf["hash"], anchor.get("proof") or []) != (
                    anchor.get("root") or "").lower():
                _check(checks, "proof", False, "the Merkle proof doesn't lead to the root")
            else:
                _check(checks, "proof", True, f"leads to root {anchor['root']} of batch "
                                              f"{anchor['batch']}")
                posts = [p for p in anchor.get("posts") or [] if p.get("status") == "posted"]
                if not posts:
                    skipped.append("the chain (the batch isn't posted yet)")
                elif not check_chain:
                    skipped.append("the chain (not asked)")
                else:
                    for post in posts:
                        _chain_post(checks, post, anchor, rpc_url, rpc)
    return checks, skipped, fields


def _check_policy(checks: list, skipped: list, receipt: dict, fields: dict | None, rpc_url,
                  check_chain: bool, rpc) -> None:
    """The checks for a decision that follows a policy (fields: its signed content's)."""
    policy = receipt["policy"] if isinstance(receipt["policy"], dict) else {}
    policy_id, signer = policy.get("policy_id"), policy.get("policy_signer")
    ends = policy.get("policy_valid_until")
    has_content = receipt.get("signed_content") is not None

    # policy link: the decision (and its wallet, if one signed it) names this policy
    wallet = receipt.get("wallet_signature")
    named = {name: policy.get(f"policy_{name}") for name in
             ("id", "version", "sha256", "signer", "valid_until")}
    if not has_content:
        skipped.append("that the decision's content names this policy, and its date (this "
                       "receipt has no signed content)")
    if has_content and (fields is None or fields.get("policy") != named):
        _check(checks, "policy link", False, "the decision's signed content doesn't name this "
                                             "policy")
    elif wallet and (((wallet.get("typed_data") or {}).get("message") or {}).get("source")
                     != f"{POLICY_SOURCE}{policy_id}"):
        _check(checks, "policy link", False, "the wallet that signed the decision didn't sign "
                                             "this policy as its source")
    elif has_content or wallet:
        _check(checks, "policy link", True, f"the decision follows policy {policy_id}, version "
                                            f"{policy.get('policy_version')}")

    # policy: its own receipt, checked in full
    own = policy.get("receipt")
    problem = None
    if not isinstance(own, dict) or own.get("type") != RECEIPT_TYPE:
        problem = "it has no receipt"
    elif (own.get("memory_id"), own.get("version")) != (policy_id, policy.get("policy_version")):
        problem = "its receipt is another memory's or version's"
    elif own.get("content_sha256") != policy.get("policy_sha256"):
        problem = "its receipt has a different content hash"
    elif "policy" in own:
        problem = "it follows a policy itself"
    else:
        own_checks, own_skipped, own_fields = _check_version(own, rpc_url, check_chain, rpc)
        passed = [c["check"] for c in own_checks if c["ok"]]
        failed = [f"{c['check']}: {c['detail']}" for c in own_checks if not c["ok"]]
        if failed:
            problem = "; ".join(failed)
        elif not {"content", "memoria", "wallet"} <= set(passed):
            problem = "its receipt has no signed content or no wallet signature"
        elif (own["wallet_signature"].get("address") or "").lower() != signer:
            problem = "another wallet signed it"
        elif own_fields.get("valid_until") != ends:
            problem = "it has a different end date"
        else:
            skipped.extend(f"for the policy, {what}" for what in own_skipped)
    _check(checks, "policy", problem is None, problem or
           f"version {policy.get('policy_version')} signed by wallet {signer} (passed: "
           f"{', '.join(passed)})")

    # policy in date: the decision was made before the policy ended
    if has_content:
        made = (fields or {}).get("created_at")
        try:
            in_date = datetime.fromisoformat(made) <= datetime.fromisoformat(ends)
        except (TypeError, ValueError):  # (missing, not a date, or without a time zone)
            in_date = False
        _check(checks, "policy in date", in_date,
               f"decided {made}, policy valid until {ends}" if in_date else
               f"the decision ({made}) wasn't made by the policy's end date ({ends})")


def _main(argv: list[str]) -> int:
    args = list(argv)
    if len(args) < 2 or args[0] != "verify":
        print("Usage: python receipts.py verify <receipt.json> [--rpc URL] [--no-chain]",
              file=sys.stderr)
        return 2
    rpc_url, check_chain = None, True
    if "--no-chain" in args:
        args.remove("--no-chain")
        check_chain = False
    if "--rpc" in args:
        i = args.index("--rpc")
        rpc_url = args[i + 1] if i + 1 < len(args) else None
        del args[i:i + 2]
    with open(args[1], encoding="utf-8") as f:
        receipt = json.load(f)
    if isinstance(receipt, dict) and isinstance(receipt.get("receipt"), dict):
        receipt = receipt["receipt"]  # (a whole save_memory answer, saved as it came)
    result = verify_receipt(receipt, rpc_url, check_chain)
    for c in result["checks"]:
        print(f"{'ok  ' if c['ok'] else 'FAIL'}  {c['check']:8}  {c['detail']}")
    print(result["summary"])
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
