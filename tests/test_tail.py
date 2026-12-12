"""The tail: a share of the funds kept on offer at rates only a squeeze reaches."""
import unittest
from decimal import Decimal
from types import SimpleNamespace

from bfxlender.api import RATE_STEP
from bfxlender.config import BotSettings, Config, ConfigError
from bfxlender.engine import Engine
from bfxlender.models import Loan, Offer, apr_percent
from bfxlender.notify import change_message, fill_message
from bfxlender.store import Store
from bfxlender.strategy import TAIL_PERIOD, compute_anchors, plan_tail, tail_band, tail_verdict

from .fake import NOW_MS, FakeExchange, make_market, rate

D = Decimal
TAIL_FROM = rate(100)  # the default lowest tail rate, before rounding to a tick


def bot(**kw) -> BotSettings:
    return BotSettings.from_dict({"name": "t", "currency": "USDT", "mode": "fast", **kw})


def engine(ex: FakeExchange, live: bool = True, clock=lambda: NOW_MS / 1000) -> Engine:
    return Engine(ex, Store(":memory:"), live=live, clock=clock, sleep=lambda s: None)


def tail_of(ex: FakeExchange) -> list[Offer]:
    return sorted((o for o in ex.open.values() if o.rate >= TAIL_FROM), key=lambda o: o.rate)


def rest_of(ex: FakeExchange) -> list[Offer]:
    return [o for o in ex.open.values() if o.rate < TAIL_FROM]


def total(offers) -> Decimal:
    return sum((o.amount for o in offers), D(0))


class SettingsTest(unittest.TestCase):
    def test_the_tail_is_off_unless_asked_for(self):
        s = bot()
        self.assertEqual((s.tail_share, s.tail_min_apr, s.tail_max_apr), (D(0), D(100), D(1000)))
        self.assertIsNone(tail_band(s))
        self.assertEqual(BotSettings.from_dict(s.to_dict()), s)  # the new fields survive a save

    def test_settings_that_make_no_sense_are_refused(self):
        for bad in ({"tail_share": -1}, {"tail_share": 101}, {"tail_min_apr": 0}, {"tail_max_apr": 2556},
                    {"tail_min_apr": 500, "tail_max_apr": 400}, {"tail_share": "lots"}):
            with self.assertRaises(ConfigError, msg=str(bad)):
                bot(**bad)

    def test_the_tail_must_start_above_ordinary_offers(self):
        with self.assertRaises(ConfigError):
            bot(tail_share=10, tail_min_apr=12, max_apr=12)
        with self.assertRaises(ConfigError):
            bot(tail_share=10, tail_min_apr=12.5, min_apr=12)
        bot(tail_share=10, tail_min_apr=13, max_apr=12)  # one point above is enough
        bot(tail_share=0, tail_min_apr=12, max_apr=12)  # switched off: nothing to collide with

    def test_the_dashboard_may_change_it(self):
        config = Config.from_dict({"bots": [{"name": "t", "currency": "USDT"}]})
        updated = config.update_bot("t", {"tail_share": 10, "tail_min_apr": 50, "tail_max_apr": 800})
        self.assertEqual((updated.tail_share, updated.tail_min_apr, updated.tail_max_apr), (D(10), D(50), D(800)))
        with self.assertRaises(ConfigError):
            config.update_bot("t", {"tail_max_apr": 20})  # under its own minimum
        self.assertEqual(config.bot("t").tail_max_apr, D(800))  # a refused change leaves the settings alone


