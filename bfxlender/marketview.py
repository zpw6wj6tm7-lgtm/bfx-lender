"""A plain summary of what borrowers recently paid, for the dashboard. No pricing decisions are made here."""
from __future__ import annotations

import math
from decimal import Decimal
from typing import Any, Callable, Iterable, Iterator

from .config import BotSettings
from .models import Market, Trade, apr_percent, daily_rate
from .strategy import weighted_quantile

BUCKETS = (("2 天", 2, 2), ("3 到 7 天", 3, 7), ("8 到 30 天", 8, 30), ("31 到 120 天", 31, 120))
HOUR_MS = 3_600_000
HOURS_SHOWN = 8
HISTORY_HOURS = 72
HISTORY_PAGE = 10_000
HISTORY_MAX_PAGES = 8
HISTORY_PAUSE_SECONDS = 4.5  # the public trades endpoint allows 15 requests a minute
LEVEL_ROWS = 10  # whole-percent rows in the comparison table (the bot's own rates are added to them)
BURST_GAP_MS = 30 * 60_000  # trades closer together than this are one wave of borrowing
BURSTS_SHOWN = 6
SAME_APR = 0.005  # two thresholds this close show as the same percentage: one row
YEAR = 36500.0  # daily decimal rate -> simple annual percentage


def _apr(rate: Decimal) -> float:
    return float(apr_percent(rate))


def _stats(trades: list[Trade]) -> dict[str, Any]:
    latest = max(trades, key=lambda t: t.mts)
    return {
        "trades": len(trades),
        "volume": sum((-t.amount for t in trades), Decimal(0)),
        "min_apr": _apr(min(t.rate for t in trades)),
        "low_apr": _apr(weighted_quantile(trades, Decimal("0.1"))),
        "median_apr": _apr(weighted_quantile(trades, Decimal("0.5"))),
        "high_apr": _apr(weighted_quantile(trades, Decimal("0.9"))),
        "last_apr": _apr(latest.rate),
        "last_ms": latest.mts,
    }


