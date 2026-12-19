"""月底持股核對：對帳單月底庫存快照 vs 日誌依成交推算的持股。

- 對帳單庫存：`holding_snapshots`（元大月對帳單庫存、IBKR 對帳單期末 Open Positions；月份覆寫）。
- 市場：快照全是 USD → 比日誌的美股（US），否則比台股（TW／TWO）。
- 日誌持股：`db.journal_positions`（快照 as_of 當天收盤、含當天，買 − 賣）。
- ⚠「可能是期初持股」：日誌開始記錄前就持有的部位（#46B 期初持股功能尚未做）。判斷口徑：
  該代號在「日誌第一筆成交日之前」的某個月底快照就出現（日誌完全沒有這檔成交時，任何快照都算），
  或日誌淨股數在核對日前曾經為負（賣出比買進多）。
只讀資料庫，不寫入。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from tj import db
from tj.timeutil import local_date

EPS = 1e-9


@dataclass(frozen=True)
class HoldingCheckRow:
    symbol: str
    name: str | None
    statement_qty: float
    journal_qty: float
    maybe_opening: bool  # ⚠ 可能是期初持股

    @property
    def diff(self) -> float:
        """差額 = 對帳單 − 日誌（正數＝日誌少記）。"""
        return self.statement_qty - self.journal_qty

    @property
    def matched(self) -> bool:
        return abs(self.diff) <= EPS

    @property
    def label(self) -> str:
        return f"{self.symbol} {self.name}" if self.name else self.symbol


@dataclass(frozen=True)
class MonthHoldingCheck:
    account: str
    month: str
    as_of: str
    rows: list[HoldingCheckRow]

    @property
    def diffs(self) -> list[HoldingCheckRow]:
        return [r for r in self.rows if not r.matched]


def snapshot_months(conn: sqlite3.Connection, account: str) -> list[str]:
    """該帳戶有對帳單庫存快照的月份（新到舊）。"""
    return [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT h.month FROM holding_snapshots h"
            " JOIN accounts a ON a.id = h.account_id WHERE a.name = ? ORDER BY h.month DESC",
            (account,),
        )
    ]


def snapshot_accounts(conn: sqlite3.Connection) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT a.name FROM holding_snapshots h JOIN accounts a ON a.id = h.account_id"
            " ORDER BY a.name"
        )
    ]


def _journal_history(
    conn: sqlite3.Connection, account: str, as_of: str, markets: tuple[str, ...]
) -> tuple[dict[str, str], set[str], dict[str, str]]:
    """（代號 → 第一筆成交當地日期、核對日前淨股數曾為負的代號、代號 → 商品名稱）。"""
    marks = ",".join("?" for _ in markets)
    rows = conn.execute(
        "SELECT i.symbol, i.name, f.side, f.quantity, f.executed_at, f.exchange_tz FROM fills f"
        " JOIN instruments i ON i.id = f.instrument_id JOIN accounts a ON a.id = f.account_id"
        f" WHERE a.name = ? AND i.market IN ({marks}) AND i.asset_type <> 'OPTION'",
        (account, *markets),
    ).fetchall()
    events = sorted(
        (
            (local_date(r["executed_at"], r["exchange_tz"]).isoformat(), r["side"] != "BUY", r)
            for r in rows
        ),
        key=lambda e: (e[0], e[1]),
    )  # 同日先買後賣，避免當沖被誤判為負
    first: dict[str, str] = {}
    names: dict[str, str] = {}
    pos: dict[str, float] = {}
    negative: set[str] = set()
    for d, _, r in events:
        sym = r["symbol"]
        first.setdefault(sym, d)
        if r["name"]:
            names[sym] = r["name"]
        if d > as_of:
            continue
        pos[sym] = pos.get(sym, 0.0) + (1 if r["side"] == "BUY" else -1) * float(r["quantity"])
        if pos[sym] < -EPS:
            negative.add(sym)
    return first, negative, names


def check_month(
    conn: sqlite3.Connection,
    account: str,
    month: str,
    markets: tuple[str, ...] | None = None,
) -> MonthHoldingCheck:
    """給帳戶＋月份（YYYY-MM）→ 每檔股票的對帳單股數、日誌股數、差額與 ⚠ 期初持股標記。"""
    snap = db.list_holding_snapshot(conn, account, month)
    if not snap:
        raise ValueError(f"「{account}」沒有 {month} 的對帳單庫存快照")
    as_of = snap[0]["as_of"]
    if markets is None:
        markets = ("US",) if all(s["currency"] == "USD" for s in snap) else ("TW", "TWO")
    journal = db.journal_positions(conn, account, as_of, markets)
    first, negative, names = _journal_history(conn, account, as_of, markets)
    # 每個代號最早出現在哪一天的快照
    earliest_snap = {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT h.symbol, MIN(h.as_of) FROM holding_snapshots h"
            " JOIN accounts a ON a.id = h.account_id WHERE a.name = ? AND h.as_of <= ?"
            " GROUP BY h.symbol",
            (account, as_of),
        )
    }
    stmt = {s["symbol"]: s for s in snap}
    rows: list[HoldingCheckRow] = []
    for sym in sorted(set(stmt) | set(journal)):
        s_qty = float(stmt[sym]["quantity"]) if sym in stmt else 0.0
        j_qty = float(journal.get(sym, 0.0))
        snap_first = earliest_snap.get(sym)
        before_journal = snap_first is not None and (sym not in first or snap_first < first[sym])
        name = (stmt[sym]["name"] if sym in stmt else None) or names.get(sym)
        rows.append(
            HoldingCheckRow(
                symbol=sym,
                name=name,
                statement_qty=s_qty,
                journal_qty=j_qty,
                maybe_opening=abs(s_qty - j_qty) > EPS and (before_journal or sym in negative),
            )
        )
    return MonthHoldingCheck(account, month, as_of, rows)
