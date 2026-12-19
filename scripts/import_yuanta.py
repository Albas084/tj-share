"""匯入元大「證券電子綜合月對帳單」PDF（上市櫃交易明細 → fills；庫存明細 → 月底持股快照）。

    # 1. 先確認欄位切得對（遮罩輸出）
    uv run python scripts/import_yuanta.py <pdf或資料夾> --check-masked
    # 2. 預演（預設）
    uv run python scripts/import_yuanta.py <pdf或資料夾> --account "元大"
    # 3. 真的寫入
    uv run python scripts/import_yuanta.py <pdf或資料夾> --account "元大" --commit
    加 --equity-snapshot：另外把月底股票市值合計寫成帳戶權益快照。

PDF 有密碼時會在終端機詢問（不顯示、不存檔）；也可以用 --password-stdin 從 stdin 讀一行。
讀成功後對帳單內容（不含密碼）存本機快取 data/imports/yuanta/.cache/，之後同一份 PDF 不用再輸密碼；
加 --no-cache 就不讀也不寫快取。
**不接受**用命令列參數或環境變數傳密碼。--account 用你在日誌裡設的帳戶分類名（不要填帳號）。
重複匯入不會重複寫入。本腳本不連網、不下單、不呼叫任何 LLM API。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tj.importers.yuanta_run import (
    PasswordError,
    PasswordSource,
    check_masked,
    format_report,
    mask_filename,
    run_import,
)


def main(argv: list[str] | None = None, *, passwords: PasswordSource | None = None) -> int:
    ap = argparse.ArgumentParser(description="匯入元大證券電子綜合月對帳單 PDF（預設預演）")
    ap.add_argument("target", type=Path, help="PDF 檔或資料夾")
    ap.add_argument("--account", help="帳戶分類名，例如 元大（不要填帳號）")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="預演（預設）")
    mode.add_argument("--commit", action="store_true", help="真的寫入資料庫（會先備份）")
    mode.add_argument(
        "--check-masked", action="store_true", help="只解析並印出遮罩結果（數字換成 9），不碰資料庫"
    )
    ap.add_argument(
        "--equity-snapshot", action="store_true", help="把月底股票市值合計寫成帳戶權益快照"
    )
    ap.add_argument(
        "--password-stdin", action="store_true", help="從 stdin 讀一行當 PDF 密碼（不顯示、不存檔）"
    )
    ap.add_argument(
        "--no-cache", action="store_true", help="不讀也不寫本機快取（data/imports/yuanta/.cache）"
    )
    ap.add_argument("--fee-report", type=Path, default=None, help="費用核對報表輸出路徑")
    args = ap.parse_args(argv)
    if passwords is None:
        passwords = PasswordSource(stdin=sys.stdin if args.password_stdin else None)
    try:
        if args.check_masked:
            print(check_masked(args.target, passwords, use_cache=not args.no_cache))
            return 0
        if not args.account:
            ap.error("匯入需要 --account（例如 --account 元大）")
        report = run_import(
            args.target,
            account=args.account,
            passwords=passwords,
            commit=args.commit,
            equity_snapshot=args.equity_snapshot,
            fee_report=args.fee_report,
            use_cache=not args.no_cache,
        )
    except (ValueError, FileNotFoundError, PasswordError) as e:
        print(f"匯入失敗：{mask_filename(str(e))}", file=sys.stderr)
        return 1
    print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
