"""每月對帳卡（收集資料）：從資料庫拿「日誌數字」與「券商對帳單數字」，交給 tj.core.reconcile 比對。

券商數字來源（都是匯入時存下來的原始對帳單資料，不另讀檔）：
- 月底持股：`holding_snapshots`（元大月對帳單庫存、IBKR 每份對帳單期末持股），逐檔比對沿用持股核對。
- 當月已實現：`import_executions.realized_pnl`（IBKR Realized P/L）；
  元大對帳單沒有此欄 → 對帳單沒有此項。
- 當月股利：`import_cash_events` 的 DIVIDEND（毛額，不含預扣稅）；
  元大月對帳單沒有股利 → 對帳單沒有此項。
- 當月費用：`import_executions.comm_fee + tax`。
「有沒有對帳單」：IBKR＝匯入資料涵蓋的第一個月到最後一個月（年度對帳單是連續的）；
其他（元大）＝有月底庫存快照的月份。只讀資料庫，不寫入。
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict

from tj import config, db
from tj.core import reconcile as rc
from tj.holdings_check import check_month
from tj.timeutil import local_date


def _month(utc_iso: str, tz: str) -> str:
    return local_date(utc_iso, tz).isoformat()[:7]


def reconcile_accounts(conn: sqlite3.Connection) -> list[str]:
    """有成交或有匯入資料的帳戶。"""
    return [
        r[0]
        for r in conn.execute(
            "SELECT name FROM accounts WHERE id IN (SELECT account_id FROM fills"
            " UNION SELECT account_id FROM import_executions"
            " UNION SELECT account_id FROM holding_snapshots) ORDER BY name"
        )
    ]


def _months_between(first: str, last: str) -> list[str]:
    y, m = int(first[:4]), int(first[5:7])
    out = []
    while f"{y:04d}-{m:02d}" <= last:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def build_cards(conn: sqlite3.Connection, account: str) -> list[rc.Card]:
    """該帳戶每個月一張對帳卡（新到舊）。"""
    row = conn.execute("SELECT id FROM accounts WHERE name = ?", (account,)).fetchone()
    if row is None:
        return []
    aid = int(row["id"])

    # ---- 日誌成交
    fills = conn.execute(
        "SELECT f.source, f.external_id, f.executed_at, f.exchange_tz, f.currency,"
        " f.fee + f.tax + f.other_cost AS cost, i.asset_type, t.possible_duplicate, f.trade_id"
        " FROM fills f JOIN instruments i ON i.id = f.instrument_id"
        " LEFT JOIN trades t ON t.id = f.trade_id WHERE f.account_id = ?",
        (aid,),
    ).fetchall()
    tz = fills[0]["exchange_tz"] if fills else config.DEFAULT_TZ
    j_fees: dict[str, float] = defaultdict(float)
    manual: dict[str, int] = defaultdict(int)
    adjust: dict[str, int] = defaultdict(int)
    options: dict[str, int] = defaultdict(int)
    dup_trades: dict[str, set] = defaultdict(set)
    currencies: dict[str, set] = defaultdict(set)
    fill_eids: set[tuple[str, str]] = set()
    fill_cost: dict[tuple[str, str], float] = defaultdict(float)  # 一筆原始成交拆開後費用合計
    months: set[str] = set()
    for f in fills:
        m = _month(f["executed_at"], f["exchange_tz"])
        months.add(m)
        j_fees[m] += float(f["cost"])
        currencies[m].add(f["currency"])
        if f["source"] == "holding_adjust":
            adjust[m] += 1
        elif f["source"] in ("manual", "entry", "entries"):
            manual[m] += 1
        if f["asset_type"] == "OPTION":
            options[m] += 1
        if f["possible_duplicate"]:
            dup_trades[m].add(f["trade_id"])
        if f["external_id"]:
            key = (f["source"], f["external_id"].split("#", 1)[0])
            fill_eids.add(key)
            fill_cost[key] += float(f["cost"])

    # ---- 券商成交（對帳單）
    execs = conn.execute(
        "SELECT source, external_id, executed_at, currency, comm_fee, tax, realized_pnl"
        " FROM import_executions WHERE account_id = ?",
        (aid,),
    ).fetchall()
    b_fees: dict[str, float] = defaultdict(float)
    b_real: dict[str, float] = defaultdict(float)
    has_realized = any(e["realized_pnl"] is not None for e in execs)
    missing: dict[str, int] = defaultdict(int)
    fee_diff: dict[str, int] = defaultdict(int)
    sources: set[str] = set()
    exec_months: set[str] = set()
    for e in execs:
        m = _month(e["executed_at"], tz)
        exec_months.add(m)
        sources.add(e["source"])
        b_fees[m] += float(e["comm_fee"] or 0.0) + float(e["tax"] or 0.0)
        b_real[m] += float(e["realized_pnl"] or 0.0)
        currencies[m].add(e["currency"])
        key = (e["source"], e["external_id"].split("#", 1)[0])
        if key not in fill_eids:
            missing[m] += 1
        elif abs(fill_cost[key] - float(e["comm_fee"] or 0.0) - float(e["tax"] or 0.0)) > 0.5:
            fee_diff[m] += 1

    # ---- 股利
    cash = conn.execute(
        "SELECT id, kind, event_date, currency, amount, allocated_at, ex_date, ex_date_source"
        " FROM import_cash_events WHERE account_id = ?",
        (aid,),
    ).fetchall()
    alloc = {
        r[0]: float(r[1])
        for r in conn.execute(
            "SELECT cash_event_id, SUM(amount) FROM import_dividend_allocations"
            " WHERE cash_event_id IN (SELECT id FROM import_cash_events WHERE account_id = ?)"
            " GROUP BY cash_event_id",
            (aid,),
        )
    }
    b_div: dict[str, float] = defaultdict(float)
    j_div: dict[str, float] = defaultdict(float)
    div_no_ex: dict[str, int] = defaultdict(int)
    div_unalloc: dict[str, int] = defaultdict(int)
    corp: dict[str, int] = defaultdict(int)
    cash_months: set[str] = set()
    for c in cash:
        m = c["event_date"][:7]
        cash_months.add(m)
        if c["kind"] == "CORP_ACTION":
            corp[m] += 1
            continue
        if c["kind"] != "DIVIDEND":
            continue
        currencies[m].add(c["currency"])
        b_div[m] += float(c["amount"])
        j_div[m] += alloc.get(c["id"], 0.0)
        if c["allocated_at"] is None:
            div_unalloc[m] += 1
        if c["ex_date"] is None or c["ex_date_source"] == "PAYMENT":
            div_no_ex[m] += 1
    has_dividend_data = bool(cash) or "ibkr" in sources

    # ---- 日誌已實現（已平倉交易，算在最後一筆出場的當地月份）
    j_real: dict[str, float] = defaultdict(float)
    split_exits: dict[str, int] = defaultdict(int)
    for t in db.list_trades(conn, account):
        close_side = "SELL" if t["direction"] == "LONG" else "BUY"
        close_months = {
            _month(f["executed_at"], f["exchange_tz"])
            for f in t["fills"]
            if f["side"] == close_side
        }
        if len(close_months) > 1:
            for m in close_months:
                split_exits[m] += 1
        if t["status"] == "CLOSED" and t["net_pnl"] is not None and t["exit_local_date"]:
            j_real[str(t["exit_local_date"])[:7]] += float(t["net_pnl"])

    # ---- 月底持股快照
    snap_months = {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT month, MIN(source) FROM holding_snapshots WHERE account_id = ? GROUP BY month",
            (aid,),
        )
    }

    # ---- 哪些月份有對帳單
    if "ibkr" in sources or "ibkr" in snap_months.values():
        covered = exec_months | cash_months | set(snap_months)
        statement_months = set(_months_between(min(covered), max(covered))) if covered else set()
    else:
        statement_months = set(snap_months)

    unit = "USD" if fills and all(f["currency"] == "USD" for f in fills) else "TWD"
    all_months = months | statement_months | exec_months | cash_months
    cards: list[rc.Card] = []
    for m in sorted(all_months, reverse=True):
        items: list[rc.Item] = []
        opening = 0
        if m in snap_months:
            hc = check_month(conn, account, m)
            stmt_total = sum(r.statement_qty for r in hc.rows)
            journal_total = sum(r.journal_qty for r in hc.rows)
            opening = sum(1 for r in hc.diffs if r.maybe_opening)
            items.append(
                rc.Item(
                    "holdings",
                    "股",
                    journal_total,
                    stmt_total,
                    mismatch=sum(abs(r.diff) for r in hc.rows),
                    note=f"截至 {hc.as_of}：{len(hc.rows)} 檔，有差異 {len(hc.diffs)} 檔",
                )
            )
        else:
            items.append(rc.Item("holdings", "股", None, None, note="這個月沒有月底庫存"))
        has = m in statement_months
        items.append(
            rc.Item(
                "realized",
                unit,
                j_real.get(m, 0.0),
                b_real.get(m, 0.0) if has and has_realized else None,
                note="" if has_realized else "對帳單沒有已實現欄位",
            )
        )
        items.append(
            rc.Item(
                "dividend",
                unit,
                j_div.get(m, 0.0),
                b_div.get(m, 0.0) if has and has_dividend_data else None,
                note="毛額、不含預扣稅" if has_dividend_data else "對帳單沒有股利",
            )
        )
        items.append(rc.Item("fees", unit, j_fees.get(m, 0.0), b_fees.get(m, 0.0) if has else None))
        hints = rc.Hints(
            missing_fills=missing.get(m, 0),
            manual_fills=manual.get(m, 0),
            adjust_fills=adjust.get(m, 0),
            duplicates=len(dup_trades.get(m, ())),
            options=options.get(m, 0),
            corp_actions=corp.get(m, 0),
            div_no_ex=div_no_ex.get(m, 0),
            div_unallocated=div_unalloc.get(m, 0),
            opening=opening,
            fee_diff=fee_diff.get(m, 0),
            split_exits=split_exits.get(m, 0),
            currencies=tuple(sorted(currencies.get(m, ()))),
        )
        cards.append(rc.Card(account, m, has, items, hints))
    return cards


def card_for(conn: sqlite3.Connection, account: str, month: str) -> rc.Card | None:
    return next((c for c in build_cards(conn, account) if c.month == month), None)
