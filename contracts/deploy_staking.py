"""Deploy MemoriaStaking (contracts/MemoriaStaking.sol) on Robinhood Chain. A dry run unless
--send is given. See contracts/STAKING_DEPLOY.md for the steps.

  python contracts/deploy_staking.py          dry run: shows what would happen, sends nothing
  python contracts/deploy_staking.py --send   deploys, after you type the word deploy

  MEMORIA_STAKING_DEPLOY_KEY  the deploying wallet's private key (it pays the gas). Read from
                              the environment only, and never printed, logged or saved: only
                              the wallet's address is shown.
  MEMORIA_STAKING_OWNER       the contract's owner (default: the deploying wallet).
  MEMORIA_RPC_URL             the RPC to use (default: Robinhood Chain's public RPC).
  MEMORIA_STAKING_MAX_GWEI    the most gas price to pay, in gwei (default 1): above it the
                              script stops, so a gas spike can't run up a bill.

The key is signed with here, on this computer: it never goes to the RPC or anywhere else.
"""
import json
import os
import sys
import time
import urllib.request
from decimal import Decimal
from pathlib import Path

from eth_abi import decode, encode
from eth_utils import is_address, keccak, to_checksum_address

ARTIFACT = Path(__file__).resolve().parent / "MemoriaStaking.json"
DEFAULT_RPC = "https://rpc.mainnet.chain.robinhood.com"
CHAIN_ID = 4663  # Robinhood Chain
TOKEN = "0xc84b411cae3b86eec20e9699256be7c43b17bd35"  # $MEMORIA
COOLDOWN = 7 * 24 * 60 * 60  # 604800 seconds
EXPLORER = "https://robinhoodchain.blockscout.com/address/"
DEFAULT_MAX_GWEI = 1
RECEIPT_WAIT_SECONDS = 180
CHECK_EVERY_SECONDS = 2


class DeployError(Exception):
    """A reason to stop, safe to show (it never holds the key)."""


