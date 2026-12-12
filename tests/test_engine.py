import dataclasses
import unittest
from unittest import mock
from decimal import Decimal

from bfxlender.api import BitfinexError
from bfxlender.config import BotSettings, Config
from bfxlender.engine import Engine, Runner, judge_permissions
from bfxlender.models import LedgerEntry
from bfxlender.store import Store

from .fake import NOW_MS, Exchanges, FakeExchange, make_market, rate

D = Decimal


def bot(**kw) -> BotSettings:
    return BotSettings.from_dict({"name": "t", "currency": "USDT", "mode": "fast", **kw})


def engine(ex: FakeExchange, live: bool = True) -> Engine:
    return Engine(ex, Store(":memory:"), live=live, clock=lambda: NOW_MS / 1000, sleep=lambda s: None)


class DryRunTest(unittest.TestCase):
    def test_writes_nothing_and_logs_a_plan_once(self):
        ex = FakeExchange("10000")
        ex.add_offer("500", 9.0)  # far above the band: would be cancelled
        e = engine(ex, live=False)
        first = e.run_cycle(bot())
        self.assertEqual(ex.writes, [])
        self.assertEqual((first.status, len(first.cancelled), len(first.placed)), ("running", 1, 8))
        self.assertEqual(sum(p["amount"] for p in first.placed), D("10000"))
        self.assertEqual(len(first.offers), 1)  # the dashboard shows what is really on the exchange
        self.assertEqual(first.available, D("9500"))
        logged = e.store.recent_actions("t")
        self.assertEqual(len(logged), 9)
        self.assertTrue(all(not a["live"] for a in logged))
        e.run_cycle(bot())
        self.assertEqual(len(e.store.recent_actions("t")), 9)  # same plan: not logged again
        self.assertEqual(ex.writes, [])


