"""Where to place funding offers. Pure functions: market data and settings in, offers out.

Two modes, both priced from what borrowers actually paid in the last few hours and from how
much the bot has to lend (the more there is to place, the less it can ask):

* fast        - always 2-day offers, priced so the whole balance should be lent within an hour
                or two: no dearer than what at least half of the recent short borrowing paid, and
                no deeper in the offer book than an hour of recent demand reaches.
* high_yield  - offers for the longest period the settings allow, priced at the highest rates at
                which the bot's own funds could recently have been lent several times over, in
                separate waves of borrowing. Pays more than fast and takes longer to fill.

Both place a small ladder of fixed-rate (LIMIT) offers between a low and a high anchor rate, and
both cascade: an offer nobody takes steps down towards the cheapest rung until it is filled.

Beside either mode there can be a tail: a share of the funds kept on offer for the longest period at
rates far above the market, which only a squeeze reaches (a few hours in which borrowers buy up the
whole book). Tail offers never step down; they wait.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal

from .api import AMOUNT_STEP, MAX_PERIOD, MIN_PERIOD, RATE_STEP
from .config import BotSettings
from .models import BookLevel, Market, Offer, Plan, Trade, apr_percent, daily_rate

SHORT_MAX_PERIOD = 7  # trades up to this many days count as the short market
MIN_TRADES = 20
FLOW_WINDOW_MS = 60 * 60 * 1000
DEPTH_FLOOR = Decimal(5_000)
DEPTH_FALLBACK = Decimal(50_000)
FRONT_MINUTES = Decimal(2)  # "the front of the book": what two minutes of recent demand reaches
SANITY_MIN_RATE = Decimal("0.000001")  # 0.0365% a year; below this the data is not believable
MIN_LOOKBACK_HOURS = Decimal("0.25")

# fast: rates at which enough short funding traded per hour to absorb the bot's funds in this long ...
FAST_LOW_HOURS = Decimal(1)  # cheapest rung
FAST_TOP_HOURS = Decimal(2)  # dearest rung
FAST_LOW_SHARE = Decimal("0.5")  # ... but never dearer than the median of what short borrowers paid
FAST_TOP_SHARE = Decimal("0.25")  # and the upper quartile for the dearest rung, however small the balance,
FAST_BOOK_MINUTES = Decimal(60)  # nor deeper in the offer book than this much recent demand reaches
FAST_FALLBACK_DEPTH = 4  # without trade data the dearest rung sits this many times deeper than the front
FAST_TOLERANCE = Decimal("0.05")
FAST_CASCADE_MINUTES = 10
FAST_CASCADE_KEEP = Decimal("0.5")

# high_yield: the dearest rate at which the bot's funds could recently have been lent this many times
# over, to borrowers that an offer of this length could have served. Borrowing arrives in short waves
# (on Bitfinex mostly three half-minute batches an hour) that buy up the book from the cheapest offer.
# One wave can lend a given sum only once, and what it pays at its very top is the first funding to be
# handed back, so no single window of time counts for more than once the funds: a rate has to come
# round again to count again.
HIGH_LOW_MULTIPLE = Decimal(4)  # cheapest rung: the funds could have been lent 4 times at or above it
HIGH_TOP_MULTIPLE = Decimal(2)  # dearest rung: twice, so never where one lone wave reached
HIGH_SHARE = Decimal("0.02")  # "the funds" are never taken as less than this share of all eligible volume,
# so a handful of odd trades cannot set the price for a small balance
HIGH_WAVE_MS = 5 * 60_000  # trades this close together are one wave
HIGH_FALLBACK_SPREAD = Decimal("1.15")
HIGH_TOLERANCE = Decimal("0.10")
HIGH_CASCADE_MINUTES = 30
HIGH_CASCADE_KEEP = Decimal("0.7")

CASCADE_SNAP = Decimal("0.005")  # closer than 0.5% to the cheapest rung: go straight to it

# tail: in a squeeze the dear funding is mostly handed back within hours, so what a tail earns is those
# hours at a very high rate. A long period costs nothing then and keeps the rate if the borrower stays.
TAIL_PERIOD = MAX_PERIOD
TAIL_RUNGS = 4  # one layout of the tail
TAIL_OFFERS = 8  # more tail offers than this (after several top-ups) are gathered into one layout again
TAIL_REFILL = Decimal("0.10")  # this share of the tail target is "enough to matter": see the engine


@dataclass(frozen=True)
class Anchors:
    low: Decimal | None  # cheapest rung; None when there is nothing to price from
    high: Decimal | None  # dearest rung
    period: int
    basis: str  # what the band was derived from, shown on the dashboard
    short_median: Decimal | None
    frr: Decimal | None
    flow_per_min: Decimal | None
    floor: Decimal  # the settings' minimum APR as a daily rate
    tolerance: Decimal
    cascade_minutes: int  # an unfilled offer steps down this often
    cascade_keep: Decimal  # and keeps this share of its distance above the cheapest rung each time
    notes: tuple[str, ...] = ()
    ceiling: Decimal | None = None  # the settings' maximum APR as a rate that can be placed; None when there is none


@dataclass(frozen=True)
class Verdict:
    """Why an open offer should come off the book, and the rate it comes back at when it is only stepping down."""

    reason: str
    new_rate: Decimal | None = None


def weighted_quantile(trades: list[Trade], q: Decimal) -> Decimal:
    """Volume-weighted quantile of trade rates."""
    pairs = sorted((t.rate, abs(t.amount)) for t in trades)
    total = sum(w for _, w in pairs)
    acc = Decimal(0)
    for rate, weight in pairs:
        acc += weight
        if acc >= q * total:
            return rate
    return pairs[-1][0]


def rate_for_volume(trades: list[Trade], volume: Decimal) -> Decimal:
    """The highest rate such that at least `volume` traded at or above it (the lowest traded rate if less ever traded)."""
    cumulative = Decimal(0)
    for t in sorted(trades, key=lambda t: t.rate, reverse=True):
        cumulative += abs(t.amount)
        if cumulative >= volume:
            return t.rate
    return min(t.rate for t in trades)


def rate_for_repeats(trades: list[Trade], once: Decimal, times: Decimal, window_ms: int = HIGH_WAVE_MS) -> Decimal:
    """The highest rate at which `once` could have been lent `times` times over.

    At least `once * times` traded at or above it, counting no more than `once` from any one window of
    time: however much a wave of borrowing takes, it can lend the same money only once. (The lowest
    traded rate if there never was that much.)
    """
    if once <= 0:
        return max(t.rate for t in trades)
    target = once * times
    counted: dict[int, Decimal] = {}
    cumulative = Decimal(0)
    for t in sorted(trades, key=lambda t: t.rate, reverse=True):
        window = t.mts // window_ms
        room = once - counted.get(window, Decimal(0))
        if room <= 0:
            continue
        part = min(abs(t.amount), room)
        counted[window] = counted.get(window, Decimal(0)) + part
        cumulative += part
        if cumulative >= target:
            return t.rate
    return min(t.rate for t in trades)


def rate_at_depth(offers: list[BookLevel], depth: Decimal) -> Decimal | None:
    """Rate of the offer level where the cumulative amount reaches `depth` (the deepest known level if it never does)."""
    if not offers:
        return None
    cumulative = Decimal(0)
    for level in offers:
        cumulative += level.amount
        if cumulative >= depth:
            return level.rate
    return offers[-1].rate


def _ahead(rate: Decimal | None) -> Decimal | None:
    """One tick below a rate: ahead of every offer already resting at it."""
    return rate - RATE_STEP if rate is not None and rate > RATE_STEP else rate


def _placeable(rate: Decimal, floor: Decimal) -> Decimal:
    """`rate` as a tick the exchange accepts, never below `floor`.

    Rounded to the nearest tick, an offer "at the minimum" can land a hair under it and be taken off
    again as too cheap on the next cycle, for ever.
    """
    tick = rate.quantize(RATE_STEP)
    return tick if tick >= floor else floor.quantize(RATE_STEP, rounding=ROUND_CEILING)


def tail_band(s: BotSettings) -> tuple[Decimal, Decimal] | None:
    """(lowest, highest) rate of the tail, as ticks; None when the tail is off.

    An offer or a loan at or above the lowest rate is part of the tail: ordinary offers stay below it.
    """
    if s.tail_share <= 0:
        return None
    low = daily_rate(s.tail_min_apr).quantize(RATE_STEP, rounding=ROUND_CEILING)
    return low, max(low, daily_rate(s.tail_max_apr).quantize(RATE_STEP, rounding=ROUND_FLOOR))


def plan_tail(amount: Decimal, s: BotSettings) -> list[Plan]:
    """The tail offers for `amount`: up to TAIL_RUNGS equal parts, spread evenly (as ratios) from the lowest to the highest tail rate."""
    band = tail_band(s)
    if band is None or amount < s.min_offer:
        return []
    low, high = band
    count = max(1, min(TAIL_RUNGS, int(amount // s.min_offer)))
    chunk = (amount / count).quantize(AMOUNT_STEP, rounding=ROUND_DOWN)
    merged: dict[Decimal, Decimal] = {}
    for i in range(count):
        rate = low if count == 1 or high <= low else low * (high / low) ** (Decimal(i) / Decimal(count - 1))
        rate = min(max(rate.quantize(RATE_STEP), low), high)
        part = chunk if i < count - 1 else amount - chunk * (count - 1)
        merged[rate] = merged.get(rate, Decimal(0)) + part
    plans = [Plan("LIMIT", rate, TAIL_PERIOD, value.quantize(AMOUNT_STEP, rounding=ROUND_DOWN), "tail") for rate, value in sorted(merged.items())]
    return [p for p in plans if p.amount >= s.min_offer]


def tail_verdict(offer: Offer, s: BotSettings) -> Verdict | None:
    """None when an open offer at a tail rate may stay. Tail offers are never repriced with the market: they wait."""
    band = tail_band(s)
    if band is None:
        return None
    if offer.period != TAIL_PERIOD:
        return Verdict(f"尾單天數不是 {TAIL_PERIOD} 天")
    if offer.rate > band[1] + RATE_STEP:
        return Verdict("高於尾單最高年化")
    return None


def compute_anchors(market: Market, s: BotSettings, now_ms: int, funds: Decimal | None = None) -> Anchors:
    """Price band for this bot. `funds` is everything the bot has to place (idle plus already offered)."""
    notes: list[str] = []
    taken = [t for t in market.trades if t.amount < 0 and t.rate > 0]  # resting offers that borrowers took
    short = [t for t in taken if t.period <= SHORT_MAX_PERIOD]
    size = funds if funds is not None and funds > 0 else Decimal(0)

    flow = short_median = None
    if len(short) >= MIN_TRADES:
        short_median = weighted_quantile(short, Decimal("0.5"))
        window_start = now_ms - FLOW_WINDOW_MS
        recent = [t for t in short if t.mts >= window_start]
        span_ms = now_ms - max(window_start, min(t.mts for t in short))
        if recent and span_ms >= 60_000:
            flow = sum((-t.amount for t in recent), Decimal(0)) / (Decimal(span_ms) / Decimal(60_000))
    else:
        notes.append("短天期成交資料不足，改用預設深度")

    def book_rate(minutes: Decimal, fallback: Decimal) -> Decimal | None:
        """The offer-book rate that this many minutes of recent short demand would reach."""
        return rate_at_depth(market.offers, max(flow * minutes, DEPTH_FLOOR) if flow is not None else fallback)

    front = _ahead(book_rate(FRONT_MINUTES, DEPTH_FALLBACK))
    if front is None:
        notes.append("掛單簿沒有資料")

    low = high = None
    if s.mode == "fast":
        period, tolerance, cascade, keep = MIN_PERIOD, FAST_TOLERANCE, FAST_CASCADE_MINUTES, FAST_CASCADE_KEEP
        basis = "掛單簿沒有資料，這一輪不掛單"
        reach = book_rate(FAST_BOOK_MINUTES, DEPTH_FALLBACK * FAST_FALLBACK_DEPTH)  # None without a book: no offers then
        if reach is not None and len(short) >= MIN_TRADES:
            total = sum((-t.amount for t in short), Decimal(0))
            hours = max(MIN_LOOKBACK_HOURS, Decimal(now_ms - min(t.mts for t in short)) / Decimal(3_600_000))
            low = min(rate_for_volume(short, max(size * hours / FAST_LOW_HOURS, total * FAST_LOW_SHARE)), reach)
            high = rate_for_volume(short, max(size * hours / FAST_TOP_HOURS, total * FAST_TOP_SHARE))
            low, high = _ahead(low), _ahead(high)
            basis = f"近 {max(1, round(hours))} 小時短天期成交中，約 {FAST_LOW_HOURS} 到 {FAST_TOP_HOURS} 小時借得完的利率；不超過掛單簿上一小時借款量會吃到的位置"
        elif reach is not None:
            low, high = front, reach
            basis = "成交資料不足，改依掛單簿深度"
        if low is not None and high is not None:
            high = max(high, low)
    else:
        period, tolerance, cascade, keep = s.max_period_days, HIGH_TOLERANCE, HIGH_CASCADE_MINUTES, HIGH_CASCADE_KEEP
        eligible = [t for t in taken if t.period <= period]  # borrowers an offer of this length could have served
        if len(eligible) >= MIN_TRADES:
            total = sum((-t.amount for t in eligible), Decimal(0))
            once = max(size, total * HIGH_SHARE)
            low = rate_for_repeats(eligible, once, HIGH_LOW_MULTIPLE)
            high = rate_for_repeats(eligible, once, HIGH_TOP_MULTIPLE)
            hours = max(1, round((now_ms - min(t.mts for t in eligible)) / 3_600_000))
            basis = f"近 {hours} 小時、{period} 天期以內的成交中，夠把你的資金借出 {HIGH_LOW_MULTIPLE} 次到 {HIGH_TOP_MULTIPLE} 次的利率（同一波借款最多算一次）"
        else:
            references = [x for x in (market.ticker.frr, front) if x is not None and x > 0]
            basis = "成交資料不足，改以 FRR 為基準"
            if references:
                low = max(references)
                high = low * HIGH_FALLBACK_SPREAD
        if low is not None and high is not None:
            if front is not None:
                low = max(low, front)  # never cheaper than what a 2-day offer gets right now
            high = max(high, low)

    floor = daily_rate(s.min_apr)
    ceiling = None
    if s.max_apr > 0:
        # A tick at or below the maximum, but never under the minimum: the minimum wins when they meet.
        ceiling = max(daily_rate(s.max_apr).quantize(RATE_STEP, rounding=ROUND_FLOOR), _placeable(floor, floor))
        if low is not None and high is not None:
            if max(high, floor) > ceiling:
                notes.append(f"行情區間最高到 {apr_percent(max(high, floor)):.2f}%，已壓在你設的最高年化 {s.max_apr.normalize():f}%")
            low, high = min(low, ceiling), min(high, ceiling)
    tail = tail_band(s)
    if tail is not None and (ceiling is None or ceiling >= tail[0]):
        # Ordinary offers stop one tick under the tail: from its lowest rate up, an offer counts as tail.
        ceiling = tail[0] - RATE_STEP
        if low is not None and high is not None:
            if max(high, floor) > ceiling:
                notes.append(f"行情區間最高到 {apr_percent(max(high, floor)):.2f}%，一般掛單壓在尾單最低年化 {s.tail_min_apr.normalize():f}% 以下")
            low, high = min(low, ceiling), min(high, ceiling)

    return Anchors(
        low=low,
        high=high,
        period=period,
        basis=basis,
        short_median=short_median,
        frr=market.ticker.frr,
        flow_per_min=flow,
        floor=floor,
        tolerance=tolerance,
        cascade_minutes=cascade,
        cascade_keep=keep,
        notes=tuple(notes),
        ceiling=ceiling,
    )


def plan_offers(amount: Decimal, anchors: Anchors, s: BotSettings, slots: int | None = None) -> list[Plan]:
    """Offers to place for `amount` of idle funds, using at most `slots` offers."""
    slots = s.max_offers if slots is None else slots
    if amount < s.min_offer or slots <= 0 or anchors.low is None or anchors.high is None:
        return []
    count = max(1, min(slots, int(amount // s.min_offer)))
    low, high = anchors.low, max(anchors.high, anchors.low)
    chunk = (amount / count).quantize(AMOUNT_STEP, rounding=ROUND_DOWN)
    merged: dict[Decimal, Decimal] = {}
    for i in range(count):
        rate = low if count == 1 or high <= low else low * (high / low) ** (Decimal(i) / Decimal(count - 1))
        rate = _placeable(max(rate, anchors.floor), anchors.floor)
        if anchors.ceiling is not None:
            rate = min(rate, anchors.ceiling)
        part = chunk if i < count - 1 else amount - chunk * (count - 1)
        merged[rate] = merged.get(rate, Decimal(0)) + part
    plans = [Plan("LIMIT", rate, anchors.period, value.quantize(AMOUNT_STEP, rounding=ROUND_DOWN), s.mode) for rate, value in sorted(merged.items())]
    return [p for p in plans if p.amount >= s.min_offer and p.rate >= SANITY_MIN_RATE]


def offer_verdict(offer: Offer, anchors: Anchors, s: BotSettings, now_ms: int) -> Verdict | None:
    """None when an open offer still fits the current market and settings."""
    if offer.is_frr:
        return Verdict("FRR 掛單不屬於目前模式")
    if offer.rate < anchors.floor:
        return Verdict("低於最低年化")
    if offer.period != anchors.period:
        return Verdict("天數不符合目前設定")
    if anchors.low is None or anchors.high is None:
        return None  # nothing to judge against this round: leave it alone
    # One tick of slack: the ceiling is a tick at or under the maximum, except that it never goes under the
    # minimum. Moving the minimum can therefore shift it by a tick, and that is no reason to re-queue an offer.
    if anchors.ceiling is not None and offer.rate > anchors.ceiling + RATE_STEP:
        return Verdict("高於你設的最高年化")
    low = max(anchors.low, anchors.floor)
    high = max(anchors.high, low)
    if offer.rate < low * (1 - anchors.tolerance):
        return Verdict("利率低於目前市場，重新掛高")
    if offer.rate > high * (1 + anchors.tolerance):
        return Verdict("利率高於目前區間")
    age_minutes = (now_ms - offer.created_ms) / 60_000 if offer.created_ms else 0
    # Cascade. Only whole offers step down: a remainder too small to offer again is better left to fill.
    if age_minutes >= anchors.cascade_minutes and offer.amount >= s.min_offer and offer.rate > low * (1 + CASCADE_SNAP):
        stepped = low + (offer.rate - low) * anchors.cascade_keep
        if stepped <= low * (1 + CASCADE_SNAP):
            stepped = low
        stepped = _placeable(stepped, anchors.floor)
        if stepped < offer.rate:
            return Verdict(f"階梯降價：年化 {apr_percent(offer.rate):.2f}% → {apr_percent(stepped):.2f}%", stepped)
    return None
