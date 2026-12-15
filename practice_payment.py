"""Pay for Memoria credits with $MEMORIA, the way an agent does it, against an RPC.

Run in CI against Stuntman's practice RPC (.github/workflows/practice-payment.yml), it
rehearses the agent side of a $MEMORIA payment with practice money: nothing is broadcast
and no tokens are spent. It fails (exit 1) when the payment would go wrong for Memoria's
claim_payment: the wrong chain, the wrong token or treasury, not enough $MEMORIA, a
failed transfer, or a receipt whose Transfer logs Memoria wouldn't count in full.

    RPC_URL=http://127.0.0.1:8545 python practice_payment.py --credits 2

Uses only Python's standard library. The token, treasury, chain and price are Memoria's
defaults from billing.py and tokenprice.py (a test keeps them the same): the price is the
manual fallback, since the live $MEMORIA price only matters to the real server.
"""
import argparse
import json
import os
import sys
import time
import urllib.request

TOKEN_ADDRESS = "0xc84b411cae3b86eec20e9699256be7c43b17bd35"  # $MEMORIA
TREASURY_ADDRESS = "0x7d61bd6d005b464c9022e1b2fadd0f16c93e935c"
CHAIN_ID = 4663  # Robinhood Chain
TOKENS_PER_CREDIT = 8_600  # tokenprice.py's manual fallback
DECIMALS = 18
UNIT = TOKENS_PER_CREDIT * 10 ** DECIMALS  # one credit, in the token's smallest units
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
TRANSFER = "0xa9059cbb"  # transfer(address,uint256)
BALANCE_OF = "0x70a08231"  # balanceOf(address)


class PaymentError(Exception):
    """The payment would go wrong."""


def rpc(url: str, method: str, params: list):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as r:
        answer = json.loads(r.read() or b"{}")
    if answer.get("error"):
        raise PaymentError(f"{method} failed: {answer['error']}")
    return answer.get("result")


def word(address_or_number) -> str:
    """One 32-byte ABI word, as 64 hex characters."""
    if isinstance(address_or_number, str):
        return address_or_number.lower().removeprefix("0x").rjust(64, "0")
    return format(address_or_number, "064x")


def transfer_data(to: str, amount: int) -> str:
    return TRANSFER + word(to) + word(amount)


def tokens(units: int) -> str:
    whole, frac = divmod(units, 10 ** DECIMALS)
    return f"{whole}.{str(frac).rjust(DECIMALS, '0').rstrip('0')}" if frac else str(whole)


def counted(receipt: dict, payer: str) -> int:
    """How much of this receipt Memoria's claim_payment would count: $MEMORIA Transfer
    logs from the payer's wallet to the treasury (as billing._transfers reads them)."""
    total = 0
    for log in receipt.get("logs") or []:
        topics = log.get("topics") or []
        if len(topics) != 3 or topics[0].lower() != TRANSFER_TOPIC:
            continue
        if (log.get("address") or "").lower() != TOKEN_ADDRESS:
            continue
        sender, receiver = "0x" + topics[1][-40:].lower(), "0x" + topics[2][-40:].lower()
        if sender == payer.lower() and receiver == TREASURY_ADDRESS:
            total += int(log.get("data") or "0x0", 16)
    return total


def check_receipt(receipt: dict | None, payer: str, amount: int) -> None:
    if receipt is None:
        raise PaymentError("The payment has no receipt.")
    if int(receipt.get("status") or "0x0", 16) != 1:
        raise PaymentError("The payment transaction failed (status 0): nothing was paid.")
    got = counted(receipt, payer)
    if got != amount:
        raise PaymentError(f"Memoria would count {tokens(got)} $MEMORIA from this payment, "
                           f"not the {tokens(amount)} sent.")
    if got % UNIT:
        raise PaymentError(f"{tokens(got)} $MEMORIA isn't a whole number of credits.")


def balance_of(url: str, holder: str) -> int:
    data = BALANCE_OF + word(holder)
    return int(rpc(url, "eth_call", [{"to": TOKEN_ADDRESS, "data": data}, "latest"]) or "0x0", 16)


def pay(url: str, credits: int, wait: float = 60.0) -> dict:
    if credits < 1:
        raise PaymentError("Pay for at least 1 credit.")
    chain = int(rpc(url, "eth_chainId", []), 16)
    if chain != CHAIN_ID:
        raise PaymentError(f"This RPC is chain {chain}, not Robinhood Chain ({CHAIN_ID}).")
    accounts = rpc(url, "eth_accounts", []) or []
    if not accounts:
        raise PaymentError("The RPC has no account to pay from.")
    payer = accounts[0].lower()
    amount = credits * UNIT
    before = balance_of(url, payer)
    if before < amount:
        raise PaymentError(f"{payer} holds {tokens(before)} $MEMORIA, less than the "
                           f"{tokens(amount)} for {credits} credit(s).")
    tx_hash = rpc(url, "eth_sendTransaction", [{
        "from": payer, "to": TOKEN_ADDRESS, "data": transfer_data(TREASURY_ADDRESS, amount)}])
    receipt, until = None, time.monotonic() + wait
    while receipt is None and time.monotonic() < until:
        receipt = rpc(url, "eth_getTransactionReceipt", [tx_hash])
        if receipt is None:
            time.sleep(1)
    check_receipt(receipt, payer, amount)
    after = balance_of(url, payer)
    if before - after != amount:
        raise PaymentError(f"The wallet's $MEMORIA went down by {tokens(before - after)}, "
                           f"not {tokens(amount)}.")
    return {"payer": payer, "tx_hash": tx_hash, "credits": credits, "tokens": tokens(amount)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--credits", type=int, default=2)
    parser.add_argument("--rpc", default=os.environ.get("RPC_URL", "http://127.0.0.1:8545"))
    parser.add_argument("--ok-file", default="", help="written when the payment checks out")
    args = parser.parse_args(argv)
    try:
        done = pay(args.rpc, args.credits)
    except (PaymentError, OSError, ValueError) as e:
        print(f"Payment would go wrong: {e}", file=sys.stderr)
        return 1
    print(f"Paid {done['tokens']} $MEMORIA for {done['credits']} credit(s) from "
          f"{done['payer']} (tx {done['tx_hash']}): Memoria's claim_payment would count it "
          "in full.")
    if args.ok_file:
        with open(args.ok_file, "w", encoding="utf-8") as f:
            json.dump(done, f)
    return 0


if __name__ == "__main__":
    sys.exit(main())
