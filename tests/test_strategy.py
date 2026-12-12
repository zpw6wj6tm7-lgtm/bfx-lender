import unittest
from unittest import mock
from decimal import Decimal

from bfxlender.api import RATE_STEP
from bfxlender.config import BotSettings
from bfxlender.models import Market, Offer, Ticker, Trade, apr_percent
from bfxlender.strategy import compute_anchors, offer_verdict, plan_offers, rate_at_depth, rate_for_repeats

from .fake import NOW_MS, make_market, rate

D = Decimal


def bot(**kw) -> BotSettings:
    return BotSettings.from_dict({"name": "t", "currency": "USDT", **kw})


def offer(apr: float, period: int = 2, age_min: int = 0, kind: str = "LIMIT") -> Offer:
    return Offer(id=1, symbol="fUST", amount=D(500), rate=rate(apr) if kind == "LIMIT" else D(0), period=period, type=kind, created_ms=NOW_MS - age_min * 60_000)


class FastModeTest(unittest.TestCase):
    # make_market(): 120,000 of 2-day trades in the last hour at 6.75%-7.25% (about 2,017 a minute),
    # and offer-book levels of 20,000 each, rising from 6.0% in steps of 0.1%.

    def setUp(self):
        self.s = bot(mode="fast")
        self.market = make_market()
        self.a = compute_anchors(self.market, self.s, NOW_MS)

    def assertRate(self, actual, apr, ticks_below=1):
        """`actual` is `ticks_below` ticks under the given APR (a tick is 0.000365% a year)."""
        self.assertAlmostEqual(float(apr_percent(actual + RATE_STEP * ticks_below)), apr, delta=1e-5)

    def test_band_is_what_recent_borrowers_paid_capped_by_the_book(self):
        self.assertAlmostEqual(float(self.a.flow_per_min), 2016.8, delta=0.1)
        # an hour of demand (121,008) reaches the seventh book level (6.6%): cheaper than the 7.00% median paid
        self.assertEqual(self.a.low, self.market.offers[6].rate - RATE_STEP)
        self.assertRate(self.a.low, 6.6)
        # the dearest quarter of the volume traded at 7.15% or more
        self.assertRate(self.a.high, 7.15)
        self.assertEqual((self.a.period, self.a.cascade_minutes, self.a.cascade_keep), (2, 10, D("0.5")))

    def test_a_thin_book_leaves_the_price_to_demand(self):
        a = compute_anchors(make_market(level_amount=5_000), self.s, NOW_MS)  # an hour of demand would reach 8.4%
        self.assertRate(a.low, 7.00)
        self.assertRate(a.high, 7.15)

    def test_a_book_full_of_cheap_offers_pulls_the_price_down(self):
        a = compute_anchors(make_market(level_amount=200_000), self.s, NOW_MS)
        self.assertRate(a.low, 6.0)
        self.assertRate(a.high, 7.15)

    def test_a_larger_balance_asks_less(self):
        thin = make_market(level_amount=5_000)
        small = compute_anchors(thin, self.s, NOW_MS, D(1_000))
        large = compute_anchors(thin, self.s, NOW_MS, D(100_000))
        self.assertRate(small.low, 7.00)
        self.assertRate(small.high, 7.15)
        self.assertRate(large.low, 6.80)  # about 100,000 an hour traded at 6.80% or more
        self.assertRate(large.high, 7.05)  # about 50,000 an hour at 7.05% or more

    def test_never_dearer_than_the_median_even_for_a_tiny_balance(self):
        a = compute_anchors(make_market(level_amount=5_000), self.s, NOW_MS, D(150))
        self.assertRate(a.low, 7.00)

    def test_ladder_spends_exactly_the_amount_inside_the_band(self):
        plans = plan_offers(D("10000.123456"), self.a, self.s)
        self.assertEqual(sum(p.amount for p in plans), D("10000.123456"))
        self.assertEqual(len(plans), 8)
        self.assertTrue(all(p.period == 2 and p.type == "LIMIT" and p.amount >= 150 for p in plans))
        self.assertEqual((plans[0].rate, plans[-1].rate), (self.a.low.quantize(RATE_STEP), self.a.high.quantize(RATE_STEP)))
        self.assertEqual([p.rate for p in plans], sorted(p.rate for p in plans))

    def test_small_amounts(self):
        self.assertEqual(plan_offers(D("149.99"), self.a, self.s), [])
        one = plan_offers(D("299"), self.a, self.s)
        self.assertEqual([(p.amount, p.rate) for p in one], [(D("299"), self.a.low.quantize(RATE_STEP))])
        two = plan_offers(D("400"), self.a, self.s)
        self.assertEqual([p.amount for p in two], [D("200"), D("200")])

    def test_slots_limit_the_number_of_offers(self):
        self.assertEqual(len(plan_offers(D("10000"), self.a, self.s, slots=3)), 3)
        self.assertEqual(plan_offers(D("10000"), self.a, self.s, slots=0), [])

    def test_minimum_apr_lifts_and_merges_rungs(self):
        s = bot(mode="fast", min_apr=8)
        plans = plan_offers(D("10000"), compute_anchors(self.market, s, NOW_MS), s)
        self.assertEqual([(p.amount, p.rate) for p in plans], [(D("10000"), rate(8).quantize(RATE_STEP))])

    def test_no_book_means_no_offers(self):
        empty = Market(symbol="fUST", ticker=Ticker(rate(9), None, None, None, None, None), offers=[], trades=self.market.trades)
        a = compute_anchors(empty, self.s, NOW_MS)
        self.assertIsNone(a.low)
        self.assertEqual(plan_offers(D("10000"), a, self.s), [])

    def test_thin_trade_data_falls_back_to_book_depth(self):
        quiet = make_market()
        quiet.trades = quiet.trades[:5]
        a = compute_anchors(quiet, self.s, NOW_MS)
        self.assertIsNone(a.flow_per_min)
        self.assertEqual(a.low, quiet.offers[2].rate - RATE_STEP)  # 50,000 deep
        self.assertEqual(a.high, quiet.offers[9].rate)  # 200,000 deep
        self.assertTrue(a.notes)

    def test_rate_at_depth(self):
        self.assertIsNone(rate_at_depth([], D(1)))
        self.assertEqual(rate_at_depth(self.market.offers, D(10**9)), self.market.offers[-1].rate)