class LayoutTest(unittest.TestCase):
    def test_rungs_run_from_the_lowest_to_the_highest_rate_in_equal_steps(self):
        s = bot(tail_share=10)
        low, high = tail_band(s)
        self.assertGreaterEqual(apr_percent(low), D(100))  # never a hair under what was asked for
        self.assertLess(apr_percent(low), D("100.001"))
        self.assertLessEqual(apr_percent(high), D(1000))
        plans = plan_tail(D(1000), s)
        self.assertEqual([p.amount for p in plans], [D(250)] * 4)
        self.assertEqual({(p.type, p.period, p.tier) for p in plans}, {("LIMIT", TAIL_PERIOD, "tail")})
        self.assertEqual((plans[0].rate, plans[-1].rate), (low, high))
        steps = [float(b.rate / a.rate) for a, b in zip(plans, plans[1:])]
        for step in steps:
            self.assertAlmostEqual(step, 10 ** (1 / 3), places=3)
        self.assertTrue(all(p.rate == p.rate.quantize(RATE_STEP) for p in plans))

    def test_small_amounts_use_fewer_rungs_and_nothing_is_lost(self):
        s = bot(tail_share=10)
        self.assertEqual(plan_tail(D("149.99"), s), [])
        one = plan_tail(D(299), s)
        self.assertEqual([(p.amount, p.rate) for p in one], [(D(299), tail_band(s)[0])])  # one offer: at the lowest rate
        three = plan_tail(D("500.000001"), s)
        self.assertEqual((len(three), total(three)), (3, D("500.000001")))
        self.assertEqual(plan_tail(D(5000), bot()), [])  # switched off

    def test_one_rate_for_the_whole_tail(self):
        plans = plan_tail(D(1000), bot(tail_share=10, tail_min_apr=300, tail_max_apr=300))
        self.assertEqual((len(plans), plans[0].amount), (1, D(1000)))

    def test_only_the_length_and_the_top_rate_can_take_a_tail_offer_off(self):
        s = bot(tail_share=10)
        low, high = tail_band(s)
        make = lambda r, period=TAIL_PERIOD: Offer(1, "fUST", D(250), r, period, "LIMIT", NOW_MS - 30 * 86_400_000)
        self.assertIsNone(tail_verdict(make(low), s))  # a month old and still fine
        self.assertIsNone(tail_verdict(make(high), s))
        self.assertIn("120", tail_verdict(make(low, 30), s).reason)
        self.assertIn("最高", tail_verdict(make(high + 2 * RATE_STEP), s).reason)

    def test_ordinary_offers_stop_under_the_tail(self):
        market = make_market(front_apr=6.0, short_apr=7.0)
        free = compute_anchors(market, bot(), NOW_MS, D(10_000))
        s = bot(tail_share=10, tail_min_apr=6.5, tail_max_apr=50)
        held = compute_anchors(market, s, NOW_MS, D(10_000))
        self.assertGreater(free.high, tail_band(s)[0])  # the market alone would go above it
        self.assertEqual(held.ceiling, tail_band(s)[0] - RATE_STEP)
        self.assertLessEqual(held.high, held.ceiling)
        self.assertTrue(any("尾單最低年化" in n for n in held.notes))
        capped = compute_anchors(market, bot(tail_share=10, max_apr=6.2), NOW_MS, D(10_000))
        self.assertLess(capped.ceiling, rate(6.3))  # the person's own maximum is lower: it still rules


