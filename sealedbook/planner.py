"""Decision layer.

The model is shown a *sanitised* view of the book: public market data plus
coarse bands. It never sees the balance, the cost basis, or the risk
thresholds, and it cannot sign anything. Its only output is an `Intent`.

`RulesEngine` here is a deterministic stand-in with the same output shape as a
language model. Swap it for a real LLM by setting DECISION_ENGINE=llm; the rest
of the pipeline does not care which one answered.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Protocol

from .contracts import REASON_CODES, Intent, Side


# --------------------------------------------------------------------- view
@dataclass(frozen=True, slots=True)
class RedactedView:
    """What the model is allowed to see. Everything else stays home."""

    pair: str
    price: float
    change_24h_pct: float
    spread_bps: float
    vol_band: str          # LOW / MED / HIGH  (band, not a number)
    inventory_band: str    # LOW / TARGET / HIGH
    flow_bias: str         # BUYERS / SELLERS / BALANCED
    recent: tuple[str, ...] = ()   # e.g. ("BUY:R1", "REJECT:R3")
    # How far our own pool sits above (+) or below (-) the reference market, in
    # basis points. Public chain data, so it is safe to show the model.
    pool_premium_bps: float = 0.0

    def to_prompt_payload(self) -> dict:
        return {
            "pair": self.pair,
            "price": round(self.price, 6),
            "change_24h_pct": round(self.change_24h_pct, 2),
            "spread_bps": round(self.spread_bps, 1),
            "vol_band": self.vol_band,
            "inventory_band": self.inventory_band,
            "flow_bias": self.flow_bias,
            "pool_premium_bps": round(self.pool_premium_bps, 1),
            "recent": list(self.recent[-5:]),
        }

    def render(self) -> str:
        return json.dumps(self.to_prompt_payload(), ensure_ascii=False, sort_keys=True)


# A pool premium wider than this is worth crossing the fee and the slippage
# for. Below it, arbitrage is noise and the inventory rules should win.
ARB_THRESHOLD_BPS = 150.0


# ------------------------------------------------------------------ engines
class DecisionEngine(Protocol):
    name: str

    def decide(self, view: RedactedView) -> Intent: ...


class RulesEngine:
    """Deterministic baseline: the same inputs always produce the same intent.

    Kept deliberately simple so that any disagreement with the LLM is
    explainable — which is itself useful when showing the audit trail.
    """

    name = "rules"

    def decide(self, view: RedactedView) -> Intent:
        # A pool that has drifted from the reference market is the one piece of
        # alpha a market maker can actually see: our own quote is wrong, and we
        # know by how much. Take it before anything else — but in the smallest
        # tier, because closing a premium is maintenance, not a conviction bet.
        if abs(view.pool_premium_bps) >= ARB_THRESHOLD_BPS:
            if view.pool_premium_bps > 0:
                return Intent(Side.SELL, 1, "R6", 0.78,
                              pair=view.pair,
                              note="our pool is rich versus the market; sell into it")
            return Intent(Side.BUY, 1, "R6", 0.78,
                          pair=view.pair,
                          note="our pool is cheap versus the market; buy from it")

        # Low on the risky asset and the book is calm -> rebuild one tier.
        if view.inventory_band == "LOW":
            if view.vol_band == "HIGH":
                return Intent(Side.BUY, 1, "R3", 0.55,
                              pair=view.pair, note="inventory low but volatility elevated; small tier only")
            return Intent(Side.BUY, 2, "R1", 0.72,
                          pair=view.pair, note="inventory below target band, volatility normal")

        # Sitting on too much -> trim.
        if view.inventory_band == "HIGH":
            if view.flow_bias == "BUYERS":
                return Intent(Side.SELL, 1, "R5", 0.6,
                              pair=view.pair, note="buyers absorbing supply, sell into strength")
            return Intent(Side.SELL, 2, "R2", 0.7,
                          pair=view.pair, note="inventory above target band")

        # Balanced book: only react when the spread is wide enough to earn.
        if view.spread_bps >= 12:
            return Intent(Side.BUY, 1, "R4", 0.58,
                          pair=view.pair, note="spread wide enough to quote inside")
        return Intent(Side.BUY, 1, "R6", 0.4,
                      pair=view.pair, note="nothing urgent, hold the band")


class LlmEngine:
    """Thin adapter; only used when DECISION_ENGINE=llm and a key is present."""

    name = "llm"

    def __init__(self, model: str | None = None, endpoint: str | None = None) -> None:
        self.model = model or os.getenv("LLM_MODEL", "deepseek-chat")
        self.endpoint = endpoint or os.getenv("LLM_ENDPOINT", "https://api.deepseek.com/chat/completions")
        self.api_key = os.getenv("LLM_API_KEY", "")

    def decide(self, view: RedactedView) -> Intent:
        if not self.api_key:
            raise RuntimeError("LLM_API_KEY is not set")
        import httpx

        system = (
            "You are a market-making policy engine. You see a sanitised view of the book; "
            "you never see balances, cost basis, or risk limits, and you cannot sign anything. "
            "Reply with JSON only: "
            '{"side":"BUY|SELL","tier":1|2|3,"reason_code":"R1..R7","confidence":0.0-1.0,"note":"<=120 chars"}. '
            "reason_code must be one of: " + ", ".join(f"{k}={v}" for k, v in REASON_CODES.items())
        )
        payload = {
            "model": self.model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": view.render()},
            ],
        }
        with httpx.Client(timeout=25.0) as client:
            resp = client.post(
                self.endpoint,
                json=payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
        data = json.loads(content)
        return Intent(
            side=Side(str(data["side"]).upper()),
            tier=int(data["tier"]),
            reason_code=str(data.get("reason_code", "R6")).upper(),
            confidence=float(data.get("confidence", 0.5)),
            pair=view.pair,
            note=str(data.get("note", ""))[:120],
        )


def make_engine(kind: str | None = None) -> DecisionEngine:
    kind = (kind or os.getenv("DECISION_ENGINE") or "rules").strip().lower()
    return LlmEngine() if kind == "llm" else RulesEngine()
