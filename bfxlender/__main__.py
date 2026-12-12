"""Command line: check the API key, preview offers, run the bot, print a report."""
from __future__ import annotations

import argparse
import os
import sys
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import __version__
from .api import Bitfinex, BitfinexError
from .config import Config, ConfigError, load_credentials, load_telegram
from .engine import Engine, Runner, judge_permissions
from .models import apr_percent
from .notify import Notifier, NotifyError, Telegram
from .store import Store
from .strategy import compute_anchors, plan_offers
from .web import make_server


def _client(args: argparse.Namespace) -> Bitfinex:
    key, secret = load_credentials(Path(args.env))
    return Bitfinex(key, secret)


def _telegram(args: argparse.Namespace, config: Config) -> tuple[Telegram | None, str]:
    """The Telegram sender and where its settings came from; raises NotifyError when they are set wrongly."""
    token, chat, source = load_telegram(Path(args.env), config.telegram_env_file)
    if not token and not chat:
        return None, ""
    if not token or not chat:
        raise NotifyError(f"{source} 裡 TELEGRAM_BOT_TOKEN 和 TELEGRAM_CHAT_ID 要兩個都有。", True)
    return Telegram(token, chat), source


def _notifier(args: argparse.Namespace, config: Config) -> Notifier:
    try:
        telegram, source = _telegram(args, config)
    except NotifyError as e:
        print(f"Telegram 通知：未啟用。{e}")
        return Notifier()
    if telegram is None:
        print("Telegram 通知：未設定（在 .env 填 TELEGRAM_BOT_TOKEN 和 TELEGRAM_CHAT_ID，或在 config.json 的 notify.telegram_env_file 指到已經有這兩項的 .env）。")
        return Notifier()
    print(f"Telegram 通知：已啟用（成交、還款、改掛單時通知；設定來自 {source}）。")
    return Notifier(telegram.send, on_error=lambda text: print(f"Telegram 通知失敗：{text}"))


def cmd_notify_test(args: argparse.Namespace) -> int:
    try:
        telegram, _ = _telegram(args, Config.load(Path(args.config)))
        if telegram is None:
            print("還沒設定。請在 .env 填 TELEGRAM_BOT_TOKEN 和 TELEGRAM_CHAT_ID，或在 config.json 的 notify.telegram_env_file 指到已經有這兩項的 .env。")
            return 2
        telegram.send("🏦 <b>bfx-lender 測試訊息</b>\nTelegram 通知已接通。之後成交、還款或改掛單都會通知到這裡。\n#bfxlender")
    except NotifyError as e:
        print(f"送不出去：{e}")
        return 1
    print("已送出測試訊息，請看 Telegram。")
    return 0


def _pct(rate: Decimal | None) -> str:
    return "—" if rate is None else f"{apr_percent(rate):.2f}%"


