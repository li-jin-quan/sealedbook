"""SealedBook live dashboard.

Read-only by design. The page never holds a key and never signs anything: it
reads the pool straight from Hedera's EVM RPC and the audit trail straight from
the Mirror Node. If this process is compromised, an attacker gets a web page -
not a wallet. That is the same argument the agent makes, applied to the demo.

Run:
    uvicorn server:app --host 0.0.0.0 --port 8000

Set SB_LIVE=1 with operator credentials in the environment to also let the
process run the decision loop on a timer; without it the page is a window.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

ROOT = Path(__file__).resolve().parent
MIRROR = "https://testnet.mirrornode.hedera.com/api/v1"
HASHSCAN = "https://hashscan.io/testnet"

app = FastAPI(title="SealedBook", docs_url=None, redoc_url=None)

_cache: dict[str, tuple[float, dict]] = {}
_CACHE_TTL = 4.0


def _deployment() -> dict:
    return json.loads((ROOT / "deployments" / "deployment.json").read_text(encoding="utf-8"))


def _env(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


def _topic_id() -> str:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    return _env("HCS_TOPIC_ID", "0.0.11711246")


# --------------------------------------------------------------------- readers
def _pool_state() -> dict:
    """Reserves and price, read from the contract. No key, no trust in us."""
    from sealedbook.evm import connect

    dep = _deployment()
    w3, _ = connect()
    abi = dep["abi"]["SealedBookPool"]
    pool = w3.eth.contract(address=w3.to_checksum_address(dep["pool"]), abi=abi)
    base_r, quote_r = pool.functions.reserves().call()
    return {
        "pool": dep["pool"],
        "base_reserve": base_r / 1e18,
        "quote_reserve": quote_r / 1e18,
        "pool_price": pool.functions.price().call() / 1e18,
        "cap_usd": dep["cap_usd"],
        "seeded_at": dep.get("seed_price_usd"),
    }


def _market() -> dict:
    from sealedbook.feeds import MarketFeed

    feed = MarketFeed(proxy=_env("MARKET_PROXY") or None)
    snap = feed.snapshot()
    return {
        "pair": snap.pair,
        "mid": snap.mid,
        "change_24h_pct": snap.change_24h_pct,
        "spread_bps": snap.spread_bps,
        "divergence_bps": snap.divergence_bps,
        "untrusted": snap.untrusted,
        "reason": snap.reason,
        "venues": [
            {"venue": q.venue, "mid": q.mid, "change_24h_pct": q.change_24h_pct}
            for q in snap.quotes
        ],
    }


def _audit(limit: int = 25) -> list[dict]:
    topic = _topic_id()
    with httpx.Client(timeout=15) as c:
        r = c.get(f"{MIRROR}/topics/{topic}/messages", params={"limit": limit, "order": "desc"})
        r.raise_for_status()
        rows = r.json().get("messages", [])

    out = []
    for m in rows:
        raw = base64.b64decode(m["message"]).decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"kind": "raw", "raw": raw[:200]}
        out.append({
            "seq": m["sequence_number"],
            "ts": m["consensus_timestamp"],
            "body": body,
            "url": f"{HASHSCAN}/topic/{topic}?sequencenumber={m['sequence_number']}",
        })
    return out


# ------------------------------------------------------------------- endpoints
@app.get("/api/state")
async def state() -> JSONResponse:
    now = time.time()
    hit = _cache.get("state")
    if hit and now - hit[0] < _CACHE_TTL:
        return JSONResponse(hit[1])

    body: dict = {"ok": True, "ts": now, "chain_id": 296, "limits": _limits()}
    for name, fn in (("market", _market), ("pool", _pool_state)):
        try:
            body[name] = await asyncio.to_thread(fn)
        except Exception as exc:
            body[name] = {"error": f"{type(exc).__name__}: {exc}"}
            body["ok"] = False
    _cache["state"] = (now, body)
    return JSONResponse(body)


@app.get("/api/audit")
async def audit(limit: int = 25) -> JSONResponse:
    try:
        rows = await asyncio.to_thread(_audit, limit)
        return JSONResponse({"ok": True, "topic": _topic_id(), "rows": rows})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}", "rows": []})


def _limits() -> dict:
    from sealedbook.guardrails import Limits

    lim = Limits()
    return {
        "single_usd": lim.max_single_usd,
        "daily_usd": lim.max_daily_usd,
        "per_hour": lim.max_trades_per_hour,
        "cooldown_s": lim.cooldown_seconds,
        "hold_above_usd": lim.hold_above_usd,
        "slippage_bps": lim.max_slippage_bps,
    }


@app.get("/healthz")
async def healthz() -> dict:
    return {"ok": True, "topic": _topic_id(), "ts": time.time()}


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse((ROOT / "web" / "index.html").read_text(encoding="utf-8"))


# ------------------------------------------------------------------ live loop
def _start_loop() -> None:
    """Optional: settle real swaps on a timer. Off unless credentials are set."""
    if _env("SB_LIVE") != "1":
        return
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    if not _env("OPERATOR_KEY"):
        print("SB_LIVE=1 but no OPERATOR_KEY; staying read-only")
        return

    import threading

    from sealedbook.audit import HcsAudit
    from sealedbook.evm import AmmExecutor
    from sealedbook.orchestrator import Orchestrator

    interval = int(_env("SB_INTERVAL", "75"))

    def run() -> None:
        orch = Orchestrator(audit=HcsAudit(), executor=AmmExecutor())
        while True:
            try:
                out = orch.run_once()
                verdict = out.get("verdict", {}).get("outcome", out.get("outcome"))
                print(f"[live] {out.get('pair')} px={out.get('price', 0):.6f} -> {verdict}")
            except Exception as exc:
                print(f"[live] cycle failed: {type(exc).__name__}: {exc}")
            time.sleep(interval)

    threading.Thread(target=run, daemon=True).start()
    print(f"live loop armed, every {interval}s")


_start_loop()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(_env("PORT", "8000")))