"""An in-memory stand-in for the exchange, with the same methods the engine calls on the real client."""
from __future__ import annotations

from decimal import Decimal

from bfxlender.api import BitfinexError
from bfxlender.models import BookLevel, LedgerEntry, Loan, Market, Offer, Ticker, Trade, Wallet

NOW_MS = 1_800_000_000_000
D = Decimal


def rate(apr: str | float) -> Decimal:
    """APR percent -> daily rate, for readable tests."""
    return D(str(apr)) / D(100) / D(365)


def make_market(front_apr: float = 6.0, step_apr: float = 0.1, levels: int = 60, level_amount: int = 20_000, short_apr: float = 7.0, term: dict[int, float] | None = None, frr_apr: float = 9.0, now_ms: int = NOW_MS, symbol: str = "fUST") -> Market:
    """A book of offers rising from `front_apr`, plus an hour of trades: short ones around `short_apr`, long ones per `term`."""
    offers = [BookLevel(rate=rate(front_apr + i * step_apr), period=2, count=3, amount=D(level_amount)) for i in range(levels)]
    trades = []
    for i in range(120):  # 120 short trades over the last hour, 1,000 each => 2,000 a minute
        spread = (i % 11 - 5) * 0.05
        trades.append(Trade(id=i, mts=now_ms - i * 30_000, amount=D(-1000), rate=rate(short_apr + spread), period=2))
    for period, apr in (term or {}).items():
        for i in range(40):
            spread = (i % 9 - 4) * 0.05
            trades.append(Trade(id=10_000 + period * 100 + i, mts=now_ms - i * 60_000, amount=D(-5000), rate=rate(apr + spread), period=period))
    ticker = Ticker(frr=rate(frr_apr), bid=None, ask=offers[0].rate if offers else None, last=None, volume=None, frr_available=D(0))
    return Market(symbol=symbol, ticker=ticker, offers=offers, bids=[], trades=trades, fetched_ms=now_ms)


class FakeExchange:
    def __init__(self, balance: str = "10000", currency: str = "UST", market: Market | None = None):
        self.currency = currency
        self.balance = D(balance)
        self.open: dict[int, Offer] = {}
        self.loans: list[Loan] = []
        self.market_data = market or make_market()
        self.ledger: list[LedgerEntry] = []
        self.next_id = 1
        self.now_ms = NOW_MS
        self.writes: list[tuple] = []
        self.calls: list[str] = []
        self.report_available = True
        self.available_ignores_offers = False  # an exchange whose 'available' still counts funds on offer
        self.fail_submit_at: int | None = None  # fail the n-th submit (1-based)
        self.fail_reads_with: BitfinexError | None = None
        self.has_credentials = True
        self.perms = {"funding": (True, True), "wallets": (True, False), "history": (True, False), "withdraw": (False, False)}
        self._submits = 0

    # ---- helpers for tests -----------------------------------------------------------------

    def add_offer(self, amount: str, apr: float, period: int = 2, age_min: int = 0, offer_type: str = "LIMIT") -> Offer:
        offer = Offer(id=self.next_id, symbol=f"f{self.currency}", amount=D(amount), rate=rate(apr) if offer_type == "LIMIT" else D(0), period=period, type=offer_type, created_ms=self.now_ms - age_min * 60_000)
        self.open[offer.id] = offer
        self.next_id += 1
        return offer

    def add_loan(self, amount: str, apr: float, period: int = 2) -> None:
        self.loans.append(Loan(id=self.next_id, symbol=f"f{self.currency}", amount=D(amount), rate=rate(apr), period=period, opened_ms=self.now_ms - 3_600_000, rate_type="FIXED", kind="credit"))
        self.next_id += 1

    @property
    def free(self) -> Decimal:
        return self.balance - sum((o.amount for o in self.open.values()), D(0)) - sum((x.amount for x in self.loans), D(0))

    @property
    def reported_available(self) -> Decimal:
        if self.available_ignores_offers:
            return self.balance - sum((x.amount for x in self.loans), D(0))
        return self.free

    def _read(self, name: str) -> None:
        self.calls.append(name)
        if self.fail_reads_with is not None:
            raise self.fail_reads_with

    # ---- the client interface --------------------------------------------------------------

    def permissions(self):
        self._read("permissions")
        return dict(self.perms)

    def funding_wallet(self, currency: str):
        self._read("wallet")
        if currency != self.currency:
            return None
        available = self.reported_available if self.report_available else None
        return Wallet(currency=currency, balance=self.balance, available=available)

    def available_for_offer(self, symbol: str) -> Decimal:
        self._read("avail")
        return self.reported_available

    def offers(self, symbol: str):
        self._read("offers")
        return sorted(self.open.values(), key=lambda o: o.id)

    def lent(self, symbol: str):
        self._read("lent")
        return list(self.loans)

    def market(self, symbol: str):
        self._read("market")
        return self.market_data

    def trades(self, symbol: str, limit: int = 5000, end_ms: int | None = None):
        self._read(f"trades:{end_ms}")
        rows = sorted(self.market_data.trades, key=lambda t: t.mts, reverse=True)
        return [t for t in rows if end_ms is None or t.mts <= end_ms][:limit]

    def interest_ledger(self, currency: str, start_ms: int = 0, limit: int = 2500):
        self._read(f"ledger:{start_ms}")
        return [e for e in self.ledger if e.mts >= start_ms]

    def submit_offer(self, symbol: str, amount: Decimal, rate: Decimal, period: int, offer_type: str = "LIMIT") -> Offer:
        self._submits += 1
        if self.fail_submit_at == self._submits:
            raise BitfinexError("not enough funding balance", code="ERROR")
        if amount > self.free and not self.available_ignores_offers:
            raise BitfinexError("not enough funding balance", code="ERROR")
        offer = Offer(id=self.next_id, symbol=symbol, amount=amount, rate=rate, period=period, type=offer_type, created_ms=self.now_ms)
        self.open[offer.id] = offer
        self.next_id += 1
        self.writes.append(("submit", amount, rate, period, offer_type))
        return offer

    def cancel_offer(self, offer_id: int) -> None:
        if offer_id not in self.open:
            raise BitfinexError("offer not found", code="ERROR")
        del self.open[offer_id]
        self.writes.append(("cancel", offer_id))

    def cancel_all(self, currency: str) -> None:
        self.open.clear()
        self.writes.append(("cancel_all", currency))


