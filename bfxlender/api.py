"""Bitfinex REST v2 client for funding (lending). Standard library only.

Written against the official reference (docs.bitfinex.com): public book/ticker/trades and the
authenticated wallets, funding offers/credits/loans, ledgers and key-permission endpoints.

No affiliate code is ever attached to a request.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
import time
import urllib.error
import urllib.request
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Any, Callable

from .models import BookLevel, LedgerEntry, Loan, Market, Offer, Ticker, Trade, Wallet

PUBLIC_BASE = "https://api-pub.bitfinex.com/v2"
AUTH_BASE = "https://api.bitfinex.com/v2"
USER_AGENT = "bfx-lender/0.1"
TIMEOUT_SECONDS = 20
AMOUNT_STEP = Decimal("0.000001")
RATE_STEP = Decimal("0.00000001")
MIN_PERIOD, MAX_PERIOD = 2, 120
OFFER_TYPES = ("LIMIT", "FRRDELTAVAR")
LEDGER_INTEREST_CATEGORY = 28  # "margin / swap / interest payment"
# The public trades endpoint allows 15 requests a minute. That is taken here as one budget for every
# symbol together (the safe reading): a lender per currency, each asking for its cycle's trades and its
# three-day history, would otherwise pass it between them.
TRADES_SPACING_SECONDS = 4.5
_monotonic = time.monotonic
_SYMBOL = re.compile(r"^f[A-Z0-9]{2,8}$")
_CURRENCY = re.compile(r"^[A-Z0-9]{2,8}$")

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]


class BitfinexError(Exception):
    """The exchange refused a request, or it could not be reached."""

    def __init__(self, message: str, code: Any = None, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status

    @property
    def is_rate_limit(self) -> bool:
        return self.status == 429 or "RATE_LIMIT" in str(self.code).upper() or "ratelimit" in str(self).lower()

    @property
    def is_network(self) -> bool:
        return self.code == "NETWORK"


def _urllib_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise BitfinexError(f"network: {type(e).__name__}: {e}", code="NETWORK") from e


def fmt_amount(amount: Decimal) -> str:
    return format(amount.quantize(AMOUNT_STEP, rounding=ROUND_DOWN), "f")


def fmt_rate(rate: Decimal) -> str:
    return format(rate.quantize(RATE_STEP, rounding=ROUND_HALF_UP), "f")


def _dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _at(row: Any, index: int) -> Any:
    return row[index] if isinstance(row, list) and len(row) > index else None


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_offer(row: Any) -> Offer:
    amount, rate = _dec(_at(row, 4)), _dec(_at(row, 14))
    if _at(row, 0) is None or amount is None or rate is None:
        raise BitfinexError(f"unexpected funding offer shape: {str(row)[:120]}")
    return Offer(
        id=_int(_at(row, 0)),
        symbol=str(_at(row, 1) or ""),
        amount=abs(amount),
        rate=rate,
        period=_int(_at(row, 15)),
        type=str(_at(row, 6) or "LIMIT"),
        created_ms=_int(_at(row, 2)),
    )


def parse_loan(row: Any, kind: str) -> Loan | None:
    """A funding credit or loan row. Returns None for rows where we are the borrower."""
    amount, rate = _dec(_at(row, 5)), _dec(_at(row, 11))
    if _at(row, 0) is None or amount is None or rate is None:
        raise BitfinexError(f"unexpected funding {kind} shape: {str(row)[:120]}")
    if _int(_at(row, 2), 1) < 0:
        return None
    return Loan(
        id=_int(_at(row, 0)),
        symbol=str(_at(row, 1) or ""),
        amount=abs(amount),
        rate=rate,
        period=_int(_at(row, 12)),
        opened_ms=_int(_at(row, 13)) or _int(_at(row, 3)),
        rate_type=str(_at(row, 8) or ""),
        kind=kind,
        last_payout_ms=max(0, _int(_at(row, 14))),
    )


class Bitfinex:
    def __init__(self, key: str = "", secret: str = "", transport: Transport | None = None, clock: Callable[[], float] = time.time):
        self._key = key
        self._secret = secret
        self._transport = transport or _urllib_transport
        self._clock = clock
        self._nonce = 0
        self._nonce_lock = threading.Lock()
        self._trades_at = float("-inf")  # when the trades endpoint was last asked, on the monotonic clock
        self._trades_lock = threading.Lock()

    @property
    def has_credentials(self) -> bool:
        return bool(self._key and self._secret)

    # ---- transport -------------------------------------------------------------------------

    def _decode(self, status: int, raw: bytes) -> Any:
        text = raw.decode("utf-8", "replace")
        try:
            data = json.loads(text, parse_float=Decimal) if text.strip() else None
        except ValueError:
            data = None
            if 200 <= status < 300:
                raise BitfinexError(f"unreadable response: {text[:120]}", status=status) from None
        if isinstance(data, list) and data and data[0] == "error":
            raise BitfinexError(str(_at(data, 2) or "error"), code=_at(data, 1), status=status)
        if isinstance(data, dict) and (data.get("error") or (status >= 400 and data.get("message"))):
            raise BitfinexError(str(data.get("error") or data.get("message")), code=data.get("error") or data.get("code"), status=status)
        if status >= 400:
            raise BitfinexError(f"HTTP {status}: {text[:160]}", status=status)
        return data

    def _public(self, path: str) -> Any:
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        last: BitfinexError | None = None
        for attempt in range(3):
            try:
                status, raw = self._transport("GET", f"{PUBLIC_BASE}/{path}", headers, None)
                return self._decode(status, raw)
            except BitfinexError as e:
                if not e.is_network:
                    raise
                last = e
                time.sleep(0.5 * (attempt + 1))
        raise last  # type: ignore[misc]

    def _next_nonce(self) -> str:
        with self._nonce_lock:
            self._nonce = max(int(self._clock() * 1_000_000), self._nonce + 1)
            return str(self._nonce)

    def sign(self, path: str, nonce: str, body: str) -> str:
        message = f"/api/v2/{path}{nonce}{body}"
        return hmac.new(self._secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha384).hexdigest()

    def _auth(self, path: str, payload: dict[str, Any] | None = None, retry_reads: bool = False) -> Any:
        if not self.has_credentials:
            raise BitfinexError("no API key configured", code="NO_KEY")
        attempts = 3 if retry_reads else 1  # writes are never repeated: the outcome may be unknown
        last: BitfinexError | None = None
        for attempt in range(attempts):
            body = json.dumps(payload or {}, separators=(",", ":"))
            nonce = self._next_nonce()
            headers = {
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "Content-Type": "application/json",
                "bfx-nonce": nonce,
                "bfx-apikey": self._key,
                "bfx-signature": self.sign(path, nonce, body),
            }
            try:
                status, raw = self._transport("POST", f"{AUTH_BASE}/{path}", headers, body.encode("utf-8"))
                return self._decode(status, raw)
            except BitfinexError as e:
                if not e.is_network:
                    raise
                last = e
                time.sleep(0.5 * (attempt + 1))
        raise last  # type: ignore[misc]

    @staticmethod
    def _symbol(symbol: str) -> str:
        if not _SYMBOL.match(symbol):
            raise ValueError(f"not a funding symbol: {symbol!r}")
        return symbol

    # ---- public market data ----------------------------------------------------------------

    def ticker(self, symbol: str) -> Ticker:
        row = self._public(f"ticker/{self._symbol(symbol)}")
        return Ticker(
            frr=_dec(_at(row, 0)),
            bid=_dec(_at(row, 1)),
            ask=_dec(_at(row, 4)),
            last=_dec(_at(row, 9)),
            volume=_dec(_at(row, 10)),
            frr_available=_dec(_at(row, 15)),
        )

    def book(self, symbol: str, length: int = 250) -> tuple[list[BookLevel], list[BookLevel]]:
        """(offers lowest rate first, bids highest rate first). In funding books a positive amount is an offer."""
        rows = self._public(f"book/{self._symbol(symbol)}/P0?len={int(length)}") or []
        offers, bids = [], []
        for row in rows:
            rate, amount = _dec(_at(row, 0)), _dec(_at(row, 3))
            if rate is None or amount is None or amount == 0:
                continue
            level = BookLevel(rate=rate, period=_int(_at(row, 1)), count=_int(_at(row, 2)), amount=abs(amount))
            (offers if amount > 0 else bids).append(level)
        offers.sort(key=lambda lv: lv.rate)
        bids.sort(key=lambda lv: lv.rate, reverse=True)
        return offers, bids

    def trades(self, symbol: str, limit: int = 5000, end_ms: int | None = None) -> list[Trade]:
        """Recent public trades, newest first; `end_ms` pages further back.

        Requests are spaced out, across symbols, so that every caller together stays inside the endpoint's limit.
        """
        query = f"limit={int(limit)}&sort=-1" + (f"&end={int(end_ms)}" if end_ms else "")
        path = f"trades/{self._symbol(symbol)}/hist?{query}"
        with self._trades_lock:
            wait = self._trades_at + TRADES_SPACING_SECONDS - _monotonic()
            if wait > 0:
                time.sleep(wait)
            self._trades_at = _monotonic()
        rows = self._public(path) or []
        out = []
        for row in rows:
            amount, rate = _dec(_at(row, 2)), _dec(_at(row, 3))
            if amount is None or rate is None:
                continue
            out.append(Trade(id=_int(_at(row, 0)), mts=_int(_at(row, 1)), amount=amount, rate=rate, period=_int(_at(row, 4))))
        return out

    def market(self, symbol: str, trade_limit: int = 5000) -> Market:
        offers, bids = self.book(symbol)
        return Market(
            symbol=symbol,
            ticker=self.ticker(symbol),
            offers=offers,
            bids=bids,
            trades=self.trades(symbol, trade_limit),
            fetched_ms=int(self._clock() * 1000),
        )

    # ---- account: read ---------------------------------------------------------------------

    def permissions(self) -> dict[str, tuple[bool, bool]]:
        """{scope: (read, write)} for the API key in use."""
        rows = self._auth("auth/r/permissions", retry_reads=True) or []
        return {str(_at(r, 0)): (bool(_at(r, 1)), bool(_at(r, 2))) for r in rows if _at(r, 0)}

    def wallets(self) -> list[Wallet]:
        rows = self._auth("auth/r/wallets", retry_reads=True) or []
        out = []
        for row in rows:
            if _at(row, 0) != "funding":
                continue
            out.append(Wallet(currency=str(_at(row, 1)), balance=_dec(_at(row, 2)) or Decimal(0), available=_dec(_at(row, 4))))
        return out

    def funding_wallet(self, currency: str) -> Wallet | None:
        return next((w for w in self.wallets() if w.currency == currency), None)

    def available_for_offer(self, symbol: str) -> Decimal:
        row = self._auth("auth/calc/order/avail", {"symbol": self._symbol(symbol), "type": "FUNDING"}, retry_reads=True)
        value = _dec(_at(row, 0))
        if value is None:
            raise BitfinexError("available funding amount missing from response")
        return abs(value)

    def offers(self, symbol: str) -> list[Offer]:
        rows = self._auth(f"auth/r/funding/offers/{self._symbol(symbol)}", retry_reads=True) or []
        return [parse_offer(r) for r in rows]

    def lent(self, symbol: str) -> list[Loan]:
        """Everything lent out right now: credits (used in positions) and loans (not used)."""
        out: list[Loan] = []
        for kind, path in (("credit", "credits"), ("loan", "loans")):
            rows = self._auth(f"auth/r/funding/{path}/{self._symbol(symbol)}", retry_reads=True) or []
            out.extend(x for x in (parse_loan(r, kind) for r in rows) if x is not None)
        return out

    def interest_ledger(self, currency: str, start_ms: int = 0, limit: int = 2500) -> list[LedgerEntry]:
        if not _CURRENCY.match(currency):
            raise ValueError(f"not a currency: {currency!r}")
        payload: dict[str, Any] = {"category": LEDGER_INTEREST_CATEGORY, "limit": int(limit)}
        if start_ms:
            payload["start"] = int(start_ms)
        rows = self._auth(f"auth/r/ledgers/{currency}/hist", payload, retry_reads=True) or []
        out = []
        for row in rows:
            amount = _dec(_at(row, 5))
            if _at(row, 0) is None or amount is None:
                continue
            out.append(
                LedgerEntry(
                    id=_int(_at(row, 0)),
                    currency=str(_at(row, 1) or currency),
                    wallet=_at(row, 2),
                    mts=_int(_at(row, 3)),
                    amount=amount,
                    balance=_dec(_at(row, 6)),
                    description=str(_at(row, 8) or ""),
                )
            )
        return out

    # ---- account: write --------------------------------------------------------------------

    def submit_offer(self, symbol: str, amount: Decimal, rate: Decimal, period: int, offer_type: str = "LIMIT") -> Offer:
        """Place one funding offer. A negative amount would be a bid (borrowing), so it is refused here."""
        if offer_type not in OFFER_TYPES:
            raise ValueError(f"unsupported offer type: {offer_type}")
        if not isinstance(amount, Decimal) or not amount.is_finite() or amount <= 0:
            raise ValueError("offer amount must be a positive number")
        if not isinstance(rate, Decimal) or not rate.is_finite() or rate < 0 or (offer_type == "LIMIT" and rate <= 0):
            raise ValueError("offer rate must be positive (0 is allowed only for an FRR offer)")
        if not MIN_PERIOD <= int(period) <= MAX_PERIOD:
            raise ValueError(f"period must be {MIN_PERIOD}-{MAX_PERIOD} days")
        payload = {"type": offer_type, "symbol": self._symbol(symbol), "amount": fmt_amount(amount), "rate": fmt_rate(rate), "period": int(period)}
        res = self._auth("auth/w/funding/offer/submit", payload)
        if _at(res, 6) != "SUCCESS":
            raise BitfinexError(str(_at(res, 7) or "offer not accepted"), code=_at(res, 6))
        return parse_offer(_at(res, 4))

    def cancel_offer(self, offer_id: int) -> None:
        res = self._auth("auth/w/funding/offer/cancel", {"id": int(offer_id)})
        if _at(res, 6) != "SUCCESS":
            raise BitfinexError(str(_at(res, 7) or "cancel not accepted"), code=_at(res, 6))

    def cancel_all(self, currency: str) -> None:
        if not _CURRENCY.match(currency):
            raise ValueError(f"not a currency: {currency!r}")
        res = self._auth("auth/w/funding/offer/cancel/all", {"currency": currency})
        if _at(res, 6) != "SUCCESS":
            raise BitfinexError(str(_at(res, 7) or "cancel all not accepted"), code=_at(res, 6))