class HighYieldModeTest(unittest.TestCase):
    # make_market(term={120: 12.0, 30: 9.0}) holds 120,000 of 2-day trades near 7%,
    # 200,000 of 30-day trades at 8.8%-9.2% and 200,000 of 120-day trades at 11.8%-12.2%.

    def test_prices_where_enough_volume_traded_for_the_size(self):
        s = bot(mode="high_yield", max_period_days=120)
        market = make_market(term={120: 12.0, 30: 9.0})
        small = compute_anchors(market, s, NOW_MS, D(10_000))
        big = compute_anchors(market, s, NOW_MS, D(100_000))
        self.assertEqual((small.period, big.period), (120, 120))
        # small: the funds count as at least 2% of all volume (10,400); lending that twice and four
        # times over, from separate five-minute waves, still lands inside the dearest trades
        self.assertEqual(small.low, rate("12.10"))
        self.assertEqual(small.high, rate("12.15"))
        # big: 2 x 100,000 needs every 12% trade; 4 x 100,000 needs every 12% and every 9% trade
        self.assertEqual(big.high, rate("11.80"))
        self.assertEqual(big.low, rate("8.80"))
        self.assertLess(big.low, small.low)  # the more there is to lend, the less it asks
        plans = plan_offers(D("100000"), big, s)
        self.assertTrue(all(p.period == 120 for p in plans))
        self.assertEqual(sum(p.amount for p in plans), D("100000"))

    def test_only_counts_borrowers_the_offer_could_serve(self):
        s = bot(mode="high_yield", max_period_days=30)
        a = compute_anchors(make_market(term={120: 12.0, 30: 9.0}), s, NOW_MS, D(10_000))
        self.assertEqual(a.period, 30)
        self.assertLess(a.high, rate("9.5"))  # 120-day demand at 12% is out of reach for a 30-day offer
        self.assertGreater(a.low, rate("8.5"))

    def test_one_large_trade_does_not_set_the_price(self):
        s = bot(mode="high_yield", max_period_days=30)
        market = make_market()
        market.trades.append(Trade(id=999, mts=NOW_MS - 1000, amount=D(-106_000), rate=rate(12), period=30))
        a = compute_anchors(market, s, NOW_MS, D(400_000))
        # 226,000 traded in total, less than the 400,000 to place: price where the volume is, not at 12%
        self.assertLess(a.high, rate(8))
        modest = compute_anchors(market, s, NOW_MS, D(50_000))
        self.assertLess(modest.high, rate(8))  # one wave lends 50,000 once, however much it took: not a price yet
        market.trades.append(Trade(id=998, mts=NOW_MS - 40 * 60_000, amount=D(-60_000), rate=rate(12), period=30))
        twice = compute_anchors(market, s, NOW_MS, D(50_000))
        self.assertEqual(twice.high, rate(12))  # 12% came round again forty minutes apart: lent twice over
        self.assertLess(twice.low, rate(8))  # but not four times

    def test_one_wave_counts_once_however_much_it_took(self):
        s = bot(mode="high_yield", max_period_days=30)
        calm = compute_anchors(make_market(term={30: 9.0}), s, NOW_MS, D(40_000))
        self.assertEqual((calm.low, calm.high), (rate("8.85"), rate("9.05")))
        swept = make_market(term={30: 9.0})  # then somebody takes a million at 12% within six seconds
        swept.trades += [Trade(id=5000 + i, mts=NOW_MS - 90_000 - i * 300, amount=D(-50_000), rate=rate(12), period=30) for i in range(20)]
        a = compute_anchors(swept, s, NOW_MS, D(40_000))
        self.assertEqual((a.low, a.high), (rate("8.90"), rate("9.15")))  # it lends the 40,000 once: the band barely moves
        self.assertIn("同一波借款最多算一次", a.basis)
        for k, minutes in enumerate((25, 45, 65)):  # 12% comes round in three more waves
            swept.trades.append(Trade(id=6000 + k, mts=NOW_MS - minutes * 60_000, amount=D(-50_000), rate=rate(12), period=30))
        again = compute_anchors(swept, s, NOW_MS, D(40_000))
        self.assertEqual((again.low, again.high), (rate(12), rate(12)))  # four waves: lent four times over at 12%

    def test_rate_for_repeats(self):
        def t(i, minutes, amount, apr):
            return Trade(id=i, mts=NOW_MS - minutes * 60_000, amount=D(-amount), rate=rate(apr), period=2)

        trades = [t(1, 1, 500, 12), t(2, 2, 500, 11), t(3, 21, 100, 12), t(4, 41, 100, 10), t(5, 61, 100, 9)]
        self.assertEqual(rate_for_repeats(trades, D(100), D(1)), rate(12))
        self.assertEqual(rate_for_repeats(trades, D(100), D(2)), rate(12))  # two separate waves reached 12%
        self.assertEqual(rate_for_repeats(trades, D(100), D(3)), rate(10))  # the 11% is the first wave again
        self.assertEqual(rate_for_repeats(trades, D(100), D(4)), rate(9))
        self.assertEqual(rate_for_repeats(trades, D(100), D(5)), rate(9))  # never that much: the lowest traded rate
        self.assertEqual(rate_for_repeats(trades, D(1000), D(1)), rate(11))  # nothing capped: plain volume, 500 + 100 + 500
        self.assertEqual(rate_for_repeats(trades, D(0), D(4)), rate(12))
        self.assertEqual(rate_for_repeats(trades, D(100), D(2), window_ms=3_600_000), rate(9))  # an hour as one wave

    def test_falls_back_to_frr_with_too_few_trades(self):
        s = bot(mode="high_yield", max_period_days=30)
        quiet = make_market(frr_apr=9.0)
        quiet.trades = quiet.trades[:5]
        a = compute_anchors(quiet, s, NOW_MS, D(10_000))
        self.assertEqual(a.low, rate(9.0))
        self.assertEqual(a.high, a.low * D("1.15"))
        self.assertIn("FRR", a.basis)

    def test_never_cheaper_than_the_short_market_front(self):
        s = bot(mode="high_yield", max_period_days=30)
        a = compute_anchors(make_market(front_apr=10.0, term={30: 8.0}), s, NOW_MS, D(10_000))
        self.assertEqual(a.low, rate(10.0) - RATE_STEP)
        self.assertGreaterEqual(a.high, a.low)

    def test_still_prices_from_frr_when_the_book_is_empty(self):
        s = bot(mode="high_yield", max_period_days=30)
        empty = Market(symbol="fUST", ticker=Ticker(rate(9), None, None, None, None, None))
        a = compute_anchors(empty, s, NOW_MS)
        self.assertEqual(a.low, rate(9))
        nothing = Market(symbol="fUST", ticker=Ticker(None, None, None, None, None, None))
        self.assertEqual(plan_offers(D("5000"), compute_anchors(nothing, s, NOW_MS), s), [])