def rpc(url: str, method: str, params: list):
    """One JSON-RPC call. Replaced by a local test chain in the tests."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    request = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json", "User-Agent": "memoria-deploy-staking"})
    with urllib.request.urlopen(request, timeout=20) as response:
        answer = json.loads(response.read())
    if answer.get("error"):
        message = answer["error"].get("message") if isinstance(answer["error"], dict) else None
        raise DeployError(f"the RPC refused {method}: {message or answer['error']}")
    return answer.get("result")


def _address_of(key: str) -> str:
    from eth_account import Account
    try:
        return Account.from_key(key).address
    except Exception:
        raise DeployError("MEMORIA_STAKING_DEPLOY_KEY isn't a valid private key.") from None


def _eth(wei: int) -> str:
    return f"{Decimal(wei) / Decimal(10 ** 18):f}"


def constructor_args(owner: str) -> str:
    """The ABI-encoded constructor arguments (token, owner, cooldown), as hex without 0x:
    what the explorer asks for to verify the contract."""
    return encode(["address", "address", "uint256"],
                  [to_checksum_address(TOKEN), to_checksum_address(owner), COOLDOWN]).hex()


def plan(url: str, key: str, owner: str | None = None,
         max_gwei: float = DEFAULT_MAX_GWEI) -> dict:
    """Everything about the deploy, without sending anything."""
    chain = int(rpc(url, "eth_chainId", []), 16)
    if chain != CHAIN_ID:
        raise DeployError(f"the RPC is on chain {chain}, not Robinhood Chain ({CHAIN_ID}). "
                          "Nothing was sent.")
    deployer = _address_of(key)
    if owner and not is_address(owner):
        raise DeployError("MEMORIA_STAKING_OWNER isn't an address.")
    owner = to_checksum_address(owner or deployer)
    artifact = json.loads(ARTIFACT.read_text(encoding="utf-8"))
    args = constructor_args(owner)
    data = artifact["bytecode"] + args
    gas_price = int(rpc(url, "eth_gasPrice", []), 16)
    if gas_price > max_gwei * 10 ** 9:
        raise DeployError(f"gas is {gas_price / 1e9:.4g} gwei, above MEMORIA_STAKING_MAX_GWEI "
                          f"({max_gwei:g}). Try again later. Nothing was sent.")
    gas = int(rpc(url, "eth_estimateGas", [{"from": deployer, "data": data}]), 16)
    balance = int(rpc(url, "eth_getBalance", [deployer, "latest"]), 16)
    return {"chain_id": chain, "deployer": deployer, "owner": owner,
            "token": to_checksum_address(TOKEN), "cooldown": COOLDOWN, "data": data,
            "constructor_args": args, "gas": gas, "gas_price": gas_price,
            "cost_wei": gas * gas_price, "balance_wei": balance}


def _read(url: str, contract: str, signature: str, kind: str):
    out = rpc(url, "eth_call", [{"to": contract, "data": "0x" + keccak(text=signature)[:4].hex()},
                                "latest"])
    if not out or out == "0x":
        raise DeployError(f"couldn't read {signature} from {contract}.")
    return decode([kind], bytes.fromhex(out[2:]))[0]


def send(url: str, key: str, p: dict) -> dict:
    """Sign the deploy here, send it, wait for it, and read the contract back."""
    from eth_account import Account
    if p["balance_wei"] < p["cost_wei"]:
        raise DeployError(f"the deployer has {_eth(p['balance_wei'])} ETH, less than the "
                          f"about {_eth(p['cost_wei'])} ETH of gas needed. Nothing was sent.")
    try:
        tip = int(rpc(url, "eth_maxPriorityFeePerGas", []), 16)
    except Exception:
        tip = 0
    tip = min(tip, p["gas_price"])
    nonce = int(rpc(url, "eth_getTransactionCount", [p["deployer"], "latest"]), 16)
    tx = {"type": 2, "chainId": p["chain_id"], "nonce": nonce, "value": 0, "data": p["data"],
          "gas": p["gas"] * 5 // 4 + 10_000, "maxFeePerGas": p["gas_price"] * 2 + tip,
          "maxPriorityFeePerGas": tip}
    signed = Account.sign_transaction(tx, key)
    raw = "0x" + signed.raw_transaction.hex().removeprefix("0x")
    tx_hash = rpc(url, "eth_sendRawTransaction", [raw]).lower()

    deadline = time.monotonic() + RECEIPT_WAIT_SECONDS
    while not (receipt := rpc(url, "eth_getTransactionReceipt", [tx_hash])):
        if time.monotonic() >= deadline:
            raise DeployError(f"no receipt yet for {tx_hash}: check it on the explorer before "
                              "trying again.")
        time.sleep(CHECK_EVERY_SECONDS)
    if int(receipt.get("status", "0x0"), 16) != 1:
        raise DeployError(f"the deploy failed (tx {tx_hash}).")
    contract = to_checksum_address(receipt["contractAddress"])

    token = _read(url, contract, "token()", "address")
    owner = _read(url, contract, "owner()", "address")
    cooldown = _read(url, contract, "cooldown()", "uint256")
    if (token.lower(), owner.lower(), cooldown) != (p["token"].lower(), p["owner"].lower(),
                                                     COOLDOWN):
        raise DeployError(f"the contract at {contract} reads back token {token}, owner {owner}, "
                          f"cooldown {cooldown}: not what was deployed. Don't use it.")
    return {"contract": contract, "tx": tx_hash}


def main(argv: list[str], env=os.environ, ask=input) -> int:
    if any(a not in ("--send",) for a in argv):
        print("Use: python contracts/deploy_staking.py [--send]", file=sys.stderr)
        return 2
    key = (env.get("MEMORIA_STAKING_DEPLOY_KEY") or "").strip()
    if not key:
        print("Set MEMORIA_STAKING_DEPLOY_KEY (the deploying wallet's private key) in this "
              "window first.", file=sys.stderr)
        return 1
    url = (env.get("MEMORIA_RPC_URL") or "").strip() or DEFAULT_RPC
    try:
        max_gwei = float(env.get("MEMORIA_STAKING_MAX_GWEI") or DEFAULT_MAX_GWEI)
    except ValueError:
        max_gwei = DEFAULT_MAX_GWEI
    try:
        p = plan(url, key, (env.get("MEMORIA_STAKING_OWNER") or "").strip() or None, max_gwei)
        print(f"Deployer:       {p['deployer']}")
        print(f"Deployer ETH:   {_eth(p['balance_wei'])}")
        print(f"Owner:          {p['owner']}")
        print(f"Token:          {p['token']}")
        print(f"Cooldown:       {p['cooldown']} seconds (7 days)")
        print(f"Estimated gas:  {p['gas']}")
        print(f"Estimated cost: {_eth(p['cost_wei'])} ETH "
              f"(at {p['gas_price'] / 1e9:.4g} gwei)")
        if "--send" not in argv:
            print("Dry run: nothing was sent. To deploy, run it again with --send.")
            return 0
        if ask("Type deploy to deploy this contract on Robinhood Chain: ").strip() != "deploy":
            print("Not deployed: nothing was sent.")
            return 1
        result = send(url, key, p)
    except Exception as e:  # (shown without a traceback, and never with the key in it)
        message = str(e) if isinstance(e, DeployError) else f"{type(e).__name__}: {e}"
        for secret in (key, key.removeprefix("0x")):
            message = message.replace(secret, "[hidden]")
        print("Stopped: " + message, file=sys.stderr)
        return 1
    print(f"Deployed MemoriaStaking at {result['contract']}")
    print(f"Transaction:    {result['tx']}")
    print(f"Explorer:       {EXPLORER}{result['contract']}")
    print(f"Constructor arguments (for verification): {p['constructor_args']}")
    print(f"Set MEMORIA_STAKING_CONTRACT={result['contract']} in Railway")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