def summarize(market: Market, s: BotSettings, period: int, now_ms: int) -> dict[str, Any]:
    """Recent executed lending rates by loan length, and how the bot's minimum APR compares.

    `period` is the length of the offers the bot places: `mine` covers the borrowing such an
    offer could have served (loans of that length or shorter).
    """
    taken = [t for t in market.trades if t.amount < 0 and t.rate > 0]  # resting offers that borrowers took
    if not taken:
        return {}
    out: dict[str, Any] = {
        "hours": round((now_ms - min(t.mts for t in taken)) / HOUR_MS, 1),
        "period": period,
        "floor_apr": float(s.min_apr),
        "rows": [],
    }
    for label, low, high in BUCKETS:
        chosen = [t for t in taken if low <= t.period <= high]
        out["rows"].append({"label": label, "serves": low <= period, **(_stats(chosen) if chosen else {"trades": 0})})
    mine = [t for t in taken if t.period <= period]
    if mine:
        summary = _stats(mine)
        if s.min_apr > 0:
            floor = daily_rate(s.min_apr)
            above = sum((-t.amount for t in mine if t.rate >= floor), Decimal(0))
            summary["share_above_floor"] = float(above / summary["volume"])
        by_hour: dict[int, list[Trade]] = {}
        for t in mine:
            by_hour.setdefault(t.mts // HOUR_MS, []).append(t)
        summary["hourly"] = [
            {"ts": hour * HOUR_MS, "median_apr": _apr(weighted_quantile(ts, Decimal("0.5"))), "low_apr": _apr(weighted_quantile(ts, Decimal("0.1"))), "volume": sum((-t.amount for t in ts), Decimal(0))}
            for hour, ts in sorted(by_hour.items())[-HOURS_SHOWN:]
        ]
        out["mine"] = summary
    return out


# ---- three days of trades: how much borrowing reaches a given rate -----------------------------


def history_pages(client: Any, symbol: str, now_ms: int, sleep: Callable[[float], Any], hours: int = HISTORY_HOURS) -> Iterator[list[Trade]]:
    """Up to three days of public trades, one page at a time, newest first. Slow: it runs outside the lending cycle.

    `sleep` may return a true value to say "stop was asked" (as `threading.Event.wait` does): the fetch then ends early.
    """
    start = now_ms - hours * HOUR_MS
    seen: set[int] = set()
    end = now_ms
    for page_no in range(HISTORY_MAX_PAGES):
        if page_no and sleep(HISTORY_PAUSE_SECONDS):
            return
        page = client.trades(symbol, HISTORY_PAGE, end_ms=end)
        fresh = [t for t in page if t.id not in seen]
        if not fresh:
            return
        seen.update(t.id for t in fresh)
        yield [t for t in fresh if t.mts >= start]
        oldest = min(t.mts for t in fresh)
        if oldest < start or len(page) < HISTORY_PAGE:
            return
        end = oldest - 1


def fetch_history(client: Any, symbol: str, now_ms: int, sleep: Callable[[float], Any], hours: int = HISTORY_HOURS) -> list[Trade]:
    return [t for page in history_pages(client, symbol, now_ms, sleep, hours) for t in page]


def merge_history(book: dict[int, Trade], trades: Iterable[Trade], now_ms: int, hours: int = HISTORY_HOURS) -> None:
    """Add trades to the rolling window (by trade id) and drop what has left it."""
    start = now_ms - hours * HOUR_MS
    for t in trades:
        if t.mts >= start:
            book[t.id] = t
    for key in [k for k, t in book.items() if t.mts < start]:
        del book[key]


Row = tuple[int, float, float, int]  # time, amount lent, daily rate, days


def _thresholds(rows: list[Row], total: float, min_apr: Decimal, offer_rates: Iterable[Decimal]) -> list[tuple[float, list[str]]]:
    """The rates to compare: whole percents across where the volume traded, plus the bot's minimum and its offers."""
    by_rate = sorted(rows, key=lambda r: r[2])

    def quantile(q: float) -> float:
        seen = 0.0
        for _, amount, rate, _ in by_rate:
            seen += amount
            if seen >= total * q:
                return rate
        return by_rate[-1][2]

    marks: list[tuple[float, str]] = []
    if min_apr > 0:
        marks.append((float(daily_rate(min_apr)), "floor"))
    live = sorted({float(r) for r in offer_rates if r > 0})
    marks += [(r, "offer") for r in ({live[0], live[-1]} if live else ())]
    low = max(1, math.floor(min([quantile(0.02)] + [r for r, _ in marks]) * YEAR + 1e-9))
    high = max(low, math.ceil(max([quantile(0.995)] + [r for r, _ in marks]) * YEAR - 1e-9))
    step = max(1, math.ceil((high - low + 1) / LEVEL_ROWS))
    levels: list[tuple[float, list[str]]] = [(apr / YEAR, []) for apr in range(low, high + 1, step)]
    for rate, tag in sorted(marks):
        same = next((i for i, (r, _) in enumerate(levels) if abs(r - rate) * YEAR < SAME_APR), None)
        if same is None:
            levels.append((rate, [tag]))
        else:
            levels[same] = (min(levels[same][0], rate), levels[same][1] + [tag])  # the lower one, so trades exactly at either count
    return sorted(levels, key=lambda x: x[0])


def _level(rate: float, marks: list[str], rows: list[Row], first_hour: int, buckets: int, now_ms: int, total: float, own: float) -> dict[str, Any]:
    """Everything the dashboard shows about lending that traded at `rate` or above."""
    hot = [r for r in rows if r[2] >= rate]
    volumes = [0.0] * buckets
    counts = [0] * buckets
    last_6h = last_24h = 0.0
    bursts: list[dict[str, Any]] = []
    for mts, amount, traded_at, _ in hot:
        index = mts // HOUR_MS - first_hour
        if 0 <= index < buckets:
            volumes[index] += amount
            counts[index] += 1
        age = now_ms - mts
        if age <= 6 * HOUR_MS:
            last_6h += amount
        if age <= 24 * HOUR_MS:
            last_24h += amount
        if bursts and mts - bursts[-1]["end_ms"] <= BURST_GAP_MS:
            b = bursts[-1]
            b["end_ms"], b["volume"], b["trades"] = mts, b["volume"] + amount, b["trades"] + 1
            b["largest"], b["min_rate"], b["max_rate"] = max(b["largest"], amount), min(b["min_rate"], traded_at), max(b["max_rate"], traded_at)
        else:
            bursts.append({"start_ms": mts, "end_ms": mts, "volume": amount, "trades": 1, "largest": amount, "min_rate": traded_at, "max_rate": traded_at})
    sizes = sorted(r[1] for r in hot)
    volume = sum(sizes)
    gap = run = 0
    for count in counts:
        run = 0 if count else run + 1
        gap = max(gap, run)
    last = hot[-1] if hot else None
    return {
        "apr": round(rate * YEAR, 4),
        "marks": marks,
        "volume": round(volume, 2),
        "trades": len(hot),
        "share": volume / total if total else 0.0,
        "volume_6h": round(last_6h, 2),
        "volume_24h": round(last_24h, 2),
        "largest": round(sizes[-1], 2) if sizes else 0.0,
        "median_size": round(sizes[len(sizes) // 2], 2) if sizes else 0.0,
        "active_hours": sum(1 for count in counts if count),
        "longest_gap_hours": gap,
        "multiple": volume / own if own > 0 else None,
        "last": None if last is None else {"ms": last[0], "amount": round(last[1], 2), "apr": round(last[2] * YEAR, 4), "period": last[3]},
        "hourly": [round(v, 2) for v in volumes],
        "hourly_trades": counts,
        "bursts_total": len(bursts),
        "bursts": [
            {"start_ms": b["start_ms"], "end_ms": b["end_ms"], "volume": round(b["volume"], 2), "trades": b["trades"], "largest": round(b["largest"], 2),
             "min_apr": round(b["min_rate"] * YEAR, 4), "max_apr": round(b["max_rate"] * YEAR, 4)}
            for b in reversed(bursts[-BURSTS_SHOWN:])  # newest first
        ],
    }


def history_summary(trades: Iterable[Trade], period: int, min_apr: Decimal, now_ms: int, own: Decimal = Decimal(0), offer_rates: Iterable[Decimal] = ()) -> dict[str, Any]:
    """For a set of rates, how much lending actually traded at or above each one over the last days.

    Only the borrowing an offer of `period` days could have served is counted. `own` is what the bot
    still has to lend and `offer_rates` are its open offers: both only add context to the figures.
    Amounts are floats here: this is for reading, never for placing offers.
    """
    rows: list[Row] = sorted((t.mts, float(-t.amount), float(t.rate), t.period) for t in trades if t.amount < 0 and t.rate > 0 and t.period <= period and t.mts <= now_ms)
    if not rows:
        return {}
    first_hour = rows[0][0] // HOUR_MS
    buckets = now_ms // HOUR_MS - first_hour + 1  # clock hours, the first and last ones partial
    total = sum(r[1] for r in rows)
    thresholds = _thresholds(rows, total, min_apr, offer_rates)
    levels = [_level(rate, marks, rows, first_hour, buckets, now_ms, total, float(own)) for rate, marks in thresholds]
    focus = next((i for i, x in enumerate(levels) if "floor" in x["marks"]), None)
    if focus is None:
        focus = next((i for i, x in enumerate(levels) if "offer" in x["marks"]), None)
    if focus is None:  # no rate of the bot's own to look at: start where half of the volume traded
        focus = min(range(len(levels)), key=lambda i: abs(levels[i]["share"] - 0.5))
    return {
        "as_of_ms": now_ms,
        "hours": round((now_ms - rows[0][0]) / HOUR_MS, 1),
        "start_ms": first_hour * HOUR_MS,
        "buckets": buckets,
        "period": period,
        "own": float(own),
        "volume": round(total, 2),
        "trades": len(rows),
        "burst_gap_minutes": BURST_GAP_MS // 60_000,
        "levels": levels,
        "focus": focus,
    }
