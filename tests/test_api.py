import json
import unittest
from decimal import Decimal
from unittest import mock

from bfxlender.api import Bitfinex, BitfinexError, fmt_amount, fmt_rate

D = Decimal
# Reference values computed with OpenSSL (openssl dgst -sha384 -hmac testsecret), not with this code.
SIG_WALLETS = "3a623df8fa689b8fbb0ac3071e467eabb9421d31a9c03576f44b684450eca0e66df9bae3bac08562e858fab05d40a8a7"
SIG_SUBMIT = "9ad4f96038dc5e335faff53c717b36d585a3816b458117e26b2422b7f6732a0f449a20a71f203417e4551e337899d262"
OFFER_ROW = [77, "fUST", 1_700_000_000_000, 1_700_000_000_000, 150, 150, "LIMIT", None, None, 0, "ACTIVE", None, None, None, 0.0002, 2, 0, None, None, 0, None]


class Recorder:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, method, url, headers, body):
        self.requests.append((method, url, dict(headers), body))
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(response, Exception):
            raise response
        status, payload = response
        return status, json.dumps(payload).encode()


def client(responses, clock=lambda: 1_700_000_000.0):
    rec = Recorder(responses)
    return Bitfinex("testkey", "testsecret", transport=rec, clock=clock), rec


class SignatureTest(unittest.TestCase):
    def test_matches_openssl_reference(self):
        c, _ = client([(200, [])])
        self.assertEqual(c.sign("auth/r/wallets", "1700000000000000", "{}"), SIG_WALLETS)

    def test_request_signs_exactly_the_bytes_it_sends(self):
        c, rec = client([(200, [])])
        c.wallets()
        method, url, headers, body = rec.requests[0]
        self.assertEqual((method, url, body), ("POST", "https://api.bitfinex.com/v2/auth/r/wallets", b"{}"))
        self.assertEqual(headers["bfx-nonce"], "1700000000000000")
        self.assertEqual(headers["bfx-apikey"], "testkey")
        self.assertEqual(headers["bfx-signature"], SIG_WALLETS)

    def test_submit_body_and_signature(self):
        c, rec = client([(200, [])])
        c.wallets()  # takes nonce ...000
        rec.responses = [(200, [1, "fon-req", None, None, OFFER_ROW, None, "SUCCESS", "ok"])]
        offer = c.submit_offer("fUST", D("150"), D("0.0002"), 2)
        _, url, headers, body = rec.requests[1]
        self.assertTrue(url.endswith("/auth/w/funding/offer/submit"))
        self.assertEqual(body, b'{"type":"LIMIT","symbol":"fUST","amount":"150.000000","rate":"0.00020000","period":2}')
        self.assertEqual(headers["bfx-nonce"], "1700000000000001")  # strictly increasing on a frozen clock
        self.assertEqual(headers["bfx-signature"], SIG_SUBMIT)
        self.assertEqual((offer.id, offer.amount, offer.period), (77, D("150"), 2))

    def test_no_affiliate_code_or_flags_are_sent(self):
        c, rec = client([(200, [1, "fon-req", None, None, OFFER_ROW, None, "SUCCESS", "ok"])])
        c.submit_offer("fUST", D("150"), D("0.0002"), 2)
        self.assertEqual(sorted(json.loads(rec.requests[0][3])), ["amount", "period", "rate", "symbol", "type"])


class WriteGuardsTest(unittest.TestCase):
    def test_refuses_anything_that_is_not_a_plain_offer(self):
        c, rec = client([(200, [])])
        bad = [
            ("fUST", D("-150"), D("0.0002"), 2, "LIMIT"),  # negative = a bid (borrowing)
            ("fUST", D("0"), D("0.0002"), 2, "LIMIT"),
            ("fUST", D("NaN"), D("0.0002"), 2, "LIMIT"),
            ("fUST", D("150"), D("0"), 2, "LIMIT"),
            ("fUST", D("150"), D("-0.1"), 2, "FRRDELTAVAR"),
            ("fUST", D("150"), D("0.0002"), 1, "LIMIT"),
            ("fUST", D("150"), D("0.0002"), 121, "LIMIT"),
            ("fUST", D("150"), D("0.0002"), 2, "MARKET"),
            ("tBTCUSD", D("150"), D("0.0002"), 2, "LIMIT"),
            ("fUST", 150.0, D("0.0002"), 2, "LIMIT"),
        ]
        for args in bad:
            with self.subTest(args=args), self.assertRaises(ValueError):
                c.submit_offer(*args)
        self.assertEqual(rec.requests, [])

    def test_a_refused_offer_raises(self):
        c, _ = client([(200, [1, "fon-req", None, None, None, None, "ERROR", "Invalid offer: not enough balance"])])
        with self.assertRaisesRegex(BitfinexError, "not enough balance"):
            c.submit_offer("fUST", D("150"), D("0.0002"), 2)

    def test_writes_are_never_repeated_but_reads_are(self):
        net = BitfinexError("network: down", code="NETWORK")
        with mock.patch("bfxlender.api.time.sleep"):
            c, rec = client([net])
            with self.assertRaises(BitfinexError):
                c.submit_offer("fUST", D("150"), D("0.0002"), 2)
            self.assertEqual(len(rec.requests), 1)
            with self.assertRaises(BitfinexError):
                c.cancel_offer(5)
            self.assertEqual(len(rec.requests), 2)
            with self.assertRaises(BitfinexError):
                c.wallets()
            self.assertEqual(len(rec.requests), 5)

    def test_no_key_means_no_request(self):
        rec = Recorder([(200, [])])
        with self.assertRaises(BitfinexError):
            Bitfinex(transport=rec).wallets()
        self.assertEqual(rec.requests, [])


