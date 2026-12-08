"""Memories signed by the agent's own wallet (EIP-712), so they can be checked without
trusting whoever runs Memoria.

Memoria already signs every memory, but with a key it keeps for the agent: that proves
Memoria vouches for it, not that the agent wrote it. An agent can also sign the memory with
its own wallet before saving. Memoria stores that signature exactly as received and shows
it with the memory, and anyone can check it against the wallet's address with any Ethereum
library. Memoria's own signature stays on every memory, as before; memories saved without a
wallet signature work exactly as before ("server" signed).

What the wallet signs (EIP-712 typed data, domain {"name": "Memoria", "version": "1"}):

  MemoriaMemory(string account, string agentId, string memoryId, string topic, string note,
                string reason, string confidence, string source, string project,
                string validUntil, uint64 signedAt, bytes32 nonce)
      save_memory (memoryId "") and update_memory (memoryId: the memory's ID). The fields are
      the memory exactly as stored: the full note, reason and topic (no spaces at either end),
      confidence in lowercase, source ("" for none), project ("default" for none) and
      validUntil in UTC as Memoria stores it (e.g. "2026-12-05T23:59:59+00:00"; "" for none).
  MemoriaDelete(string account, string agentId, string memoryId, uint64 signedAt,
                bytes32 nonce)
      delete_memory.

The tools take wallet_signature = {"address", "signature", "signed_at", "nonce"}: the
wallet's address, its 65-byte signature (0x and 130 hex characters), signedAt (Unix seconds,
UTC, within 10 minutes of now) and a fresh random 32-byte nonce (0x and 64 hex characters;
each works once). The wallet must be linked to that same agent with link_wallet. A signature
that doesn't fit is refused before anything is saved, and uses no credit.
"""
import functools
import json
import re
import time

import db

DOMAIN = {"name": "Memoria", "version": "1"}
DOMAIN_TYPES = [{"name": "name", "type": "string"}, {"name": "version", "type": "string"}]
MEMORY_TYPES = [
    {"name": "account", "type": "string"},
    {"name": "agentId", "type": "string"},
    {"name": "memoryId", "type": "string"},
    {"name": "topic", "type": "string"},
    {"name": "note", "type": "string"},
    {"name": "reason", "type": "string"},
    {"name": "confidence", "type": "string"},
    {"name": "source", "type": "string"},
    {"name": "project", "type": "string"},
    {"name": "validUntil", "type": "string"},
    {"name": "signedAt", "type": "uint64"},
    {"name": "nonce", "type": "bytes32"},
]
DELETE_TYPES = [
    {"name": "account", "type": "string"},
    {"name": "agentId", "type": "string"},
    {"name": "memoryId", "type": "string"},
    {"name": "signedAt", "type": "uint64"},
    {"name": "nonce", "type": "bytes32"},
]
CONTENT_FIELDS = ("topic", "note", "reason", "confidence", "source", "project", "validUntil")
WINDOW_SECONDS = 600  # signedAt must be within 10 minutes of the server's clock
ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
SIGNATURE = re.compile(r"^0x[0-9a-fA-F]{130}$")
NONCE = re.compile(r"^0x[0-9a-fA-F]{64}$")
UINT64_MAX = 2 ** 64 - 1


class WalletSignatureError(ValueError):
    """A wallet signature refused, explained in plain words."""


def typed_data(kind: str, message: dict) -> dict:
    """The full EIP-712 typed data for a memory ("MemoriaMemory") or a delete
    ("MemoriaDelete"): what the wallet signs, and what's stored and shown."""
    types = MEMORY_TYPES if kind == "MemoriaMemory" else DELETE_TYPES
    return {"types": {"EIP712Domain": DOMAIN_TYPES, kind: types}, "primaryType": kind,
            "domain": dict(DOMAIN), "message": message}


def memory_message(mem: dict, signed_at: int, nonce: str, memory_id: str = "") -> dict:
    """What the wallet signs for this memory, from the memory exactly as stored."""
    return {"account": mem.get("account") or "local", "agentId": mem["agent_id"],
            "memoryId": memory_id, "topic": mem["topic"], "note": mem["note"],
            "reason": mem["reason"], "confidence": mem["confidence"],
            "source": mem.get("source") or "", "project": mem.get("project") or "default",
            "validUntil": mem.get("valid_until") or "", "signedAt": signed_at,
            "nonce": nonce.lower()}


def delete_message(account: str, agent_id: str, memory_id: str, signed_at: int,
                   nonce: str) -> dict:
    return {"account": account, "agentId": agent_id, "memoryId": memory_id,
            "signedAt": signed_at, "nonce": nonce.lower()}


def _encode(data: dict):
    from eth_account.messages import encode_typed_data
    message = dict(data["message"])
    message["nonce"] = bytes.fromhex(message["nonce"][2:])
    return encode_typed_data(full_message={**data, "message": message})


@functools.lru_cache(maxsize=4096)
def _recover_cached(data_json: str, signature: str) -> str | None:
    from eth_account import Account
    try:
        return Account.recover_message(_encode(json.loads(data_json)),
                                       signature=bytes.fromhex(signature[2:])).lower()
    except Exception:
        return None


def recover(data: dict, signature: str) -> str | None:
    """The wallet that signed this typed data (lowercase 0x...), or None if it can't be told."""
    if not isinstance(signature, str) or not SIGNATURE.match(signature):
        return None
    return _recover_cached(json.dumps(data, sort_keys=True, separators=(",", ":")),
                           signature.lower())


