"""匯出：週檢討輸入檔（JSON；決定紀錄 Q14、「Q15 修訂」）。

只寫本機檔案，不呼叫任何 LLM API、不連網。內容由 tj.core.review.review_input() 決定：
每筆交易的完整內容（金額為原幣、與資料庫一致），不含帳號、姓名、身分證字號；
自由文字欄位先套用本機禁用詞清單（姓名等）與代稱，再遮罩像身分證字號／帳號／Email／電話的字串。
預設輸出到 data/exports/（data/ 已 gitignore）。trades_export（03-架構 §5.1）屬 M3。
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from tj import config, db
from tj.core.redact_terms import RedactTerms, load_terms
from tj.core.review import review_input, scrub_text, weekly_stats, weekly_stats_by_account


def default_export_dir() -> Path:
    return config.data_dir() / "exports"


def review_input_for_week(
    conn: sqlite3.Connection,
    week: str,
    account: str | None = None,
    terms: RedactTerms | None = None,
) -> dict[str, Any]:
    """account 省略 = 全部帳戶（另附依帳戶分開的統計）；有給 = 只含該帳戶。

    terms 省略 = 讀本機禁用詞清單（TJ_REDACT_CONFIG 或 ~/.config/tj/redact.toml；
    不存在就只套用內建正規表示式，輸出的 privacy.redact_list 會註明）。
    """
    if terms is None:
        terms = load_terms()
    rows = db.list_trades(conn, account=account)
    by_account = weekly_stats_by_account(rows, week) if account is None else None
    return review_input(
        weekly_stats(rows, week), account_filter=account, by_account=by_account, terms=terms
    )


def _file_name(week: str, account: str | None) -> str:
    if account is None:
        return f"review_input_{week}.json"
    clean, _ = scrub_text(account)
    slug = re.sub(r"[^\w-]+", "_", clean or "").strip("_") or "account"
    return f"review_input_{week}_{slug}.json"


def write_review_input(
    conn: sqlite3.Connection,
    week: str,
    out_dir: str | Path | None = None,
    account: str | None = None,
    terms: RedactTerms | None = None,
) -> Path:
    """寫出 review_input_<週>[_<帳戶>].json（同名覆寫；先寫暫存檔再改名），回傳路徑。"""
    data = review_input_for_week(conn, week, account, terms)
    out = Path(out_dir) if out_dir is not None else default_export_dir()
    out.mkdir(parents=True, exist_ok=True)
    path = out / _file_name(week, account)
    tmp = out / f".{path.name}.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path