def reason(verdict):
    return "" if verdict is None else verdict.reason


class VerdictTest(unittest.TestCase):
    def setUp(self):
        self.s = bot(mode="fast")
        self.a = compute_anchors(make_market(), self.s, NOW_MS)  # band 6.6% - 7.15%, tolerance 5%

    def test_keeps_offers_inside_the_band(self):
        for apr in (6.6, 7.1, 6.3):  # 6.3% is within 5% below the band
            self.assertIsNone(offer_verdict(offer(apr), self.a, self.s, NOW_MS), apr)

    def test_replaces_offers_the_market_left_behind(self):
        self.assertIn("高於", reason(offer_verdict(offer(7.6), self.a, self.s, NOW_MS)))
        self.assertIn("低於", reason(offer_verdict(offer(6.0), self.a, self.s, NOW_MS)))
        self.assertIn("天數", reason(offer_verdict(offer(6.6, period=30), self.a, self.s, NOW_MS)))
        self.assertIn("FRR", reason(offer_verdict(offer(0, kind="FRRDELTAVAR"), self.a, self.s, NOW_MS)))

    def test_fast_offers_step_halfway_down_every_ten_minutes(self):
        self.assertIsNone(offer_verdict(offer(7.1, age_min=9), self.a, self.s, NOW_MS))
        v = offer_verdict(offer(7.1, age_min=10), self.a, self.s, NOW_MS)
        self.assertIn("階梯降價", v.reason)
        self.assertEqual(v.new_rate, (self.a.low + (rate(7.1) - self.a.low) * D("0.5")).quantize(RATE_STEP))
        self.assertIsNone(offer_verdict(offer(6.6, age_min=999), self.a, self.s, NOW_MS))  # at the cheapest rung: wait

    def test_minimum_apr(self):
        s = bot(mode="fast", min_apr=8)
        a = compute_anchors(make_market(), s, NOW_MS)
        self.assertIn("最低年化", reason(offer_verdict(offer(6.6), a, s, NOW_MS)))
        self.assertIsNone(offer_verdict(offer(8.0, age_min=999), a, s, NOW_MS))

    def test_without_market_data_offers_are_left_alone(self):
        nothing = Market(symbol="fUST", ticker=Ticker(None, None, None, None, None, None))
        a = compute_anchors(nothing, self.s, NOW_MS)
        self.assertIsNone(offer_verdict(offer(3.0, age_min=999), a, self.s, NOW_MS))
        self.assertIn("天數", reason(offer_verdict(offer(3.0, period=30), a, self.s, NOW_MS)))


