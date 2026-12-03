"""One decision cycle, end to end.

    live prices -> redacted view -> intent -> guardrails -> fill -> HCS

The private book (balances, cost basis, tier sizing) lives in this module and
is never serialised into the view handed to the model.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import time
from dataclasses import dataclass, field

from .audit import HcsAudit
from .contracts import Intent, Outcome, Side
from .feeds import MarketFeed, Snapshot
from .guardrails import Guardrails, Limits
from .planner import DecisionEngine, RedactedView, make_engine

# Tier -> notional. This mapping is the private part: the model emits a tier,
# code turns it into money. Never in a prompt.
TIER_USD = {1: 8.0, 2: 22.0, 3: 55.0}

# The pool we make markets in, versus the reference pair we price it against.
POOL_PAIR = "HBAR/sUSD"
REF_PAIR = "HBAR-USD"


@dataclass
class PrivateBook:
    """Held locally. Exposes bands outward, never raw quantities."""

    base_qty: float = 1_000.0
    quote_qty: float = 400.0
    target_base: float = 1_000.0
    cost_basis: float = 0.052          # deliberately worse than market
    history: list[str] = field(default_factory=list)

    def inventory_band(self) -> str:
        if self.target_base <= 0:
            return "TARGET"
        ratio = self.base_qty / self.target_base
        if ratio < 0.7:
            return "LOW"
        if ratio > 1.3:
            return "HIGH"
        return "TARGET"

    def notional_for(self, intent: Intent) -> float:
        return TIER_USD[intent.tier]

    def apply_fill(self, side: Side, fill: dict | None) -> None:
        """Move the book by what the pool actually filled, not by what we asked.

        Slippage means the requested notional and the settled quantity differ;
        tracking the settled one keeps the band honest over a long run.
        """
        if not fill:
            return
        qty = float(fill.get("qty") or 0.0)
        if qty <= 0:
            return
        if side is Side.BUY:
            self.base_qty += qty
            self.quote_qty -= float(fill.get("amount_in") or 0.0)
        else:
            self.base_qty -= qty
            self.quote_qty += float(fill.get("amount_out") or 0.0)


class DryRunExecutor:
    """Fills at mid with no chain interaction. Swapped for the AMM once it is
    deployed; the orchestrator does not care which one it holds."""

    name = "dry-run"

    def execute(self, intent: Intent, notional_usd: float, snap: Snapshot) -> dict:
        qty = notional_usd / snap.mid if snap.mid else 0.0
        return {
            "status": "dry-run",
            "fill_px": round(snap.mid, 6),
            "qty": round(qty, 4),
            "mode": self.name,
        }


def band_for_vol(vol_bps: float) -> str:
    if vol_bps >= 40:
        return "HIGH"
    if vol_bps >= 12:
        return "MED"
    return "LOW"


def band_for_flow(snap: Snapshot) -> str:
    """Cheap proxy: a one-sided quote book plus a falling price reads as sellers."""
    change = snap.change_24h_pct
    if change <= -1.5:
        return "SELLERS"
    if change >= 1.5:
        return "BUYERS"
    return "BALANCED"


class Orchestrator:
    def __init__(
        self,
        feed: MarketFeed | None = None,
        engine: DecisionEngine | None = None,
        guardrails: Guardrails | None = None,
        audit: HcsAudit | None = None,
        executor=None,
        book: PrivateBook | None = None,
    ) -> None:
        # No proxy by default: MarketFeed reads MARKET_PROXY itself and falls
        # back to a direct connection. Hard-coding a localhost proxy here is how
        # a laptop-only setting ends up breaking the deployed container.
        self.feed = feed or MarketFeed()
        self.engine = engine or make_engine()
        self.guardrails = guardrails or Guardrails(Limits())
        self.audit = audit
        self.executor = executor or DryRunExecutor()
        self.book = book or PrivateBook()
        self.cycles = 0

    # ------------------------------------------------------------------ cycle
    def run_once(self) -> dict:
        self.cycles += 1
        snap = self.feed.snapshot()

        # Data-quality gate: never trade on a tick we do not trust.
        if snap.untrusted:
            record = self._record(snap, None, None, None, extra={"standdown": snap.reason})
            return {"outcome": "STANDDOWN", "reason": snap.reason, "audit": record}

        view = self._build_view(snap)
        intent = self.engine.decide(view)
        notional = self.book.notional_for(intent)
        slippage_bps = int(round((snap.spread_bps or 0) * 2))

        verdict = self.guardrails.check(intent, notional, slippage_bps)

        fill = None
        if verdict.executed:
            fill = self.executor.execute(intent, notional, snap)
            self.guardrails.settle(notional)
            self.book.history.append(f"PASS:{intent.reason_code}")
            # Keep the private book in step with what actually settled. Without
            # this the inventory band never leaves TARGET, and a long-running
            # loop would only ever push the pool in one direction.
            self.book.apply_fill(intent.side, fill)
        else:
            self.book.history.append(f"{verdict.outcome.value}:{intent.reason_code}")

        record = self._record(snap, view, intent, verdict, extra={"fill": fill})

        return {
            "cycle": self.cycles,
            "pair": POOL_PAIR,
            "ref_pair": snap.pair,
            "price": snap.mid,
            "change_24h_pct": round(snap.change_24h_pct, 2),
            "view": view.to_prompt_payload(),
            "intent": {
                "side": intent.side.value,
                "tier": intent.tier,
                "reason_code": intent.reason_code,
                "confidence": intent.confidence,
            },
            "verdict": {"outcome": verdict.outcome.value, "code": verdict.code, "detail": verdict.detail},
            "fill": fill,
            "audit": record,
        }

    # ---------------------------------------------------------------- helpers
    def _build_view(self, snap: Snapshot) -> RedactedView:
        return RedactedView(
            pair=POOL_PAIR,
            price=snap.mid,
            change_24h_pct=snap.change_24h_pct,
            spread_bps=snap.spread_bps,
            vol_band=band_for_vol(self.feed.realized_vol_bps()),
            inventory_band=self.book.inventory_band(),
            flow_bias=band_for_flow(snap),
            recent=tuple(self.book.history[-5:]),
            pool_premium_bps=self._pool_premium_bps(snap.mid),
        )

    def _pool_premium_bps(self, mid: float) -> float:
        """How far our own pool sits from the reference market, in bps.

        Read-only: it asks the executor for its current price and never trades.
        """
        preview = getattr(self.executor, "preview", None)
        if preview is None or not mid:
            return 0.0
        try:
            pool_px = float((preview() or {}).get("pool_price") or 0.0)
        except Exception:
            return 0.0
        return (pool_px - mid) / mid * 10_000 if pool_px else 0.0

    def _record(self, snap, view, intent, verdict, extra: dict | None = None) -> dict | None:
        if self.audit is None:
            return None
        payload = {
            "kind": "decision",
            "pair": POOL_PAIR,
            "ref": REF_PAIR,
            "px": round(snap.mid, 6),
            "chg24h": round(snap.change_24h_pct, 2),
            "engine": getattr(self.engine, "name", "?"),
            "pool_prem": round(view.pool_premium_bps, 1) if view else None,
            "view_sha256": hashlib.sha256(view.render().encode()).hexdigest()[:16] if view else None,
        }
        if intent is not None:
            payload["intent"] = {
                "side": intent.side.value,
                "tier": intent.tier,
                "rc": intent.reason_code,
                "conf": round(intent.confidence, 2),
            }
        if verdict is not None:
            payload["verdict"] = {"o": verdict.outcome.value, "c": verdict.code}
        if extra:
            payload.update({k: v for k, v in extra.items() if v is not None})
        try:
            result = self.audit.append(payload)
            return {"seq": result.sequence_number, "tx": result.transaction_id, "bytes": result.bytes}
        except Exception as exc:  # auditing must never crash the trader
            return {"error": f"{type(exc).__name__}: {exc}"}


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="run one or more decision cycles")
    parser.add_argument("--cycles", type=int, default=1,
                        help="number of cycles; 0 or negative means run forever")
    parser.add_argument("--interval", type=float, default=12.0, help="seconds between cycles")
    parser.add_argument("--audit", action="store_true", help="write each decision to HCS")
    parser.add_argument("--amm", action="store_true", help="settle passing intents as real swaps")
    args = parser.parse_args()

    audit = HcsAudit() if args.audit else None
    executor = None
    if args.amm:
        from .evm import AmmExecutor

        executor = AmmExecutor()
        print(f"executor: amm @ {executor.dep['pool']}  {executor.preview()}")
    orch = Orchestrator(audit=audit, executor=executor)

    cycle = 0
    while args.cycles <= 0 or cycle < args.cycles:
        cycle += 1
        out = orch.run_once()
        marker = out.get("verdict", {}).get("outcome", out.get("outcome"))
        print(
            f"[{cycle:04d}] {out.get('pair', '?')} px={out.get('price', 0):.6f} "
            f"-> {marker}"
            + (f" · {out['verdict']['code']}" if "verdict" in out else f" · {out.get('reason', '')}")
            + (f" · tx 0x{out['fill']['tx'][:12]}" if out.get("fill") and out["fill"].get("tx") else ""),
            flush=True,
        )
        if os.getenv("SB_VERBOSE"):
            print(json.dumps(out, ensure_ascii=False, indent=2), flush=True)
        if args.cycles <= 0 or cycle < args.cycles:
            time.sleep(args.interval + random.uniform(0, 2))


if __name__ == "__main__":
    main()
