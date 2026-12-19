"""建立示範資料並打開畫面：不用匯入任何東西，就能先看結果長什麼樣子。

    uv run python scripts/demo.py              # 建立（第一次）並打開 http://localhost:8501
    uv run python scripts/demo.py --reset      # 重做一份示範資料再打開
    uv run python scripts/demo.py --no-serve   # 只建立資料，不開畫面

全部是程式用固定亂數產生的假資料（價格、匯率、損益、大盤走勢都是假的），放在 data/demo/，
和你自己的 data/journal.db 完全分開。不連網。
"""

from __future__ import annotations

import argparse
import os
import random
import subprocess
import sys
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from tj import config, db
from tj.core.fees import tw_cost
from tj.core.fx import write_fx_csv
from tj.core.portfolio import PriceBar
from tj.core.us_fees import us_cost
from tj.models import FillInput
from tj.prices import upsert_prices
from tj.timeutil import to_utc_iso

FIRST, LAST = date(2025, 7, 1), date(2026, 6, 30)
DEMO_DIR = config.PROJECT_ROOT / "data" / "demo"

# 代號、市場、起始價、每日漂移（示範用，不是真的股票）
SYMBOLS = (
    ("9901", "TW", 100.0, 0.0012),
    ("9902", "TW", 48.0, -0.0016),
    ("9903", "TWO", 220.0, 0.0008),
    ("DEMOA", "US", 80.0, 0.0014),
    ("DEMOB", "US", 35.0, -0.0018),
)
# 大盤基準：代號是真的，價格一樣是亂數
BENCHMARKS = (
    ("0050", "TW", 60.0, 0.0004),
    ("00631L", "TW", 25.0, 0.0007),
    ("SPY", "US", 600.0, 0.0004),
    ("QQQ", "US", 520.0, 0.0005),
    ("SOXX", "US", 240.0, 0.0006),
)
# 代號、買進第幾個交易日、抱幾個交易日（None＝還沒賣）、股數、進場理由
TRADES = (
    ("9901", 10, 8, 1000, "突破前高"),
    ("9902", 15, 70, 2000, "跌深反彈"),
    ("DEMOA", 22, 9, 40, "財報後續強"),
    ("9903", 40, 12, 500, None),
    ("DEMOB", 45, 80, 100, "攤平"),
    ("9901", 60, 10, 1000, None),
    ("DEMOA", 75, 14, 50, None),
    ("9902", 110, 65, 1000, None),
    ("9903", 130, 11, 500, "回檔買進"),
    ("DEMOB", 150, 60, 80, None),
    ("9901", 170, 15, 1000, None),
    ("DEMOA", 190, None, 60, "長期持有"),
    ("9903", 215, None, 500, None),
)
TZ = {"TW": "Asia/Taipei", "TWO": "Asia/Taipei", "US": "America/New_York"}


def weekdays(first: date, last: date) -> list[date]:
    span = (last - first).days + 1
    return [d for d in (first + timedelta(days=i) for i in range(span)) if d.weekday() < 5]


def walk(rng: random.Random, start: float, drift: float, n: int, vol: float) -> list[float]:
    out, price = [], start
    for _ in range(n):
        price *= 1 + drift + rng.gauss(0, vol)
        out.append(round(price, 2))
    return out


def build(folder: Path) -> int:
    """在 folder 建立示範資料庫與匯率檔，回傳交易筆數。資料庫已存在就報錯，不覆寫。"""
    path = folder / "journal.db"
    if path.exists():
        raise FileExistsError(f"{path} 已存在")
    folder.mkdir(parents=True, exist_ok=True)
    rng = random.Random(20260101)
    days = weekdays(FIRST, LAST)
    fx = walk(rng, 31.5, 0.0, len(days), 0.002)
    write_fx_csv(
        folder / "fx" / "usd_twd_cbc.csv",
        dict(zip(days, fx, strict=True)),
        fetched_at=datetime(2026, 7, 1, tzinfo=UTC),
        url="示範資料（假的，不是央行匯率）",
    )
    conn = db.connect(path)
    try:
        db.init_db(conn)
        market, closes = {}, {}
        for sym, mkt, start, drift in (*SYMBOLS, *BENCHMARKS):
            market[sym], closes[sym] = mkt, walk(rng, start, drift, len(days), 0.015)
            bars = [(d, PriceBar(c)) for d, c in zip(days, closes[sym], strict=True)]
            upsert_prices(conn, sym, mkt, db.MARKET_CURRENCY[mkt], bars)
        for sym, i, hold, qty, note in TRADES:
            mkt = market[sym]
            legs = [("BUY", i)] + ([("SELL", i + hold)] if hold else [])
            db.add_trade_with_fills(
                conn,
                account="示範-美股" if mkt == "US" else "示範-台股",
                symbol=sym,
                market=mkt,
                setup_note=note,
                fills=[_fill(side, qty, closes[sym][j], days[j], mkt, fx[j]) for side, j in legs],
            )
    finally:
        conn.close()
    return len(TRADES)


def _fill(side: str, qty: int, price: float, day: date, market: str, fx: float) -> FillInput:
    at = to_utc_iso(datetime.combine(day, time(11, 0)), TZ[market])
    if market == "US":
        c = us_cost(side, price, qty, config.us_fee_profile())
        cost = {"fee": float(c.broker_fees), "other_cost": float(c.regulatory_fees)}
        return FillInput(
            at, side, qty, price, **cost, exchange_tz=TZ["US"], currency="USD", fx_to_twd=fx
        )
    t = tw_cost(side, price, qty, config.fee_profile(), day)
    return FillInput(at, side, qty, price, fee=float(t.fee), tax=float(t.tax))


def main(argv: list[str] | None = None, *, folder: Path = DEMO_DIR) -> int:
    ap = argparse.ArgumentParser(description="建立示範資料並打開畫面（全部是假資料）")
    ap.add_argument("--reset", action="store_true", help="重做示範資料（只動 data/demo）")
    ap.add_argument("--no-serve", action="store_true", help="只建立資料，不開畫面")
    ap.add_argument("--port", type=int, default=8501)
    args = ap.parse_args(argv)
    path = folder / "journal.db"
    if args.reset:
        for name in ("journal.db", "journal.db-wal", "journal.db-shm"):
            (folder / name).unlink(missing_ok=True)
    if path.exists():
        print(f"沿用示範資料：{path}")
    else:
        print(f"已建立 {build(folder)} 筆假交易：{path}")
    if args.no_serve:
        return 0
    env = {**os.environ, "TJ_DATA_DIR": str(folder), "TJ_DEMO": "1"}
    for key in ("TJ_DB_PATH", "TJ_FX_CSV"):
        env.pop(key, None)  # 不讓別的設定把示範畫面指到真資料
    cmd = [sys.executable, "-m", "streamlit", "run", str(config.PROJECT_ROOT / "app" / "Home.py")]
    return subprocess.call([*cmd, "--server.port", str(args.port)], env=env)


if __name__ == "__main__":
    raise SystemExit(main())
