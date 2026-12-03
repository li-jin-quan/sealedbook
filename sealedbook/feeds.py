"""Live market data.

Two independent venues are read on every tick and cross-checked. A single
source is never trusted on its own: if the two disagree by more than
`max_divergence_bps`, the tick is marked untrusted and the agent is expected
to stand down. This is a data-quality gate, not a price oracle — we are not
pretending to be Chainlink.

Set `MARKET_PROXY` (e.g. http://127.0.0.1:10809) when the machine needs a
proxy to reach these endpoints. Unset means direct.
"""
from __future__ import annotations

import os
import statistics
import time
from dataclasses import dataclass, field

import httpx


# Venues that quote their own order book. Aggregators are deliberately not in
# this set: they are a fallback for availability, never a consensus peer.
DIRECT_VENUES = frozenset({"okx", "gateio"})


@dataclass(frozen=True, slots=True)
class Quote:
    venue: str
    mid: float
    bid: float | None
    ask: float | None
    change_24h_pct: float | None
    ts: float

    @property
    def spread_bps(self) -> float | None:
        if self.bid is None or self.ask is None or self.mid <= 0:
            return None
        return (self.ask - self.bid) / self.mid * 10_000


@dataclass(frozen=True, slots=True)
class Snapshot:
    pair: str
    mid: float
    change_24h_pct: float
    spread_bps: float
    divergence_bps: float
    untrusted: bool
    reason: str
    quotes: tuple[Quote, ...] = field(default=())
    ts: float = 0.0


