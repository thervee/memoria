"""contracts/deploy_staking.py against a local test chain (py-evm, in this process). Nothing
here touches a real chain or a real wallet: the keys are made up for each test."""
import importlib.util
from pathlib import Path

import pytest
from eth_abi import decode, encode
from eth_account import Account
from eth_tester import EthereumTester, PyEVMBackend
from eth_tester.exceptions import TransactionFailed, TransactionNotFound
from eth_utils import keccak, to_checksum_address

SCRIPT = Path(__file__).resolve().parent.parent / "contracts" / "deploy_staking.py"
spec = importlib.util.spec_from_file_location("deploy_staking", SCRIPT)
deploy_staking = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy_staking)

TOKEN = "0xc84b411cae3b86eec20e9699256be7c43b17bd35"


class LocalChain:
    """A local chain answering the JSON-RPC calls deploy_staking.py makes."""

    def __init__(self):
        self.t = EthereumTester(PyEVMBackend())
        self.chain_id = self.t.backend.chain.chain_id
        self.funder = self.t.get_accounts()[0]
        self.sent = []

    def fund(self, address, eth=1):
        self.t.send_transaction({"from": self.funder, "to": address, "value": eth * 10 ** 18,
                                 "gas": 21000, "max_fee_per_gas": 10 ** 10,
                                 "max_priority_fee_per_gas": 10 ** 9})

    def rpc(self, url, method, params):
        t = self.t
        if method == "eth_chainId":
            return hex(self.chain_id)
        if method == "eth_gasPrice":
            return hex(t.get_block_by_number("pending")["base_fee_per_gas"])
        if method == "eth_maxPriorityFeePerGas":
            return hex(10 ** 9)
        if method == "eth_estimateGas":
            return hex(t.estimate_gas(params[0]))
        if method == "eth_getBalance":
            return hex(t.get_balance(params[0]))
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
            return {"status": hex(r["status"]), "contractAddress": r["contract_address"]}
        if method == "eth_call":
            try:
                out = t.call({"from": self.funder, **params[0]}, params[1])
            except TransactionFailed:
                return "0x"
            return out if isinstance(out, str) else "0x" + out.hex()
        raise AssertionError(f"unexpected RPC call {method}")

    def read(self, contract, signature, kind):
        out = self.t.call({"from": self.funder, "to": contract,
                           "data": "0x" + keccak(text=signature)[:4].hex()}, "latest")
        value = decode([kind], bytes.fromhex(out[2:]))[0]
        return to_checksum_address(value) if kind == "address" else value


@pytest.fixture
def chain(monkeypatch):
    local = LocalChain()
    monkeypatch.setattr(deploy_staking, "rpc", local.rpc)
    monkeypatch.setattr(deploy_staking, "RECEIPT_WAIT_SECONDS", 0)
    return local


@pytest.fixture
def wallet(chain, monkeypatch):
    """A funded deployer, and the script told it's on Robinhood Chain (the local chain's ID)."""
    account = Account.create()
    chain.fund(account.address)
    monkeypatch.setattr(deploy_staking, "CHAIN_ID", chain.chain_id)
    return account


def key_of(account):
    return "0x" + account.key.hex().removeprefix("0x")


def run(argv, key, capsys, answer="deploy", **env):
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return answer
    code = deploy_staking.main(argv, env={"MEMORIA_STAKING_DEPLOY_KEY": key,
                                          "MEMORIA_RPC_URL": "local", **env}, ask=ask)
    out = capsys.readouterr()
    text = out.out + out.err
    # The key never appears, with or without its 0x.
    assert key not in text and key.removeprefix("0x") not in text
    assert key.removeprefix("0x").lower() not in text.lower()
    return code, text, asked


def test_a_dry_run_shows_the_plan_and_sends_nothing(chain, wallet, capsys):
    nonce = chain.t.get_nonce(wallet.address)
    code, text, asked = run([], key_of(wallet), capsys)
    assert code == 0 and asked == [] and chain.sent == []
    assert chain.t.get_nonce(wallet.address) == nonce
    assert f"Deployer:       {wallet.address}" in text
    assert "Deployer ETH:   1" in text
    assert f"Owner:          {wallet.address}" in text  # (the deployer, by default)
    assert f"Token:          {to_checksum_address(TOKEN)}" in text
    assert "Cooldown:       604800 seconds" in text
    assert "Estimated gas:" in text and "Estimated cost:" in text and " ETH" in text
    assert "Dry run: nothing was sent." in text


