"""匯入 IBKR Activity Statement CSV（股票成交、股利、預扣稅、公司行動）。

    uv run python scripts/import_ibkr.py <csv檔或資料夾> --account "IBKR"            # 預演（預設）
    uv run python scripts/import_ibkr.py <csv檔或資料夾> --account "IBKR" --commit   # 真的寫入

--account 用你在日誌裡設的帳戶分類名（不要填帳號）。資料夾會一次讀進所有 *.csv，
依成交時間排序後用 FIFO 配對，所以多年份對帳單建議放同一個資料夾一起匯入。
重複匯入不會重複寫入。本腳本不連網、不下單、不呼叫任何 LLM API。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tj.importers import ibkr
from tj.importers.run import format_report, run_import


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="匯入 IBKR Activity Statement CSV（預設預演）")
    ap.add_argument("target", type=Path, help="CSV 檔或資料夾")
    ap.add_argument("--account", required=True, help="帳戶分類名，例如 IBKR（不要填帳號）")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="預演（預設）")
    mode.add_argument("--commit", action="store_true", help="真的寫入資料庫（會先備份）")
    ap.add_argument(
        "--tz", default=ibkr.DEFAULT_TZ, help=f"對帳單時間的時區（預設 {ibkr.DEFAULT_TZ}）"
    )
    ap.add_argument("--fee-report", type=Path, default=None, help="費用核對報表輸出路徑")
    args = ap.parse_args(argv)
    try:
        report = run_import(
            args.target,
            account=args.account,
            commit=args.commit,
            tz=args.tz,
            fee_report=args.fee_report,
        )
    except (ValueError, FileNotFoundError) as e:
        print(f"匯入失敗：{ibkr.mask(str(e))}", file=sys.stderr)
        return 1
    print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
