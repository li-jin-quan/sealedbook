"""Data contracts.

The model's entire output surface is `Intent`. It never sees balances, cost
basis, or risk thresholds, and it holds no signing key. Anything money-shaped
is resolved by code afterwards — never by the model.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

# Closed vocabulary. The model may only pick a code from this set; it is not
# allowed to invent new ones, which keeps the audit log queryable.
REASON_CODES = {
    "R1": "inventory below target band",
    "R2": "inventory above target band",
    "R3": "volatility in upper decile",
    "R4": "spread widened past comfort",
    "R5": "flow imbalance detected",
    "R6": "rebalance window open",
    "R7": "stop touching this pair",
}


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class Outcome(str, Enum):
    PASS = "PASS"        # policy cleared, executed on-chain
    HOLD = "HOLD"        # above an approval threshold, parked for a human
    REJECT = "REJECT"    # policy violation, refused and recorded
    BLOCKED = "BLOCKED"  # egress gate killed the request before it left the box


@dataclass(frozen=True, slots=True)
class Intent:
    """What the model is allowed to say. Note what is absent: no amount, no
    price, no address, no key. `tier` is a coarse bucket, not a notional."""

    side: Side
    tier: int              # 1..3
    reason_code: str       # key of REASON_CODES
    confidence: float      # 0..1
    pair: str = "SEAL/sUSD"
    note: str = ""         # model's own words; sanitised before storage

    def __post_init__(self) -> None:
        if not isinstance(self.side, Side):
            raise ValueError(f"side must be Side, got {self.side!r}")
        if self.tier not in (1, 2, 3):
            raise ValueError(f"tier must be 1..3, got {self.tier!r}")
        if self.reason_code not in REASON_CODES:
            raise ValueError(f"unknown reason_code {self.reason_code!r}")
        if not 0.0 <= self.confidence <= 1.0:
            raise ValueError(f"confidence must be 0..1, got {self.confidence!r}")


@dataclass(frozen=True, slots=True)
class Verdict:
    """Result of running one intent through the guardrails."""

    outcome: Outcome
    code: str      # stable machine-readable rule id, e.g. "CAP_SINGLE"
    detail: str    # short human sentence, safe to publish on-chain

    @property
    def executed(self) -> bool:
        return self.outcome is Outcome.PASS
