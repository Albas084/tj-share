"""交易計畫短表單的純計算：招式表、代號正規化、事前／事後判斷。不碰資料庫。"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, time, timedelta
from zoneinfo import ZoneInfo

from tj.timeutil import from_utc_iso

# 代碼 → （中文名＝策略標籤名, 方向）。來源：使用者整理的 7 招＋其他
SETUPS: dict[str, tuple[str, str]] = {
    "PULLBACK": ("回檔買進", "LONG"),
    "RETEST": ("突破後回測", "LONG"),
    "BREAKOUT": ("突破", "LONG"),
    "EP": ("EP", "LONG"),
    "PANIC": ("恐慌急跌搶反彈", "LONG"),
    "SHORT_BOUNCE": ("反彈放空", "SHORT"),
    "SHORT_CLIMAX": ("噴出後放空", "SHORT"),
    "OTHER": ("其他", "LONG"),
}

ENTRY_WINDOW_DAYS = 7  # 計畫日當天起 0～7 天內買進才配
BACKFILL_DAYS = 7  # 「已經買了，補填」：往前找幾天的買進
EXIT_BACK_DAYS = 5  # 賣後紀錄：往前找幾天的賣出
EXIT_AHEAD_DAYS = 1

BEFORE, AFTER, UNSURE = "BEFORE", "AFTER", "UNSURE"
TIMING_LABELS = {
    BEFORE: "事前填寫",
    AFTER: "事後才填",
    UNSURE: "無法確認是不是事前填寫",
}

# 成交有真實時間的來源；其他（元大固定 13:30、手動與手機是預設時間）只能比日期
EXACT_TIME_SOURCES = frozenset({"ibkr"})
PLAN_TZ = {"TW": "Asia/Taipei", "US": "America/New_York"}
# 同一天時：早於前者＝一定在成交前；不早於後者＝一定在成交後（美股含盤前盤後）
_SESSION = {"TW": (time(9, 0), time(14, 30)), "US": (time(4, 0), time(20, 0))}

_TW_RE = re.compile(r"\d{4,6}[A-Z]?")
_US_RE = re.compile(r"[A-Z]{1,6}( [A-Z]{1,3})?")


def market_group(market: str) -> str:
    """TW 與 TWO（上市、上櫃）視為同一組。"""
    return "TW" if market in ("TW", "TWO") else market


def normalize_symbol(text: str) -> str:
    """全形轉半形、大寫；點和連字號換成空白（IBKR 寫法 ``BRK B``）。"""
    s = unicodedata.normalize("NFKC", text or "").strip().upper()
    s = re.sub(r"\.TWO?$", "", s)
    return " ".join(re.sub(r"[.\-/]", " ", s).split())


def parse_symbol(text: str) -> tuple[str, str]:
    """回傳（代號, 市場 'TW'／'US'）；看不懂就丟 ValueError。"""
    s = normalize_symbol(text)
    if _TW_RE.fullmatch(s):
        return s, "TW"
    if _US_RE.fullmatch(s):
        return s, "US"
    raise ValueError("代號看不懂：台股填數字（例 2330），美股填英文（例 NVDA）")


def plan_date(created_at: str, market: str) -> date:
    """填寫當下的交易所當地日期。"""
    return from_utc_iso(created_at).astimezone(ZoneInfo(PLAN_TZ[market])).date()


def timing_of(created_at: str, executed_at: str, source: str, market: str) -> str:
    """填寫時間相對於成交時間：BEFORE／AFTER／UNSURE。"""
    created, executed = from_utc_iso(created_at), from_utc_iso(executed_at)
    if source in EXACT_TIME_SOURCES:
        return BEFORE if created <= executed else AFTER
    tz = ZoneInfo(PLAN_TZ[market])
    c, e = created.astimezone(tz), executed.astimezone(tz)
    if c.date() != e.date():
        return BEFORE if c.date() < e.date() else AFTER
    start, end = _SESSION[market]
    if c.time() < start:
        return BEFORE
    return AFTER if c.time() >= end else UNSURE


def in_entry_window(planned: date, bought: date) -> bool:
    return planned <= bought <= planned + timedelta(days=ENTRY_WINDOW_DAYS)


def in_backfill_window(recorded: date, bought: date) -> bool:
    return recorded - timedelta(days=BACKFILL_DAYS) <= bought <= recorded


def in_exit_window(recorded: date, sold: date) -> bool:
    return (
        recorded - timedelta(days=EXIT_BACK_DAYS)
        <= sold
        <= recorded + timedelta(days=EXIT_AHEAD_DAYS)
    )


def adjusted_stop(stop: float, price_ratios: list[float]) -> float:
    """停損依買進後的股票分割調整（price_ratios＝各次分割的 新價 ÷ 舊價）。"""
    if not price_ratios:
        return stop
    for r in price_ratios:
        stop *= r
    return round(stop, 8)
