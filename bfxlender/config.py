"""Settings: config.json for bots (no secrets) and .env for the API key."""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

MODES = ("high_yield", "fast")
CURRENCIES = {"UST": "UST", "USDT": "UST", "USD": "USD"}
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
EDITABLE = ("enabled", "mode", "reserve", "min_apr", "max_apr", "max_period_days", "max_offers", "tail_share", "tail_min_apr", "tail_max_apr")
MAX_APR = Decimal(2555)  # Bitfinex takes no funding rate above 7% a day


class ConfigError(ValueError):
    pass


def unit_of(currency: str) -> str:
    """The name people know a currency by: Bitfinex calls USDT "UST"."""
    return "USDT" if currency == "UST" else currency


def _decimal(value: Any, name: str, low: Decimal | None = None, high: Decimal | None = None) -> Decimal:
    if isinstance(value, bool):
        raise ConfigError(f"{name}: 必須是數字")
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ConfigError(f"{name}: 必須是數字") from None
    if not d.is_finite():
        raise ConfigError(f"{name}: 必須是有限的數字")
    if low is not None and d < low:
        raise ConfigError(f"{name}: 不可小於 {low}")
    if high is not None and d > high:
        raise ConfigError(f"{name}: 不可大於 {high}")
    return d


def _integer(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)) or (isinstance(value, str) and not value.strip().lstrip("-").isdigit()):
        raise ConfigError(f"{name}: 必須是整數")
    n = int(value)
    if not low <= n <= high:
        raise ConfigError(f"{name}: 必須介於 {low} 與 {high}")
    return n


def _num(d: Decimal) -> int | float:
    return int(d) if d == d.to_integral_value() else float(d)


@dataclass
class BotSettings:
    name: str
    currency: str
    enabled: bool = True
    mode: str = "high_yield"
    reserve: Decimal = Decimal(0)
    min_apr: Decimal = Decimal(0)
    max_apr: Decimal = Decimal(0)  # no offer above this; 0 = no ceiling
    max_period_days: int = 30
    max_offers: int = 8
    min_offer: Decimal = Decimal(150)
    # The tail: this share (percent) of what may be lent is kept on offer at rates only a squeeze reaches. 0 = off.
    tail_share: Decimal = Decimal(0)
    tail_min_apr: Decimal = Decimal(100)
    tail_max_apr: Decimal = Decimal(1000)

    @property
    def symbol(self) -> str:
        return f"f{self.currency}"

    @classmethod
    def from_dict(cls, raw: Any) -> "BotSettings":
        if not isinstance(raw, dict):
            raise ConfigError("bots: 每個機器人必須是一個物件")
        unknown = sorted(set(raw) - {"name", "currency", "enabled", "mode", "reserve", "min_apr", "max_apr", "max_period_days", "max_offers", "min_offer", "tail_share", "tail_min_apr", "tail_max_apr"})
        if unknown:
            raise ConfigError(f"{raw.get('name', '?')}: 不認得的設定 {', '.join(map(str, unknown))}")
        name = str(raw.get("name", "")).strip()
        if not name or len(name) > 40 or not all(c.isalnum() or c in "-_ " for c in name):
            raise ConfigError("name: 需為 1-40 個字，只能用文字、數字、空格、- 或 _")
        currency = CURRENCIES.get(str(raw.get("currency", "")).upper())
        if not currency:
            raise ConfigError(f"{name}.currency: 只支援 USDT（UST）或 USD")
        mode = str(raw.get("mode", "high_yield"))
        if mode not in MODES:
            raise ConfigError(f"{name}.mode: 必須是 {' / '.join(MODES)}")
        enabled = raw.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"{name}.enabled: 必須是 true 或 false")
        min_apr = _decimal(raw.get("min_apr", 0), f"{name}.min_apr", Decimal(0), Decimal(365))
        max_apr = _decimal(raw.get("max_apr", 0), f"{name}.max_apr", Decimal(0), Decimal(365))
        if 0 < max_apr < min_apr:
            raise ConfigError(f"{name}.max_apr: 最高年化不可低於最低年化（0 代表不設上限）")
        tail_share = _decimal(raw.get("tail_share", 0), f"{name}.tail_share", Decimal(0), Decimal(100))
        tail_min_apr = _decimal(raw.get("tail_min_apr", 100), f"{name}.tail_min_apr", Decimal(1), MAX_APR)
        tail_max_apr = _decimal(raw.get("tail_max_apr", 1000), f"{name}.tail_max_apr", Decimal(1), MAX_APR)
        if tail_max_apr < tail_min_apr:
            raise ConfigError(f"{name}.tail_max_apr: 尾單最高年化不可低於尾單最低年化")
        if tail_share > 0 and tail_min_apr < max(min_apr, max_apr) + 1:
            # The tail starts where ordinary offers stop: an offer at or above its lowest rate counts as tail.
            raise ConfigError(f"{name}.tail_min_apr: 尾單最低年化至少要比一般掛單的最低年化、最高年化高 1 個百分點")
        return cls(
            name=name,
            currency=currency,
            enabled=enabled,
            mode=mode,
            reserve=_decimal(raw.get("reserve", 0), f"{name}.reserve", Decimal(0)),
            min_apr=min_apr,
            max_apr=max_apr,
            max_period_days=_integer(raw.get("max_period_days", 30), f"{name}.max_period_days", 2, 120),
            max_offers=_integer(raw.get("max_offers", 8), f"{name}.max_offers", 1, 30),
            min_offer=_decimal(raw.get("min_offer", 150), f"{name}.min_offer", Decimal(150)),
            tail_share=tail_share,
            tail_min_apr=tail_min_apr,
            tail_max_apr=tail_max_apr,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "currency": self.currency,
            "enabled": self.enabled,
            "mode": self.mode,
            "reserve": _num(self.reserve),
            "min_apr": _num(self.min_apr),
            "max_apr": _num(self.max_apr),
            "max_period_days": self.max_period_days,
            "max_offers": self.max_offers,
            "min_offer": _num(self.min_offer),
            "tail_share": _num(self.tail_share),
            "tail_min_apr": _num(self.tail_min_apr),
            "tail_max_apr": _num(self.tail_max_apr),
        }