class LiveCycleTest(unittest.TestCase):
    def test_offers_all_idle_funds_then_leaves_them_alone(self):
        ex = FakeExchange("10000.5")
        e = engine(ex)
        first = e.run_cycle(bot())
        self.assertEqual(len(ex.open), 8)
        self.assertEqual(sum(o.amount for o in ex.open.values()), D("10000.5"))
        self.assertEqual(ex.free, D(0))
        self.assertEqual((first.offered, first.available, len(first.offers)), (D("10000.5"), D(0), 8))
        self.assertEqual(first.market["rows"][0]["label"], "2 天")  # the snapshot carries the market summary
        self.assertEqual(e.store.latest_snapshot("t")["market"]["period"], 2)
        writes = len(ex.writes)
        second = e.run_cycle(bot())
        self.assertEqual(len(ex.writes), writes)  # no churn while the market stands still
        self.assertEqual((len(second.cancelled), len(second.placed), second.offered), (0, 0, D("10000.5")))

    def test_reprices_when_the_market_falls(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        e.run_cycle(bot())
        old_rates = sorted(o.rate for o in ex.open.values())
        ex.market_data = make_market(front_apr=4.0, short_apr=4.5)
        res = e.run_cycle(bot())
        self.assertEqual(len(res.cancelled), 8)
        self.assertLess(max(o.rate for o in ex.open.values()), old_rates[0])
        self.assertEqual(sum(o.amount for o in ex.open.values()), D("10000"))

    def test_reserve_is_never_offered(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        res = e.run_cycle(bot(reserve=2500))
        self.assertEqual(sum(o.amount for o in ex.open.values()), D("7500"))
        self.assertEqual((ex.free, res.reserve), (D("2500"), D("2500")))
        e.run_cycle(bot(reserve=10000))  # raise the reserve: offers are pulled back to cover it
        self.assertEqual(ex.free, D("10000"))
        self.assertEqual(ex.open, {})

    def test_returned_funds_and_interest_are_offered_again(self):
        ex = FakeExchange("10000")
        ex.add_loan("9900", 7.0)
        e = engine(ex)
        res = e.run_cycle(bot())
        self.assertEqual((res.lent, res.placed, ex.open), (D("9900"), [], {}))  # 100 idle: below the 150 minimum
        self.assertAlmostEqual(res.lent_apr, 7.0, places=6)
        ex.loans.clear()  # the loan came back
        ex.balance = D("10002.7")  # with interest
        e.run_cycle(bot())
        self.assertEqual(sum(o.amount for o in ex.open.values()), D("10002.7"))

    def test_pause_cancels_everything_and_offers_nothing(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        e.run_cycle(bot())
        res = e.run_cycle(bot(enabled=False))
        self.assertEqual((res.status, ex.open, len(res.cancelled), res.placed), ("paused", {}, 8, []))
        self.assertEqual(res.available, D("10000"))

    def test_too_many_offers_are_consolidated(self):
        ex = FakeExchange("10000")
        for _ in range(3):
            ex.add_offer("1000", 6.0)
        e = engine(ex)
        res = e.run_cycle(bot(max_offers=3))
        self.assertEqual(len(res.cancelled), 3)
        self.assertEqual(len(ex.open), 3)
        self.assertEqual(sum(o.amount for o in ex.open.values()), D("10000"))

    def test_high_yield_uses_the_longest_period(self):
        ex = FakeExchange("10000", market=make_market(term={30: 9.5}))
        e = engine(ex)
        e.run_cycle(bot(mode="high_yield", max_period_days=30))
        self.assertTrue(ex.open and all(o.period == 30 for o in ex.open.values()))
        e.run_cycle(bot(mode="fast"))  # switching mode replaces the long offers with 2-day ones
        self.assertTrue(ex.open and all(o.period == 2 for o in ex.open.values()))
        self.assertEqual(sum(o.amount for o in ex.open.values()), D("10000"))

    def test_pricing_sees_the_whole_working_balance(self):
        market = make_market(term={30: 9.0})
        for trade_id, ago_ms in ((999, 1000), (998, 40 * 60_000)):  # 12% was paid in two separate waves
            market.trades.append(type(market.trades[0])(id=trade_id, mts=NOW_MS - ago_ms, amount=D(-20_000), rate=rate(12), period=30))
        small = FakeExchange("10000", market=market)
        engine(small).run_cycle(bot(mode="high_yield", max_period_days=30))
        large = FakeExchange("300000", market=market)
        engine(large).run_cycle(bot(mode="high_yield", max_period_days=30))
        self.assertEqual(max(o.rate for o in small.open.values()), rate(12).quantize(D("0.00000001")))
        self.assertLess(max(o.rate for o in large.open.values()), rate(10))
        again = engine(large)
        before = len(large.writes)
        again.run_cycle(bot(mode="high_yield", max_period_days=30))  # funds = idle + already offered: same band, no churn
        self.assertEqual(len(large.writes), before)

    def test_falls_back_when_the_wallet_gives_no_available_balance(self):
        ex = FakeExchange("10000")
        ex.report_available = False
        e = engine(ex)
        e.run_cycle(bot())
        self.assertIn("avail", ex.calls)
        self.assertEqual(sum(o.amount for o in ex.open.values()), D("10000"))

    def test_a_fill_between_the_two_reads_does_not_leave_impossible_totals(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        e.run_cycle(bot())
        taken = next(iter(ex.open.values()))
        list_loans = ex.lent

        def lent_after_a_fill(symbol):
            if taken.id in ex.open:  # the borrower takes the offer after the engine has listed the offers
                del ex.open[taken.id]
                ex.add_loan(str(taken.amount), 7.0, taken.period)
            return list_loans(symbol)

        ex.lent = lent_after_a_fill
        ex.calls.clear()
        writes = len(ex.writes)
        res = e.run_cycle(bot())
        self.assertEqual(ex.calls.count("offers"), 2)  # read again: the first list still had the taken offer
        self.assertEqual((res.lent, len(res.fills)), (taken.amount, 1))
        self.assertNotIn(taken.id, [o["id"] for o in res.offers])
        self.assertEqual(res.offered + res.lent + res.available, ex.balance)
        self.assertEqual((res.errors, len(ex.writes)), ([], writes))
        ex.calls.clear()
        e.run_cycle(bot())
        self.assertEqual(ex.calls.count("offers"), 1)  # an ordinary cycle lists the offers once


class CeilingTest(unittest.TestCase):
    """The reserve must hold even if the exchange's 'available' figure does not mean what we expect."""

    def exchange(self, balance="400000"):
        ex = FakeExchange(balance)
        ex.available_ignores_offers = True  # worst case: funds on offer are still reported as available
        return ex

    def test_never_offers_more_than_balance_minus_reserve(self):
        ex = self.exchange()
        e = engine(ex)
        s = bot(reserve=399000)
        first = e.run_cycle(s)
        self.assertEqual(sum(o.amount for o in ex.open.values()), D("1000"))
        for _ in range(5):  # every later cycle is told 400,000 is still available
            res = e.run_cycle(s)
            self.assertEqual(res.placed, [])
        self.assertEqual(sum(o.amount for o in ex.open.values()), D("1000"))
        self.assertEqual(first.errors, [])
        self.assertIn("限制掛單金額", res.note)

    def test_counts_funds_already_lent(self):
        ex = self.exchange()
        ex.add_loan("600", 8.0)
        e = engine(ex)
        e.run_cycle(bot(reserve=399000))
        self.assertEqual(sum(o.amount for o in ex.open.values()), D("400"))  # 1,000 allowed, 600 already lent
        e.run_cycle(bot(reserve=399000))
        self.assertEqual(sum(o.amount for o in ex.open.values()), D("400"))

    def test_cascade_cannot_grow_the_total(self):
        ex = self.exchange()
        now = {"ms": NOW_MS}
        e = Engine(ex, Store(":memory:"), live=True, clock=lambda: now["ms"] / 1000, sleep=lambda s: None)
        s = bot(reserve=399000)
        e.run_cycle(s)
        for _ in range(6):
            now["ms"] += 10 * 60_000
            ex.now_ms = now["ms"]
            e.run_cycle(s)
            self.assertLessEqual(sum(o.amount for o in ex.open.values()), D("1000"))

    def test_normal_exchange_is_unaffected(self):
        ex = FakeExchange("400000")
        res = engine(ex).run_cycle(bot(reserve=399000))
        self.assertEqual(sum(o.amount for o in ex.open.values()), D("1000"))
        self.assertEqual((ex.free, res.note), (D("399000"), ""))


class CascadeEngineTest(unittest.TestCase):
    def setUp(self):
        self.ex = FakeExchange("40000", market=make_market(term={30: 9.0}))
        self.now = NOW_MS
        self.engine = Engine(self.ex, Store(":memory:"), live=True, clock=lambda: self.now / 1000, sleep=lambda s: None)
        self.s = bot(mode="high_yield", max_period_days=30)

    def advance(self, minutes, s=None):
        self.now += minutes * 60_000
        self.ex.now_ms = self.now
        return self.engine.run_cycle(s or self.s)

    def rates(self):
        return sorted(o.rate for o in self.ex.open.values())

    def test_unfilled_offers_walk_down_and_then_rest(self):
        self.engine.run_cycle(self.s)
        first = self.rates()
        low, near = first[0], first[0] * D("1.005")
        self.assertEqual(len(first), 8)
        placed = dict(self.ex.open)

        writes = len(self.ex.writes)
        self.advance(10)
        self.assertEqual(len(self.ex.writes), writes)  # too early: nothing moves

        res = self.advance(20)  # half an hour after they were placed
        stepping = sorted(o.rate for o in placed.values() if o.rate > near)
        resting = [o for o in placed.values() if o.rate <= near]
        self.assertTrue(stepping and resting)
        self.assertTrue(all(self.ex.open.get(o.id) == o for o in resting))  # already at the cheapest rung: left where they are
        stepped = sorted(o.rate for i, o in self.ex.open.items() if i not in placed)
        self.assertEqual(len(stepped), len(stepping))
        for before, after in zip(stepping, stepped):
            self.assertTrue(low <= after < before, (before, after))
        moved = stepping
        self.assertEqual(len(res.cancelled), len(moved))
        self.assertTrue(all("階梯降價" in c["reason"] for c in res.cancelled))
        self.assertEqual((len(self.ex.open), sum(o.amount for o in self.ex.open.values())), (8, D("40000")))
        self.assertEqual(self.ex.free, D(0))

        for _ in range(12):
            self.advance(30)
        self.assertTrue(all(r <= near for r in self.rates()))  # everything reached the cheapest rung
        self.assertEqual(sum(o.amount for o in self.ex.open.values()), D("40000"))
        writes = len(self.ex.writes)
        self.advance(30)
        self.assertEqual(len(self.ex.writes), writes)  # and stays there

    def test_fast_mode_reaches_the_cheapest_rung_within_the_hour(self):
        fast = bot(mode="fast")
        self.engine.run_cycle(fast)
        first = self.rates()
        near = first[0] * D("1.005")
        self.assertTrue(all(o.period == 2 for o in self.ex.open.values()))
        self.assertGreater(first[-1], near)
        for _ in range(6):
            self.advance(10, fast)
        self.assertTrue(all(r <= near for r in self.rates()))
        self.assertEqual(sum(o.amount for o in self.ex.open.values()), D("40000"))

    def test_a_larger_reserve_shrinks_what_comes_back(self):
        self.engine.run_cycle(self.s)
        self.advance(30, bot(mode="high_yield", max_period_days=30, reserve=30000))
        self.assertGreaterEqual(self.ex.free, D("30000"))
        self.assertLessEqual(sum(o.amount for o in self.ex.open.values()), D("10000"))

    def test_new_funds_join_the_ladder_while_others_cascade(self):
        self.engine.run_cycle(bot(mode="high_yield", max_period_days=30, max_offers=4))
        taken = max(self.ex.open.values(), key=lambda o: o.rate)
        del self.ex.open[taken.id]  # one offer got filled ...
        self.ex.add_loan(str(taken.amount), 9.1, 30)
        self.ex.balance += D("5000")  # ... and fresh funds arrived
        self.advance(30, bot(mode="high_yield", max_period_days=30, max_offers=4))
        self.assertEqual(self.ex.free, D(0))
        self.assertLessEqual(len(self.ex.open), 4)
        self.assertEqual(sum(o.amount for o in self.ex.open.values()), D("35000"))


class FailureTest(unittest.TestCase):
    def test_a_refused_offer_stops_the_ladder_without_crashing(self):
        ex = FakeExchange("10000")
        ex.fail_submit_at = 3
        e = engine(ex)
        res = e.run_cycle(bot())
        self.assertEqual((res.status, len(ex.open), len(res.placed)), ("running", 2, 2))
        self.assertIn("not enough funding balance", res.note)
        failed = [a for a in e.store.recent_actions("t") if not a["ok"]]
        self.assertEqual(len(failed), 1)
        res = e.run_cycle(bot())  # the next cycle places the rest
        self.assertEqual(sum(o.amount for o in ex.open.values()), D("10000"))
        self.assertEqual(res.errors, [])

    def test_exchange_errors_become_an_error_status(self):
        ex = FakeExchange("10000")
        ex.fail_reads_with = BitfinexError("ERR_RATE_LIMIT", code="ERR_RATE_LIMIT", status=429)
        e = engine(ex)
        res = e.run_cycle(bot())
        self.assertEqual((res.status, ex.writes), ("error", []))
        self.assertIn("稍後自動重試", res.note)
        self.assertEqual(e.store.latest_snapshot("t")["status"], "error")

    def test_a_refusal_a_person_can_fix_says_what_to_do(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        e.run_cycle(bot())
        ex.fail_reads_with = BitfinexError("ip: invalid", code=10100, status=500)
        res = e.run_cycle(bot())
        self.assertEqual((res.status, res.errors, len(ex.open)), ("error", ["ip: invalid"], 8))  # nothing is touched
        self.assertTrue(res.note.startswith("交易所回應錯誤：ip: invalid。這把 API 金鑰限制了可以使用的 IP"))
        self.assertIn("機器人會自己恢復", res.note)
        ex.fail_reads_with = BitfinexError("apikey: digest invalid", code=10100)
        self.assertIn("API 金鑰或密鑰不被接受", e.run_cycle(bot()).note)
        ex.fail_reads_with = BitfinexError("nonce: small", code=10114)
        self.assertIn("另一個程式", e.run_cycle(bot()).note)
        ex.fail_reads_with = BitfinexError("zip: invalid tip", code=1)
        self.assertEqual(e.run_cycle(bot()).note, "交易所回應錯誤：zip: invalid tip")  # no advice for what is not understood
        ex.fail_reads_with = None
        self.assertEqual(e.run_cycle(bot()).status, "running")  # and it recovers by itself

    def test_unexpected_exceptions_are_contained(self):
        ex = FakeExchange("10000")
        ex.market = lambda symbol: 1 / 0  # type: ignore[method-assign]
        res = engine(ex).run_cycle(bot())
        self.assertEqual((res.status, ex.writes), ("error", []))
        self.assertIn("ZeroDivisionError", res.note)

    def test_no_funding_wallet(self):
        ex = FakeExchange("10000", currency="USD")
        res = engine(ex).run_cycle(bot())
        self.assertEqual((res.status, ex.writes), ("idle", []))

    def test_no_market_data_places_nothing_and_keeps_offers(self):
        ex = FakeExchange("10000")
        ex.add_offer("500", 6.0)
        ex.market_data = make_market(levels=0)
        ex.market_data.trades = []
        ex.market_data.ticker = type(ex.market_data.ticker)(None, None, None, None, None, None)
        res = engine(ex).run_cycle(bot())
        self.assertEqual((ex.writes, res.placed, len(res.offers)), ([], [], 1))


class RunnerTest(unittest.TestCase):
    def test_backs_off_after_errors_and_recovers(self):
        ex = FakeExchange("10000")
        config = Config.from_dict({"bots": [{"name": "t", "currency": "USDT", "mode": "fast"}]})
        runner = Runner(engine(ex), config)
        ex.fail_reads_with = BitfinexError("down", code="NETWORK")
        runner.tick()
        runner.tick()
        self.assertEqual((runner.failures, runner.delay()), (2, 240))
        ex.fail_reads_with = None
        runner.tick()
        self.assertEqual((runner.failures, runner.delay()), (0, 60))
        self.assertEqual(len(ex.open), 8)


class TwoLendersTest(unittest.TestCase):
    """A lender per currency on one account: each works only with its own wallet, offers and loans."""

    BOTS = [{"name": "USDT Lender", "currency": "USDT", "mode": "fast"}, {"name": "USD Lender", "currency": "USD", "mode": "fast"}]

    def account(self):
        ust, usd = FakeExchange("10000"), FakeExchange("6000", currency="USD", market=make_market(symbol="fUSD"))
        return ust, usd, Exchanges(ust, usd)

    def test_each_lender_offers_its_own_wallet_and_keeps_its_own_records(self):
        ust, usd, both = self.account()
        usd.add_loan("1000", 8.0)
        e = Engine(both, Store(":memory:"), live=True, clock=lambda: NOW_MS / 1000, sleep=lambda s: None)
        results = Runner(e, Config.from_dict({"bots": self.BOTS})).tick()
        self.assertEqual([(r.bot, r.status, r.balance, r.lent) for r in results], [("USDT Lender", "running", D("10000"), D(0)), ("USD Lender", "running", D("6000"), D("1000"))])
        self.assertEqual(sum(o.amount for o in ust.open.values()), D("10000"))
        self.assertEqual(sum(o.amount for o in usd.open.values()), D("5000"))
        self.assertEqual({o.symbol for o in ust.open.values()} | {o.symbol for o in usd.open.values()}, {"fUST", "fUSD"})
        self.assertFalse(set(ust.open) & set(usd.open))
        self.assertEqual((e.store.latest_snapshot("USDT Lender")["balance"], e.store.latest_snapshot("USD Lender")["balance"]), (10000, 6000))
        self.assertEqual(set(e.history), {"fUST", "fUSD"})  # the long view is kept per market

    def test_a_paused_lender_withdraws_only_its_own_currency(self):
        ust, usd, both = self.account()
        mine = ust.add_offer("500", 7.0)
        by_hand = usd.add_offer("700", 9.0)  # put there by the person before the USD lender existed
        e = Engine(both, Store(":memory:"), live=True, clock=lambda: NOW_MS / 1000, sleep=lambda s: None)
        bots = [self.BOTS[0], {**self.BOTS[1], "enabled": False}]
        results = Runner(e, Config.from_dict({"bots": bots})).tick()
        self.assertEqual([r.status for r in results], ["running", "paused"])
        self.assertEqual(usd.writes, [("cancel", by_hand.id)])
        self.assertEqual(usd.open, {})
        self.assertNotIn(("cancel", by_hand.id), ust.writes)
        self.assertTrue(ust.open and all(w[0] != "cancel" or w[1] == mine.id for w in ust.writes))

    def test_a_lender_added_while_running_joins_the_next_cycle_paused(self):
        ust, usd, both = self.account()
        e = Engine(both, Store(":memory:"), live=True, clock=lambda: NOW_MS / 1000, sleep=lambda s: None)
        config = Config.from_dict({"bots": [{**self.BOTS[0], "min_apr": 6.5, "max_apr": 9, "max_period_days": 14}]})
        runner = Runner(e, config)
        self.assertEqual([r.bot for r in runner.tick()], ["USDT Lender"])
        added = config.add_bot("USD")
        self.assertEqual((added.name, added.enabled, added.min_apr, added.max_apr, added.max_period_days), ("USD Lender", False, D("6.5"), D(9), 14))
        results = runner.tick()
        self.assertEqual([(r.bot, r.status) for r in results], [("USDT Lender", "running"), ("USD Lender", "paused")])
        self.assertEqual((usd.writes, results[1].balance), ([], D("6000")))  # nothing of its own on offer: nothing to withdraw, nothing placed

    def test_a_currency_with_no_funding_wallet_waits_without_touching_anything(self):
        ust = FakeExchange("10000")
        e = Engine(Exchanges(ust), Store(":memory:"), live=True, clock=lambda: NOW_MS / 1000, sleep=lambda s: None)
        runner = Runner(e, Config.from_dict({"bots": self.BOTS}))
        results = runner.tick()
        self.assertEqual([(r.bot, r.status) for r in results], [("USDT Lender", "running"), ("USD Lender", "idle")])
        self.assertIn("USD", results[1].note)
        self.assertEqual((runner.failures, len(ust.open)), (0, 8))

    def test_one_lender_failing_does_not_stop_the_other_but_both_then_wait_longer(self):
        ust, usd, both = self.account()
        usd.fail_reads_with = BitfinexError("down", code="NETWORK")
        e = Engine(both, Store(":memory:"), live=True, clock=lambda: NOW_MS / 1000, sleep=lambda s: None)
        runner = Runner(e, Config.from_dict({"bots": [self.BOTS[1], self.BOTS[0]]}))  # the failing one first
        results = runner.tick()
        self.assertEqual([(r.bot, r.status) for r in results], [("USD Lender", "error"), ("USDT Lender", "running")])
        self.assertEqual(len(ust.open), 8)
        self.assertEqual((runner.failures, runner.delay()), (1, 120))  # the wait after errors is shared by the whole loop


class HistoryEngineTest(unittest.TestCase):
    def test_every_cycle_stores_the_view_and_the_backfill_runs_once(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        config = Config.from_dict({"bots": [{"name": "t", "currency": "USDT", "mode": "fast", "min_apr": 7}]})
        runner = Runner(e, config)
        first = runner.tick()[0]
        self.assertNotIn("history", first.market)  # large: kept out of the per-cycle snapshots
        view = e.store.get_view("t", "history")
        floor = next(x for x in view["levels"] if "floor" in x["marks"])
        self.assertEqual((floor["volume"], view["own"], view["period"], view["as_of_ms"]), (65000.0, 10000.0, 2, NOW_MS))  # 2-day volume at 7% or more
        self.assertTrue(any("offer" in x["marks"] for x in view["levels"]))  # the offers this cycle placed
        calls = [c for c in ex.calls if c.startswith("trades")]
        self.assertEqual(len(calls), 1)  # one paged backfill, after the first cycle
        self.assertEqual(len(e.history["fUST"]), 120)
        runner.tick()
        self.assertEqual(len([c for c in ex.calls if c.startswith("trades")]), 1)  # later cycles only add the trades they fetch anyway

    def test_a_failing_backfill_never_stops_lending_and_is_retried_sooner(self):
        ex = FakeExchange("10000")
        ex.trades = lambda *a, **k: 1 / 0  # type: ignore[method-assign]
        e = engine(ex)
        runner = Runner(e, Config.from_dict({"bots": [{"name": "t", "currency": "USDT", "mode": "fast"}]}))
        results = runner.tick()
        self.assertEqual((results[0].status, len(ex.open)), ("running", 8))
        self.assertEqual(runner.failures, 0)
        self.assertIn("levels", e.store.get_view("t", "history"))  # still built from the trades the cycle read
        self.assertEqual(e._history_at["fUST"], NOW_MS / 1000 - 6 * 3600 + 300)  # due again in five minutes, not six hours

    def test_a_settings_change_cuts_the_backfill_short_and_it_is_retried(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        with mock.patch("bfxlender.marketview.HISTORY_PAGE", 50):  # 120 trades: three pages
            self.assertFalse(e.refresh_history("fUST", sleep=lambda seconds: True))  # woken during the first pause
            self.assertEqual((len(e.history["fUST"]), len([c for c in ex.calls if c.startswith("trades")])), (50, 1))
            self.assertEqual(e._history_at["fUST"], NOW_MS / 1000 - 6 * 3600 + 300)  # not counted as done
            self.assertFalse(e.refresh_history("fUST"))  # not due yet
            self.assertTrue(e.refresh_history("fUST", force=True))
        self.assertEqual((len(e.history["fUST"]), e._history_at["fUST"]), (120, NOW_MS / 1000))
        runner = Runner(e, Config.from_dict({"bots": [{"name": "t", "currency": "USDT", "mode": "fast"}]}))
        runner.wake()
        runner.tick()
        self.assertTrue(runner.wake_event.is_set())  # the loop still sees the wake and runs the next cycle at once

    def test_a_failing_summary_never_fails_the_cycle(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        with mock.patch("bfxlender.engine.history_summary", side_effect=ZeroDivisionError("boom")):
            res = e.run_cycle(bot())
        self.assertEqual((res.status, len(ex.open)), ("running", 8))
        self.assertEqual(e.store.get_view("t", "history"), {"error": "ZeroDivisionError: boom"})

    def test_views_replace_each_other(self):
        store = Store(":memory:")
        self.assertIsNone(store.get_view("t", "history"))
        store.set_view("t", "history", {"a": D("1.5")})
        store.set_view("t", "history", {"a": 2})
        store.set_view("other", "history", {"a": 3})
        self.assertEqual((store.get_view("t", "history"), store.get_view("other", "history")), ({"a": 2}, {"a": 3}))


class CeilingEngineTest(unittest.TestCase):
    def test_a_dearer_offer_is_replaced_at_the_maximum_and_then_stays(self):
        ex = FakeExchange("10000", market=make_market(term={30: 12.8}))
        ex.add_offer("10000", 12.78, period=30, age_min=5)
        e = engine(ex)
        self.assertEqual(e.run_cycle(bot(mode="high_yield", max_period_days=30, min_apr=12)).cancelled, [])  # no ceiling: the market supports it
        capped = bot(mode="high_yield", max_period_days=30, min_apr=12, max_apr=12)
        res = e.run_cycle(capped)
        self.assertEqual([c["reason"] for c in res.cancelled], ["高於你設的最高年化"])
        self.assertEqual([(o.amount, o.rate, o.period) for o in ex.open.values()], [(D(10000), D("0.00032877"), 30)])  # 12.00%
        self.assertEqual(res.anchors["ceiling_apr"], float(D("0.00032877") * 36500))
        again = e.run_cycle(capped)
        self.assertEqual((again.cancelled, again.placed, len(ex.open)), ([], [], 1))

    def test_offers_at_the_minimum_are_not_cancelled_every_cycle(self):
        ex = FakeExchange("10000", market=make_market(front_apr=5.0, short_apr=6.0))
        e = engine(ex)
        s = bot(min_apr=7)
        self.assertTrue(e.run_cycle(s).placed)
        second = e.run_cycle(s)
        self.assertEqual((second.cancelled, second.placed), ([], []))


class PermissionsTest(unittest.TestCase):
    GOOD = {"funding": (True, True), "wallets": (True, False), "history": (True, False), "withdraw": (False, False)}

    def test_minimal_key_is_accepted(self):
        self.assertEqual(judge_permissions(self.GOOD), ([], []))

    def test_withdrawal_permission_is_refused(self):
        for scope in ("withdraw", "ui_withdraw"):
            problems, _ = judge_permissions({**self.GOOD, scope: (False, True)})
            self.assertTrue(any("提款" in p for p in problems), scope)

    def test_missing_and_extra_permissions(self):
        problems, _ = judge_permissions({**self.GOOD, "funding": (True, False)})
        self.assertTrue(any("funding" in p for p in problems))
        problems, _ = judge_permissions({"funding": (True, True)})
        self.assertEqual(len(problems), 2)  # wallets and history are missing
        problems, warnings = judge_permissions({**self.GOOD, "orders": (True, True), "wallets": (True, True)})
        self.assertEqual((problems, len(warnings)), ([], 2))


class EarningsScheduleTest(unittest.TestCase):
    """Interest is read at start-up, then once a day at 09:31 Taiwan time (01:31 UTC), retrying until that day's payment shows."""

    def setUp(self):
        self.day0 = (NOW_MS // 1000) - (NOW_MS // 1000) % 86_400  # 00:00 UTC of the test day
        self.t = self.day0 + 3600  # 01:00 UTC = 09:00 Taiwan
        self.ex = FakeExchange("10000")
        self.e = Engine(self.ex, Store(":memory:"), live=True, clock=lambda: self.t, sleep=lambda s: None)

    def at(self, hh, mm):
        self.t = self.day0 + hh * 3600 + mm * 60

    def reads(self):
        return sum(1 for c in self.ex.calls if c.startswith("ledger:"))

    def pay(self, hh, mm, n, amount="1"):
        mts = (self.day0 + hh * 3600 + mm * 60) * 1000
        self.ex.ledger.append(LedgerEntry(n, "UST", "funding", mts, D(amount), D("10000"), "Margin Funding Payment on wallet funding"))

    def test_start_up_then_daily_at_0931_taiwan(self):
        self.pay(-23, 30, 1)  # yesterday's 09:30 payment
        self.assertEqual(self.e.sync_earnings("UST"), 1)  # first call: read at start-up
        self.at(1, 20)
        self.assertEqual(self.e.sync_earnings("UST"), 0)  # 09:20 Taiwan: nothing until 09:31
        self.assertEqual(self.reads(), 1)
        self.pay(1, 30, 2)  # today's payment booked at 09:30 Taiwan
        self.at(1, 30)
        self.assertEqual(self.e.sync_earnings("UST"), 0)
        self.assertEqual(self.reads(), 1)
        self.at(1, 31)
        self.assertEqual(self.e.sync_earnings("UST"), 1)  # 09:31 Taiwan: read, today's payment is in
        for hh, mm in ((1, 40), (5, 0), (12, 0), (23, 59), (25, 30)):
            self.at(hh, mm)
            self.assertEqual(self.e.sync_earnings("UST"), 0)  # done for the day, including 09:30 the next day
        self.assertEqual(self.reads(), 2)
        self.at(25, 31)
        self.e.sync_earnings("UST")
        self.assertEqual(self.reads(), 3)  # next day's 09:31

    def test_late_payment_is_retried_every_five_minutes_then_given_up(self):
        self.e.sync_earnings("UST")  # start-up at 09:00 Taiwan, nothing yet
        self.at(1, 31)
        self.assertEqual(self.e.sync_earnings("UST"), 0)  # payment not booked yet
        self.at(1, 34)
        self.e.sync_earnings("UST")
        self.assertEqual(self.reads(), 2)  # not before five minutes
        self.pay(1, 35, 7)
        self.at(1, 36)
        self.assertEqual(self.e.sync_earnings("UST"), 1)  # five minutes later: found
        self.at(1, 50)
        self.e.sync_earnings("UST")
        self.assertEqual(self.reads(), 3)
        # another day where the payment never shows: stops asking three hours after 09:31
        self.at(25, 31)
        self.e.sync_earnings("UST")
        for minute in range(36, 60 * 4, 5):
            self.t = self.day0 + 86_400 + 3600 + minute * 60
            self.e.sync_earnings("UST")
        reads = self.reads()
        self.at(30, 0)
        self.e.sync_earnings("UST")
        self.assertEqual(self.reads(), reads)

    def test_a_failed_read_is_tried_again(self):
        self.e.sync_earnings("UST")
        self.at(1, 31)
        with mock.patch.object(self.ex, "interest_ledger", side_effect=BitfinexError("down")):
            with self.assertRaises(BitfinexError):
                self.e.sync_earnings("UST")
        self.pay(1, 30, 9)
        self.at(1, 37)
        self.assertEqual(self.e.sync_earnings("UST"), 1)

    def test_force_reads_now(self):
        self.e.sync_earnings("UST")
        self.e.sync_earnings("UST", force=True)
        self.assertEqual(self.reads(), 2)


class EarningsTest(unittest.TestCase):
    def test_syncs_interest_payments_incrementally(self):
        ex = FakeExchange("10000")
        day = 86_400_000
        ex.ledger = [
            LedgerEntry(1, "UST", "funding", NOW_MS - 2 * day, D("2.0"), D("10002"), "Margin Funding Payment on wallet funding"),
            LedgerEntry(2, "UST", "funding", NOW_MS - day, D("2.5"), D("10004.5"), "Margin Funding Payment on wallet funding"),
            LedgerEntry(3, "UST", "margin", NOW_MS - day, D("9"), D("9"), "something on another wallet"),
            LedgerEntry(4, "UST", "funding", NOW_MS - day, D("-1"), D("1"), "a charge"),
        ]
        e = engine(ex)
        self.assertEqual(e.sync_earnings("UST"), 2)
        self.assertEqual(e.sync_earnings("UST"), 0)  # throttled
        ex.ledger.append(LedgerEntry(5, "UST", "funding", NOW_MS, D("3.0"), D("10007.5"), "Margin Funding Payment on wallet funding"))
        self.assertEqual(e.sync_earnings("UST", force=True), 1)
        self.assertEqual(ex.calls[-1], f"ledger:{NOW_MS - day + 1}")
        summary = e.store.earnings_summary("UST", NOW_MS)
        self.assertEqual((summary["payments"], summary["interest_30d"], summary["days_30d"]), (3, D("7.5"), 3))
        # day 1: 2 / 10000 ; day 2: 2.5 / 10002 ; day 3: 3 / 10004.5 -> average daily rate x 365 x 100
        expected = (D("2") / D("10000") + D("2.5") / D("10002") + D("3") / D("10004.5")) / 3 * 36500
        self.assertAlmostEqual(float(summary["apr_30d"]), float(expected), places=9)


class LastPayoutTest(unittest.TestCase):
    def test_the_snapshot_says_when_each_loan_was_last_paid(self):
        ex = FakeExchange("1000")
        ex.add_loan("300", 8.0)
        ex.add_loan("300", 8.0)
        ex.loans[0] = dataclasses.replace(ex.loans[0], last_payout_ms=NOW_MS - 3_600_000)
        e = engine(ex)
        res = e.run_cycle(bot())
        self.assertEqual([x["last_payout_ms"] for x in res.loans], [NOW_MS - 3_600_000, None])  # None: Bitfinex gave no time
        # the daily payout moves the time on: the loan is the same one, neither handed back nor new
        ex.loans[0] = dataclasses.replace(ex.loans[0], last_payout_ms=NOW_MS)
        res = e.run_cycle(bot())
        self.assertEqual((res.fills, res.returned), ([], []))
        self.assertEqual(res.loans[0]["last_payout_ms"], NOW_MS)


if __name__ == "__main__":
    unittest.main()
