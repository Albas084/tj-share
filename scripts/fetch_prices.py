"""抓每日收盤價（yfinance）寫進 daily_prices：uv run python scripts/fetch_prices.py

- 抓資料庫裡有成交的所有商品＋基準 0050、SPY、QQQ；只抓缺的（見 tj.prices）。
- 寫入前先備份資料庫到 data/backups/prices/（journal-YYYYMMDD-HHMMSS.db，保留 14 份）。
- 每檔間隔 ≥ 1 秒；抓不到的代號 30 天內不重抓（--retry-failed 強制重抓）。
- 輸出只有筆數與代號，不印金額。
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from tj import config, db
from tj.backup import backup_db
from tj.prices import fetch_all
from tj.timeutil import TAIPEI


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="抓每日收盤價（yfinance）")
    ap.add_argument("--db", type=Path, default=None)
    ap.add_argument("--retry-failed", action="store_true", help="重抓之前查無資料的代號")
    ap.add_argument("--interval", type=float, default=1.0, help="每檔間隔秒數（≥ 1）")
    args = ap.parse_args(argv)
    path = args.db or config.db_path()
    if not Path(path).is_file():
        print(f"找不到資料庫：{path}", file=sys.stderr)
        return 1
    now = datetime.now().astimezone()
    res = backup_db(path, config.data_dir() / "backups" / "prices", keep=14, stamp=now)
    print(f"已備份：{res.path.name}")
    conn = db.connect(path)
    db.init_db(conn)
    today = now.astimezone(ZoneInfo(TAIPEI)).date()
    summ = fetch_all(
        conn, today=today, interval=max(args.interval, 1.0), retry_failed=args.retry_failed
    )
    print(
        f"價格：成功 {summ.ok} 檔、查無資料 {summ.empty}、錯誤 {summ.error}、略過 {summ.skipped}；"
        f"寫入 {summ.rows} 列"
    )
    if summ.failed:
        print("抓不到：" + "、".join(sorted(set(summ.failed))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