def test_send_deploys_after_the_word_deploy_and_reads_it_back(chain, wallet, capsys):
    code, text, asked = run(["--send"], key_of(wallet), capsys)
    assert code == 0 and len(asked) == 1 and len(chain.sent) == 1
    contract = text.split("Deployed MemoriaStaking at ")[1].split()[0]
    assert chain.read(contract, "token()", "address").lower() == TOKEN
    assert chain.read(contract, "owner()", "address") == wallet.address
    assert chain.read(contract, "cooldown()", "uint256") == 604800
    args = encode(["address", "address", "uint256"],
                  [to_checksum_address(TOKEN), wallet.address, 604800]).hex()
    assert f"Constructor arguments (for verification): {args}" in text
    assert f"https://robinhoodchain.blockscout.com/address/{contract}" in text
    assert f"Set MEMORIA_STAKING_CONTRACT={contract} in Railway" in text
    assert "Transaction:    0x" in text


def test_the_owner_can_be_another_address(chain, wallet, capsys):
    owner = Account.create().address
    code, text, _ = run(["--send"], key_of(wallet), capsys, MEMORIA_STAKING_OWNER=owner)
    assert code == 0 and f"Owner:          {owner}" in text
    contract = text.split("Deployed MemoriaStaking at ")[1].split()[0]
    assert chain.read(contract, "owner()", "address") == owner
    code, text, _ = run([], key_of(wallet), capsys, MEMORIA_STAKING_OWNER="not-an-address")
    assert code == 1 and "MEMORIA_STAKING_OWNER isn't an address" in text


@pytest.mark.parametrize("answer", ["", "yes", "Deploy it", "y"])
def test_anything_but_deploy_sends_nothing(chain, wallet, capsys, answer):
    code, text, asked = run(["--send"], key_of(wallet), capsys, answer=answer)
    assert code == 1 and len(asked) == 1 and chain.sent == []
    assert "Not deployed" in text


def test_a_wrong_chain_id_is_refused(chain, capsys):
    account = Account.create()  # (CHAIN_ID left at 4663: the local chain answers its own)
    chain.fund(account.address)
    code, text, asked = run(["--send"], key_of(account), capsys)
    assert code == 1 and asked == [] and chain.sent == []
    assert f"not Robinhood Chain (4663)" in text and "Nothing was sent" in text
    assert account.address not in text  # (it stops before anything else)


def test_gas_above_the_limit_is_refused(chain, wallet, capsys):
    code, text, _ = run(["--send"], key_of(wallet), capsys, MEMORIA_STAKING_MAX_GWEI="0.000001")
    assert code == 1 and chain.sent == [] and "above MEMORIA_STAKING_MAX_GWEI" in text


def test_an_empty_wallet_is_refused_before_sending(chain, monkeypatch, capsys):
    account = Account.create()  # (not funded)
    monkeypatch.setattr(deploy_staking, "CHAIN_ID", chain.chain_id)
    code, text, _ = run(["--send"], key_of(account), capsys)
    assert code == 1 and chain.sent == [] and "Stopped:" in text


def test_no_key_and_a_bad_key(chain, wallet, capsys):
    code = deploy_staking.main([], env={}, ask=lambda _: "deploy")
    assert code == 1 and "Set MEMORIA_STAKING_DEPLOY_KEY" in capsys.readouterr().err
    bad = "0x" + "zz" * 32
    code, text, _ = run([], bad, capsys)
    assert code == 1 and "isn't a valid private key" in text


def test_the_key_is_hidden_even_in_an_unexpected_error(chain, wallet, monkeypatch, capsys):
    key = key_of(wallet)

    def leaky(url, method, params):
        raise RuntimeError(f"something went wrong near {key} and {key[2:]}")
    monkeypatch.setattr(deploy_staking, "rpc", leaky)
    code, text, _ = run([], key, capsys)  # (run() checks the key isn't in the output)
    assert code == 1 and "[hidden]" in text


def test_unknown_arguments_are_refused(capsys):
    assert deploy_staking.main(["--sned"], env={}, ask=lambda _: "deploy") == 2
