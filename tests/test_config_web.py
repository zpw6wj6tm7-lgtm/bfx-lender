import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path
from unittest import mock

from bfxlender.config import BotSettings, Config, ConfigError, load_credentials, read_env_file
from bfxlender.store import Store
from bfxlender.web import make_server

D = Decimal
BASE = {"bots": [{"name": "USDT Lender", "currency": "USDT"}]}


class ConfigTest(unittest.TestCase):
    def test_defaults(self):
        c = Config.from_dict(BASE)
        b = c.bots[0]
        self.assertEqual((b.currency, b.symbol, b.mode, b.max_period_days, b.reserve, b.min_offer), ("UST", "fUST", "high_yield", 30, D(0), D(150)))
        self.assertEqual((c.interval_seconds, c.host, c.port), (60, "127.0.0.1", 8787))

    def test_rejects_bad_settings(self):
        def bots(**kw):
            return {"bots": [{"name": "a", "currency": "USDT", **kw}]}

        bad = [
            {},
            {"bots": []},
            bots(currency="BTC"),
            bots(mode="yolo"),
            bots(reserve=-1),
            bots(reserve="abc"),
            bots(reserve=True),
            bots(reserve="NaN"),
            bots(max_period_days=1),
            bots(max_period_days=121),
            bots(max_period_days=2.5),
            bots(min_offer=10),
            bots(max_offers=0),
            bots(enabled="yes"),
            bots(aff_code="x"),
            bots(name="../etc"),
            {"bots": [{"name": "a", "currency": "USDT"}, {"name": "b", "currency": "UST"}]},
            {"bots": [{"name": "a", "currency": "USDT"}, {"name": "A", "currency": "USD"}]},
            {**BASE, "dashboard": {"host": "0.0.0.0"}},
            {**BASE, "dashboard": {"port": 80}},
            {**BASE, "interval_seconds": 5},
        ]
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises(ConfigError):
                Config.from_dict(raw)

    def test_update_saves_and_refuses_protected_fields(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.json"
            path.write_text(json.dumps(BASE), encoding="utf-8")
            c = Config.load(path)
            updated = c.update_bot("USDT Lender", {"mode": "fast", "reserve": 250.5, "enabled": False})
            self.assertEqual((updated.mode, updated.reserve, updated.enabled), ("fast", D("250.5"), False))
            again = Config.load(path)
            self.assertEqual((again.bots[0].mode, again.bots[0].reserve, again.bots[0].enabled), ("fast", D("250.5"), False))
            self.assertFalse(list(Path(d).glob("*.tmp")))
            for changes in ({"currency": "USD"}, {"name": "x"}, {"min_offer": 1}, {}, {"reserve": -5}, {"mode": "bad"}):
                with self.subTest(changes=changes), self.assertRaises(ConfigError):
                    c.update_bot("USDT Lender", changes)
            with self.assertRaises(ConfigError):
                c.update_bot("nobody", {"mode": "fast"})
            self.assertEqual(Config.load(path).bots[0].reserve, D("250.5"))  # failed edits changed nothing

    def test_adding_a_lender_copies_the_first_one_paused_and_saves(self):
        first = {"name": "USDT Lender", "currency": "USDT", "mode": "high_yield", "reserve": 50, "min_apr": 11, "max_apr": 16, "max_period_days": 120, "max_offers": 6, "tail_share": 10, "tail_min_apr": 150, "tail_max_apr": 900}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.json"
            path.write_text(json.dumps({"bots": [first], "notify": {"telegram_env_file": "x/.env"}}), encoding="utf-8")
            c = Config.load(path)
            self.assertEqual(c.addable(), [{"currency": "USD", "name": "USD Lender", "like": "USDT Lender"}])
            added = c.add_bot("usd")
            self.assertEqual((added.name, added.currency, added.symbol, added.enabled), ("USD Lender", "USD", "fUSD", False))
            copied = {k: v for k, v in added.to_dict().items() if k not in ("name", "currency", "enabled")}
            self.assertEqual(copied, {k: v for k, v in c.bots[0].to_dict().items() if k not in ("name", "currency", "enabled")})
            self.assertTrue(c.bots[0].enabled)  # the lender that was already there is left as it was
            again = Config.load(path)
            self.assertEqual([b.to_dict() for b in again.bots], [b.to_dict() for b in c.bots])
            self.assertEqual(again.telegram_env_file, "x/.env")
            self.assertEqual((c.addable(), [s.name for s in c.snapshot()]), ([], ["USDT Lender", "USD Lender"]))
            for currency in ("USD", "usd", "UST", "USDT", "BTC", "", None, 5, ["USD"]):
                with self.subTest(currency=currency), self.assertRaises(ConfigError):
                    c.add_bot(currency)
            self.assertEqual(len(Config.load(path).bots), 2)

    def test_a_lender_that_cannot_be_saved_is_not_added(self):
        c = Config.from_dict(BASE, Path("config.json"))
        with mock.patch.object(Config, "save", side_effect=OSError("disk full")), self.assertRaisesRegex(ConfigError, "沒有新增"):
            c.add_bot("USD")
        self.assertEqual([b.name for b in c.bots], ["USDT Lender"])

    def test_an_added_lender_gets_a_name_that_is_free(self):
        c = Config.from_dict({"bots": [{"name": "usdt lender", "currency": "USD"}]})  # a USD lender that took the other name
        self.assertEqual(c.addable(), [{"currency": "UST", "name": "USDT Lender 2", "like": "usdt lender"}])
        self.assertEqual(c.add_bot("USDT").name, "USDT Lender 2")

    def test_maximum_apr(self):
        def bots(**kw):
            return {"bots": [{"name": "a", "currency": "USDT", **kw}]}

        self.assertEqual(Config.from_dict(BASE).bots[0].max_apr, D(0))  # no ceiling unless asked
        b = Config.from_dict(bots(min_apr=12, max_apr=12)).bots[0]
        self.assertEqual((b.max_apr, b.to_dict()["max_apr"]), (D(12), 12))
        for raw in (bots(min_apr=12, max_apr=11), bots(max_apr=-1), bots(max_apr=400), bots(max_apr="x")):
            with self.subTest(raw=raw), self.assertRaises(ConfigError):
                Config.from_dict(raw)
        c = Config.from_dict(bots(min_apr=10))
        self.assertEqual(c.update_bot("a", {"max_apr": 12}).max_apr, D(12))
        with self.assertRaises(ConfigError):
            c.update_bot("a", {"min_apr": 13})  # would cross the ceiling
        self.assertEqual(c.bots[0].min_apr, D(10))
        self.assertEqual(c.update_bot("a", {"max_apr": 0, "min_apr": 13}).min_apr, D(13))

    def test_snapshot_is_a_copy(self):
        c = Config.from_dict(BASE)
        c.snapshot()[0].reserve = D(999)
        self.assertEqual(c.bots[0].reserve, D(0))

    def test_env_file_and_credentials(self):
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / ".env"
            env.write_text('# comment\nBFX_API_KEY = "abc"\nBFX_API_SECRET=\'s3\'\nOTHER\n', encoding="utf-8")
            self.assertEqual(read_env_file(env), {"BFX_API_KEY": "abc", "BFX_API_SECRET": "s3"})
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(load_credentials(env), ("abc", "s3"))
                self.assertEqual(load_credentials(Path(d) / "missing"), ("", ""))
            with mock.patch.dict(os.environ, {"BFX_API_KEY": "fromenv"}, clear=True):
                self.assertEqual(load_credentials(env), ("fromenv", "s3"))


class WebTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        path = Path(self.dir.name) / "config.json"
        path.write_text(json.dumps(BASE), encoding="utf-8")
        self.config = Config.load(path)
        self.config.port = 0  # any free port
        self.store = Store(":memory:")
        self.changes = 0
        self.server = make_server(self.config, self.store, live=False, has_key=True, on_change=self._changed)
        self.port = self.server.server_address[1]
        self.config.port = 8787  # what gets saved must stay a valid setting
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.token = self._get("/")[2].split('name="lender-token" content="')[1].split('"')[0]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.dir.cleanup()

    def _changed(self):
        self.changes += 1

    def _call(self, method, path, body=None, headers=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, dict(r.headers), r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode("utf-8")

    def _get(self, path, headers=None):
        return self._call("GET", path, headers=headers)

    def _post(self, changes, token=None, headers=None, name="USDT%20Lender"):
        h = {"Content-Type": "application/json", "X-Lender-Token": self.token if token is None else token, **(headers or {})}
        return self._call("POST", f"/api/bots/{name}/settings", json.dumps(changes).encode(), h)

    def test_serves_the_page_with_a_token_and_a_strict_policy(self):
        status, headers, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertNotIn("__TOKEN__", body)
        self.assertGreaterEqual(len(self.token), 32)
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertNotIn("unsafe-inline", headers["Content-Security-Policy"])
        for path in ("/app.js", "/app.css"):
            self.assertEqual(self._get(path)[0], 200)
        self.assertEqual(self._get("/../config.json")[0], 404)
        self.assertEqual(self._get("/.env")[0], 404)

    def test_state_has_settings_but_no_secrets(self):
        with mock.patch.dict(os.environ, {"BFX_API_KEY": "KEY-SHOULD-NOT-LEAK", "BFX_API_SECRET": "SECRET-SHOULD-NOT-LEAK"}):
            status, _, body = self._get("/api/state")
        state = json.loads(body)
        self.assertEqual((status, state["live"], state["bots"][0]["settings"]["name"]), (200, False, "USDT Lender"))
        self.assertIsNone(state["bots"][0]["snapshot"])
        self.assertNotIn("SHOULD-NOT-LEAK", body)
        self.assertNotIn(self.token, body)

    def test_state_attaches_the_stored_history_view(self):
        self.store.add_snapshot("USDT Lender", 1, {"ts": 1, "market": {"rows": []}})
        self.assertIsNone(json.loads(self._get("/api/state")[2])["bots"][0]["snapshot"]["market"]["history"])
        self.store.set_view("USDT Lender", "history", {"levels": [{"apr": 12.0}]})
        state = json.loads(self._get("/api/state")[2])
        self.assertEqual(state["bots"][0]["snapshot"]["market"]["history"], {"levels": [{"apr": 12.0}]})

    def test_a_failed_cycle_shows_the_last_figures_that_were_read_not_zeros(self):
        now = int(time.time() * 1000)
        good, failed = now - 4_000_000, now - 400_000
        lent = {"ts": good, "status": "running", "note": "", "balance": 399999.3, "lent": 399999.3, "offered": 0, "loans": [{"amount": 399000}], "placed": [{"amount": 1}], "fills": [{"amount": 2}]}
        self.store.add_snapshot("USDT Lender", good, lent)
        refused = {"ts": failed, "status": "error", "note": "交易所回應錯誤：ip: invalid", "errors": ["ip: invalid"], "balance": 0, "lent": 0, "offered": 0, "loans": []}
        self.store.add_snapshot("USDT Lender", failed, refused)
        bot = json.loads(self._get("/api/state")[2])["bots"][0]
        snap = bot["snapshot"]
        self.assertEqual((snap["status"], snap["note"], snap["errors"]), ("error", "交易所回應錯誤：ip: invalid", ["ip: invalid"]))
        self.assertEqual((snap["balance"], snap["lent"], len(snap["loans"])), (399999.3, 399999.3, 1))  # what was last read
        self.assertEqual((snap["ts"], snap["as_of_ms"]), (failed, good))  # tried then, figures from then
        self.assertEqual((snap["placed"], snap["fills"]), ([], []))  # what that old cycle did is not news now
        self.assertFalse(bot["stale"])  # 400 seconds since the last try: backing off after errors, not stopped
        self.assertEqual([p["balance"] for p in bot["series"]], [399999.3])  # the failed cycle's zeros are not charted
        self.assertEqual(self.store.latest_snapshot("USDT Lender")["balance"], 0)  # the record itself is left as it was

    def test_a_bot_that_never_read_anything_or_went_silent_says_so(self):
        now = int(time.time() * 1000)
        self.store.add_snapshot("USDT Lender", now - 60_000, {"ts": now - 60_000, "status": "error", "note": "交易所回應錯誤：apikey: invalid", "balance": 0})
        bot = json.loads(self._get("/api/state")[2])["bots"][0]
        self.assertEqual((bot["snapshot"]["status"], bot["snapshot"]["as_of_ms"], bot["stale"]), ("error", None, False))
        self.store.add_snapshot("USDT Lender", now - 30_000, {"ts": now - 30_000, "status": "running", "balance": 5})
        bot = json.loads(self._get("/api/state")[2])["bots"][0]
        self.assertEqual((bot["snapshot"]["balance"], "as_of_ms" in bot["snapshot"]), (5, False))  # back to normal: nothing carried
        with mock.patch("bfxlender.web.time.time", return_value=now / 1000 + 400):
            self.assertTrue(json.loads(self._get("/api/state")[2])["bots"][0]["stale"])  # a healthy loop is never this quiet

    def test_rejects_requests_for_another_host(self):
        self.assertEqual(self._get("/api/state", {"Host": "evil.example"})[0], 403)
        self.assertEqual(self._post({"mode": "fast"}, headers={"Host": "evil.example:8787"})[0], 403)

    def test_changes_need_the_token_and_the_same_origin(self):
        self.assertEqual(self._post({"mode": "fast"}, token="")[0], 403)
        self.assertEqual(self._post({"mode": "fast"}, token="x" * 43)[0], 403)
        self.assertEqual(self._post({"mode": "fast"}, headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self._post({"mode": "fast"}, headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual((self.config.bots[0].mode, self.changes), ("high_yield", 0))

    def test_valid_change_is_applied_saved_and_wakes_the_loop(self):
        status, _, body = self._post({"mode": "fast", "reserve": 300, "enabled": False}, headers={"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["settings"]["mode"], "fast")
        self.assertEqual((self.config.bots[0].reserve, self.config.bots[0].enabled, self.changes), (D(300), False, 1))
        self.assertEqual(Config.load(self.config.path).bots[0].mode, "fast")

    def test_invalid_changes_are_refused(self):
        for changes in ({"currency": "USD"}, {"reserve": -1}, {"max_period_days": 500}, {"name": "x"}):
            with self.subTest(changes=changes):
                self.assertEqual(self._post(changes)[0], 400)
        self.assertEqual(self._post({"mode": "fast"}, name="nobody")[0], 400)
        self.assertEqual(self._call("POST", "/api/bots/USDT%20Lender/settings", b"{not json", {"Content-Type": "application/json", "X-Lender-Token": self.token})[0], 400)
        self.assertEqual(self._call("POST", "/api/other", b"{}", {"Content-Type": "application/json", "X-Lender-Token": self.token})[0], 404)
        self.assertEqual(self.changes, 0)

    def _add(self, body, token=None, headers=None):
        h = {"Content-Type": "application/json", "X-Lender-Token": self.token if token is None else token, **(headers or {})}
        return self._call("POST", "/api/bots", json.dumps(body).encode(), h)

    def test_the_page_can_add_a_lender_for_a_currency_that_has_none(self):
        state = json.loads(self._get("/api/state")[2])
        self.assertEqual(state["addable"], [{"currency": "USD", "name": "USD Lender", "like": "USDT Lender"}])
        status, _, body = self._add({"currency": "USD"}, headers={"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual((status, json.loads(body)["settings"]["name"], json.loads(body)["settings"]["enabled"]), (200, "USD Lender", False))
        self.assertEqual(self.changes, 1)  # the loop is woken: the new lender's first cycle runs now
        state = json.loads(self._get("/api/state")[2])
        self.assertEqual(([b["settings"]["name"] for b in state["bots"]], state["addable"]), (["USDT Lender", "USD Lender"], []))
        self.assertIsNone(state["bots"][1]["snapshot"])  # no cycle yet: the page says so
        self.assertEqual([(b.currency, b.enabled) for b in Config.load(self.config.path).bots], [("UST", True), ("USD", False)])
        self.assertEqual(self._post({"min_apr": 9}, name="USD%20Lender")[0], 200)  # and it is edited like any other

    def test_adding_a_lender_is_guarded_like_every_other_change(self):
        self.assertEqual(self._add({"currency": "USD"}, token="")[0], 403)
        self.assertEqual(self._add({"currency": "USD"}, headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self._add({"currency": "USD"}, headers={"Host": "evil.example:8787"})[0], 403)
        self.assertEqual(self._add({"currency": "USD"}, headers={"Content-Type": "text/plain"})[0], 415)
        for body in ({"currency": "USDT"}, {"currency": "BTC"}, {"currency": 5}, {}, {"currency": "USD", "enabled": True}, {"currency": "USD", "min_apr": 1}, ["USD"]):
            with self.subTest(body=body):
                self.assertEqual(self._add(body)[0], 400)
        self.assertEqual(([b.name for b in self.config.bots], self.changes), (["USDT Lender"], 0))
        self.assertEqual(self._add({"currency": "USD"})[0], 200)
        self.assertEqual(self._add({"currency": "USD"})[0], 400)  # one lender per currency
        self.assertEqual((len(self.config.bots), self.changes), (2, 1))


if __name__ == "__main__":
    unittest.main()
