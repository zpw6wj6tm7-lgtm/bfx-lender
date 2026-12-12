"""One reconcile cycle per bot: read the account, replace offers that no longer fit, offer idle funds.

The bot owns every open funding offer of its currency (it does not track ids), so a restart or a
lost response heals itself on the next cycle. Nothing is written to the exchange unless `live`.
"""
from __future__ import annotations

import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal
from typing import Any, Callable

from .api import AMOUNT_STEP, Bitfinex, BitfinexError
from .config import BotSettings, Config
from .marketview import history_pages, history_summary, merge_history, summarize
from .models import Loan, Market, Offer, Plan, Trade, Wallet, apr_percent
from .notify import Notifier, messages
from .store import Store
from .strategy import TAIL_OFFERS, TAIL_REFILL, TAIL_RUNGS, Anchors, compute_anchors, offer_verdict, plan_offers, plan_tail, tail_band, tail_verdict

MAX_CANCELS_PER_CYCLE = 40
IMPOSSIBLE_SLACK = Decimal("0.01")  # offers + loans may not exceed the wallet balance by more than rounding
EXPIRY_SLACK_MS = 10 * 60_000  # a loan gone this close to its end ran its full length
WATCH_GAP_MS = 5 * 60_000  # the last look was this recent: a loan now gone was returned about now
# Interest is read once a day, at 09:31 Taiwan time (01:31 UTC): Bitfinex books the day's payment at about 09:30.
# Also once when the program starts. If the 09:31 read does not yet show that day's payment (or fails), it is tried
# again every EARNINGS_RETRY_SECONDS until the payment shows up or EARNINGS_GIVE_UP_SECONDS after 09:31.
EARNINGS_SYNC_UTC_MINUTE = 1 * 60 + 31
EARNINGS_RETRY_SECONDS = 5 * 60
EARNINGS_GIVE_UP_SECONDS = 3 * 3600
EARNINGS_PAYMENT_EARLY_MS = 15 * 60_000  # a payment booked this long before 09:31 still counts as that day's
HISTORY_REFRESH_SECONDS = 6 * 3600  # every cycle already adds the newest trades; this only closes gaps
HISTORY_RETRY_SECONDS = 5 * 60
RETENTION_MS = 90 * 86_400_000
REQUIRED_SCOPES = {"funding": (True, True), "wallets": (True, False), "history": (True, False)}
RISKY_WRITE_SCOPES = ("orders", "positions", "wallets", "settings", "account", "bfxpay")


def judge_permissions(perms: dict[str, tuple[bool, bool]]) -> tuple[list[str], list[str]]:
    """(problems that block live running, warnings) for an API key's permissions."""
    problems, warnings = [], []
    for scope, (_read, write) in perms.items():
        if "withdraw" in scope and write:
            problems.append(f"金鑰有提款權限（{scope}），拒絕使用。請到 Bitfinex 關閉提款權限或重建金鑰。")
    for scope, (need_read, need_write) in REQUIRED_SCOPES.items():
        read, write = perms.get(scope, (False, False))
        if need_read and not read:
            problems.append(f"缺少必要的讀取權限：{scope}")
        if need_write and not write:
            problems.append(f"缺少必要的寫入權限：{scope}")
    for scope in RISKY_WRITE_SCOPES:
        if perms.get(scope, (False, False))[1]:
            warnings.append(f"金鑰有不需要的寫入權限：{scope}，建議關閉。")
    return problems, warnings


def _what_to_do(error: BitfinexError) -> str:
    """Plain words for the refusals a person can fix; empty for anything else."""
    text = str(error).lower()
    if "ip" in text.replace(":", " ").split() and "invalid" in text:
        return (
            "這把 API 金鑰限制了可以使用的 IP，而這台電腦現在對外的 IP 不在名單裡。"
            "常見原因：VPN 或 WARP 連上、重連後換了 IP，或是家裡的 IP 變了。"
            "到 Bitfinex 的 API Keys 修改這把金鑰的 IP 限制，或讓連到 Bitfinex 的流量不要經過 VPN。"
            "修好後機器人會自己恢復（最慢 10 分鐘），已借出和已掛出的單不受影響。"
        )
    if "apikey" in text:
        return "API 金鑰或密鑰不被接受：可能被刪除、停用，或 .env 裡填的不是同一把。"
    if "nonce" in text:
        return "同一把 API 金鑰正被另一個程式使用（nonce 過小）。這把金鑰請只給這個機器人用。"
    return ""