def _lock(data_dir: Path):
    """Hold an exclusive lock so two loops never run on one account (they would fight over offers and nonces)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    handle = open(data_dir / "lender.lock", "a+b")  # noqa: SIM115 - kept open for the life of the process
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def cmd_check(args: argparse.Namespace) -> int:
    client = _client(args)
    if not client.has_credentials:
        print("找不到 API 金鑰。請把 BFX_API_KEY 與 BFX_API_SECRET 寫進 .env（參考 .env.example）。")
        return 2
    perms = client.permissions()
    problems, warnings = judge_permissions(perms)
    print("金鑰權限（讀 / 寫）：")
    for scope, (read, write) in sorted(perms.items()):
        print(f"  {scope:<12} {'讀' if read else '—'} {'寫' if write else '—'}")
    for w in warnings:
        print("  注意：" + w)
    for p in problems:
        print("  問題：" + p)
    wallets = client.wallets()
    print("融資錢包：" if wallets else "融資錢包是空的（請先在 Bitfinex 把資金劃轉到融資錢包）。")
    for w in wallets:
        available = "未提供" if w.available is None else f"{w.available:,.2f}"
        print(f"  {w.currency:<5} 餘額 {w.balance:,.2f}  可用 {available}")
    print("結果：" + ("金鑰不可用於實際放貸，請先修正上面的問題。" if problems else "金鑰可用。"))
    return 1 if problems else 0


def cmd_plan(args: argparse.Namespace) -> int:
    config = Config.load(Path(args.config))
    client = _client(args)
    try:
        amount = Decimal(args.amount) if args.amount else None
    except InvalidOperation:
        print("--amount 必須是數字")
        return 2
    code = 0
    for s in config.snapshot():
        if args.bot and s.name != args.bot:
            continue
        now_ms = int(time.time() * 1000)
        market = client.market(s.symbol)
        funds = amount
        if funds is None:
            if not client.has_credentials:
                print(f"[{s.name}] 沒有 API 金鑰：請用 --amount 指定試算金額。")
                code = 2
                continue
            wallet = client.funding_wallet(s.currency)
            funds = max(Decimal(0), (wallet.available or Decimal(0)) - s.reserve) if wallet else Decimal(0)
        anchors = compute_anchors(market, s, now_ms, funds)
        mode = "高利" if s.mode == "high_yield" else "極速"
        print(f"[{s.name}] {s.currency} · {mode} · {anchors.period} 天 · 可掛金額 {funds:,.2f}")
        print(f"  市場：FRR {_pct(anchors.frr)}，短天期成交中位 {_pct(anchors.short_median)}，短天期每分鐘借款量 {'—' if anchors.flow_per_min is None else f'{anchors.flow_per_min:,.0f}'}")
        print(f"  掛單區間：{_pct(anchors.low)} 到 {_pct(anchors.high)}（{anchors.basis}）")
        for note in anchors.notes:
            print("  注意：" + note)
        plans = plan_offers(funds, anchors, s)
        if not plans:
            print(f"  不掛單（金額低於最小掛單 {s.min_offer} 或沒有可用的市場資料）。")
        for p in plans:
            print(f"  掛單 {p.amount:>14,.2f} @ 年化 {_pct(p.rate)}（日利率 {p.rate * 100:.6f}%）{p.period} 天")
    print("以上是試算，沒有送出任何掛單。")
    return code


def cmd_report(args: argparse.Namespace) -> int:
    config = Config.load(Path(args.config))
    store = Store(Path(args.data) / "lender.db")
    for s in config.snapshot():
        summary = store.earnings_summary(s.currency)
        apr = summary["apr_30d"]
        print(f"[{s.name}] {s.currency}：累計利息 {summary['total']:,.4f}，近 30 日 {summary['interest_30d']:,.4f}，近 30 日實收年化 {'—' if apr is None else f'{apr:.2f}%'}")
        for day in store.daily_earnings(s.currency, args.days):
            rate = day["daily_rate"]
            print(f"  {day['date']}  {day['interest']:>12,.4f}  {'—' if rate is None else f'{rate * 365 * 100:.2f}%'}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    config = Config.load(Path(args.config))
    data_dir = Path(args.data)
    lock = _lock(data_dir)
    if lock is None:
        print("已經有一個 bfx-lender 在執行（data/lender.lock 被占用）。同一個帳戶不能同時跑兩個。")
        return 3
    client = _client(args)
    if not client.has_credentials:
        print("找不到 API 金鑰。請把 BFX_API_KEY 與 BFX_API_SECRET 寫進 .env（參考 .env.example）。")
        return 2
    problems, warnings = judge_permissions(client.permissions())
    for w in warnings:
        print("注意：" + w)
    for p in problems:
        print("問題：" + p)
    if problems and args.live:
        print("金鑰權限有問題，拒絕以 --live 啟動。")
        return 1

    store = Store(data_dir / "lender.db")
    engine = Engine(client, store, live=args.live)
    notifier = _notifier(args, config)
    runner = Runner(engine, config, notifier)
    print(f"bfx-lender {__version__} · " + ("實際放貸模式（會送出掛單）" if args.live else "試算模式（不送出任何掛單；加 --live 才會實際放貸）"))
    if args.once:
        for result in runner.tick():
            print(f"[{result.bot}] {result.status} 餘額 {result.balance:,.2f} 放貸中 {result.lent:,.2f} 掛單 {result.offered:,.2f} 取消 {len(result.cancelled)} 新掛 {len(result.placed)} {result.note}")
        notifier.drain()
        return 0
    server = None
    if not args.no_dashboard:
        server = make_server(config, store, args.live, True, on_change=runner.wake)
        print(f"儀表板：http://{config.host}:{config.port}/")
    runner.start()
    try:
        if server is not None:
            server.serve_forever()
        else:
            while runner.is_alive():
                runner.join(1)
    except KeyboardInterrupt:
        print("停止中…（已掛出的單會留在交易所；要收回請先在儀表板暫停機器人）")
    finally:
        runner.stop()
        if server is not None:
            server.server_close()
        notifier.drain(5)
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="bfxlender", description="自架的 Bitfinex 自動放貸機器人")
    parser.add_argument("--config", default="config.json", help="設定檔路徑（預設 config.json）")
    parser.add_argument("--env", default=".env", help="放 API 金鑰的檔案（預設 .env）")
    parser.add_argument("--data", default="data", help="資料夾：資料庫與鎖檔（預設 data）")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="檢查 API 金鑰權限與融資錢包").set_defaults(func=cmd_check)
    plan = sub.add_parser("plan", help="用即時行情試算會掛哪些單（不送出）")
    plan.add_argument("--bot", help="只看這個機器人")
    plan.add_argument("--amount", help="試算金額；不給就讀帳戶的可用餘額")
    plan.set_defaults(func=cmd_plan)
    run = sub.add_parser("run", help="啟動機器人與儀表板")
    run.add_argument("--live", action="store_true", help="實際送出掛單（不加就是試算模式）")
    run.add_argument("--once", action="store_true", help="只跑一輪就結束")
    run.add_argument("--no-dashboard", action="store_true", help="不開儀表板")
    run.set_defaults(func=cmd_run)
    sub.add_parser("notify-test", help="送一則 Telegram 測試訊息").set_defaults(func=cmd_notify_test)
    report = sub.add_parser("report", help="列出利息收入")
    report.add_argument("--days", type=int, default=30)
    report.set_defaults(func=cmd_report)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as e:
        print(f"設定錯誤：{e}")
        return 2
    except BitfinexError as e:
        print(f"交易所錯誤：{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
