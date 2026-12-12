import dataclasses
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
from decimal import Decimal
from pathlib import Path
from unittest import mock

from bfxlender.config import Config, ConfigError, load_telegram, read_env_file
from bfxlender.engine import CycleResult, Engine, Runner
from bfxlender.notify import Notifier, NotifyError, Telegram, _span, change_message, fill_message, messages, return_message
from bfxlender.store import Store

from .fake import NOW_MS, FakeExchange

D = Decimal
TOKEN = "123456789:AAfake-token_for-tests-0123456789abcdef"
CHAT = "-1001234567890"


class Reply:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body


def refusal(code, description):
    return urllib.error.HTTPError(f"https://api.telegram.org/bot{TOKEN}/sendMessage", code, "nope", None, io.BytesIO(json.dumps({"ok": False, "description": description}).encode()))


class TelegramTest(unittest.TestCase):
    def test_sends_html_to_the_chat(self):
        seen = []

        def opener(request, timeout):
            seen.append((request.full_url, request.get_method(), request.headers, json.loads(request.data), timeout))
            return Reply(b'{"ok": true, "result": {"message_id": 7}}')

        Telegram(TOKEN, CHAT, opener=opener).send("✅ <b>成交</b>")
        url, method, headers, body, timeout = seen[0]
        self.assertEqual((url, method, timeout), (f"https://api.telegram.org/bot{TOKEN}/sendMessage", "POST", 8.0))
        self.assertEqual(body, {"chat_id": CHAT, "text": "✅ <b>成交</b>", "parse_mode": "HTML", "disable_web_page_preview": True})
        self.assertEqual(headers["Content-type"], "application/json")

    def test_refuses_values_that_cannot_be_right(self):
        for token, chat in (("", CHAT), ("abc", CHAT), (TOKEN, ""), (TOKEN, "my chat"), (TOKEN + " ", CHAT)):
            with self.subTest(chat=chat), self.assertRaises(NotifyError) as caught:
                Telegram(token, chat)
            self.assertTrue(caught.exception.permanent)
            self.assertNotIn(TOKEN, str(caught.exception))
        Telegram(TOKEN, "987654321")
        Telegram(TOKEN, "@my_channel")

    def test_errors_never_carry_the_token(self):
        cases = [
            (refusal(401, "Unauthorized"), True, "TELEGRAM_BOT_TOKEN"),
            (refusal(400, f"Bad Request: chat not found for bot{TOKEN}"), True, "TELEGRAM_CHAT_ID"),
            (refusal(403, "Forbidden: bot was blocked by the user"), True, "開始"),
            (refusal(502, "Bad Gateway"), False, "502"),
            (urllib.error.URLError(f"cannot reach https://api.telegram.org/bot{TOKEN}/sendMessage"), False, "連不上"),
            (TimeoutError("timed out"), False, "連不上"),
        ]
        for error, permanent, hint in cases:
            def opener(request, timeout, error=error):
                raise error

            with self.subTest(hint=hint), self.assertRaises(NotifyError) as caught:
                Telegram(TOKEN, CHAT, opener=opener).send("x")
            self.assertEqual(caught.exception.permanent, permanent)
            self.assertIn(hint, str(caught.exception))
            self.assertNotIn(TOKEN, str(caught.exception))
            self.assertIsNone(caught.exception.__cause__)  # the original error knows the URL
        with self.assertRaises(NotifyError):
            Telegram(TOKEN, CHAT, opener=lambda request, timeout: Reply(b'{"ok": false}')).send("x")
        with self.assertRaises(NotifyError):
            Telegram(TOKEN, CHAT, opener=lambda request, timeout: Reply(b"<html>proxy</html>")).send("x")