class MarketFeed:
    """Reads a pair from two venues and reconciles them."""

    def __init__(
        self,
        symbol: str = "HBAR-USD",
        proxy: str | None = None,
        timeout: float = 8.0,
        max_divergence_bps: float = 80.0,
    ) -> None:
        self.symbol = symbol
        self.proxy = proxy if proxy is not None else os.getenv("MARKET_PROXY") or None
        self.timeout = timeout
        self.max_divergence_bps = max_divergence_bps
        self._history: list[float] = []
        # Per-venue cache. The dashboard polls every few seconds and free
        # endpoints rate-limit, so each venue is cached on its own: one slow or
        # throttled source must not drag the whole snapshot down with it.
        self._venue_cache: dict[str, tuple[float, Quote]] = {}

    # ------------------------------------------------------------------ public
    def snapshot(self) -> Snapshot:
        quotes = [
            q
            for q in (
                self._venue("okx", self._okx),
                self._venue("gateio", self._gateio),
                self._venue("coingecko", self._coingecko),
            )
            if q is not None
        ]
        if not quotes:
            raise RuntimeError("no market venue reachable")

        # An aggregator lags a live order book. Comparing the two directly
        # manufactures a fake disagreement on a fast move, so the consensus is
        # built from direct exchange feeds and the aggregator only stands in
        # when no exchange answers.
        direct = [q for q in quotes if q.venue in DIRECT_VENUES]
        basis = direct if direct else quotes

        mid = statistics.fmean(q.mid for q in basis)
        spread = max((q.spread_bps or 0.0) for q in basis)
        if len(basis) >= 2:
            lo = min(q.mid for q in basis)
            hi = max(q.mid for q in basis)
            divergence = (hi - lo) / mid * 10_000 if mid else 0.0
        else:
            divergence = 0.0

        changes = [q.change_24h_pct for q in quotes if q.change_24h_pct is not None]

        untrusted = len(basis) < 2 or divergence > self.max_divergence_bps
        reason = ""
        if len(basis) < 2:
            reason = f"only {len(basis)} direct venue reachable"
        elif divergence > self.max_divergence_bps:
            reason = f"venues disagree by {divergence:.0f}bps"

        self._history.append(mid)
        del self._history[:-120]

        return Snapshot(
            pair=self.symbol,
            mid=mid,
            change_24h_pct=statistics.fmean(changes) if changes else 0.0,
            spread_bps=spread,
            divergence_bps=divergence,
            untrusted=untrusted,
            reason=reason,
            quotes=tuple(quotes),
            ts=time.time(),
        )

    def realized_vol_bps(self) -> float:
        """Std-dev of tick-over-tick returns, in bps. Cheap proxy for vol."""
        if len(self._history) < 3:
            return 0.0
        rets = [
            (b - a) / a * 10_000
            for a, b in zip(self._history, self._history[1:])
            if a > 0
        ]
        return statistics.pstdev(rets) if len(rets) >= 2 else 0.0

    # ------------------------------------------------------------------ venues
    def _get(self, url: str, **kwargs) -> dict | None:
        try:
            with httpx.Client(timeout=self.timeout, proxy=self.proxy) as client:
                resp = client.get(url, **kwargs)
                resp.raise_for_status()
                return resp.json()
        except Exception:
            return None

    def _venue(self, name: str, fn, ttl: float = 15.0) -> Quote | None:
        """Serve a venue from cache when it is fresh, otherwise refresh it.
        A failed refresh keeps the last good quote rather than dropping the
        venue, which is what keeps the divergence check meaningful under load."""
        hit = self._venue_cache.get(name)
        now = time.time()
        if hit and now - hit[0] < ttl:
            return hit[1]
        fresh = fn()
        if fresh is not None:
            self._venue_cache[name] = (now, fresh)
            return fresh
        return hit[1] if hit else None

    def _okx(self) -> Quote | None:
        data = self._get("https://www.okx.com/api/v5/market/ticker", params={"instId": "HBAR-USDT"})
        if not data or data.get("code") != "0" or not data.get("data"):
            return None
        row = data["data"][0]
        try:
            last = float(row["last"])
            bid = float(row["bidPx"]) if row.get("bidPx") else None
            ask = float(row["askPx"]) if row.get("askPx") else None
            open24 = float(row["open24h"]) if row.get("open24h") else None
        except (KeyError, TypeError, ValueError):
            return None
        change = (last - open24) / open24 * 100 if open24 else None
        return Quote("okx", last, bid, ask, change, time.time())

    def _gateio(self) -> Quote | None:
        """Gate.io is the second venue because it stays reachable from the
        regions the others refuse or throttle. Bybit and Binance both answer
        451 / a CloudFront country block from the networks this runs on."""
        data = self._get(
            "https://api.gateio.ws/api/v4/spot/tickers",
            params={"currency_pair": "HBAR_USDT"},
        )
        if not data or not isinstance(data, list) or not data:
            return None
        row = data[0]
        try:
            last = float(row["last"])
            bid = float(row["highest_bid"]) if row.get("highest_bid") else None
            ask = float(row["lowest_ask"]) if row.get("lowest_ask") else None
            pct = float(row["change_percentage"]) if row.get("change_percentage") else None
        except (KeyError, TypeError, ValueError):
            return None
        if last <= 0:
            return None
        return Quote("gateio", last, bid, ask, pct, time.time())

    def _coingecko(self) -> Quote | None:
        data = self._get(
            "https://api.coingecko.com/api/v3/simple/price",
            params={
                "ids": "hedera-hashgraph",
                "vs_currencies": "usd",
                "include_24hr_change": "true",
            },
        )
        if not data:
            return None
        row = data.get("hedera-hashgraph") or {}
        price = row.get("usd")
        if not isinstance(price, (int, float)) or price <= 0:
            return None
        return Quote("coingecko", float(price), None, None, row.get("usd_24h_change"), time.time())


if __name__ == "__main__":
    feed = MarketFeed(proxy=os.getenv("MARKET_PROXY") or "http://127.0.0.1:10809")
    snap = feed.snapshot()
    print(f"pair            {snap.pair}")
    print(f"mid             {snap.mid:.6f}")
    print(f"24h change      {snap.change_24h_pct:+.2f}%")
    print(f"spread          {snap.spread_bps:.1f} bps")
    print(f"divergence      {snap.divergence_bps:.1f} bps")
    print(f"untrusted       {snap.untrusted} {snap.reason}")
    for q in snap.quotes:
        print(f"  - {q.venue:<10} {q.mid:.6f}")