class CycleTest(unittest.TestCase):
    def test_a_share_of_the_funds_is_parked_and_then_left_alone(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        res = e.run_cycle(bot(tail_share=10))
        tail = tail_of(ex)
        self.assertEqual([(o.amount, o.period) for o in tail], [(D(250), 120)] * 4)
        self.assertEqual((total(rest_of(ex)), len(rest_of(ex)), ex.free), (D(9000), 8, D(0)))
        self.assertTrue(all(o.period == 2 for o in rest_of(ex)))
        self.assertEqual(res.tail, {"share": 10.0, "target": D(1000), "lent": D(0), "offered": D(1000), "min_apr": res.tail["min_apr"], "max_apr": res.tail["max_apr"]})
        self.assertAlmostEqual(res.tail["min_apr"], 100, places=2)
        self.assertEqual(sum(1 for o in res.offers if o.get("tail")), 4)
        self.assertEqual(len([p for p in res.placed if p["tier"] == "tail"]), 4)
        writes = len(ex.writes)
        again = e.run_cycle(bot(tail_share=10))
        self.assertEqual((len(ex.writes), again.cancelled, again.placed), (writes, [], []))  # no churn
        self.assertEqual(again.tail["offered"], D(1000))

    def test_tail_offers_wait_while_ordinary_ones_are_repriced(self):
        ex = FakeExchange("10000")
        now = [NOW_MS / 1000]
        e = engine(ex, clock=lambda: now[0])
        s = bot(tail_share=10, max_apr=8)  # the ceiling is for ordinary offers only
        e.run_cycle(s)
        parked = {o.id for o in tail_of(ex)}
        self.assertEqual(len(parked), 4)
        now[0] += 6 * 3600  # hours later, and the market has fallen
        ex.market_data = make_market(front_apr=4.0, short_apr=4.5, now_ms=int(now[0] * 1000))
        res = e.run_cycle(s)
        self.assertEqual(len(res.cancelled), 8)
        self.assertEqual({o.id for o in tail_of(ex)}, parked)  # the same four offers, never touched
        self.assertTrue(all(o.rate <= rate(8) for o in rest_of(ex)))

    def test_switching_it_on_takes_the_share_out_of_resting_offers(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        e.run_cycle(bot())
        self.assertEqual((len(ex.open), tail_of(ex)), (8, []))
        dearest = sorted(ex.open.values(), key=lambda o: o.rate)[-2:]
        res = e.run_cycle(bot(tail_share=20))
        self.assertEqual({c["id"] for c in res.cancelled}, {o.id for o in dearest})  # only as many as it needs, dearest first
        self.assertEqual({c["reason"] for c in res.cancelled}, {"挪給尾單"})
        self.assertEqual((total(tail_of(ex)), total(rest_of(ex)), ex.free), (D(2000), D(8000), D(0)))

    def test_what_a_squeeze_lent_out_of_the_tail_still_counts(self):
        ex = FakeExchange("10000")
        ex.add_loan("1000", 300, period=120)
        res = engine(ex).run_cycle(bot(tail_share=10))
        self.assertEqual((tail_of(ex), total(rest_of(ex))), ([], D(9000)))  # nothing more is parked on top of it
        self.assertEqual((res.tail["lent"], res.tail["offered"]), (D(1000), D(0)))
        self.assertTrue(res.loans[0]["tail"])

    def test_a_filled_tail_offer_is_reported_and_replaced_when_the_money_is_back(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        e.run_cycle(bot(tail_share=10))
        taken = tail_of(ex)[0]
        del ex.open[taken.id]  # a squeeze reached the cheapest tail offer
        ex.loans.append(Loan(id=900, symbol="fUST", amount=taken.amount, rate=taken.rate, period=120, opened_ms=NOW_MS, rate_type="FIXED", kind="credit"))
        writes = len(ex.writes)
        res = e.run_cycle(bot(tail_share=10))
        self.assertEqual([(f["amount"], f.get("tail")) for f in res.fills], [(D(250), True)])
        self.assertEqual((len(ex.writes), res.tail["lent"], res.tail["offered"]), (writes, D(250), D(750)))  # the other three wait on
        self.assertIn("尾單", fill_message("t", "UST", res))
        kept = {o.id for o in tail_of(ex)}
        ex.loans.clear()  # the borrower hands it back
        res = e.run_cycle(bot(tail_share=10))
        self.assertEqual(res.cancelled, [])
        self.assertEqual((len(tail_of(ex)), total(tail_of(ex))), (4, D(1000)))
        self.assertTrue(kept <= {o.id for o in tail_of(ex)})  # the resting offers kept their place in the queue
        self.assertEqual(ex.free, D(0))

    def test_money_that_comes_back_goes_to_the_tail_first(self):
        ex = FakeExchange("10000")
        ex.add_loan("9500", 7.0)
        e = engine(ex)
        res = e.run_cycle(bot(tail_share=10))
        self.assertEqual((len(tail_of(ex)), total(tail_of(ex)), rest_of(ex)), (3, D(500), []))  # all 500 that is free
        self.assertEqual(res.tail["target"], D(1000))
        first = {o.id for o in tail_of(ex)}
        ex.loans.clear()
        e.run_cycle(bot(tail_share=10))
        self.assertEqual((len(tail_of(ex)), total(tail_of(ex)), total(rest_of(ex))), (6, D(1000), D(9000)))
        self.assertTrue(first <= {o.id for o in tail_of(ex)})
        writes = len(ex.writes)
        e.run_cycle(bot(tail_share=10))
        self.assertEqual(len(ex.writes), writes)

    def test_many_small_top_ups_are_gathered_into_one_layout(self):
        ex = FakeExchange("10000")
        for _ in range(7):
            ex.add_offer("150", 100.5, period=120)
        res = engine(ex).run_cycle(bot(tail_share=20))
        self.assertEqual(len([c for c in res.cancelled if c["reason"] == "重新配置尾單"]), 7)
        self.assertEqual([(o.amount, o.period) for o in tail_of(ex)], [(D(500), 120)] * 4)
        self.assertEqual((total(rest_of(ex)), ex.free), (D(8000), D(0)))

    def test_a_lower_share_shrinks_the_tail_and_the_rest_goes_to_work(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        e.run_cycle(bot(tail_share=10))
        e.run_cycle(bot(tail_share=2))
        self.assertEqual((len(tail_of(ex)), total(tail_of(ex))), (1, D(200)))
        self.assertEqual((total(rest_of(ex)), ex.free), (D(9800), D(0)))

    def test_switching_it_off_puts_everything_back_to_work(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        e.run_cycle(bot(tail_share=10))
        res = e.run_cycle(bot())
        self.assertEqual((tail_of(ex), total(ex.open.values()), ex.free), ([], D(10000), D(0)))
        self.assertEqual(res.tail, {})
        self.assertFalse(any(o.get("tail") for o in res.offers))

    def test_it_is_a_share_of_what_may_be_lent(self):
        ex = FakeExchange("10000")
        res = engine(ex).run_cycle(bot(tail_share=20, reserve=2500))
        self.assertEqual((total(tail_of(ex)), total(rest_of(ex)), ex.free), (D(1500), D(6000), D(2500)))
        self.assertEqual(res.tail["target"], D(1500))

    def test_a_larger_reserve_takes_ordinary_offers_before_the_tail(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        e.run_cycle(bot(tail_share=10))
        parked = {o.id for o in tail_of(ex)}
        e.run_cycle(bot(tail_share=10, reserve=500))  # the tail's share falls by 50: not worth laying it out again
        self.assertEqual({o.id for o in tail_of(ex)}, parked)
        self.assertGreaterEqual(ex.free, D(500))
        self.assertLessEqual(total(ex.open.values()), D(9500))

    def test_a_day_of_interest_does_not_move_anything(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        e.run_cycle(bot(tail_share=10))
        ex.balance += D("27.4")
        writes = len(ex.writes)
        res = e.run_cycle(bot(tail_share=10))
        self.assertEqual((len(ex.writes), res.cancelled, res.placed), (writes, [], []))

    def test_a_refused_tail_offer_does_not_hold_back_the_rest(self):
        ex = FakeExchange("10000")
        ex.fail_submit_at = 9  # the eight ordinary offers go first
        e = engine(ex)
        res = e.run_cycle(bot(tail_share=10))
        self.assertEqual((total(rest_of(ex)), tail_of(ex)), (D(9000), []))
        self.assertTrue(res.errors)
        e.run_cycle(bot(tail_share=10))  # tried again on the next cycle
        self.assertEqual((total(tail_of(ex)), ex.free), (D(1000), D(0)))

    def test_pausing_takes_the_tail_off_too(self):
        ex = FakeExchange("10000")
        e = engine(ex)
        e.run_cycle(bot(tail_share=10))
        res = e.run_cycle(bot(tail_share=10, enabled=False))
        self.assertEqual((ex.open, res.status, ex.free), ({}, "paused", D(10000)))

    def test_a_dry_run_only_plans_it(self):
        ex = FakeExchange("10000")
        res = engine(ex, live=False).run_cycle(bot(tail_share=10))
        self.assertEqual(ex.writes, [])
        self.assertEqual(sum(p["amount"] for p in res.placed if p["tier"] == "tail"), D(1000))
        self.assertEqual(sum(p["amount"] for p in res.placed if p["tier"] != "tail"), D(9000))
        self.assertEqual(res.tail["offered"], D(0))  # the dashboard shows what is really on the exchange

    def test_with_the_tail_off_nothing_changes(self):
        with_field, without = FakeExchange("10000"), FakeExchange("10000")
        engine(with_field).run_cycle(bot(tail_share=0, tail_min_apr=50))
        engine(without).run_cycle(bot())
        self.assertEqual(with_field.writes, without.writes)


class MessageTest(unittest.TestCase):
    def test_tail_offers_are_named_in_the_change_message(self):
        result = SimpleNamespace(live=True, status="running", errors=[], cancelled=[], lent=D(0), offered=D(1000), available=D(0), fills=[], returned=[],
                                 placed=[{"amount": D(250), "apr": 100.0, "period": 120, "type": "LIMIT", "tier": "tail"},
                                         {"amount": D(750), "apr": 7.0, "period": 2, "type": "LIMIT", "tier": "fast"}])
        text = change_message("t", "UST", result)
        self.assertIn("250.00 @ 年化 100.00%，120 天（尾單）", text)
        self.assertIn("750.00 @ 年化 7.00%，2 天\n", text)


if __name__ == "__main__":
    unittest.main()