class CascadeTest(unittest.TestCase):
    def setUp(self):
        self.s = bot(mode="high_yield", max_period_days=30)
        # 200,000 of 30-day trades at 8.8%-9.2%: with 40,000 to place the band is 8.85% - 9.05%
        self.a = compute_anchors(make_market(term={30: 9.0}), self.s, NOW_MS, D(40_000))

    def test_band_and_step_interval(self):
        self.assertEqual((self.a.low, self.a.high, self.a.cascade_minutes), (rate("8.85"), rate("9.05"), 30))

    def test_waits_for_the_interval(self):
        self.assertIsNone(offer_verdict(offer(9.15, period=30, age_min=29), self.a, self.s, NOW_MS))

    def test_steps_thirty_percent_of_the_way_down(self):
        v = offer_verdict(offer(9.15, period=30, age_min=30), self.a, self.s, NOW_MS)
        self.assertIn("階梯降價", v.reason)
        expected = (self.a.low + (rate("9.15") - self.a.low) * D("0.7")).quantize(RATE_STEP)
        self.assertEqual(v.new_rate, expected)
        self.assertTrue(self.a.low < v.new_rate < rate("9.15"))
        self.assertIn("9.15%", v.reason)
        self.assertIn("9.06%", v.reason)

    def test_snaps_to_the_cheapest_rung_and_then_stops(self):
        near = offer_verdict(offer(8.90, period=30, age_min=45), self.a, self.s, NOW_MS)
        self.assertEqual(near.new_rate, self.a.low.quantize(RATE_STEP))
        self.assertIsNone(offer_verdict(offer(8.86, period=30, age_min=999), self.a, self.s, NOW_MS))
        self.assertIsNone(offer_verdict(offer(8.85, period=30, age_min=999), self.a, self.s, NOW_MS))

    def test_never_steps_below_the_minimum_apr(self):
        s = bot(mode="high_yield", max_period_days=30, min_apr=9.0)
        a = compute_anchors(make_market(term={30: 9.0}), s, NOW_MS, D(40_000))
        v = offer_verdict(offer(9.15, period=30, age_min=60), a, s, NOW_MS)
        self.assertGreaterEqual(v.new_rate, rate("9.0").quantize(RATE_STEP))
        self.assertIsNone(offer_verdict(offer(9.0, period=30, age_min=999), a, s, NOW_MS))

    def test_small_remainders_are_left_to_fill(self):
        tiny = Offer(id=1, symbol="fUST", amount=D(100), rate=rate("9.15"), period=30, type="LIMIT", created_ms=NOW_MS - 3_600_000)
        self.assertIsNone(offer_verdict(tiny, self.a, self.s, NOW_MS))

    def test_other_reasons_still_win(self):
        self.assertIn("天數", reason(offer_verdict(offer(9.15, period=2, age_min=60), self.a, self.s, NOW_MS)))
        far = offer_verdict(offer(11.0, period=30, age_min=60), self.a, self.s, NOW_MS)
        self.assertIn("高於", far.reason)
        self.assertIsNone(far.new_rate)


