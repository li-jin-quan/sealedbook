"""Deterministic guardrails.

The model proposes, this module disposes. Every rule below runs *after* the
model has finished and is plain Python, so no prompt can argue its way past
them. The model never learns the thresholds; it only sees the verdict.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass

from .contracts import Intent, Outcome, Verdict


@dataclass(frozen=True, slots=True)
class Limits:
    """Risk envelope. Lives in the private layer, never in a prompt."""

    max_single_usd: float = 40.0     # hard ceiling for one trade
    max_daily_usd: float = 120.0     # rolling calendar-day ceiling
    max_trades_per_hour: int = 6
    cooldown_seconds: int = 30
    max_slippage_bps: int = 150
    hold_above_usd: float = 20.0     # above this, a human must approve
    allowed_pairs: tuple[str, ...] = ("HBAR/sUSD",)


class Guardrails:
    def __init__(self, limits: Limits | None = None) -> None:
        self.limits = limits or Limits()
        self._sessions: dict[str, float] = {}   # day-key -> notional traded
        self._recent: deque[float] = deque()    # settle timestamps
        self._last_settle: float | None = None

    # ---------------------------------------------------------------- checks
    def check(
        self,
        intent: Intent,
        notional_usd: float,
        slippage_bps: int,
        now: float | None = None,
    ) -> Verdict:
        """Pure judgement: never mutates state. Call `settle()` after a fill."""
        ts = time.time() if now is None else now
        lim = self.limits

        if intent.pair not in lim.allowed_pairs:
            return Verdict(Outcome.REJECT, "PAIR_NOT_ALLOWED", f"{intent.pair} is not on the allow-list")

        if not (notional_usd > 0) or notional_usd != notional_usd:  # NaN-safe
            return Verdict(Outcome.REJECT, "NOTIONAL_INVALID", "resolved notional is not a positive number")

        if slippage_bps > lim.max_slippage_bps:
            return Verdict(
                Outcome.REJECT, "SLIPPAGE_EXCEEDED",
                f"quoted slippage {slippage_bps}bps over the {lim.max_slippage_bps}bps cap",
            )

        if self._last_settle is not None and ts - self._last_settle < lim.cooldown_seconds:
            left = int(lim.cooldown_seconds - (ts - self._last_settle)) + 1
            return Verdict(Outcome.REJECT, "COOLDOWN", f"cooling down, {left}s left")

        traded = self._sessions.get(self._day_key(ts), 0.0)
        if traded + notional_usd > lim.max_daily_usd:
            return Verdict(
                Outcome.REJECT, "DAILY_CAP",
                f"daily budget would be exceeded ({traded:.0f} + {notional_usd:.0f} > {lim.max_daily_usd:.0f})",
            )

        if notional_usd > lim.max_single_usd:
            return Verdict(
                Outcome.REJECT, "SINGLE_CAP",
                f"single trade {notional_usd:.0f} over the {lim.max_single_usd:.0f} ceiling",
            )

        self._prune(ts)
        if len(self._recent) >= lim.max_trades_per_hour:
            return Verdict(Outcome.REJECT, "RATE_LIMIT", f"{lim.max_trades_per_hour}/hour reached")

        if notional_usd > lim.hold_above_usd:
            return Verdict(
                Outcome.HOLD, "HUMAN_APPROVAL",
                f"size {notional_usd:.0f} over the {lim.hold_above_usd:.0f} auto-approve line",
            )

        return Verdict(Outcome.PASS, "OK", "cleared all guardrails")

    # ---------------------------------------------------------------- state
    def settle(self, notional_usd: float, now: float | None = None) -> None:
        """Record a completed fill. Only called after the chain confirms."""
        ts = time.time() if now is None else now
        key = self._day_key(ts)
        self._sessions[key] = self._sessions.get(key, 0.0) + notional_usd
        self._recent.append(ts)
        self._last_settle = ts
        self._prune(ts)

    def snapshot(self, now: float | None = None) -> dict:
        ts = time.time() if now is None else now
        self._prune(ts)
        return {
            "traded_today_usd": round(self._sessions.get(self._day_key(ts), 0.0), 2),
            "daily_budget_usd": self.limits.max_daily_usd,
            "trades_last_hour": len(self._recent),
            "trades_per_hour_cap": self.limits.max_trades_per_hour,
            "cooldown_left_s": (
                max(0, int(self.limits.cooldown_seconds - (ts - self._last_settle)))
                if self._last_settle is not None else 0
            ),
        }

    # ---------------------------------------------------------------- helpers
    def _prune(self, now: float) -> None:
        horizon = now - 3600
        while self._recent and self._recent[0] < horizon:
            self._recent.popleft()
        stale = [k for k in self._sessions if k < self._day_key(now - 86400 * 2)]
        for k in stale:
            self._sessions.pop(k, None)

    @staticmethod
    def _day_key(ts: float) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(ts))
