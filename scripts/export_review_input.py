"""匯出週檢討輸入檔。

    uv run python scripts/export_review_input.py [--week 2026-W48] [--account 元大] [--out 資料夾]

預設週 = 今天（台北）所在的 ISO 週；預設輸出 data/exports/review_input_<週>.json
（有 --account 時檔名加帳戶名，只含該帳戶）。內容是完整交易內容，
不含帳號、姓名、身分證字號；自由文字欄位會套用本機禁用詞清單
（~/.config/tj/redact.toml，可用 TJ_REDACT_CONFIG 覆寫）。本腳本不呼叫任何 LLM API。
"""

from __future__ import annotations

import argparse
import sys
import tomllib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from tj import config, db
from tj.core.redact_terms import load_terms
from tj.core.review import week_label
from tj.export import write_review_input


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="匯出週檢討輸入檔（完整交易內容，不含帳號）")
    ap.add_argument("--week", default=None, help="ISO 週，例如 2026-W48（預設本週）")
    ap.add_argument("--account", default=None, help="只匯出這個帳戶（帳戶分類名）")
    ap.add_argument("--out", type=Path, default=None, help="輸出資料夾（預設 data/exports）")
    args = ap.parse_args(argv)
    week = args.week or week_label(datetime.now(ZoneInfo("Asia/Taipei")).date())
    path = config.db_path()
    if not path.is_file():
        print(f"找不到資料庫：{path}", file=sys.stderr)
        return 1
    try:
        terms = load_terms()
    except (ValueError, tomllib.TOMLDecodeError) as e:
        print(f"禁用詞清單格式錯誤，未匯出：{e}", file=sys.stderr)
        return 1
    conn = db.connect(path)
    try:
        db.init_db(conn)
        out = write_review_input(conn, week, args.out, account=args.account, terms=terms)
    except ValueError as e:
        print(f"匯出失敗：{e}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(f"已匯出：{out}")
    if terms.loaded:
        print(f"已套用禁用詞清單（{len(terms.names)} 個禁用詞、{len(terms.euphemisms)} 個代稱）")
    else:
        print(
            "沒有禁用詞清單（找不到 ~/.config/tj/redact.toml"
            " 或 TJ_REDACT_CONFIG 指定的檔案）：只套用內建規則，檢討文字裡的姓名不會被換掉"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
