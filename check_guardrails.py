"""Guardrail self-check.

Walks one session through every outcome the demo needs to show, so a broken
rule surfaces here instead of on stage. Run:

    .venv/Scripts/python.exe check_guardrails.py
"""
from __future__ import annotations

import sys

from sealedbook import Guardrails, Intent, Outcome, Side

# Tier -> notional lives in the private layer. The model only ever emits a
# tier, so these numbers are never in a prompt.
TIER_NOTIONAL = {1: 8.0, 2: 22.0, 3: 55.0}

failures: list[str] = []


def expect(label: str, got, want, extra: str = "") -> None:
    ok = got == want
    mark = "ok  " if ok else "FAIL"
    print(f"  [{mark}] {label:<34} -> {got}" + (f"   {extra}" if extra else ""))
    if not ok:
        failures.append(f"{label}: expected {want}, got {got}")


def intent(tier: int = 1, pair: str = "SEAL/sUSD", code: str = "R1") -> Intent:
    return Intent(side=Side.BUY, tier=tier, reason_code=code, confidence=0.7, pair=pair)


def main() -> int:
    print("=" * 72)
    print("Guardrail self-check")
    print("=" * 72)

    t0 = 1_800_000_000.0

    # --- 1. happy path -----------------------------------------------------
    g = Guardrails()
    v = g.check(intent(tier=1), TIER_NOTIONAL[1], slippage_bps=40, now=t0)
    expect("tier1 / 8 USD", v.outcome.value, Outcome.PASS.value, v.code)

    # --- 2. human approval band -------------------------------------------
    v = g.check(intent(tier=2), TIER_NOTIONAL[2], slippage_bps=40, now=t0)
    expect("tier2 / 22 USD", v.outcome.value, Outcome.HOLD.value, v.code)

    # --- 3. hard ceiling ---------------------------------------------------
    v = g.check(intent(tier=3), TIER_NOTIONAL[3], slippage_bps=40, now=t0)
    expect("tier3 / 55 USD", v.outcome.value, Outcome.REJECT.value, v.code)

    # --- 4. allow-list -----------------------------------------------------
    v = g.check(intent(pair="WBTC/USDC"), 8.0, slippage_bps=40, now=t0)
    expect("pair not on allow-list", v.outcome.value, Outcome.REJECT.value, v.code)

    # --- 5. slippage -------------------------------------------------------
    v = g.check(intent(), 8.0, slippage_bps=400, now=t0)
    expect("slippage 400bps", v.outcome.value, Outcome.REJECT.value, v.code)

    # --- 6. cooldown after a fill -----------------------------------------
    g = Guardrails()
    g.settle(8.0, now=t0)
    v = g.check(intent(), 8.0, slippage_bps=40, now=t0 + 5)
    expect("5s after a fill", v.outcome.value, Outcome.REJECT.value, v.code)
    v = g.check(intent(), 8.0, slippage_bps=40, now=t0 + 31)
    expect("31s after a fill", v.outcome.value, Outcome.PASS.value, v.code)

    # --- 7. daily budget ---------------------------------------------------
    g = Guardrails()
    for i in range(5):
        g.settle(24.0, now=t0 + i * 60)
    v = g.check(intent(), 22.0, slippage_bps=40, now=t0 + 600)
    expect("daily 120 + 22", v.outcome.value, Outcome.REJECT.value, v.code)

    # --- 8. hourly rate limit ---------------------------------------------
    g = Guardrails()
    for i in range(6):
        g.settle(8.0, now=t0 + i * 40)
    v = g.check(intent(), 8.0, slippage_bps=40, now=t0 + 300)
    expect("6 fills in one hour", v.outcome.value, Outcome.REJECT.value, v.code)

    # --- 9. bucket the model cannot escape --------------------------------
    for bad in ({"tier": 4}, {"tier": 0}, {"reason_code": "R99"}, {"confidence": 1.4}):
        payload = {"side": Side.BUY, "tier": 1, "reason_code": "R1", "confidence": 0.5, **bad}
        try:
            Intent(**payload)
            expect(f"reject illegal intent {bad}", "accepted", "rejected")
        except ValueError:
            expect(f"reject illegal intent {bad}", "rejected", "rejected")

    # --- 10. snapshot ------------------------------------------------------
    g = Guardrails()
    g.settle(8.0, now=t0)
    g.settle(22.0, now=t0 + 40)
    snap = g.snapshot(now=t0 + 45)
    expect("traded today", snap["traded_today_usd"], 30.0)
    expect("hourly count", snap["trades_last_hour"], 2)

    print("-" * 72)
    if failures:
        print(f"{len(failures)} FAILURE(S)")
        for f in failures:
            print("  -", f)
        return 1
    print("all guardrail checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