class CeilingTest(unittest.TestCase):
    # 30-day borrowers paid about 12.8% for 200,000: far more than the 10,000 the bot has.

    def placed(self, plan):
        return Offer(id=9, symbol="fUST", amount=plan.amount, rate=plan.rate, period=plan.period, type="LIMIT", created_ms=NOW_MS - 999 * 60_000)

    def test_no_offer_above_the_maximum(self):
        market = make_market(term={30: 12.8})
        free = compute_anchors(market, bot(max_period_days=30, min_apr=12), NOW_MS, D(10000))
        self.assertGreater(apr_percent(free.low), D("12.5"))  # without a ceiling the bot asks what the market paid
        self.assertIsNone(free.ceiling)
        s = bot(max_period_days=30, min_apr=12, max_apr=12)
        a = compute_anchors(market, s, NOW_MS, D(10000))
        self.assertEqual((a.low, a.high, a.ceiling), (D("0.00032877"),) * 3)  # 12.0001%: the tick at the minimum
        self.assertTrue(any("最高年化 12%" in n for n in a.notes))
        plans = plan_offers(D(10000), a, s)
        self.assertEqual([(p.amount, p.rate, p.period) for p in plans], [(D(10000), D("0.00032877"), 30)])
        self.assertIsNone(offer_verdict(self.placed(plans[0]), a, s, NOW_MS))  # what it places, it keeps
        self.assertEqual(reason(offer_verdict(offer(12.78, period=30), a, s, NOW_MS)), "高於你設的最高年化")  # a dearer one comes off at once

    def test_moving_the_minimum_does_not_requeue_an_offer_at_the_maximum(self):
        market = make_market(term={30: 12.8})
        pinned = bot(max_period_days=30, min_apr=12, max_apr=12)
        resting = self.placed(plan_offers(D(10000), compute_anchors(market, pinned, NOW_MS, D(10000)), pinned)[0])  # 0.00032877
        lower = bot(max_period_days=30, min_apr=10, max_apr=12)
        a = compute_anchors(market, lower, NOW_MS, D(10000))
        self.assertEqual(a.ceiling, D("0.00032876"))  # one tick under where the offer rests
        self.assertIsNone(offer_verdict(resting, a, lower, NOW_MS))  # on the real account this once cost the place in the queue
        two_ticks = Offer(id=9, symbol="fUST", amount=D(10000), rate=D("0.00032878"), period=30, type="LIMIT", created_ms=NOW_MS)
        self.assertEqual(reason(offer_verdict(two_ticks, a, lower, NOW_MS)), "高於你設的最高年化")

    def test_a_maximum_above_the_minimum_caps_the_ladder(self):
        s = bot(max_period_days=30, min_apr=10, max_apr=12)
        a = compute_anchors(make_market(term={30: 12.8}), s, NOW_MS, D(10000))
        self.assertEqual(a.ceiling, D("0.00032876"))  # the tick just under 12%: never above what was asked
        plans = plan_offers(D(10000), a, s)
        self.assertTrue(plans)
        self.assertEqual(sum(p.amount for p in plans), D(10000))
        for p in plans:
            self.assertTrue(rate(10) <= p.rate <= rate(12))
            self.assertIsNone(offer_verdict(self.placed(p), a, s, NOW_MS))

    def test_a_maximum_above_the_market_changes_nothing(self):
        market = make_market(term={30: 12.8})
        capped = compute_anchors(market, bot(max_period_days=30, max_apr=20), NOW_MS, D(10000))
        free = compute_anchors(market, bot(max_period_days=30), NOW_MS, D(10000))
        self.assertEqual((capped.low, capped.high, capped.notes), (free.low, free.high, free.notes))

    def test_fast_mode_is_capped_too(self):
        s = bot(mode="fast", max_apr=6)
        a = compute_anchors(make_market(), s, NOW_MS)
        plans = plan_offers(D(10000), a, s)
        self.assertTrue(plans)
        self.assertTrue(all(p.rate <= rate(6) for p in plans))

    def test_an_offer_at_the_minimum_is_never_placed_below_it(self):
        for apr in (7, 9.5, 10, 12):  # to the nearest tick, 7%, 9.5% and 10% land a hair under the minimum
            with self.subTest(apr=apr):
                s = bot(mode="fast", min_apr=apr)
                a = compute_anchors(make_market(front_apr=5.0, short_apr=6.0), s, NOW_MS)
                plans = plan_offers(D(10000), a, s)
                self.assertTrue(plans)
                for p in plans:
                    self.assertGreaterEqual(p.rate, rate(apr))
                    self.assertLess(p.rate - rate(apr), RATE_STEP)
                    self.assertEqual(p.rate, p.rate.quantize(RATE_STEP))
                    self.assertIsNone(offer_verdict(self.placed(p), a, s, NOW_MS))  # not taken off again as too cheap


