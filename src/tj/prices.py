"""每日收盤價：daily_prices 表的讀寫＋yfinance 抓取（只抓缺的）。

- 抓哪些：資料庫裡有成交的 instruments、市場想法筆記有填市場的標的
  ＋ 基準 0050、00631L（TW）、SPY、QQQ、SOXX（US）。
- 從哪天開始：該檔第一筆成交日前 10 天（基準：全部成交最早一天前 10 天）；已有資料就從最後一天
  的隔天開始（每次也重抓最後 3 天，收盤若被修正會覆寫）。
- 抓不到（查無資料）的代號記在 price_fetch_status，30 天內不重抓（--retry-failed 可強制）。
- 台股查無資料時自動改試另一個後綴（.TW ↔ .TWO），抓到就記住實際代號。
- 每檔之間至少間隔 1 秒；yfinance 遇到 4xx 不重試（一次失敗就記 ERROR／EMPTY）。
- 這是本專案唯一抓行情的地方（匯率仍只走 scripts/fetch_fx_cbc.py 的央行資料）。
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from tj.core import options
from tj.core.portfolio import PriceBar, unadjust
from tj.timeutil import local_date

BENCHMARKS: tuple[tuple[str, str, str], ...] = (
    ("0050", "TW", "TWD"),
    ("00631L", "TW", "TWD"),  # 元大台灣50正2
    ("SPY", "US", "USD"),
    ("QQQ", "US", "USD"),
    ("SOXX", "US", "USD"),  # 費城半導體 ETF
)
LEAD_DAYS = 10
REFETCH_DAYS = 3
RETRY_FAILED_DAYS = 30

# (ticker, start, end_exclusive) → [(日期, 還原後收盤, 還原後股利, 分割比例)]
Downloader = Callable[[str, date, date], list[tuple[date, float, float, float]]]


def yahoo_ticker(symbol: str, market: str) -> str:
    if market == "US" and (occ := options.occ_ticker(symbol)):
        return occ  # 選擇權：'NVDA 17DEC27 100 C' → 'NVDA271217C00100000'
    if market == "TW":
        return f"{symbol}.TW"
    if market == "TWO":
        return f"{symbol}.TWO"
    return symbol.replace(".", "-").replace(" ", "-")


def alternate_ticker(symbol: str, market: str) -> str | None:
    """台股上市／上櫃互換的 yfinance 代號（轉上市、轉上櫃後原後綴會查無資料）。"""
    if market == "TW":
        return f"{symbol}.TWO"
    if market == "TWO":
        return f"{symbol}.TW"
    return None


def yfinance_download(
    ticker: str, start: date, end: date
) -> list[tuple[date, float, float, float]]:
    import yfinance as yf  # 延後載入：測試與 UI 不需要

    h = yf.Ticker(ticker).history(
        start=start.isoformat(), end=end.isoformat(), auto_adjust=False, actions=True
    )
    if h is None or h.empty:
        return []
    out = []
    for ts, row in h.iterrows():
        close = float(row.get("Close", float("nan")))
        if not close or close != close:  # NaN
            continue
        out.append(
            (
                ts.date(),
                close,
                float(row.get("Dividends", 0.0) or 0.0),
                float(row.get("Stock Splits", 0.0) or 0.0),
            )
        )
    return out


@dataclass(frozen=True)
class Target:
    symbol: str
    market: str
    currency: str
    start: date


def fetch_targets(conn: sqlite3.Connection, today: date | None = None) -> list[Target]:
    """要抓價的代號。給 today 時排除已到期的選擇權（到期日 < today，yfinance 也查不到）。"""
    rows = conn.execute(
        "SELECT i.symbol, i.market, i.currency, i.expiry, f.executed_at, f.exchange_tz FROM fills f"
        " JOIN instruments i ON i.id = f.instrument_id"
    ).fetchall()
    first: dict[tuple[str, str], tuple[str, date]] = {}
    for r in rows:
        if today is not None and r["expiry"] and r["expiry"] < today.isoformat():
            continue
        d = local_date(r["executed_at"], r["exchange_tz"])
        k = (r["symbol"], r["market"])
        if k not in first or d < first[k][1]:
            first[k] = (r["currency"], d)
    # 市場想法筆記裡有填市場的標的也抓（對照記錄當時價 vs 最新收盤）
    for r in conn.execute(
        "SELECT subject, market, MIN(note_date) AS d FROM market_notes"
        " WHERE market IS NOT NULL GROUP BY subject, market"
    ):
        k = (r["subject"], r["market"])
        d = date.fromisoformat(r["d"])
        if k not in first or d < first[k][1]:
            first[k] = ("USD" if r["market"] == "US" else "TWD", d)
    out = [Target(s, m, c, d - timedelta(days=LEAD_DAYS)) for (s, m), (c, d) in first.items()]
    if first:
        earliest = min(d for _, d in first.values()) - timedelta(days=LEAD_DAYS)
        for s, m, c in BENCHMARKS:
            prev = next((t for t in out if (t.symbol, t.market) == (s, m)), None)
            if prev is None:
                out.append(Target(s, m, c, earliest))
            elif prev.start > earliest:
                out[out.index(prev)] = Target(s, m, c, earliest)
    return sorted(out, key=lambda t: (t.market, t.symbol))


def last_price_date(conn: sqlite3.Connection, symbol: str, market: str) -> date | None:
    r = conn.execute(
        "SELECT MIN(date), MAX(date) FROM daily_prices WHERE symbol = ? AND market = ?",
        (symbol, market),
    ).fetchone()
    return date.fromisoformat(r[1]) if r and r[1] else None


def first_price_date(conn: sqlite3.Connection, symbol: str, market: str) -> date | None:
    r = conn.execute(
        "SELECT MIN(date) FROM daily_prices WHERE symbol = ? AND market = ?", (symbol, market)
    ).fetchone()
    return date.fromisoformat(r[0]) if r and r[0] else None


def upsert_prices(
    conn: sqlite3.Connection,
    symbol: str,
    market: str,
    currency: str,
    bars: Sequence[tuple[date, PriceBar]],
) -> int:
    with conn:
        conn.executemany(
            "INSERT INTO daily_prices"
            " (symbol, market, date, close, dividend, split_ratio, currency)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (symbol, market, date) DO UPDATE SET close = excluded.close,"
            " dividend = excluded.dividend, split_ratio = excluded.split_ratio,"
            " fetched_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
            # 對帳單結束日的 IBKR 標價（選擇權）為準，yfinance 不覆寫
            f" WHERE daily_prices.source <> '{STATEMENT_SOURCE}'",
            [
                (symbol, market, d.isoformat(), b.close, b.dividend, b.split, currency)
                for d, b in bars
            ],
        )
    return len(bars)


STATEMENT_SOURCE = "ibkr_statement"


def upsert_statement_prices(
    conn: sqlite3.Connection, rows: Sequence[tuple[str, str, date, float, str]]
) -> int:
    """對帳單結束日的標價（symbol, market, 日期, 收盤, 幣別）→ daily_prices。

    source='ibkr_statement'。

    蓋過同一天 yfinance 的價格；之後 upsert_prices 不會再覆寫這幾列。
    """
    with conn:
        conn.executemany(
            "INSERT INTO daily_prices (symbol, market, date, close, currency, source)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (symbol, market, date) DO UPDATE SET close = excluded.close,"
            " dividend = 0, split_ratio = 1, source = excluded.source,"
            " fetched_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')",
            [(s, m, d.isoformat(), c, cur, STATEMENT_SOURCE) for s, m, d, c, cur in rows],
        )
    return len(rows)


def _set_status(conn, t: Target, ticker: str, status: str, n: int, msg: str | None) -> None:
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with conn:
        conn.execute(
            "INSERT INTO price_fetch_status (symbol, market, ticker, last_attempt, status,"
            " rows_added, message) VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (symbol, market) DO UPDATE SET ticker = excluded.ticker,"
            " last_attempt = excluded.last_attempt, status = excluded.status,"
            " rows_added = excluded.rows_added, message = excluded.message",
            (t.symbol, t.market, ticker, now, status, n, msg),
        )


@dataclass
class FetchSummary:
    ok: int = 0
    empty: int = 0
    error: int = 0
    skipped: int = 0
    rows: int = 0
    failed: list[str] | None = None


def fetch_all(
    conn: sqlite3.Connection,
    *,
    today: date,
    download: Downloader = yfinance_download,
    sleep: Callable[[float], None] = time.sleep,
    interval: float = 1.0,
    retry_failed: bool = False,
    targets: Sequence[Target] | None = None,
) -> FetchSummary:
    summ = FetchSummary(failed=[])
    first_call = True
    for t in targets if targets is not None else fetch_targets(conn, today=today):
        ticker = yahoo_ticker(t.symbol, t.market)
        last = last_price_date(conn, t.symbol, t.market)
        first = first_price_date(conn, t.symbol, t.market)
        status = conn.execute(
            "SELECT status, last_attempt, ticker FROM price_fetch_status"
            " WHERE symbol = ? AND market = ?",
            (t.symbol, t.market),
        ).fetchone()
        if status and status["status"] == "OK" and status["ticker"]:
            ticker = status["ticker"]  # 之前改用另一個後綴抓到的，沿用
        if last is None and status and status["status"] != "OK" and not retry_failed:
            tried = date.fromisoformat(status["last_attempt"][:10])
            if (today - tried).days < RETRY_FAILED_DAYS:
                summ.skipped += 1
                summ.failed.append(t.symbol)
                continue
        # 起點是成交日前 10 天，常落在假日 → 第一筆價格只要不晚於第一筆成交日就算已涵蓋，
        # 不然這些代號每天都會從頭重抓
        if last is not None and first is not None and first <= t.start + timedelta(days=LEAD_DAYS):
            start = last - timedelta(days=REFETCH_DAYS)
        else:
            start = t.start  # 第一次抓，或成交日往前延伸了 → 從頭抓
        if start > today:
            summ.skipped += 1
            continue
        if not first_call:
            sleep(interval)
        first_call = False
        try:
            raw = download(ticker, start, today + timedelta(days=1))
        except Exception as e:  # noqa: BLE001 — 網路／解析錯誤一律記錄後跳過，不重試
            _set_status(conn, t, ticker, "ERROR", 0, type(e).__name__)
            summ.error += 1
            summ.failed.append(t.symbol)
            continue
        alt = alternate_ticker(t.symbol, t.market) if last is None else None
        if not raw and alt and alt != ticker:
            # 台股查無資料 → 改試另一個後綴（上市 .TW ↔ 上櫃 .TWO），只多試這一次
            sleep(interval)
            try:
                raw = download(alt, start, today + timedelta(days=1))
            except Exception:  # noqa: BLE001 — 同上，不重試
                raw = []
            if raw:
                ticker = alt
        if not raw:
            if last is None:
                _set_status(conn, t, ticker, "EMPTY", 0, None)
                summ.empty += 1
                summ.failed.append(t.symbol)
            else:
                _set_status(conn, t, ticker, "OK", 0, None)
                summ.ok += 1
            continue
        n = upsert_prices(conn, t.symbol, t.market, t.currency, unadjust(raw))
        _set_status(conn, t, ticker, "OK", n, None)
        summ.ok += 1
        summ.rows += n
    return summ


def latest_closes(conn: sqlite3.Connection) -> dict[tuple[str, str], tuple[date, float]]:
    """每檔最新一天的未還原收盤價：(symbol, market) → (日期, 收盤)。"""
    out: dict[tuple[str, str], tuple[date, float]] = {}
    for r in conn.execute(
        "SELECT p.symbol, p.market, p.date, p.close FROM daily_prices p"
        " JOIN (SELECT symbol, market, MAX(date) AS d FROM daily_prices"
        " GROUP BY symbol, market) m"
        " ON m.symbol = p.symbol AND m.market = p.market AND m.d = p.date"
    ):
        out[(r["symbol"], r["market"])] = (date.fromisoformat(r["date"]), float(r["close"]))
    return out


def load_prices(conn: sqlite3.Connection) -> dict[tuple[str, str], dict[date, PriceBar]]:
    out: dict[tuple[str, str], dict[date, PriceBar]] = {}
    for r in conn.execute(
        "SELECT symbol, market, date, close, dividend, split_ratio FROM daily_prices"
    ):
        out.setdefault((r["symbol"], r["market"]), {})[date.fromisoformat(r["date"])] = PriceBar(
            float(r["close"]), float(r["dividend"]), float(r["split_ratio"])
        )
    return out