class TradesBudgetTest(unittest.TestCase):
    """The public trades endpoint allows 15 requests a minute; every symbol is held to that one budget together."""

    def run_loop(self, symbols):
        """What the loop asks of the trades endpoint in one round: per lender, its cycle's market, then its three-day history."""
        from bfxlender.marketview import history_pages

        now = [1000.0]
        asked: list[tuple[float, str]] = []

        def transport(method, url, headers, body):
            if "/trades/" not in url:
                return 200, b"[]"
            asked.append((now[0], url))
            end = int(url.split("end=")[1]) if "end=" in url else 1_700_000_000_000
            return 200, json.dumps([[end - i, end - i, -100, 0.0002, 2] for i in range(1, 6)]).encode()  # always a full page: there is more to read

        def advance(seconds):
            now[0] += seconds

        c = Bitfinex(transport=transport)
        with mock.patch("bfxlender.api._monotonic", lambda: now[0]), mock.patch("bfxlender.api.time.sleep", advance), mock.patch("bfxlender.marketview.HISTORY_PAGE", 5):
            for symbol in symbols:
                c.market(symbol)
                for _ in history_pages(c, symbol, 1_700_000_000_000, advance, hours=10**6):
                    pass
        return asked

    def test_two_lenders_together_stay_inside_the_limit(self):
        asked = self.run_loop(("fUST", "fUSD"))
        times = [t for t, _ in asked]
        self.assertEqual(len(asked), 18)  # per lender: one for the cycle, eight pages of history
        self.assertEqual({url.split("/trades/")[1].split("/")[0] for _, url in asked}, {"fUST", "fUSD"})
        self.assertGreaterEqual(min(b - a for a, b in zip(times, times[1:])), 4.5)
        busiest = max(sum(1 for t in times if start <= t < start + 60) for start in times)
        self.assertLessEqual(busiest, 14)

    def test_requests_already_far_apart_are_not_delayed(self):
        now, slept = [50.0], []
        c = Bitfinex(transport=lambda *a: (200, b"[]"))
        with mock.patch("bfxlender.api._monotonic", lambda: now[0]), mock.patch("bfxlender.api.time.sleep", slept.append):
            c.trades("fUST")  # the first request never waits
            now[0] += 4.5
            c.trades("fUSD")
            now[0] += 1.5
            c.trades("fUST")
        self.assertEqual(slept, [3.0])


class DecodeTest(unittest.TestCase):
    def test_error_shapes(self):
        c, _ = client([(500, ["error", 10100, "apikey: invalid"])])
        with self.assertRaises(BitfinexError) as cm:
            c.wallets()
        self.assertEqual((cm.exception.code, str(cm.exception)), (10100, "apikey: invalid"))
        c, _ = client([(429, {"error": "ERR_RATE_LIMIT"})])
        with self.assertRaises(BitfinexError) as cm:
            c.ticker("fUST")
        self.assertTrue(cm.exception.is_rate_limit)

    def test_book_splits_sides_by_sign(self):
        c, _ = client([(200, [[0.0003, 2, 1, -500], [0.0002, 2, 3, 900.5], [0.00015, 30, 1, 150], [0.0001, 2, 1, -70]])])
        offers, bids = c.book("fUST")
        self.assertEqual([(o.rate, o.amount) for o in offers], [(D("0.00015"), D("150")), (D("0.0002"), D("900.5"))])
        self.assertEqual([b.rate for b in bids], [D("0.0003"), D("0.0001")])

    def test_wallets_keep_only_funding(self):
        c, _ = client([(200, [["exchange", "UST", 5, 0, 5, None, None], ["funding", "UST", 1000.5, 0, None, None, None], ["funding", "USD", 20, 0, 20, None, None]])])
        wallets = c.wallets()
        self.assertEqual([(w.currency, w.balance, w.available) for w in wallets], [("UST", D("1000.5"), None), ("USD", D("20"), D("20"))])

    def test_lent_skips_rows_where_we_borrow(self):
        row = [9, "fUST", 1, 1, 1, 350, None, "ACTIVE", "FIXED", None, None, 0.0024, 2, 1_700_000_000_000, 1, 0, None, None, 0, None, 0, "tBTCUST"]
        borrowed = list(row)
        borrowed[2] = -1
        c, _ = client([(200, [row, borrowed]), (200, [])])
        loans = c.lent("fUST")
        self.assertEqual([(x.id, x.amount, x.rate, x.kind) for x in loans], [(9, D("350"), D("0.0024"), "credit")])
        self.assertEqual(loans[0].expires_ms, 1_700_000_000_000 + 2 * 86_400_000)

    def test_lent_reads_when_interest_was_last_paid(self):
        row = [9, "fUST", 1, 1, 1, 350, None, "ACTIVE", "FIXED", None, None, 0.0024, 2, 1_700_000_000_000, 1_700_003_600_000, 0, None, None, 0, None, 0, "tBTCUST"]
        unpaid = list(row)
        unpaid[14] = None
        c, _ = client([(200, [row, unpaid, row[:14]]), (200, [])])  # the last row stops before that field
        self.assertEqual([x.last_payout_ms for x in c.lent("fUST")], [1_700_003_600_000, 0, 0])

    def test_permissions(self):
        c, _ = client([(200, [["funding", 1, 1], ["withdraw", 0, 0], ["wallets", 1, 0]])])
        self.assertEqual(c.permissions(), {"funding": (True, True), "withdraw": (False, False), "wallets": (True, False)})

    def test_formatting(self):
        self.assertEqual(fmt_amount(D("150.1234569")), "150.123456")  # never rounds an amount up
        self.assertEqual(fmt_rate(D("0.000200005")), "0.00020001")
        self.assertEqual(fmt_rate(D("2E-4")), "0.00020000")


if __name__ == "__main__":
    unittest.main()