class MarketViewTest(unittest.TestCase):
    # 120,000 of 2-day trades at 6.75%-7.25%, 200,000 of 30-day trades at 8.8%-9.2%

    def test_rows_and_what_the_bot_can_serve(self):
        from bfxlender.marketview import summarize

        m = summarize(make_market(term={30: 9.0}), bot(mode="fast", min_apr=7), 2, NOW_MS)
        rows = {r["label"]: r for r in m["rows"]}
        self.assertEqual([r["label"] for r in m["rows"]], ["2 天", "3 到 7 天", "8 到 30 天", "31 到 120 天"])
        self.assertEqual((rows["2 天"]["trades"], rows["2 天"]["volume"], rows["2 天"]["serves"]), (120, D(120000), True))
        self.assertAlmostEqual(rows["2 天"]["median_apr"], 7.0, places=6)
        self.assertAlmostEqual(rows["2 天"]["min_apr"], 6.75, places=6)
        self.assertEqual((rows["3 到 7 天"]["trades"], rows["8 到 30 天"]["trades"], rows["8 到 30 天"]["serves"]), (0, 40, False))
        self.assertAlmostEqual(rows["8 到 30 天"]["median_apr"], 8.95, places=6)  # half of the 200,000 traded at 8.95% or less
        mine = m["mine"]
        self.assertEqual((m["period"], m["floor_apr"], mine["volume"]), (2, 7.0, D(120000)))
        # 2-day volume at 7.00% or more: 65,000 of 120,000
        self.assertAlmostEqual(mine["share_above_floor"], 65000 / 120000, places=9)
        self.assertTrue(1 <= len(mine["hourly"]) <= 8)
        self.assertEqual(sum(x["volume"] for x in mine["hourly"]), D(120000))

    def test_longer_offers_serve_more_and_no_floor_means_no_share(self):
        from bfxlender.marketview import summarize

        m = summarize(make_market(term={30: 9.0}), bot(mode="high_yield", max_period_days=30), 30, NOW_MS)
        self.assertEqual([r["serves"] for r in m["rows"]], [True, True, True, False])
        self.assertEqual(m["mine"]["volume"], D(320000))
        self.assertNotIn("share_above_floor", m["mine"])
        high = summarize(make_market(term={30: 9.0}), bot(mode="fast", min_apr=20), 2, NOW_MS)
        self.assertEqual(high["mine"]["share_above_floor"], 0.0)

    def test_no_trades_gives_nothing(self):
        from bfxlender.marketview import summarize

        self.assertEqual(summarize(Market(symbol="fUST", ticker=Ticker(None, None, None, None, None, None)), bot(), 2, NOW_MS), {})