def _apr(rate: Decimal | None) -> float | None:
    return None if rate is None else float(apr_percent(rate))


def _offer_view(o: Offer) -> dict[str, Any]:
    return {"id": o.id, "amount": o.amount, "apr": None if o.is_frr else _apr(o.rate), "period": o.period, "type": o.type, "created_ms": o.created_ms}


def _loan_view(x: Loan) -> dict[str, Any]:
    return {
        "id": x.id, "amount": x.amount, "apr": _apr(x.rate), "period": x.period, "opened_ms": x.opened_ms, "expires_ms": x.expires_ms,
        "rate_type": x.rate_type, "kind": x.kind, "last_payout_ms": x.last_payout_ms or None,
    }


def _return_view(loan: dict[str, Any], seen_ms: int | None, now_ms: int) -> dict[str, Any]:
    """A loan that is gone, with what can be said about how long it ran.

    `held_ms` runs to this cycle. It is close when the program looked moments ago (`watched`);
    after a pause it is only an upper bound, because the loan went some time in between.
    """
    opened, expires = int(loan.get("opened_ms") or now_ms), loan.get("expires_ms")
    return {
        **loan,
        "early": expires is not None and now_ms < int(expires) - EXPIRY_SLACK_MS,
        "held_ms": max(0, now_ms - opened),
        "watched": seen_ms is not None and now_ms - int(seen_ms) <= WATCH_GAP_MS,
    }


def _plan_view(p: Plan) -> dict[str, Any]:
    return {"amount": p.amount, "apr": None if p.type != "LIMIT" else _apr(p.rate), "period": p.period, "type": p.type, "tier": p.tier}


def _anchor_view(a: Anchors | None) -> dict[str, Any]:
    if a is None:
        return {}
    return {
        "low_apr": _apr(a.low),
        "high_apr": _apr(a.high),
        "period": a.period,
        "basis": a.basis,
        "short_median_apr": _apr(a.short_median),
        "frr_apr": _apr(a.frr),
        "flow_per_min": a.flow_per_min,
        "ceiling_apr": _apr(a.ceiling),
        "notes": list(a.notes),
    }


@dataclass
class CycleResult:
    bot: str
    ts: int
    live: bool
    status: str = "running"  # running | paused | idle | error
    note: str = ""
    balance: Decimal = Decimal(0)
    available: Decimal = Decimal(0)
    offered: Decimal = Decimal(0)
    lent: Decimal = Decimal(0)
    reserve: Decimal = Decimal(0)
    lent_apr: float | None = None
    anchors: dict[str, Any] = field(default_factory=dict)
    market: dict[str, Any] = field(default_factory=dict)  # what others recently paid, for the dashboard
    offers: list[dict[str, Any]] = field(default_factory=list)
    loans: list[dict[str, Any]] = field(default_factory=list)
    cancelled: list[dict[str, Any]] = field(default_factory=list)
    placed: list[dict[str, Any]] = field(default_factory=list)
    fills: list[dict[str, Any]] = field(default_factory=list)  # offers that became loans since the last cycle
    returned: list[dict[str, Any]] = field(default_factory=list)  # loans that ended since the last cycle
    tail: dict[str, Any] = field(default_factory=dict)  # the funds parked at squeeze rates; empty when that is off
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


