"""EVM side of SealedBook: compile, deploy, and trade against the sandbox pool.

The off-chain rule engine decides whether a trade is allowed. This module is
what actually moves value once it says yes. Everything here is deliberately
dumb: convert the intent, call the pool, return the receipt. No policy lives in
this file, so there is exactly one place to read when asking "what can stop a
trade" — `guardrails.py` and the pool's immutable cap.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from eth_account import Account
from web3 import Web3
from web3.contract import Contract

from .contracts import Intent, Side
from .feeds import Snapshot

ROOT = Path(__file__).resolve().parent.parent
CONTRACT_SRC = ROOT / "contracts" / "SealedBookPool.sol"
BUILD_DIR = ROOT / "deployments"
ARTIFACT = BUILD_DIR / "contracts.json"
DEPLOYMENT = BUILD_DIR / "deployment.json"

DECIMALS = 18
UNIT = 10**DECIMALS


# ---------------------------------------------------------------- compilation
def compile_contracts(force: bool = False) -> dict:
    """Compile the Solidity source once and cache the artifacts on disk."""
    if ARTIFACT.exists() and not force:
        if ARTIFACT.stat().st_mtime >= CONTRACT_SRC.stat().st_mtime:
            return json.loads(ARTIFACT.read_text(encoding="utf-8"))

    import solcx

    solcx.set_solc_version("0.8.24")
    compiled = solcx.compile_files(
        [str(CONTRACT_SRC)],
        output_values=["abi", "bin"],
        solc_version="0.8.24",
        optimize=True,
        optimize_runs=200,
    )
    out = {
        name.split(":")[-1]: {"abi": body["abi"], "bin": body["bin"]}
        for name, body in compiled.items()
    }
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


# ------------------------------------------------------------------- plumbing
def connect() -> tuple[Web3, Account | None]:
    """Connect to the chain. The account is optional on purpose: the public
    dashboard reads state and must keep working on a host that holds no key at
    all, so a missing OPERATOR_KEY is a read-only host rather than an error."""
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    url = os.environ.get("RPC_URL", "https://testnet.hashio.io/api")
    w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 60}))
    if not w3.is_connected():
        raise RuntimeError(f"cannot reach {url}")
    key = os.environ.get("OPERATOR_KEY", "").strip()
    return w3, (Account.from_key(key) if key else None)


def require_account(acct: Account | None) -> Account:
    if acct is None:
        raise RuntimeError("no OPERATOR_KEY in the environment: this host is read-only")
    return acct


def _send(w3: Web3, acct, tx: dict, gas: int | None = None) -> dict:
    """Sign and broadcast a legacy transaction, then wait for the receipt.

    Hedera's `eth_estimateGas` under-reports on contract creation often enough
    that we always pass an explicit ceiling.
    """
    tx.setdefault("nonce", w3.eth.get_transaction_count(acct.address))
    tx.setdefault("chainId", w3.eth.chain_id)
    tx["gas"] = gas or tx.get("gas") or 4_000_000
    tx.setdefault("gasPrice", w3.eth.gas_price)
    if "from" in tx:
        del tx["from"]
    signed = acct.sign_transaction(tx)
    raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
    tx_hash = w3.eth.send_raw_transaction(raw)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=180)
    if receipt.status != 1:
        raise RuntimeError(f"tx reverted: {tx_hash.hex()}")
    return receipt


def _deploy(w3: Web3, acct, abi: list, bytecode: str, args: list, gas: int = 4_000_000) -> str:
    factory = w3.eth.contract(abi=abi, bytecode=bytecode)
    tx = factory.constructor(*args).build_transaction(
        {"from": acct.address, "nonce": w3.eth.get_transaction_count(acct.address), "gasPrice": w3.eth.gas_price, "gas": gas}
    )
    receipt = _send(w3, acct, tx, gas=gas)
    addr = receipt["contractAddress"]
    # HashIO occasionally serves a stale eth_getCode right after creation.
    for _ in range(20):
        if w3.eth.get_code(addr):
            break
        time.sleep(1.5)
    return Web3.to_checksum_address(addr)


# ----------------------------------------------------------------- deployment
def deploy(seed_price_usd: float, base_notional_usd: float = 5_000.0, cap_usd: float = 60.0) -> dict:
    """Deploy the pair and the pool, then seed it at `seed_price_usd`.

    The pool is seeded at the live oracle price on purpose: the agent then trades
    against a curve whose starting point is real, and the difference between the
    oracle and the pool after a fill is genuine slippage rather than a fantasy
    number we invented for the demo.
    """
    arts = compile_contracts()
    w3, acct = connect()
    acct = require_account(acct)

    token_art = arts["SealedToken"]
    pool_art = arts["SealedBookPool"]

    print(f"deploying from {acct.address} (nonce {w3.eth.get_transaction_count(acct.address)})")
    base_addr = _deploy(w3, acct, token_art["abi"], token_art["bin"], ["HBARx", "HBARx"], gas=1_500_000)
    print(f"  base  (HBARx) {base_addr}")
    quote_addr = _deploy(w3, acct, token_art["abi"], token_art["bin"], ["Sealed USD", "sUSD"], gas=1_500_000)
    print(f"  quote (sUSD)  {quote_addr}")
    pool_addr = _deploy(
        w3, acct, pool_art["abi"], pool_art["bin"], [base_addr, quote_addr, int(cap_usd * UNIT)], gas=3_000_000
    )
    print(f"  pool          {pool_addr}")

    base = w3.eth.contract(address=base_addr, abi=token_art["abi"])
    quote = w3.eth.contract(address=quote_addr, abi=token_art["abi"])
    pool = w3.eth.contract(address=pool_addr, abi=pool_art["abi"])

    base_qty = base_notional_usd / seed_price_usd
    # Operator needs working inventory on both sides, plus what goes into the pool.
    mint_base = int(base_qty * 1.5 * UNIT)
    mint_quote = int(base_notional_usd * 3 * UNIT)

    for name, contract, amount in (("HBARx", base, mint_base), ("sUSD", quote, mint_quote)):
        tx = contract.functions.mint(acct.address, amount).build_transaction(
            {"from": acct.address, "nonce": w3.eth.get_transaction_count(acct.address),
             "gasPrice": w3.eth.gas_price, "gas": 300_000}
        )
        _send(w3, acct, tx, gas=300_000)
        print(f"  minted {amount / UNIT:,.2f} {name}")

    for name, contract in (("HBARx", base), ("sUSD", quote)):
        tx = contract.functions.approve(pool_addr, 2**256 - 1).build_transaction(
            {"from": acct.address, "nonce": w3.eth.get_transaction_count(acct.address),
             "gasPrice": w3.eth.gas_price, "gas": 300_000}
        )
        _send(w3, acct, tx, gas=300_000)
        print(f"  approved {name} -> pool (max)")

    tx = pool.functions.seed(int(base_qty * UNIT), int(base_notional_usd * UNIT)).build_transaction(
        {"from": acct.address, "nonce": w3.eth.get_transaction_count(acct.address),
         "gasPrice": w3.eth.gas_price, "gas": 800_000}
    )
    _send(w3, acct, tx, gas=800_000)

    reserves = pool.functions.reserves().call()
    out = {
        "chain_id": w3.eth.chain_id,
        "rpc": os.environ.get("RPC_URL"),
        "operator": acct.address,
        "base": base_addr,
        "quote": quote_addr,
        "pool": pool_addr,
        "cap_usd": cap_usd,
        "seed_price_usd": seed_price_usd,
        "seeded": {"base": reserves[0] / UNIT, "quote": reserves[1] / UNIT},
        "pool_price": pool.functions.price().call() / 1e18,
        "deployed_at": int(time.time()),
        "abi": {"SealedToken": token_art["abi"], "SealedBookPool": pool_art["abi"]},
    }
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    DEPLOYMENT.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


# ------------------------------------------------------------------- executor
class AmmExecutor:
    """Real swaps against the testnet pool. Same interface as DryRunExecutor."""

    name = "amm"

    def __init__(self, deployment: dict | None = None) -> None:
        self.dep = deployment or json.loads(DEPLOYMENT.read_text(encoding="utf-8"))
        self.w3, acct = connect()
        self.acct = require_account(acct)
        abi = self.dep["abi"]["SealedBookPool"]
        self.pool: Contract = self.w3.eth.contract(
            address=Web3.to_checksum_address(self.dep["pool"]), abi=abi
        )

    def preview(self) -> dict:
        base_r, quote_r = self.pool.functions.reserves().call()
        return {
            "base_reserve": base_r / UNIT,
            "quote_reserve": quote_r / UNIT,
            "pool_price": self.pool.functions.price().call() / 1e18,
        }

    def execute(self, intent: Intent, notional_usd: float, snap: Snapshot) -> dict:
        before = self.preview()
        # BUY base with quote, or sell base for quote. Notional is always in
        # quote units, mirroring how the off-chain cap is expressed.
        if intent.side is Side.BUY:
            token_in = Web3.to_checksum_address(self.dep["quote"])
            amount_in = int(notional_usd * UNIT)
        else:
            token_in = Web3.to_checksum_address(self.dep["base"])
            amount_in = int((notional_usd / snap.mid) * UNIT)

        min_out = 0  # the pool's own cap and the guardrails already bound loss
        tx = self.pool.functions.swap(token_in, amount_in, min_out, intent.reason_code).build_transaction(
            {
                "from": self.acct.address,
                "nonce": self.w3.eth.get_transaction_count(self.acct.address),
                "gasPrice": self.w3.eth.gas_price,
                "gas": 900_000,
            }
        )
        receipt = _send(self.w3, self.acct, tx, gas=900_000)
        after = self.preview()

        # The receipt also carries ERC-20 Transfer logs, which the pool ABI
        # cannot decode. Filter by address before decoding so the run stays
        # quiet instead of spewing MismatchedABI warnings.
        pool_logs = [
            log for log in receipt["logs"]
            if log["address"].lower() == self.dep["pool"].lower()
        ]
        ev = self.pool.events.Swap().process_log(pool_logs[-1])["args"] if pool_logs else {}
        amount_out = ev.get("amountOut", 0) / UNIT
        qty = amount_out if intent.side is Side.BUY else amount_in / UNIT
        spent = amount_in / UNIT if intent.side is Side.BUY else amount_out

        return {
            "status": "filled",
            "mode": self.name,
            "side": intent.side.value,
            "tx": receipt["transactionHash"].hex(),
            "block": receipt["blockNumber"],
            "gas_used": receipt["gasUsed"],
            "amount_in": round(amount_in / UNIT, 6),
            "amount_out": round(amount_out, 6),
            "qty": round(qty, 6),
            "fill_px": round(spent / qty, 8) if qty else None,
            "pool_price_before": round(before["pool_price"], 8),
            "pool_price_after": round(after["pool_price"], 8),
            "impact_bps": round((after["pool_price"] / before["pool_price"] - 1) * 10_000, 2)
            if before["pool_price"]
            else None,
        }
