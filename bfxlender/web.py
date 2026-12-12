"""Local dashboard: read state, pause/resume a bot, edit its settings, add a bot for another currency. Loopback only.

The page can change what the bot does with real funds, so every request must name this server in
its Host header (stops DNS rebinding) and every change must carry the per-process token that only
the served page knows (stops other websites from posting to localhost).
"""
from __future__ import annotations

import hmac
import json
import secrets
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

from .config import Config, ConfigError
from .store import Store, dumps

STATIC = Path(__file__).parent / "static"
FILES = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"), "/app.css": ("app.css", "text/css; charset=utf-8")}
CSP = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
MAX_BODY = 16 * 1024
SERIES_FIELDS = ("balance", "lent", "offered", "available", "lent_apr")
MAX_BACKOFF_SECONDS = 600  # the loop waits up to this long between tries after failed cycles
THIS_CYCLE_ONLY = ("cancelled", "placed", "fills", "returned")


def _shown(store: Store, bot: str) -> dict[str, Any] | None:
    """The snapshot the page shows. After a failed cycle: the last figures that were read, marked with when."""
    snap = store.latest_snapshot(bot)
    if not snap or snap.get("status") != "error":
        return snap
    good = store.latest_good_snapshot(bot)
    if good is None:
        return {**snap, "as_of_ms": None}  # never read anything yet: say so instead of showing zeros
    carried = {**good, **{key: [] for key in THIS_CYCLE_ONLY}}
    return {**carried, "ts": snap["ts"], "status": "error", "note": snap.get("note", ""), "errors": snap.get("errors", []), "as_of_ms": good["ts"]}


def build_state(config: Config, store: Store, live: bool, has_key: bool, now_ms: int | None = None) -> dict[str, Any]:
    """Everything the page shows. Never includes the API key or secret."""
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    bots = []
    for s in config.snapshot():
        snap = _shown(store, s.name)
        if snap and snap.get("market"):
            snap["market"]["history"] = store.get_view(s.name, "history")
        quiet = max(config.interval_seconds * 5, 300)
        if snap and snap.get("status") == "error":
            quiet = max(quiet, MAX_BACKOFF_SECONDS + config.interval_seconds * 2)  # it is backing off, not stopped
        bots.append(
            {
                "settings": s.to_dict(),
                "snapshot": snap,
                "stale": snap is None or now_ms - snap["ts"] > quiet * 1000,
                "earnings": store.earnings_summary(s.currency, now_ms),
                "daily": store.daily_earnings(s.currency, 30, now_ms),
                "series": store.series(s.name, now_ms - 86_400_000, SERIES_FIELDS),
                "actions": store.recent_actions(s.name, 30),
            }
        )
    return {"now": now_ms, "live": live, "has_key": has_key, "interval_seconds": config.interval_seconds, "bots": bots, "addable": config.addable()}


def make_server(config: Config, store: Store, live: bool, has_key: bool, on_change: Callable[[], None] = lambda: None) -> ThreadingHTTPServer:
    token = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        server_version = "bfx-lender"

        def log_message(self, *args: Any) -> None:  # keep the console quiet
            pass

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, value: Any) -> None:
            self._send(status, dumps(value).encode("utf-8"), "application/json; charset=utf-8")

        def _host_ok(self) -> bool:
            port = self.server.server_address[1]
            return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def do_GET(self) -> None:  # noqa: N802
            if not self._host_ok():
                return self._json(403, {"error": "bad host"})
            path = self.path.split("?", 1)[0]
            if path in FILES:
                name, content_type = FILES[path]
                body = (STATIC / name).read_bytes()
                if name == "index.html":
                    body = body.replace(b"__TOKEN__", token.encode("ascii"))
                return self._send(200, body, content_type)
            if path == "/api/state":
                return self._json(200, build_state(config, store, live, has_key))
            self._json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            # Taken off the wire before any refusal: closing a connection on unread bytes resets it, and the
            # page would see a network failure instead of the reason. Nothing is done with it until every check passed.
            raw = self.rfile.read(length) if 0 <= length <= MAX_BODY else b""
            if not self._host_ok():
                return self._json(403, {"error": "bad host"})
            port = self.server.server_address[1]
            origin = self.headers.get("Origin")
            if origin is not None and origin not in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
                return self._json(403, {"error": "bad origin"})
            if not hmac.compare_digest(self.headers.get("X-Lender-Token", ""), token):
                return self._json(403, {"error": "bad token"})
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return self._json(415, {"error": "json only"})
            if not 0 <= length <= MAX_BODY:
                return self._json(413, {"error": "body too large"})
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except ValueError:
                return self._json(400, {"error": "不是有效的 JSON"})
            parts = [unquote(p) for p in self.path.split("?", 1)[0].strip("/").split("/")]
            try:
                if parts == ["api", "bots"]:  # a lender for a currency that has none yet
                    if not isinstance(body, dict) or set(body) != {"currency"}:
                        raise ConfigError("新增機器人只需要 currency 一個欄位")
                    updated = config.add_bot(body["currency"])
                elif len(parts) == 4 and parts[:2] == ["api", "bots"] and parts[3] == "settings":
                    updated = config.update_bot(parts[2], body)
                else:
                    return self._json(404, {"error": "not found"})
            except ConfigError as e:
                return self._json(400, {"error": str(e)})
            on_change()
            self._json(200, {"settings": updated.to_dict()})

    return ThreadingHTTPServer((config.host, config.port), Handler)