@dataclass
class Config:
    bots: list[BotSettings]
    interval_seconds: int = 60
    host: str = "127.0.0.1"
    port: int = 8787
    telegram_env_file: str = ""  # another .env to take TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID from (not a secret itself)
    path: Path | None = None
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    @classmethod
    def from_dict(cls, raw: Any, path: Path | None = None) -> "Config":
        if not isinstance(raw, dict):
            raise ConfigError("設定檔必須是一個 JSON 物件")
        bots = [BotSettings.from_dict(b) for b in raw.get("bots", [])]
        if not bots:
            raise ConfigError("bots: 至少要有一個機器人")
        for key, label in ((lambda b: b.name.lower(), "名稱"), (lambda b: b.currency, "幣種")):
            seen = [key(b) for b in bots]
            if len(seen) != len(set(seen)):
                # One bot owns every open offer of its currency, so two bots on one currency would fight.
                raise ConfigError(f"bots: {label}不可重複（每個幣種只能有一個機器人）")
        dash = raw.get("dashboard", {})
        if not isinstance(dash, dict):
            raise ConfigError("dashboard: 必須是物件")
        host = str(dash.get("host", "127.0.0.1"))
        if host not in LOOPBACK_HOSTS:
            raise ConfigError("dashboard.host: 只能是 127.0.0.1 或 localhost（儀表板可以控制放貸，不開放給其他電腦）")
        notify = raw.get("notify", {})
        if not isinstance(notify, dict) or not isinstance(notify.get("telegram_env_file", ""), str):
            raise ConfigError("notify.telegram_env_file: 必須是一個檔案路徑")
        return cls(
            bots=bots,
            interval_seconds=_integer(raw.get("interval_seconds", 60), "interval_seconds", 30, 3600),
            host=host,
            port=_integer(dash.get("port", 8787), "dashboard.port", 1024, 65535),
            telegram_env_file=notify.get("telegram_env_file", "").strip(),
            path=path,
        )

    @classmethod
    def load(cls, path: Path) -> "Config":
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise ConfigError(f"找不到設定檔 {path}（可複製 config.example.json）") from None
        except ValueError as e:
            raise ConfigError(f"設定檔不是有效的 JSON：{e}") from None
        return cls.from_dict(raw, Path(path))

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"interval_seconds": self.interval_seconds, "dashboard": {"host": self.host, "port": self.port}}
        if self.telegram_env_file:
            out["notify"] = {"telegram_env_file": self.telegram_env_file}
        out["bots"] = [b.to_dict() for b in self.bots]
        return out

    def save(self) -> None:
        if self.path is None:
            return
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_bytes((json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        os.replace(tmp, self.path)

    def bot(self, name: str) -> BotSettings | None:
        with self._lock:
            return next((b for b in self.bots if b.name == name), None)

    def snapshot(self) -> list[BotSettings]:
        """A copy the engine can work from while the dashboard edits settings."""
        with self._lock:
            return [BotSettings.from_dict(b.to_dict()) for b in self.bots]

    def update_bot(self, name: str, changes: dict[str, Any]) -> BotSettings:
        """Validate and apply dashboard edits, then save. Unknown or protected fields are refused."""
        if not isinstance(changes, dict) or not changes:
            raise ConfigError("沒有要修改的欄位")
        unknown = sorted(set(changes) - set(EDITABLE))
        if unknown:
            raise ConfigError(f"不可修改的欄位：{', '.join(unknown)}")
        with self._lock:
            index = next((i for i, b in enumerate(self.bots) if b.name == name), None)
            if index is None:
                raise ConfigError(f"找不到機器人 {name}")
            updated = BotSettings.from_dict({**self.bots[index].to_dict(), **changes})
            self.bots[index] = updated
            self.save()
            return updated

    def _free_name(self, currency: str) -> str:
        base = f"{unit_of(currency)} Lender"
        taken = {b.name.lower() for b in self.bots}
        name, n = base, 2
        while name.lower() in taken:
            name, n = f"{base} {n}", n + 1
        return name

    def addable(self) -> list[dict[str, str]]:
        """Currencies that have no lender yet: the name one would get, and the lender whose settings it would copy."""
        with self._lock:
            return [
                {"currency": c, "name": self._free_name(c), "like": self.bots[0].name}
                for c in sorted(set(CURRENCIES.values()))
                if all(b.currency != c for b in self.bots)
            ]

    def add_bot(self, currency: Any) -> BotSettings:
        """Add a lender for a currency that has none, with the first lender's settings, then save.

        It starts paused. From its first cycle a lender owns every open offer of its currency, and the
        copied rates were set for another market: starting it is for the person, after a look.
        """
        canonical = CURRENCIES.get(currency.upper()) if isinstance(currency, str) else None
        if not canonical:
            raise ConfigError("currency: 只支援 USDT（UST）或 USD")
        with self._lock:
            if any(b.currency == canonical for b in self.bots):
                raise ConfigError(f"{unit_of(canonical)} 已經有機器人了（每個幣種只能有一個）")
            added = BotSettings.from_dict({**self.bots[0].to_dict(), "name": self._free_name(canonical), "currency": canonical, "enabled": False})
            self.bots.append(added)
            try:
                self.save()
            except OSError as e:
                self.bots.pop()  # not saved: a lender that would be gone after a restart must not start working now
                raise ConfigError(f"設定檔寫不進去，沒有新增：{e}") from None
            return added


def read_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines. Values are never logged or printed by this program."""
    out: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if value[:1] in ("\"", "'") and value.find(value[0], 1) > 0:
            value = value[1 : value.find(value[0], 1)]  # what is inside the quotes; anything after them is a comment
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()  # a trailing comment, as other .env readers allow
        out[key] = value
    return out


def load_telegram(env_path: Path, shared_env_file: str = "") -> tuple[str, str, str]:
    """(bot token, chat id, where they were found) for notifications. Empty strings when absent.

    Looked for in the environment, then this program's .env, then `shared_env_file`: another
    program's .env that already holds TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID, so the token lives
    in one place. Both values come from the same source. They are never printed.
    """
    sources: list[tuple[str, Any]] = [("環境變數", os.environ), (str(env_path), read_env_file(env_path))]
    if shared_env_file:
        sources.append((shared_env_file, read_env_file(Path(shared_env_file))))
    for label, values in sources:
        token, chat = values.get("TELEGRAM_BOT_TOKEN", "").strip(), values.get("TELEGRAM_CHAT_ID", "").strip()
        if token or chat:
            return token, chat, label
    return "", "", ""


def load_credentials(env_path: Path) -> tuple[str, str]:
    """(key, secret) from the environment, else from the .env file. Empty strings when absent."""
    file_values = read_env_file(env_path)
    key = os.environ.get("BFX_API_KEY") or file_values.get("BFX_API_KEY", "")
    secret = os.environ.get("BFX_API_SECRET") or file_values.get("BFX_API_SECRET", "")
    return key.strip(), secret.strip()