class NotifierTest(unittest.TestCase):
    def test_without_a_sender_it_does_nothing(self):
        n = Notifier()
        n.post("x")
        self.assertEqual((n.enabled, n.sent, n.drain(0.1)), (False, 0, True))

    def test_sends_in_the_background_in_order(self):
        got, release = [], threading.Event()

        def send(text):
            release.wait(5)
            got.append((text, threading.current_thread().name))

        n = Notifier(send)
        n.post("one")  # returns at once although the sender is stuck
        n.post("two")
        self.assertEqual(got, [])
        release.set()
        self.assertTrue(n.drain(5))
        self.assertEqual(got, [("one", "lender-notify"), ("two", "lender-notify")])
        self.assertEqual((n.sent, n.last_error), (2, None))

    def test_tries_again_after_a_passing_failure_but_not_after_a_final_one(self):
        naps, complaints, calls = [], [], []

        def send(text):
            calls.append(text)
            if text == "flaky" and len(calls) < 3:
                raise NotifyError("連不上 Telegram")
            if text == "bad":
                raise NotifyError("權杖無效", True)
            if text == "down":
                raise NotifyError("連不上 Telegram")

        n = Notifier(send, on_error=complaints.append, sleep=naps.append)
        n.post("flaky")
        self.assertTrue(n.drain(5))
        self.assertEqual((calls, naps, n.sent, complaints), (["flaky"] * 3, [2.0, 6.0], 1, []))
        n.post("bad")
        n.post("bad")
        self.assertTrue(n.drain(5))
        self.assertEqual((calls.count("bad"), complaints, n.last_error), (2, ["權杖無效"], "權杖無效"))  # not retried; said once
        n.post("down")
        self.assertTrue(n.drain(5))
        self.assertEqual((calls.count("down"), complaints[-1]), (3, "連不上 Telegram"))

    def test_a_broken_sender_or_a_full_queue_never_reaches_the_caller(self):
        complaints, started, hold = [], threading.Event(), threading.Event()

        def send(text):
            started.set()
            hold.wait(5)
            if text == "boom":
                raise RuntimeError("unexpected")

        n = Notifier(send, on_error=complaints.append, capacity=2)
        n.post("boom")
        self.assertTrue(started.wait(5))  # the thread is busy with the first one: two more fit, the rest are dropped
        for text in ("a", "b", "c", "d"):
            n.post(text)  # never blocks, never raises
        hold.set()
        self.assertTrue(n.drain(5))
        self.assertEqual(complaints, ["通知排隊太多，略過了一則", "RuntimeError: unexpected"])
        self.assertEqual(n.sent, 2)  # the thread outlived the failure


def result(**kw):
    base = dict(bot="USDT Lender", ts=NOW_MS, live=True, lent=D("1000"), offered=D("398999.3"), available=D(0))
    return CycleResult(**{**base, **kw})