class Exchanges:
    """One account with a funding wallet per currency: several single-currency stand-ins behind one client."""

    def __init__(self, *exchanges: FakeExchange):
        self.by_currency = {ex.currency: ex for ex in exchanges}
        for n, ex in enumerate(exchanges):
            ex.next_id = 1 + n * 1_000_000  # offer and loan ids are unique across the account
        self.has_credentials = True

    def _of(self, symbol: str) -> FakeExchange:
        return self.by_currency[symbol[1:]]

    def permissions(self):
        return next(iter(self.by_currency.values())).permissions()

    def funding_wallet(self, currency: str):
        ex = self.by_currency.get(currency)
        return ex.funding_wallet(currency) if ex else None

    def available_for_offer(self, symbol: str) -> Decimal:
        return self._of(symbol).available_for_offer(symbol)

    def offers(self, symbol: str):
        return self._of(symbol).offers(symbol)

    def lent(self, symbol: str):
        return self._of(symbol).lent(symbol)

    def market(self, symbol: str):
        return self._of(symbol).market(symbol)

    def trades(self, symbol: str, limit: int = 5000, end_ms: int | None = None):
        ex = self.by_currency.get(symbol[1:])
        return ex.trades(symbol, limit, end_ms) if ex else []

    def interest_ledger(self, currency: str, start_ms: int = 0, limit: int = 2500):
        ex = self.by_currency.get(currency)
        return ex.interest_ledger(currency, start_ms, limit) if ex else []

    def submit_offer(self, symbol: str, amount: Decimal, rate: Decimal, period: int, offer_type: str = "LIMIT") -> Offer:
        return self._of(symbol).submit_offer(symbol, amount, rate, period, offer_type)

    def cancel_offer(self, offer_id: int) -> None:
        for ex in self.by_currency.values():
            if offer_id in ex.open:
                return ex.cancel_offer(offer_id)
        raise BitfinexError("offer not found", code="ERROR")

    def cancel_all(self, currency: str) -> None:
        self.by_currency[currency].cancel_all(currency)