class HistoryTest(unittest.TestCase):
    def trades(self):
        hour = 3_600_000
        rows = [Trade(id=i, mts=NOW_MS - i * hour, amount=D(-1000), rate=rate(8), period=2) for i in range(0, 48)]  # steady 8%
        rows += [Trade(id=100, mts=NOW_MS - 2 * hour, amount=D(-300000), rate=rate("12.78"), period=120),
                 Trade(id=101, mts=NOW_MS - 2 * hour, amount=D(-500), rate=rate("12.5"), period=120),
                 Trade(id=102, mts=NOW_MS - 40 * hour, amount=D(-20000), rate=rate(12), period=60),
                 Trade(id=103, mts=NOW_MS - 3 * hour, amount=D(900000), rate=rate(13), period=120)]  # a bid being hit: not counted
        return rows

    def test_volume_at_each_rate_and_how_bursty_it_is(self):
        from bfxlender.marketview import history_summary

        h = history_summary(self.trades(), 120, D(12), NOW_MS, own=D(100000), offer_rates=[rate("12.78")])
        self.assertEqual((h["hours"], h["trades"], h["volume"], h["buckets"], h["own"], h["period"]), (47.0, 51, 368500.0, 48, 100000.0, 120))
        self.assertEqual(h["start_ms"], NOW_MS - 47 * 3_600_000)
        self.assertEqual([(round(x["apr"], 2), x["marks"]) for x in h["levels"]], [(8.0, []), (9.0, []), (10.0, []), (11.0, []), (12.0, ["floor"]), (12.78, ["offer"]), (13.0, [])])
        self.assertEqual(h["focus"], 4)  # the minimum APR is what the page opens on
        floor = h["levels"][4]
        self.assertEqual((floor["volume"], floor["trades"], floor["largest"], floor["median_size"]), (320500.0, 3, 300000.0, 20000.0))
        self.assertAlmostEqual(floor["share"], 320500 / 368500)
        self.assertAlmostEqual(floor["multiple"], 3.205)
        self.assertEqual((floor["volume_6h"], floor["volume_24h"]), (300500.0, 300500.0))
        self.assertEqual((floor["active_hours"], floor["longest_gap_hours"]), (2, 37))  # hours 7 and 45 of 48
        self.assertEqual((floor["hourly"][45], floor["hourly"][7], floor["hourly_trades"][45], sum(floor["hourly"])), (300500.0, 20000.0, 2, 320500.0))
        self.assertEqual(floor["last"], {"ms": NOW_MS - 2 * 3_600_000, "amount": 300000.0, "apr": 12.78, "period": 120})
        self.assertEqual(floor["bursts_total"], 2)
        newest = floor["bursts"][0]
        self.assertEqual((newest["volume"], newest["trades"], newest["largest"], newest["min_apr"], newest["max_apr"]), (300500.0, 2, 300000.0, 12.5, 12.78))
        self.assertEqual(floor["bursts"][1]["start_ms"], NOW_MS - 40 * 3_600_000)
        offer = h["levels"][5]
        self.assertEqual((offer["volume"], offer["trades"]), (300000.0, 1))  # a trade exactly at the offer's rate counts
        top = h["levels"][6]
        self.assertEqual((top["volume"], top["trades"], top["last"], top["bursts"], top["multiple"], top["longest_gap_hours"]), (0.0, 0, None, [], 0.0, 48))
        everything = h["levels"][0]
        self.assertEqual((everything["volume"], everything["share"], everything["active_hours"], everything["longest_gap_hours"]), (368500.0, 1.0, 48, 0))
        self.assertEqual((everything["bursts_total"], len(everything["bursts"])), (48, 6))  # an hour apart: separate waves, six shown

    def test_only_what_the_offer_could_serve_and_no_rates_of_its_own(self):
        from bfxlender.marketview import history_summary

        short = history_summary(self.trades(), 2, D(12), NOW_MS)
        floor = short["levels"][short["focus"]]
        self.assertEqual((short["volume"], floor["marks"], floor["volume"], floor["trades"], floor["multiple"]), (48000.0, ["floor"], 0.0, 0, None))
        plain = history_summary(self.trades(), 2, D(0), NOW_MS)
        self.assertEqual(([x["marks"] for x in plain["levels"]], plain["focus"]), ([[]], 0))  # every trade at 8%: one row
        self.assertEqual(history_summary([], 120, D(12), NOW_MS), {})
        later = history_summary(self.trades(), 120, D(12), NOW_MS - 10 * 3_600_000)  # trades after "now" are not counted
        self.assertEqual((later["trades"], later["levels"][later["focus"]]["volume"]), (39, 20000.0))

    def test_a_far_away_minimum_keeps_the_table_short(self):
        from bfxlender.marketview import history_summary

        h = history_summary(self.trades(), 120, D(40), NOW_MS, offer_rates=[rate(40), rate(41)])
        self.assertLessEqual(len(h["levels"]), 12)
        self.assertEqual([x["marks"] for x in h["levels"] if x["marks"]], [["floor", "offer"], ["offer"]])  # same rate: one row
        self.assertEqual(h["levels"][h["focus"]]["volume"], 0.0)

    def test_the_window_rolls(self):
        from bfxlender.marketview import merge_history

        hour = 3_600_000
        book = {}
        merge_history(book, self.trades(), NOW_MS)
        merge_history(book, self.trades(), NOW_MS)  # the same trades again: by id, not twice
        self.assertEqual(len(book), 52)
        merge_history(book, [Trade(id=500, mts=NOW_MS + hour, amount=D(-1), rate=rate(8), period=2), Trade(id=501, mts=NOW_MS - 80 * hour, amount=D(-1), rate=rate(8), period=2)], NOW_MS + 30 * hour)
        self.assertIn(500, book)
        self.assertNotIn(501, book)  # already outside the window
        self.assertEqual(min(t.mts for t in book.values()), NOW_MS - 42 * hour)  # older ones dropped

    def test_fetch_pages_back_until_the_window_is_covered(self):
        from bfxlender import marketview

        hour = 3_600_000
        rows = [Trade(id=i, mts=NOW_MS - i * hour, amount=D(-1), rate=rate(8), period=2) for i in range(0, 100)]

        class Client:
            def __init__(self):
                self.calls = []

            def trades(self, symbol, limit, end_ms=None):
                self.calls.append(end_ms)
                return [t for t in rows if t.mts <= end_ms][:limit]

        naps = []
        client = Client()
        with mock.patch.object(marketview, "HISTORY_PAGE", 30):
            got = marketview.fetch_history(client, "fUST", NOW_MS, naps.append, hours=72)
        self.assertEqual(len(got), 73)  # hours 0..72
        self.assertEqual(len({t.id for t in got}), 73)
        self.assertEqual(len(client.calls), 3)  # 30 + 30 + 30 rows reach past 72 hours
        self.assertEqual(naps, [4.5, 4.5])  # paced between pages
        client = Client()
        with mock.patch.object(marketview, "HISTORY_PAGE", 5), mock.patch.object(marketview, "HISTORY_MAX_PAGES", 4):
            self.assertEqual(len(marketview.fetch_history(client, "fUST", NOW_MS, naps.append)), 20)  # bounded
        client = Client()
        with mock.patch.object(marketview, "HISTORY_PAGE", 30):
            self.assertEqual(len(marketview.fetch_history(client, "fUST", NOW_MS, lambda seconds: True)), 30)  # stop asked: no second page
        self.assertEqual(len(client.calls), 1)


if __name__ == "__main__":
    unittest.main()