class MessageTest(unittest.TestCase):
    def test_one_fill(self):
        text = fill_message("USDT Lender", "UST", result(fills=[{"amount": D("399000"), "apr": 12.0001, "period": 120}], lent=D("399999.3"), offered=D(0)))
        self.assertEqual(text.split("\n"), [
            "✅ <b>USDT Lender 成交 399,000.00 USDT</b>",
            "399,000.00 @ 年化 12.00%，120 天",
            "放貸中 399,999.30｜掛單中 0.00｜閒置 0.00",
            "#bfxlender",
        ])

    def test_many_fills_are_summed_and_cut_short(self):
        fills = [{"amount": D(100 + i), "apr": 10.0 + i, "period": 2} for i in range(10)]
        lines = fill_message("a<b", "USD", result(fills=fills, status="error")).split("\n")
        self.assertEqual(lines[0], "✅ <b>a&lt;b 成交 1,045.00 USD</b>（10 筆）")  # the name cannot break the markup
        self.assertEqual((lines[1], lines[8], lines[9]), ("100.00 @ 年化 10.00%，2 天", "107.00 @ 年化 17.00%，2 天", "…另外 2 筆"))
        self.assertEqual(lines[10], f"平均年化 {sum((100 + i) * (10 + i) for i in range(10)) / 1045:.2f}%")
        self.assertEqual(lines[11:], ["#bfxlender"])  # no totals after a cycle that failed
        self.assertIsNone(fill_message("a", "UST", result()))

    def test_offers_moved(self):
        cancelled = [{"amount": D("399000"), "apr": 12.775, "period": 120, "reason": "高於你設的最高年化"}]
        placed = [{"amount": D("399000"), "apr": 12.0001, "period": 120}]
        lines = change_message("USDT Lender", "UST", result(cancelled=cancelled, placed=placed, errors=["掛單失敗：<rate limit>"])).split("\n")
        self.assertEqual(lines, [
            "🔄 <b>USDT Lender 改掛單</b>（USDT）",
            "撤 399,000.00 @ 年化 12.78%，120 天（高於你設的最高年化）",
            "掛 399,000.00 @ 年化 12.00%，120 天",
            "⚠️ 掛單失敗：&lt;rate limit&gt;",
            "放貸中 1,000.00｜掛單中 398,999.30｜閒置 0.00",
            "#bfxlender",
        ])
        self.assertIn("<b>USDT Lender 掛單</b>", change_message("USDT Lender", "UST", result(placed=placed)))
        self.assertIn("<b>USDT Lender 撤單</b>", change_message("USDT Lender", "UST", result(cancelled=cancelled)))
        self.assertIn("掛 150.00 @ FRR，30 天", change_message("a", "UST", result(placed=[{"amount": D(150), "apr": None, "period": 30}])))
        many = change_message("a", "UST", result(placed=placed * 11))
        self.assertEqual((many.count("\n掛 "), "…另外掛 3 張" in many), (8, True))

    def test_a_dry_run_plans_but_changes_nothing_so_says_nothing(self):
        planned = result(live=False, placed=[{"amount": D(150), "apr": 8.0, "period": 2}], cancelled=[{"amount": D(150), "apr": 9.0, "period": 2, "reason": "x"}])
        self.assertIsNone(change_message("a", "UST", planned))
        self.assertIsNone(change_message("a", "UST", result()))
        both = result(fills=[{"amount": D(150), "apr": 8.0, "period": 2}], placed=[{"amount": D(150), "apr": 8.0, "period": 2}])
        self.assertEqual([m[0] for m in messages("a", "UST", both)], ["✅", "🔄"])
        dry_fill = dataclasses.replace(planned, fills=[{"amount": D(150), "apr": 8.0, "period": 2}])
        self.assertEqual(len(messages("a", "UST", dry_fill)), 1)  # a fill is real even when the bot only watches

    def test_funding_returned_early_and_offered_again_is_one_message(self):
        back = [{"amount": 91286.07453718, "apr": 11.99974, "period": 120, "early": True, "held_ms": 19.6 * 60_000, "watched": True}]
        placed = [{"amount": D("91286.074537"), "apr": 11.99974, "period": 120}]
        res = result(returned=back, placed=placed, lent=D("999.3"), offered=D("399000"))
        self.assertEqual(return_message("USDT Lender", "UST", res).split("\n"), [
            "↩️ <b>USDT Lender 提前還款 91,286.07 USDT</b>",
            "91,286.07 @ 年化 12.00%，120 天，借了約 20 分鐘",
            "🔄 掛單",
            "掛 91,286.07 @ 年化 12.00%，120 天",
            "放貸中 999.30｜掛單中 399,000.00｜閒置 0.00",
            "#bfxlender",
        ])
        self.assertEqual([m[0] for m in messages("USDT Lender", "UST", res)], ["↩"])  # not a second message for the offer
        with_fill = dataclasses.replace(res, fills=[{"amount": D(150), "apr": 8.0, "period": 2}])
        self.assertEqual([m[0] for m in messages("USDT Lender", "UST", with_fill)], ["✅", "↩"])
        self.assertIsNone(return_message("a", "UST", result(placed=placed)))

    def test_funding_returned_at_its_end_mixed_or_while_nobody_watched(self):
        ended = {"amount": D("166.55"), "apr": 8.04, "period": 2, "early": False, "held_ms": 2 * 86_400_000, "watched": True}
        unseen = {"amount": D("5000"), "apr": 9.0, "period": 30, "early": True, "held_ms": 185 * 60_000, "watched": False}
        lines = return_message("a<b", "UST", result(returned=[ended] * 6, live=False, placed=[{"amount": D(999), "apr": 8.0, "period": 2}])).split("\n")
        self.assertEqual(lines[:2], ["↩️ <b>a&lt;b 到期還款 999.30 USDT</b>（6 筆）", "166.55 @ 年化 8.04%，2 天，到期"])
        self.assertEqual(lines[7:], ["放貸中 1,000.00｜掛單中 398,999.30｜閒置 0.00", "#bfxlender"])  # a dry run's plan is not in it
        mixed = return_message("a", "UST", result(returned=[ended, unseen], status="error")).split("\n")
        self.assertEqual(mixed, ["↩️ <b>a 還款 5,166.55 USDT</b>（2 筆）", "166.55 @ 年化 8.04%，2 天，到期", "5,000.00 @ 年化 9.00%，30 天，最多借了 3 小時 5 分", "#bfxlender"])
        many = return_message("a", "UST", result(returned=[unseen] * 11))
        self.assertEqual((many.count("最多借了"), "…另外 3 筆" in many, "提前還款 55,000.00" in many), (8, True, True))

    def test_spans_read_like_a_person_would_say_them(self):
        spoken = [(0, "1 分鐘"), (59.4 * 60_000, "59 分鐘"), (60 * 60_000, "1 小時"), (185 * 60_000, "3 小時 5 分"), (47.99 * 3_600_000, "47 小時 59 分"), (50 * 3_600_000, "2 天 2 小時"), (72 * 3_600_000, "3 天")]
        self.assertEqual([_span(ms) for ms, _ in spoken], [text for _, text in spoken])


