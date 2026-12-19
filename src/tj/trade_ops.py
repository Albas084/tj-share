"""交易列表的篩選與批次刪除。

- filter_trades()：依來源、帳戶、代號／名稱、日期區間、可能重複篩選 db.list_trades 的列。
- deletion_preview()：刪除前的筆數與摘要（給 UI 要求確認用）。
- delete_trades()：先用 tj.backup 備份資料庫（帶時間的檔名，同一天多次不互相覆蓋），再刪除。
  連帶刪除：fills、trade_tags、import_split_lots（外鍵 ON DELETE CASCADE），以及匯入紀錄
  import_executions——只有當這筆原始成交拆出的 fills 全部都在這次刪除範圍內才刪
  （刪掉後重新匯入同一份對帳單會補回）；若還有一部分留在其他交易，保留匯入紀錄並在結果裡註明。
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from tj import db
from tj.backup import backup_db
from tj.timeutil import local_date

PRE_DELETE_DIR = "pre-delete"  # data/backups/pre-delete/


def trade_local_date(row: dict[str, Any]) -> date | None:
    """交易的日期（第一筆成交的交易所當地日期）。"""
    if not row.get("opened_at"):
        return None
    return local_date(row["opened_at"], row["exchange_tz"])


def trade_exit_date(row: dict[str, Any]) -> date | None:
    """已平倉交易的出場日（最後一筆平倉成交的交易所當地日期）；未平倉回傳 None。"""
    if row.get("status") != "CLOSED" or not row.get("closed_at"):
        return None
    return local_date(row["closed_at"], row["exchange_tz"])


DATE_BASIS = {"close": "出場日（已實現，同券商報表）", "open": "進場日"}


def filter_trades(
    rows: Iterable[dict[str, Any]],
    *,
    sources: Sequence[str] | None = None,
    account: str | None = None,
    symbol: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    possible_duplicate: bool | None = None,
    daytrade: bool | None = None,
    date_basis: str = "open",
) -> list[dict[str, Any]]:
    """篩選交易列。sources 用 'manual'／'ibkr'／'yuanta'。

    symbol 比對代號或名稱（不分大小寫、部分符合）。
    日期區間含頭尾；沒有成交日期的交易在有日期條件時不列出。
    date_basis='open'：依進場日（trade_local_date）。
    date_basis='close'：已平倉依出場日（trade_exit_date，券商「今年已實現」的口徑：
    去年買、今年賣的算今年）；未平倉的一律列出（未實現是「現在」的快照，同券商報表）。
    """
    if date_basis not in DATE_BASIS:
        raise ValueError(f"date_basis 只能是 {list(DATE_BASIS)}")
    q = (symbol or "").strip().lower()
    out = []
    for r in rows:
        if sources is not None and r["source"] not in sources:
            continue
        if account is not None and r["account"] != account:
            continue
        if q and q not in r["symbol"].lower() and q not in (r.get("name") or "").lower():
            continue
        if possible_duplicate is not None and bool(r["possible_duplicate"]) != possible_duplicate:
            continue
        if daytrade is not None and bool(r.get("daytrade")) != daytrade:
            continue
        held = date_basis == "close" and r.get("status") == "OPEN"
        if (date_from is not None or date_to is not None) and not held:
            d = trade_exit_date(r) if date_basis == "close" else trade_local_date(r)
            if d is None:
                continue
            if date_from is not None and d < date_from:
                continue
            if date_to is not None and d > date_to:
                continue
        out.append(r)
    return out


@dataclass
class DeletionPreview:
    trade_ids: list[int]
    fills: int
    by_source: Counter
    by_account: Counter
    lines: list[str]  # 每筆一行：#編號 帳戶｜代號 名稱｜日期｜來源
    import_records: int  # 會一起刪除的匯入紀錄（import_executions）筆數
    shared_imports: list[str] = field(default_factory=list)  # 留在其他交易、不刪匯入紀錄的說明

    def summary_text(self) -> str:
        src = "、".join(f"{db.source_label(k)} {v}" for k, v in sorted(self.by_source.items()))
        acct = "、".join(f"{k} {v}" for k, v in sorted(self.by_account.items()))
        text = (
            f"將刪除 {len(self.trade_ids)} 筆交易（{src}；帳戶：{acct}），"
            f"連帶刪除 {self.fills} 筆成交"
        )
        if self.import_records:
            text += f"、{self.import_records} 筆匯入紀錄（重新匯入對帳單可補回）"
        return text + "。"


def _import_groups(
    conn: sqlite3.Connection, ids: list[int]
) -> tuple[set[tuple[str, str]], dict[tuple[str, str], list[int]]]:
    """回傳（可刪的匯入紀錄 (source, external_id)、還有部分留在其他交易的 {key: 其他交易編號}）。"""
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT DISTINCT source, external_id FROM fills WHERE trade_id IN ({marks})"
        " AND source <> 'manual' AND external_id IS NOT NULL",
        ids,
    ).fetchall()
    removable: set[tuple[str, str]] = set()
    shared: dict[tuple[str, str], list[int]] = {}
    chosen = set(ids)
    for r in rows:
        base = r["external_id"].split("#", 1)[0]
        key = (r["source"], base)
        if key in removable or key in shared:
            continue
        owners = {
            int(x["trade_id"])
            for x in conn.execute(
                "SELECT trade_id FROM fills WHERE source = ?"
                " AND (external_id = ? OR external_id LIKE ?)",
                (r["source"], base, base + "#%"),
            )
            if x["trade_id"] is not None
        }
        others = sorted(owners - chosen)
        if others:
            shared[key] = others
        else:
            removable.add(key)
    return removable, shared


def deletion_preview(conn: sqlite3.Connection, trade_ids: Sequence[int]) -> DeletionPreview:
    ids = sorted({int(i) for i in trade_ids})
    if not ids:
        return DeletionPreview([], 0, Counter(), Counter(), [], 0)
    by_id = {r["trade_id"]: r for r in db.list_trades(conn) if r["trade_id"] in set(ids)}
    missing = [i for i in ids if i not in by_id]
    if missing:
        raise ValueError(f"找不到交易：{missing}")
    lines = []
    for i in ids:
        r = by_id[i]
        d = trade_local_date(r)
        lines.append(
            f"#{i} {r['account']}｜{r['label']}｜{d.isoformat() if d else '—'}｜"
            f"{r['source_label']}" + ("｜可能重複" if r["possible_duplicate"] else "")
        )
    marks = ",".join("?" * len(ids))
    n_fills = conn.execute(
        f"SELECT COUNT(*) FROM fills WHERE trade_id IN ({marks})", ids
    ).fetchone()[0]
    removable, shared = _import_groups(conn, ids)
    n_imports = 0
    for source, eid in removable:
        n_imports += conn.execute(
            "SELECT COUNT(*) FROM import_executions WHERE source = ? AND external_id = ?",
            (source, eid),
        ).fetchone()[0]
    shared_lines = [
        f"{db.source_label(s)} 成交 {eid[:8]}… 還有一部分在交易 "
        + "、".join(f"#{t}" for t in others)
        + "，保留匯入紀錄（重新匯入不會補回這次刪掉的部分）"
        for (s, eid), others in sorted(shared.items())
    ]
    return DeletionPreview(
        trade_ids=ids,
        fills=int(n_fills),
        by_source=Counter(by_id[i]["source"] for i in ids),
        by_account=Counter(by_id[i]["account"] for i in ids),
        lines=lines,
        import_records=n_imports,
        shared_imports=shared_lines,
    )


@dataclass
class DeletionResult:
    preview: DeletionPreview
    backup_path: Path
    trades_deleted: int
    fills_deleted: int
    import_records_deleted: int


def delete_trades(
    conn: sqlite3.Connection,
    trade_ids: Sequence[int],
    *,
    db_path: str | Path,
    backup_dir: str | Path,
    stamp: datetime | None = None,
) -> DeletionResult:
    """備份資料庫後刪除交易與相關資料（一個交易內完成；備份失敗就不刪）。"""
    preview = deletion_preview(conn, trade_ids)
    ids = preview.trade_ids
    if not ids:
        raise ValueError("沒有勾選任何交易")
    stamp = stamp or datetime.now(ZoneInfo("Asia/Taipei"))
    backup = backup_db(db_path, backup_dir, stamp=stamp).path  # 失敗會丟錯，不會往下刪
    marks = ",".join("?" * len(ids))
    with conn:
        removable, _ = _import_groups(conn, ids)
        n_imports = 0
        for source, eid in sorted(removable):
            n_imports += conn.execute(
                "DELETE FROM import_executions WHERE source = ? AND external_id = ?",
                (source, eid),
            ).rowcount
        n_fills = conn.execute(f"DELETE FROM fills WHERE trade_id IN ({marks})", ids).rowcount
        n_trades = conn.execute(f"DELETE FROM trades WHERE id IN ({marks})", ids).rowcount
    return DeletionResult(preview, backup, n_trades, n_fills, n_imports)
