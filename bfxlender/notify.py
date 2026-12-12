"""Telegram notifications: offers that borrowers took, and offers the bot moved.

Messages are sent from a background thread, so a slow or unreachable Telegram can never delay or
fail the lending loop. The bot token is a secret: it is never printed, logged or put in an error.
"""
from __future__ import annotations

import html
import json
import queue
import re
import threading
import time
import urllib.error
import urllib.request
from decimal import Decimal
from typing import Any, Callable

API = "https://api.telegram.org"
TOKEN_SHAPE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{20,}$")
CHAT_SHAPE = re.compile(r"^(-?\d{1,20}|@[A-Za-z0-9_]{4,})$")
MAX_TEXT = 3500  # Telegram refuses more than 4096 characters
LINES_SHOWN = 8
ATTEMPTS = 3
TAG = "#bfxlender"  # the chat is shared with other alerts: a tag to search by
RETRY_SECONDS = (2.0, 6.0)


class NotifyError(Exception):
    """A message could not be sent. `permanent` errors (bad token, unknown chat) are not worth trying again."""

    def __init__(self, message: str, permanent: bool = False):
        super().__init__(message)
        self.permanent = permanent


class Telegram:
    def __init__(self, token: str, chat_id: str, timeout: float = 8.0, opener: Callable[..., Any] = urllib.request.urlopen):
        if not TOKEN_SHAPE.match(token):
            raise NotifyError("TELEGRAM_BOT_TOKEN 的格式不對（BotFather 給的權杖，長得像 123456789:AA…）", True)
        if not CHAT_SHAPE.match(chat_id):
            raise NotifyError("TELEGRAM_CHAT_ID 的格式不對（應該是一串數字，群組是負數）", True)
        self._token = token
        self._chat_id = chat_id
        self._timeout = timeout
        self._opener = opener

    def _clean(self, text: str) -> str:
        return text.replace(self._token, "***")

    def send(self, text: str) -> None:
        """Send one message. `text` is Telegram HTML: anything that is not markup must already be escaped."""
        body = json.dumps({"chat_id": self._chat_id, "text": text[:MAX_TEXT], "parse_mode": "HTML", "disable_web_page_preview": True}).encode("utf-8")
        request = urllib.request.Request(f"{API}/bot{self._token}/sendMessage", data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with self._opener(request, timeout=self._timeout) as response:
                answer = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise self._refusal(e) from None  # no chaining: the original error knows the URL, and the URL holds the token
        except (OSError, ValueError) as e:
            raise NotifyError(self._clean(f"連不上 Telegram（{type(e).__name__}: {e}）")) from None
        if not isinstance(answer, dict) or not answer.get("ok"):
            raise NotifyError(self._clean(f"Telegram 沒有接受訊息：{str(answer)[:200]}"))

    def _refusal(self, e: urllib.error.HTTPError) -> NotifyError:
        try:
            detail = str(json.loads(e.read().decode("utf-8")).get("description", ""))
        except (OSError, ValueError, AttributeError):
            detail = ""
        detail = self._clean(detail)[:200]
        if e.code in (401, 404):
            return NotifyError("Telegram 不認得這個權杖，請檢查 TELEGRAM_BOT_TOKEN。", True)
        if e.code == 400:
            return NotifyError(f"Telegram 拒絕了訊息（{detail}）。常見原因：TELEGRAM_CHAT_ID 不對，或你還沒在 Telegram 對這個機器人按過「開始」。", True)
        if e.code == 403:
            return NotifyError(f"Telegram 不讓機器人傳訊息給這個對象（{detail}）。請在 Telegram 對機器人按「開始」，群組則要先把它加進去。", True)
        return NotifyError(f"Telegram 回應 HTTP {e.code}（{detail}）")


class Notifier:
    """Queues messages and sends them from its own thread. With no sender it does nothing."""

    def __init__(self, send: Callable[[str], None] | None = None, on_error: Callable[[str], None] = lambda text: None, sleep: Callable[[float], None] = time.sleep, capacity: int = 200):
        self._send = send
        self._on_error = on_error
        self._sleep = sleep
        self._queue: queue.Queue[str] = queue.Queue(maxsize=capacity)
        self.sent = 0
        self.last_error: str | None = None
        if send is not None:
            threading.Thread(target=self._work, name="lender-notify", daemon=True).start()

    @property
    def enabled(self) -> bool:
        return self._send is not None

    def post(self, text: str) -> None:
        """Queue a message. Never blocks: when the queue is full the message is dropped."""
        if self._send is None:
            return
        try:
            self._queue.put_nowait(text)
        except queue.Full:
            self._fail("通知排隊太多，略過了一則")

    def drain(self, timeout: float = 10.0) -> bool:
        """Wait until everything queued so far has been dealt with. False when the time ran out."""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.01)
        return not self._queue.unfinished_tasks

    def _fail(self, text: str) -> None:
        if text != self.last_error:  # say a repeating problem once
            self._on_error(text)
        self.last_error = text

    def _work(self) -> None:
        while True:
            text = self._queue.get()
            try:
                self._deliver(text)
            except Exception as e:  # noqa: BLE001 - this thread must outlive any one message
                self._fail(f"{type(e).__name__}: {e}")
            finally:
                self._queue.task_done()

    def _deliver(self, text: str) -> None:
        assert self._send is not None
        for attempt in range(ATTEMPTS):
            try:
                self._send(text)
            except NotifyError as e:
                if e.permanent or attempt == ATTEMPTS - 1:
                    self._fail(str(e))
                    return
                self._sleep(RETRY_SECONDS[min(attempt, len(RETRY_SECONDS) - 1)])
            else:
                self.sent += 1
                self.last_error = None
                return