class Inbox:
    enabled = True

    def __init__(self):
        self.texts = []

    def post(self, text):
        self.texts.append(text)


def engine(ex, store=None, live=True):
    return Engine(ex, store or Store(":memory:"), live=live, clock=lambda: NOW_MS / 1000, sleep=lambda s: None)


CONFIG = {"bots": [{"name": "t", "currency": "USDT", "mode": "fast"}]}


class FillDetectionTest(unittest.TestCase):
    def take(self, ex, offer_id):
        """A borrower takes one resting offer: it leaves the book and shows up as a loan."""
        offer = ex.open.pop(offer_id)
        ex.add_loan(str(offer.amount), 7.0, offer.period)
        return offer

    def test_what_is_already_lent_is_not_news_and_a_new_loan_is_told_once(self):
        ex = FakeExchange("10000")
        ex.add_loan("999.3", 8.0, 2)
        inbox = Inbox()
        runner = Runner(engine(ex), Config.from_dict(CONFIG), inbox)
        first = runner.tick()[0]
        self.assertEqual(first.fills, [])
        self.assertEqual(len(inbox.texts), 1)  # only "offers placed"
        self.assertTrue(inbox.texts[0].startswith("🔄 <b>t 掛單</b>（USDT）"))
        taken = self.take(ex, next(iter(ex.open)))
        second = runner.tick()[0]
        self.assertEqual([(f["amount"], f["period"]) for f in second.fills], [(taken.amount, 2)])
        self.assertEqual(len(inbox.texts), 2)
        self.assertIn(f"成交 {taken.amount:,.2f} USDT", inbox.texts[1])
        third = runner.tick()[0]
        self.assertEqual((third.fills, len(inbox.texts)), ([], 2))  # not again

    def test_a_fill_while_the_program_was_stopped_is_reported_after_the_restart(self):
        ex = FakeExchange("10000")
        store = Store(":memory:")
        Runner(engine(ex, store), Config.from_dict(CONFIG), Inbox()).tick()
        taken = self.take(ex, next(iter(ex.open)))
        inbox = Inbox()
        res = Runner(engine(ex, store), Config.from_dict(CONFIG), inbox).tick()[0]  # a new process, the same database
        self.assertEqual([f["amount"] for f in res.fills], [taken.amount])
        self.assertEqual(sum("成交" in t for t in inbox.texts), 1)

    def test_equal_loans_are_counted_and_a_changed_id_or_rate_is_not_a_new_loan(self):
        ex = FakeExchange("10000")
        e = engine(ex, live=False)
        s = Config.from_dict(CONFIG).snapshot()[0]
        ex.add_loan("200", 8.0, 2)
        self.assertEqual(e.run_cycle(s).fills, [])
        ex.add_loan("200", 8.0, 2)  # the same amount, opened at the same moment
        ex.add_loan("200", 8.0, 2)
        self.assertEqual(len(e.run_cycle(s).fills), 2)
        ex.loans[0] = dataclasses.replace(ex.loans[0], id=999_999, rate=ex.loans[0].rate * 2, kind="loan")
        self.assertEqual(e.run_cycle(s).fills, [])
        ex.loans.pop()  # repaid
        self.assertEqual(e.run_cycle(s).fills, [])
        ex.add_loan("200", 8.0, 2)
        self.assertEqual(len(e.run_cycle(s).fills), 1)

    def test_a_dry_run_reports_fills_but_not_its_plans(self):
        ex = FakeExchange("10000")
        inbox = Inbox()
        runner = Runner(engine(ex, live=False), Config.from_dict(CONFIG), inbox)
        runner.tick()
        self.assertEqual(inbox.texts, [])
        ex.add_loan("150", 8.0, 2)
        runner.tick()
        self.assertEqual(len(inbox.texts), 1)
        self.assertIn("成交 150.00 USDT", inbox.texts[0])

    def test_funding_that_comes_back_is_told_once_with_its_new_offer(self):
        ex = FakeExchange("10000")
        ex.add_loan("999.3", 8.0, 2)  # opened an hour ago, for two days
        inbox = Inbox()
        runner = Runner(engine(ex), Config.from_dict(CONFIG), inbox)
        first = runner.tick()[0]
        self.assertEqual((first.returned, len(inbox.texts)), ([], 1))
        ex.loans.pop()  # the borrower returns it: the money is free again
        second = runner.tick()[0]
        self.assertEqual([(x["amount"], x["period"], x["early"], x["held_ms"], x["watched"]) for x in second.returned], [(999.3, 2, True, 3_600_000, True)])
        # All eight slots were taken, so the bot lays the whole 10,000 out afresh to fit the money in.
        self.assertEqual((second.fills, sum(p["amount"] for p in second.placed), ex.free), ([], D("10000"), D(0)))
        self.assertEqual(len(inbox.texts), 2)  # one message: the return and where the money went
        lines = inbox.texts[1].split("\n")
        self.assertEqual(lines[:3], ["↩️ <b>t 提前還款 999.30 USDT</b>", "999.30 @ 年化 8.00%，2 天，借了約 1 小時", "🔄 改掛單"])
        self.assertEqual((lines[3][:2], sum(x.startswith("掛 ") for x in lines)), ("撤 ", 8))
        self.assertEqual(lines[-2:], ["放貸中 0.00｜掛單中 10,000.00｜閒置 0.00", "#bfxlender"])
        third = runner.tick()[0]
        self.assertEqual((third.returned, len(inbox.texts)), ([], 2))  # not again

    def test_a_loan_that_ran_its_length_is_not_called_early(self):
        ex = FakeExchange("10000")
        ex.add_loan("200", 8.0, 2)
        ex.add_loan("300", 8.0, 2)
        ex.loans[0] = dataclasses.replace(ex.loans[0], opened_ms=NOW_MS - 2 * 86_400_000 + 5 * 60_000)  # ends in five minutes
        e = engine(ex, live=False)
        s = Config.from_dict(CONFIG).snapshot()[0]
        e.run_cycle(s)
        ex.loans.clear()
        res = e.run_cycle(s)
        self.assertEqual([(x["amount"], x["early"]) for x in res.returned], [(200.0, False), (300.0, True)])
        self.assertIn("<b>t 還款 500.00 USDT</b>（2 筆）", return_message("t", "UST", res))
        self.assertEqual(e.store.latest_snapshot("t")["returned"][0]["amount"], 200.0)  # kept with the cycle

    def test_a_return_while_the_program_was_stopped_gives_an_upper_bound(self):
        ex = FakeExchange("10000")
        ex.add_loan("200", 8.0, 2)
        ex.add_loan("200", 8.0, 2)  # an equal one, opened at the same moment
        store = Store(":memory:")
        s = Config.from_dict(CONFIG).snapshot()[0]
        engine(ex, store, live=False).run_cycle(s)
        ex.loans.pop()
        ex.add_loan("150", 8.0, 2)
        later = Engine(ex, store, live=False, clock=lambda: (NOW_MS + 3 * 3_600_000) / 1000, sleep=lambda s: None)  # a new process, three hours on
        res = later.run_cycle(s)
        self.assertEqual([(x["amount"], x["watched"], x["held_ms"]) for x in res.returned], [(200.0, False, 4 * 3_600_000)])  # one of the two equal loans
        self.assertEqual([f["amount"] for f in res.fills], [D("150")])
        texts = messages("t", "UST", res)
        self.assertEqual([t[0] for t in texts], ["✅", "↩"])
        self.assertIn("最多借了 4 小時", texts[1])

    def test_what_an_older_version_stored_reports_no_return_and_breaks_nothing(self):
        ex = FakeExchange("10000")
        ex.add_loan("200", 8.0, 2)
        e = engine(ex, live=False)
        s = Config.from_dict(CONFIG).snapshot()[0]
        e.run_cycle(s)
        e.store.set_view("t", "loans_seen", {"keys": e.store.get_view("t", "loans_seen")["keys"]})  # the keys only
        ex.loans.pop()
        ex.add_loan("150", 8.0, 2)
        res = e.run_cycle(s)
        self.assertEqual((res.returned, [f["amount"] for f in res.fills], res.status), ([], [D("150")], "running"))
        ex.loans.pop()
        self.assertEqual([x["amount"] for x in e.run_cycle(s).returned], [150.0])  # from the next cycle on it works

    def test_a_notifier_that_breaks_never_stops_the_lending(self):
        class Broken:
            def post(self, text):
                raise RuntimeError("no network")

        ex = FakeExchange("10000")
        results = Runner(engine(ex), Config.from_dict(CONFIG), Broken()).tick()
        self.assertEqual((results[0].status, len(ex.open)), ("running", 8))


