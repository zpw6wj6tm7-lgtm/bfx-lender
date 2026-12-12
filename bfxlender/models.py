"""Plain data types shared by the API client, the strategy and the engine.

Rates are Bitfinex daily rates as decimals (0.0002 = 0.02% per day). Amounts are Decimal.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

DAYS_PER_YEAR = Decimal(365)
HUNDRED = Decimal(100)


def apr_percent(daily_rate: Decimal) -> Decimal:
    """Daily decimal rate -> simple annual percentage (0.0002 -> 7.3)."""
    return daily_rate * DAYS_PER_YEAR * HUNDRED


def daily_rate(apr: Decimal) -> Decimal:
    """Simple annual percentage -> daily decimal rate (7.3 -> 0.0002)."""
    return apr / HUNDRED / DAYS_PER_YEAR


@dataclass(frozen=True)
class Wallet:
    currency: str
    balance: Decimal
    available: Decimal | None  # None when the exchange did not calculate it


@dataclass(frozen=True)
class Offer:
    id: int
    symbol: str
    amount: Decimal  # what is still on the book
    rate: Decimal  # for FRR offers: the offset over the FRR
    period: int
    type: str
    created_ms: int

    @property
    def is_frr(self) -> bool:
        return self.type.upper().startswith("FRR")


@dataclass(frozen=True)
class Loan:
    """Funding that is lent out right now (a 'credit' is used in a position, a 'loan' is not)."""

    id: int
    symbol: str
    amount: Decimal
    rate: Decimal
    period: int
    opened_ms: int
    rate_type: str
    kind: str
    last_payout_ms: int = 0  # when Bitfinex last settled interest on it; 0 when it has not said

    @property
    def expires_ms(self) -> int:
        return self.opened_ms + self.period * 86_400_000


@dataclass(frozen=True)
class BookLevel:
    rate: Decimal
    period: int
    count: int
    amount: Decimal  # always positive here; side is told by which list it is in


@dataclass(frozen=True)
class Trade:
    id: int
    mts: int
    amount: Decimal  # negative: a resting offer was taken; positive: a resting bid was hit
    rate: Decimal
    period: int


@dataclass(frozen=True)
class Ticker:
    frr: Decimal | None
    bid: Decimal | None
    ask: Decimal | None
    last: Decimal | None
    volume: Decimal | None
    frr_available: Decimal | None


@dataclass
class Market:
    symbol: str
    ticker: Ticker
    offers: list[BookLevel] = field(default_factory=list)  # lenders, lowest rate first
    bids: list[BookLevel] = field(default_factory=list)  # borrowers, highest rate first
    trades: list[Trade] = field(default_factory=list)  # newest first
    fetched_ms: int = 0


@dataclass(frozen=True)
class LedgerEntry:
    id: int
    currency: str
    wallet: str | None
    mts: int
    amount: Decimal
    balance: Decimal | None
    description: str


@dataclass(frozen=True)
class Plan:
    """One funding offer the strategy wants on the book."""

    type: str  # LIMIT or FRRDELTAVAR
    rate: Decimal  # daily rate; 0 for an FRR offer
    period: int
    amount: Decimal
    tier: str  # short | term | frr
