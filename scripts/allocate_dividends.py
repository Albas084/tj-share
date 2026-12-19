"""把已匯入、還沒分配的 IBKR 股利／預扣稅分配到交易。

    uv run python scripts/allocate_dividends.py              # 預演（預設）：只列結果，不寫入
    uv run python scripts/allocate_dividends.py --commit     # 真的寫入（會先備份資料庫）

- 依除息日當天持股、按股數比例分；預扣稅另列（trades.dividend_tax），不從股利扣。
- 已分配過的不會重複加；找不到持股的留著，下次匯入或再跑本腳本時再試。本腳本不連網。
- 輸出只有筆數、代號與 ⚠，不含帳號。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tj import config, db
from tj.importers.run import _open_target_db, dividend_lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="分配已匯入的股利／預扣稅（預設預演）")
    ap.add_argument("--commit", action="store_true", help="真的寫入資料庫（會先備份）")
    ap.add_argument("--db", type=Path, default=None, help="資料庫路徑（預設 data/journal.db）")
    ap.add_argument("--source", default="ibkr", help="匯入來源（預設 ibkr）")
    args = ap.parse_args(argv)
    db_path = Path(args.db or config.db_path())
    if not db_path.is_file():
        print(f"找不到資料庫 {db_path}", file=sys.stderr)
        return 1
    conn, backup = _open_target_db(db_path, args.commit)
    try:
        res = db.allocate_dividends(conn, source=args.source)
        names = {r[0]: r[1] for r in conn.execute("SELECT symbol, name FROM instruments") if r[1]}
    finally:
        conn.close()
    mode = "寫入" if args.commit else "預演（沒有寫入）"
    lines = [f"股利分配｜{mode}"]
    if backup:
        lines.append(f"寫入前備份：{backup}")
    body = dividend_lines(res, names)
    lines += body or ["沒有需要分配的股利或預扣稅"]
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