def parse(given) -> dict | None:
    """The wallet_signature argument, checked for shape: {"address", "signature",
    "signed_at", "nonce"}, or None when none was given."""
    if given is None:
        return None
    if isinstance(given, str):
        try:
            given = json.loads(given)
        except ValueError:
            given = None
    if not isinstance(given, dict):
        raise WalletSignatureError(
            'wallet_signature must be {"address", "signature", "signed_at", "nonce"}.')
    address, signature = given.get("address"), given.get("signature")
    signed_at, nonce = given.get("signed_at"), given.get("nonce")
    if not isinstance(address, str) or not ADDRESS.match(address):
        raise WalletSignatureError("wallet_signature.address must be a wallet address (0x and "
                                   "40 hex characters).")
    if not isinstance(signature, str) or not SIGNATURE.match(signature):
        raise WalletSignatureError("wallet_signature.signature must be a 65-byte signature "
                                   "(0x and 130 hex characters).")
    if isinstance(signed_at, bool) or not isinstance(signed_at, int) \
            or not 0 <= signed_at <= UINT64_MAX:
        raise WalletSignatureError("wallet_signature.signed_at must be the signing time in "
                                   "Unix seconds (UTC), a whole number.")
    if not isinstance(nonce, str) or not NONCE.match(nonce):
        raise WalletSignatureError("wallet_signature.nonce must be 32 random bytes (0x and 64 "
                                   "hex characters).")
    if abs(signed_at - time.time()) > WINDOW_SECONDS:
        raise WalletSignatureError(
            f"wallet_signature.signed_at must be within {WINDOW_SECONDS // 60} minutes of now "
            "(UTC). Sign again with the current time.")
    return {"address": address.lower(), "signature": signature.lower(),
            "signed_at": signed_at, "nonce": nonce.lower()}


def check(sig: dict, kind: str, message: dict, account: str, agent_id: str) -> dict:
    """Check a parsed wallet_signature against the message the server built. Returns what is
    stored: {"address", "signature", "typed_data"}. Raises WalletSignatureError otherwise.
    (Doesn't use up the nonce: see use_nonce.)"""
    data = typed_data(kind, message)
    if recover(data, sig["signature"]) != sig["address"]:
        what = "memory" if kind == "MemoriaMemory" else "delete"
        raise WalletSignatureError(
            f"The wallet signature doesn't match this {what}: sign the EIP-712 {kind} typed "
            f"data with exactly these fields: {json.dumps(message, ensure_ascii=False)}.")
    rows = db.query("SELECT account, agent FROM wallets WHERE address = ?", (sig["address"],))
    if not rows or rows[0]["account"] != account or rows[0]["agent"] != agent_id:
        raise WalletSignatureError(
            f"The wallet {sig['address']} isn't linked to agent '{agent_id}'. Link it with "
            "wallet_challenge and link_wallet (as this agent) first.")
    return {"address": sig["address"], "signature": sig["signature"], "typed_data": data}


def use_nonce(sig: dict) -> None:
    """Use up the signature's nonce (call inside the write). Each nonce works once per
    wallet, so a signature can never be sent again."""
    try:
        db.execute("INSERT INTO wallet_signature_nonces (address, nonce, used_at) "
                   "VALUES (?, ?, ?)", (sig["address"], sig["nonce"],
                                        time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())))
    except Exception as e:
        if "UNIQUE" in str(e) or "constraint" in str(e).lower():
            raise WalletSignatureError("That wallet signature's nonce was already used: sign "
                                       "again with a new random nonce.") from None
        raise


def verification(mem: dict) -> dict | None:
    """The memory's wallet signature, checked again now, as results show it (None if it has
    none): the address, signature and typed data, and whether it still matches."""
    stored = mem.get("wallet_signature")
    if not stored:
        return None
    if not isinstance(stored, dict):
        return {"verification": "NOT verified",
                "verification_detail": "the wallet signature can't be read"}
    data, address = stored.get("typed_data") or {}, stored.get("address", "")
    message = data.get("message") or {}
    shown = {"address": address, "signature": stored.get("signature"), "typed_data": data}
    try:
        signer = recover(data, stored.get("signature", ""))
    except Exception:
        signer = None
    if signer is None or signer != address or data.get("primaryType") != "MemoriaMemory":
        return {**shown, "verification": "NOT verified",
                "verification_detail": "the wallet signature doesn't match its typed data"}
    now = memory_message(mem, message.get("signedAt"), message.get("nonce", ""),
                         message.get("memoryId", ""))
    changed = [f for f in CONTENT_FIELDS if message.get(f) != now[f]]
    if changed:
        return {**shown, "verification": "NOT verified",
                "verification_detail": "the memory was changed after the wallet signed it ("
                                       + ", ".join(changed) + ")"}
    if message.get("memoryId") not in ("", mem.get("id"), mem.get("restored_from")):
        return {**shown, "verification": "NOT verified",
                "verification_detail": "the wallet signed a different memory"}
    detail = f"signed by wallet {address}"
    if (message.get("agentId"), message.get("account")) != (now["agentId"], now["account"]):
        if not mem.get("restored_from"):
            return {**shown, "verification": "NOT verified",
                    "verification_detail": "the wallet signed it for another agent or account"}
        detail += (f" for agent '{message.get('agentId')}' in account "
                   f"'{message.get('account')}' (this is a restored copy)")
    return {**shown, "verification": "verified", "verification_detail": detail}