# ---- what to say ---------------------------------------------------------------------------------


def _money(value: Any) -> str:
    return f"{Decimal(str(value)):,.2f}"


def _unit(currency: str) -> str:
    return "USDT" if currency == "UST" else currency


def _terms(item: dict[str, Any]) -> str:
    rate = "FRR" if item.get("apr") is None else f"年化 {item['apr']:.2f}%"
    tail = "（尾單）" if item.get("tail") or item.get("tier") == "tail" else ""
    return f"{_money(item['amount'])} @ {rate}，{item['period']} 天{tail}"


def _funds(result: Any) -> str:
    return f"放貸中 {_money(result.lent)}｜掛單中 {_money(result.offered)}｜閒置 {_money(result.available)}"


def _span(ms: Any) -> str:
    minutes = max(1, round(float(ms) / 60_000))
    if minutes < 60:
        return f"{minutes} 分鐘"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} 小時" + (f" {minutes} 分" if minutes else "")
    days, hours = divmod(hours, 24)
    return f"{days} 天" + (f" {hours} 小時" if hours else "")


def _close(lines: list[str], result: Any) -> str:
    if result.status != "error":  # after a failed cycle the totals were never worked out
        lines = lines + [_funds(result)]
    return "\n".join(lines + [TAG])


def fill_message(name: str, currency: str, result: Any) -> str | None:
    """Offers that became loans since the last cycle."""
    fills = result.fills
    if not fills:
        return None
    total = sum((Decimal(str(f["amount"])) for f in fills), Decimal(0))
    head = f"✅ <b>{html.escape(name)} 成交 {_money(total)} {_unit(currency)}</b>" + (f"（{len(fills)} 筆）" if len(fills) > 1 else "")
    lines = [head] + [_terms(f) for f in fills[:LINES_SHOWN]]
    if len(fills) > LINES_SHOWN:
        lines.append(f"…另外 {len(fills) - LINES_SHOWN} 筆")
    priced = [f for f in fills if f.get("apr") is not None]
    if len(fills) > 1 and priced and total > 0:
        average = sum(Decimal(str(f["apr"])) * Decimal(str(f["amount"])) for f in priced) / sum(Decimal(str(f["amount"])) for f in priced)
        lines.append(f"平均年化 {average:.2f}%")
    return _close(lines, result)


def _how_it_ended(loan: dict[str, Any]) -> str:
    if not loan.get("early"):
        return "到期"
    return ("借了約 " if loan.get("watched") else "最多借了 ") + _span(loan.get("held_ms", 0))


def return_message(name: str, currency: str, result: Any) -> str | None:
    """Loans that ended since the last cycle, and where the bot put the money in that same cycle."""
    back = getattr(result, "returned", None)
    if not back:
        return None
    total = sum((Decimal(str(x["amount"])) for x in back), Decimal(0))
    early = [bool(x.get("early")) for x in back]
    what = "提前還款" if all(early) else "還款" if any(early) else "到期還款"
    head = f"↩️ <b>{html.escape(name)} {what} {_money(total)} {_unit(currency)}</b>" + (f"（{len(back)} 筆）" if len(back) > 1 else "")
    lines = [head] + [f"{_terms(x)}，{_how_it_ended(x)}" for x in back[:LINES_SHOWN]]
    if len(back) > LINES_SHOWN:
        lines.append(f"…另外 {len(back) - LINES_SHOWN} 筆")
    moved = _change_lines(name, currency, result, titled=False)
    return _close(lines + moved, result)


def change_message(name: str, currency: str, result: Any) -> str | None:
    """Offers the bot really took off or put on the book this cycle (never the plans of a dry run)."""
    lines = _change_lines(name, currency, result, titled=True)
    return _close(lines, result) if lines else None


def _change_lines(name: str, currency: str, result: Any, titled: bool) -> list[str]:
    if not result.live or not (result.cancelled or result.placed):
        return []
    what = "改掛單" if result.cancelled and result.placed else "掛單" if result.placed else "撤單"
    lines = [f"🔄 <b>{html.escape(name)} {what}</b>（{_unit(currency)}）" if titled else f"🔄 {what}"]
    for kind, items in (("撤", result.cancelled), ("掛", result.placed)):
        for item in items[:LINES_SHOWN]:
            reason = f"（{html.escape(str(item['reason']))}）" if item.get("reason") else ""
            lines.append(f"{kind} {_terms(item)}{reason}")
        if len(items) > LINES_SHOWN:
            lines.append(f"…另外{kind} {len(items) - LINES_SHOWN} 張")
    return lines + [f"⚠️ {html.escape(str(problem)[:200])}" for problem in result.errors[:3]]


def messages(name: str, currency: str, result: Any) -> list[str]:
    """What one cycle is worth telling. Money that came back and its new offers go out as one message."""
    moved = return_message(name, currency, result) or change_message(name, currency, result)
    return [text for text in (fill_message(name, currency, result), moved) if text]