class Engine:
    def __init__(self, client: Bitfinex, store: Store, live: bool = False, clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep, settle_seconds: float = 2.0):
        self.client = client
        self.store = store
        self.live = live
        self.clock = clock
        self.sleep = sleep
        self.settle_seconds = settle_seconds
        self._last_plan: dict[str, str] = {}
        self._last_earnings_sync: dict[str, float] = {}  # last attempt, by currency
        self._earnings_done_slot: dict[str, float] = {}  # the 09:31 slot whose payment is already in, by currency
        self.history: dict[str, dict[int, Trade]] = {}  # three days of public trades per symbol, by trade id: dashboard only
        self._history_at: dict[str, float] = {}

    # ---- reading ---------------------------------------------------------------------------

    def _available(self, s: BotSettings, wallet: Wallet) -> Decimal:
        value = wallet.available if wallet.available is not None else self.client.available_for_offer(s.symbol)
        return max(Decimal(0), min(value, wallet.balance))

    def _loan_changes(self, s: BotSettings, loans: list[Loan], now_ms: int) -> tuple[list[Loan], list[dict[str, Any]]]:
        """(loans that were not there at the last cycle, loans that are gone since then).

        The first are offers that borrowers took; the second is funding that came back, at its end or
        early (the length of a loan binds the lender only). What was seen is kept in the store, so a
        change while the program was stopped is still reported once, and never twice. A loan is known
        by when it opened, its amount and its length: its id and its rate are not relied on to stay
        the same for its whole life.
        """
        keys = [f"{x.opened_ms}:{x.amount.normalize():f}:{x.period}" for x in loans]
        seen = self.store.get_view(s.name, "loans_seen")
        self.store.set_view(s.name, "loans_seen", {"at_ms": now_ms, "keys": keys, "loans": [_loan_view(x) for x in loans]})
        if seen is None:
            return [], []  # the first cycle ever: what is already lent is not news
        before = seen.get("keys", [])
        left = Counter(before)
        fresh = []
        for key, loan in zip(keys, loans):
            if left[key] > 0:
                left[key] -= 1
            else:
                fresh.append(loan)
        details = seen.get("loans") or []
        if len(details) != len(before):
            return fresh, []  # written by a version that kept the keys only: nothing to describe a return with
        still = Counter(keys)
        gone = []
        for key, view in zip(before, details):
            if still[key] > 0:
                still[key] -= 1
            else:
                gone.append(_return_view(view, seen.get("at_ms"), now_ms))
        return fresh, gone

    # ---- writing ---------------------------------------------------------------------------

    def _log(self, res: CycleResult, kind: str, ok: bool, detail: dict[str, Any]) -> None:
        self.store.add_action(res.ts, res.bot, kind, self.live, ok, detail)

    def _cancel(self, s: BotSettings, targets: list[tuple[Offer, str]], res: CycleResult) -> list[Offer]:
        """Cancel offers (live) or note that they would be cancelled. Returns the ones dealt with."""
        done: list[Offer] = []
        for offer, why in targets[:MAX_CANCELS_PER_CYCLE]:
            view = {**_offer_view(offer), "reason": why}
            if self.live:
                try:
                    self.client.cancel_offer(offer.id)
                except BitfinexError as e:
                    res.errors.append(f"取消掛單 {offer.id} 失敗：{e}")
                    self._log(res, "cancel", False, {**view, "error": str(e)})
                    if e.is_rate_limit or e.is_network:
                        break
                    continue
                self._log(res, "cancel", True, view)
            done.append(offer)
            res.cancelled.append(view)
        return done

    def _place(self, s: BotSettings, plans: list[Plan], res: CycleResult) -> list[Plan]:
        done: list[Plan] = []
        for plan in plans:
            view = _plan_view(plan)
            if self.live:
                try:
                    self.client.submit_offer(s.symbol, plan.amount, plan.rate, plan.period, plan.type)
                except (BitfinexError, ValueError) as e:
                    # Stop at the first refusal: the rest of the plan assumed this offer went through.
                    res.errors.append(f"掛單失敗：{e}")
                    self._log(res, "offer", False, {**view, "error": str(e)})
                    break
                self._log(res, "offer", True, view)
            done.append(plan)
            res.placed.append(view)
        return done

    def _log_dry_plan(self, res: CycleResult) -> None:
        """In dry-run, record a plan only when it differs from the last one (no line per minute)."""
        signature = repr([(c["id"], c["reason"]) for c in res.cancelled] + [(p["type"], p["apr"], p["period"], str(p["amount"])) for p in res.placed])
        if signature == self._last_plan.get(res.bot) or not (res.cancelled or res.placed):
            self._last_plan[res.bot] = signature
            return
        self._last_plan[res.bot] = signature
        for c in res.cancelled:
            self._log(res, "cancel", True, c)
        for p in res.placed:
            self._log(res, "offer", True, p)

    # ---- the cycle -------------------------------------------------------------------------

    def run_cycle(self, s: BotSettings) -> CycleResult:
        res = CycleResult(bot=s.name, ts=int(self.clock() * 1000), live=self.live, reserve=s.reserve)
        try:
            self._cycle(s, res)
        except BitfinexError as e:
            res.status = "error"
            res.note = "交易所暫時限制請求，稍後自動重試" if e.is_rate_limit else f"交易所回應錯誤：{e}" + (f"。{hint}" if (hint := _what_to_do(e)) else "")
            res.errors.append(str(e))
        except Exception as e:  # noqa: BLE001 - one bad cycle must never stop the loop
            res.status = "error"
            res.note = f"程式錯誤：{type(e).__name__}: {e}"
            res.errors.append(res.note)
        if res.errors and res.status == "running":
            res.note = res.errors[0]
        self.store.add_snapshot(s.name, res.ts, res.to_dict())
        return res

    def _cycle(self, s: BotSettings, res: CycleResult) -> None:
        wallet = self.client.funding_wallet(s.currency)
        if wallet is None:
            res.status, res.note = "idle", f"融資錢包沒有 {s.currency}，請先把資金劃轉到融資錢包"
            return
        offers = self.client.offers(s.symbol)
        loans = self.client.lent(s.symbol)
        on_loan = sum((x.amount for x in loans), Decimal(0))
        if sum((o.amount for o in offers), Decimal(0)) + on_loan > wallet.balance + IMPOSSIBLE_SLACK:
            # More on offer plus on loan than the wallet holds: a borrower took an offer between the two
            # reads, so the loans show the fill and the offers do not yet. Read the offers once more,
            # or this cycle would report (and judge) an offer that is no longer there.
            offers = self.client.offers(s.symbol)
        available = self._available(s, wallet)
        band = tail_band(s)  # None when the tail is off

        def in_tail(rate: Decimal) -> bool:
            return band is not None and rate >= band[0]

        def loan_view(x: Loan) -> dict[str, Any]:
            return {**_loan_view(x), "tail": True} if in_tail(x.rate) else _loan_view(x)

        res.balance = wallet.balance
        res.loans = [loan_view(x) for x in loans]
        fresh, res.returned = self._loan_changes(s, loans, res.ts)
        res.fills = [loan_view(x) for x in fresh]
        res.lent = sum((x.amount for x in loans), Decimal(0))
        if res.lent > 0:
            res.lent_apr = float(sum((apr_percent(x.rate) * x.amount for x in loans), Decimal(0)) / res.lent)

        if not s.enabled:
            done = self._cancel(s, [(o, "機器人已暫停") for o in offers], res)
            kept = [o for o in offers if o not in done]
            res.status, res.note = "paused", "已暫停：不掛新單，放貸中的部位到期後回到錢包"
            self._finish(s, res, kept if self.live else offers, available + sum((o.amount for o in done), Decimal(0)))
            return

        market = self.client.market(s.symbol)
        funds = max(Decimal(0), available + sum((o.amount for o in offers), Decimal(0)) - s.reserve)
        # The tail is a share of everything that may be lent. What a squeeze already took from it (loans at
        # tail rates) still counts, so the rest of the funds is not parked on top of it.
        tail_lent = sum((x.amount for x in loans if in_tail(x.rate)), Decimal(0))
        tail_target = max(Decimal(0), wallet.balance - s.reserve) * s.tail_share / 100 if band is not None else Decimal(0)
        tail_want = min(funds, max(Decimal(0), tail_target - tail_lent)).quantize(AMOUNT_STEP, rounding=ROUND_DOWN)
        if tail_want < s.min_offer:
            tail_want = Decimal(0)
        ordinary = funds - tail_want
        anchors = compute_anchors(market, s, res.ts, ordinary)
        res.anchors = _anchor_view(anchors)
        res.market = summarize(market, s, anchors.period, res.ts)

        tail_ids = {o.id for o in offers if not o.is_frr and in_tail(o.rate)}
        verdicts = {o.id: v for o in offers if (v := tail_verdict(o, s) if o.id in tail_ids else offer_verdict(o, anchors, s, res.ts)) is not None}
        targets = [(o, verdicts[o.id].reason) for o in offers if o.id in verdicts]
        steps = {oid: v.new_rate for oid, v in verdicts.items() if v.new_rate is not None}  # cascade: comes back lower
        doomed = set(verdicts)
        kept = [o for o in offers if o.id not in doomed]
        freed = sum((o.amount for o, _ in targets), Decimal(0))

        # The tail. Offers already resting keep their place in the queue: money that is missing is added
        # beside them. Everything is taken off and laid out again only when clearly too much is parked
        # (the share was lowered, or a squeeze lent part of it) or the top-ups have piled up too many offers.
        tail_kept = [o for o in kept if o.id in tail_ids]
        tail_have = sum((o.amount for o in tail_kept), Decimal(0))
        gap = tail_want - tail_have
        matters = max(s.min_offer, tail_target * TAIL_REFILL)
        crowded = gap >= s.min_offer and len(tail_kept) + min(TAIL_RUNGS, int(gap // s.min_offer)) > TAIL_OFFERS
        relay_tail = band is not None and (gap <= -matters or crowded)
        lay_tail = band is not None and (relay_tail or gap >= s.min_offer)

        crowd = [o for o in kept if o.id not in tail_ids]  # tail offers do not use up the ordinary slots
        spare = available + freed - s.reserve - (gap if lay_tail else Decimal(0))  # free money that is not the tail's
        if spare >= s.min_offer and len(crowd) >= s.max_offers:
            targets += [(o, "掛單張數已滿，重新整理") for o in crowd]
            freed += sum((o.amount for o in crowd), Decimal(0))
            kept = [o for o in kept if o.id in tail_ids]
            steps = {}  # everything is laid out afresh
        if relay_tail:
            targets += [(o, "重新配置尾單") for o in kept if o.id in tail_ids]
            freed += tail_have
            kept = [o for o in kept if o.id not in tail_ids]
        shortfall = s.reserve - (available + freed)
        for o in sorted(kept, key=lambda x: (x.id in tail_ids, -x.rate)):  # ordinary offers first, dearest first
            if shortfall <= 0:
                break
            targets.append((o, "釋出保留資金"))
            kept = [k for k in kept if k.id != o.id]
            shortfall -= o.amount
            freed += o.amount
        if lay_tail and gap >= matters:  # short by enough to matter: the tail takes its share out of ordinary offers
            lacking = (tail_want if relay_tail else gap) - (available + freed - s.reserve)
            for o in sorted((k for k in kept if k.id not in tail_ids), key=lambda x: x.rate, reverse=True):
                if lacking <= 0:
                    break
                targets.append((o, "挪給尾單"))
                kept = [k for k in kept if k.id != o.id]
                lacking -= o.amount
                freed += o.amount

        done = self._cancel(s, targets, res)
        returning = [(steps[o.id], o) for o in done if o.id in steps]
        if done and self.live:
            self.sleep(self.settle_seconds)  # cancels settle asynchronously: read the account again
            wallet = self.client.funding_wallet(s.currency) or wallet
            kept = self.client.offers(s.symbol)
            available = self._available(s, wallet)
        else:
            gone = {o.id for o in done}
            kept = [o for o in offers if o.id not in gone]
            available += sum((o.amount for o in done), Decimal(0))

        placeable = available - s.reserve
        # Independent ceiling: whatever the exchange reports as available, never have more than
        # balance - reserve out on offer or on loan (the wallet balance includes funds that are lent).
        headroom = wallet.balance - s.reserve - res.lent - sum((o.amount for o in kept), Decimal(0))
        if headroom < placeable:
            if placeable - headroom >= s.min_offer:
                res.note = "交易所回報的可用餘額高於「餘額－保留－已掛出－已借出」，已依後者限制掛單金額"
            placeable = headroom
        tail_plans: list[Plan] = []
        if lay_tail and tail_want > 0:
            left = sum((o.amount for o in kept if not o.is_frr and in_tail(o.rate)), Decimal(0))  # what still rests at tail rates
            tail_plans = plan_tail(min(tail_want - left, placeable).quantize(AMOUNT_STEP, rounding=ROUND_DOWN), s)
            placeable -= sum((p.amount for p in tail_plans), Decimal(0))
        plans: list[Plan] = []
        for rate, old in returning:  # stepped-down offers come back first, at their new rate
            # Less may be free than was cancelled: a cancel still settling, or a larger reserve.
            amount = min(old.amount, placeable).quantize(AMOUNT_STEP, rounding=ROUND_DOWN)
            if amount >= s.min_offer:
                plans.append(Plan("LIMIT", rate, old.period, amount, "cascade"))
                placeable -= amount
        if placeable >= s.min_offer:
            crowd = [o for o in kept if o.is_frr or not in_tail(o.rate)]
            plans += plan_offers(placeable, anchors, s, slots=s.max_offers - len(crowd) - len(plans))
        # Ordinary offers go first: if the exchange refuses a tail offer, the rest of the money is already out.
        placed = self._place(s, plans + tail_plans, res)
        if not self.live:
            self._log_dry_plan(res)
        if self.live:
            available -= sum((p.amount for p in placed), Decimal(0))
        # The long view on the dashboard is about ordinary lending: the tail waits for something else.
        shown_rates = [o.rate for o in (kept if self.live else offers) if not o.is_frr and not in_tail(o.rate)]
        shown_rates += [p.rate for p in (placed if self.live else []) if p.type == "LIMIT" and p.tier != "tail"]
        self._save_history_view(s, market, anchors.period, ordinary, shown_rates, res.ts)
        # In dry-run the dashboard shows what is really on the exchange, not the plan.
        self._finish(s, res, kept if self.live else offers, available, placed if self.live else [], in_tail)
        if band is not None:
            res.tail = {
                "share": float(s.tail_share),
                "target": tail_target,
                "lent": tail_lent,
                "offered": sum((Decimal(str(o["amount"])) for o in res.offers if o.get("tail")), Decimal(0)),
                "min_apr": _apr(band[0]),
                "max_apr": _apr(band[1]),
            }

    def _finish(self, s: BotSettings, res: CycleResult, shown: list[Offer], available: Decimal, placed: list[Plan] | None = None, in_tail: Callable[[Decimal], bool] | None = None) -> None:
        res.offers = [_offer_view(o) for o in shown] + [{**_plan_view(p), "id": None, "created_ms": res.ts} for p in (placed or [])]
        if in_tail is not None:
            for view, rate in zip(res.offers, [None if o.is_frr else o.rate for o in shown] + [p.rate if p.type == "LIMIT" else None for p in (placed or [])]):
                if rate is not None and in_tail(rate):
                    view["tail"] = True
        res.offered = sum((Decimal(str(o["amount"])) for o in res.offers), Decimal(0))
        res.available = max(Decimal(0), available if self.live else res.balance - res.lent - res.offered)

    # ---- market history (dashboard only) ---------------------------------------------------

    def _save_history_view(self, s: BotSettings, market: Market, period: int, funds: Decimal, offer_rates: list[Decimal], now_ms: int) -> None:
        """Keep the three-day window current with the trades this cycle already fetched, and store what the dashboard shows.

        One replaceable row per bot, not part of the per-cycle snapshots: it is large. Never fails a cycle.
        """
        try:
            book = self.history.setdefault(s.symbol, {})
            merge_history(book, market.trades, now_ms)
            view = history_summary(book.values(), period, s.min_apr, now_ms, funds, offer_rates)
        except Exception as e:  # noqa: BLE001 - a reading aid must never turn a good cycle into an error
            view = {"error": f"{type(e).__name__}: {e}"}
        self.store.set_view(s.name, "history", view)

    def refresh_history(self, symbol: str, force: bool = False, sleep: Callable[[float], Any] | None = None) -> bool:
        """Fetch three days of public trades. Slow (paged), so the loop calls it between cycles.

        Pages are merged as they arrive, so a failure half-way keeps what was read; it is then tried again sooner.
        """
        now = self.clock()
        if not force and now - self._history_at.get(symbol, float("-inf")) < HISTORY_REFRESH_SECONDS:
            return False
        self._history_at[symbol] = now - HISTORY_REFRESH_SECONDS + HISTORY_RETRY_SECONDS
        book = self.history.setdefault(symbol, {})
        cut_short = False

        def pause(seconds: float) -> bool:
            nonlocal cut_short
            cut_short = bool((sleep or self.sleep)(seconds))  # a sleeper may report that something more urgent came up
            return cut_short

        for page in history_pages(self.client, symbol, int(now * 1000), pause):
            merge_history(book, page, int(now * 1000))
        if not cut_short:
            self._history_at[symbol] = now
        return not cut_short

    # ---- earnings --------------------------------------------------------------------------

    @staticmethod
    def earnings_slot(now: float) -> float:
        """The most recent daily read time (09:31 Taiwan = 01:31 UTC) at or before now, in epoch seconds."""
        day = now - now % 86_400
        slot = day + EARNINGS_SYNC_UTC_MINUTE * 60
        return slot if slot <= now else slot - 86_400

    def sync_earnings(self, currency: str, force: bool = False) -> int:
        """Pull new interest payments from the ledger. Returns how many were new.

        Reads once when the program starts, then once a day at 09:31 Taiwan time (see EARNINGS_SYNC_UTC_MINUTE);
        force reads now.
        """
        now = self.clock()
        slot = self.earnings_slot(now)
        first = currency not in self._last_earnings_sync
        if not force and not first:
            if self._earnings_done_slot.get(currency) == slot:
                return 0
            if self._last_earnings_sync[currency] >= slot and now - self._last_earnings_sync[currency] < EARNINGS_RETRY_SECONDS:
                return 0
        self._last_earnings_sync[currency] = now
        start = self.store.last_earning_ms(currency)
        entries = self.client.interest_ledger(currency, start_ms=start + 1 if start else 0)
        funding = [e for e in entries if e.amount > 0 and (e.wallet in (None, "funding"))]
        added = self.store.upsert_earnings(funding)
        latest = self.store.last_earning_ms(currency) or 0
        if latest >= (slot * 1000 - EARNINGS_PAYMENT_EARLY_MS) or now - slot >= EARNINGS_GIVE_UP_SECONDS:
            self._earnings_done_slot[currency] = slot  # today's payment is in (or it is too late to keep asking)
        return added


class Runner(threading.Thread):
    """The loop: every interval, one cycle per bot. Errors back off instead of stopping."""

    def __init__(self, engine: Engine, config: Config, notifier: Notifier | None = None):
        super().__init__(name="lender-loop", daemon=True)
        self.engine = engine
        self.config = config
        self.notifier = notifier or Notifier()
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.failures = 0

    def tick(self) -> list[CycleResult]:
        results = []
        for s in self.config.snapshot():
            if self.stop_event.is_set():
                break
            result = self.engine.run_cycle(s)
            results.append(result)
            try:
                for text in messages(s.name, s.currency, result):
                    self.notifier.post(text)  # queued: sending never holds the loop up
            except Exception:  # noqa: BLE001 - telling the person must never stop the lending
                pass
            if result.status != "error":
                try:
                    self.engine.sync_earnings(s.currency)
                except BitfinexError:
                    pass  # reports can wait for the next sync; lending must not
            try:
                # A stop or a settings change (both set the wake event) ends the slow fetch; it is tried again in a few minutes.
                self.engine.refresh_history(s.symbol, sleep=self.wake_event.wait)
            except Exception:  # noqa: BLE001 - the dashboard's long view must never stop the loop
                pass
        self.failures = self.failures + 1 if any(r.status == "error" for r in results) else 0
        return results

    def delay(self) -> float:
        return min(self.config.interval_seconds * (2 ** min(self.failures, 4)), 600)

    def run(self) -> None:
        last_prune = 0.0
        while not self.stop_event.is_set():
            self.tick()
            if time.time() - last_prune > 86_400:
                self.engine.store.prune(int(time.time() * 1000) - RETENTION_MS)
                last_prune = time.time()
            self.wake_event.wait(self.delay())
            self.wake_event.clear()

    def wake(self) -> None:
        """Run the next cycle now (after a settings change)."""
        self.wake_event.set()

    def stop(self) -> None:
        self.stop_event.set()
        self.wake_event.set()
