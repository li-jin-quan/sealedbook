"""Deploy the SealedBook sandbox market and seed it at the live price.

    python deploy_pool.py

Writes build/deployment.json, which AmmExecutor reads on every fill.
"""
from __future__ import annotations

import json
import os

from sealedbook.evm import deploy
from sealedbook.feeds import MarketFeed


def main() -> None:
    proxy = os.getenv("MARKET_PROXY") or "http://127.0.0.1:10809"
    snap = MarketFeed(proxy=proxy).snapshot()
    if snap.untrusted:
        raise SystemExit(f"refusing to seed on an untrusted tick: {snap.reason}")

    print(f"live {snap.pair} = {snap.mid:.6f}  (divergence {snap.divergence_bps:.1f} bps)")
    out = deploy(seed_price_usd=snap.mid)

    print()
    print("=" * 62)
    print(f"pool      {out['pool']}")
    print(f"HBARx     {out['base']}")
    print(f"sUSD      {out['quote']}")
    print(f"seeded    {out['seeded']['base']:,.2f} HBARx / {out['seeded']['quote']:,.2f} sUSD")
    print(f"price     {out['pool_price']:.6f} sUSD per HBARx")
    print(f"hard cap  {out['cap_usd']:.0f} sUSD per swap (on chain, immutable)")
    print("=" * 62)
    print(json.dumps({k: out[k] for k in ("pool", "base", "quote")}, indent=2))


if __name__ == "__main__":
    main()