class SettingsTest(unittest.TestCase):
    def test_env_files_other_programs_write(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / ".env"
            path.write_text('export A=1\nB="two # words" # a comment after the quotes\nC=three # a comment\n#D=4\nE=\nF=\'x\'\nG="\n', encoding="utf-8")
            self.assertEqual(read_env_file(path), {"A": "1", "B": "two # words", "C": "three", "E": "", "F": "x", "G": '"'})

    def test_where_the_telegram_settings_come_from(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {}, clear=False):
            for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
                os.environ.pop(name, None)
            own, shared = Path(d) / ".env", Path(d) / "other.env"
            own.write_text("BFX_API_KEY=k\n", encoding="utf-8")
            self.assertEqual(load_telegram(own), ("", "", ""))
            self.assertEqual(load_telegram(own, str(Path(d) / "missing.env")), ("", "", ""))
            shared.write_text(f"OTHER=1\nTELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_CHAT_ID={CHAT}\n", encoding="utf-8")
            self.assertEqual(load_telegram(own, str(shared)), (TOKEN, CHAT, str(shared)))
            own.write_text("TELEGRAM_CHAT_ID=42\n", encoding="utf-8")
            self.assertEqual(load_telegram(own, str(shared)), ("", "42", str(own)))  # never half from one file, half from another
            os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"] = "env-token", "7"
            self.assertEqual(load_telegram(own, str(shared)), ("env-token", "7", "環境變數"))

    def test_the_shared_file_is_a_setting_that_survives_a_save(self):
        base = {"bots": [{"name": "a", "currency": "USDT"}]}
        self.assertEqual(Config.from_dict(base).telegram_env_file, "")
        self.assertNotIn("notify", Config.from_dict(base).to_dict())
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.json"
            path.write_text(json.dumps({**base, "notify": {"telegram_env_file": " C:/x/.env "}}), encoding="utf-8")
            c = Config.load(path)
            self.assertEqual(c.telegram_env_file, "C:/x/.env")
            c.update_bot("a", {"min_apr": 5})  # the dashboard saving a setting
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["notify"], {"telegram_env_file": "C:/x/.env"})
        for bad in ({"notify": []}, {"notify": {"telegram_env_file": 5}}):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                Config.from_dict({**base, **bad})


if __name__ == "__main__":
    unittest.main()
