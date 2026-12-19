"""把既有美元成交空白的匯率補上央行收盤匯率。

    uv run python scripts/backfill_fx.py              # 預演（預設）：列出會補哪些，不寫入
    uv run python scripts/backfill_fx.py --commit     # 真的寫入（會先備份資料庫）

- 匯率檔：data/fx/usd_twd_cbc.csv（先跑 scripts/fetch_fx_cbc.py）。
- 依成交當地日期（交易所時區）查；當天沒有用前一個營業日，標記「沿用前日」。
- 只補 fx_to_twd 為空的美元成交，手動輸入過的不覆蓋。本腳本不連網。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tj import config, db
from tj.core.fx import load_fx_table
from tj.importers.run import _open_target_db


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="補上美元成交的央行收盤匯率（預設預演）")
    ap.add_argument("--commit", action="store_true", help="真的寫入資料庫（會先備份）")
    ap.add_argument("--db", type=Path, default=None, help="資料庫路徑（預設 data/journal.db）")
    ap.add_argument(
        "--fx-csv", type=Path, default=None, help="匯率檔（預設 data/fx/usd_twd_cbc.csv）"
    )
    ap.add_argument("--source", default=None, help="只補某來源的成交，例如 ibkr（預設全部）")
    args = ap.parse_args(argv)
    fx_path = args.fx_csv or config.fx_csv_path()
    try:
        table = load_fx_table(fx_path)
    except ValueError as e:
        print(f"匯率檔格式錯誤：{e}", file=sys.stderr)
        return 1
    if table is None or not len(table):
        print(f"找不到匯率檔 {fx_path}，請先跑 scripts/fetch_fx_cbc.py", file=sys.stderr)
        return 1
    db_path = Path(args.db or config.db_path())
    if args.commit and not db_path.is_file():
        print(f"找不到資料庫 {db_path}", file=sys.stderr)
        return 1
    conn, backup = _open_target_db(db_path, args.commit)
    try:
        res = db.backfill_fx(conn, table, commit=args.commit, source=args.source)
    finally:
        conn.close()
    print(format_result(res, committed=args.commit, backup=backup))
    return 0


def format_result(res: db.FxBackfill, *, committed: bool, backup: Path | None) -> str:
    mode = "寫入" if committed else "預演（沒有寫入）"
    carried = sum(1 for p in res.planned if p.carried)
    lines = [
        f"匯率補登｜{mode}",
        f"可補 {len(res.planned)} 筆（其中沿用前日 {carried} 筆）；查不到 {len(res.missing)} 筆",
    ]
    if committed:
        lines.append(f"已寫入 {res.updated} 筆；寫入前備份：{backup}")
    for p in res.planned:
        tag = f"（沿用 {p.rate_date}）" if p.carried else ""
        side = "買" if p.side == "BUY" else "賣"
        lines.append(f"   {p.local_date} {p.label} {side}：{p.rate:g}{tag}")
    if res.missing:
        lines.append("查不到匯率（日期超出匯率檔範圍或連續缺值過久），維持空白：")
        for p in res.missing:
            side = "買" if p.side == "BUY" else "賣"
            lines.append(f"   {p.local_date} {p.label} {side}")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
