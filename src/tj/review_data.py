"""從資料庫收集賣出檢討統計的資料（只讀）。計算在 tj.core.review_stats。

- EXIT 計畫：trade_plans kind='EXIT'、沒取消。
- 損益：trade_plan_links 配到的交易裡，已平倉、不是疑似重複的 Σnet_pnl ÷ Σcost_basis。
- 標籤：trade_tags × tags，只算 rows 裡的交易；損益同上（未平倉＝None）。
- only_linked=True（頁面篩選了帳戶）時，只算配到 rows 裡交易的 EXIT 計畫；
  否則還沒配到交易的 EXIT 計畫也算筆數。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from typing import Any

from tj import db
from tj.core import review_stats as rs


def _closed(rows: Sequence[Mapping[str, Any]]) -> dict[int, Mapping[str, Any]]:
    return {
        int(r["trade_id"]): r
        for r in rows
        if r.get("status") == "CLOSED"
        and not r.get("possible_duplicate")
        and r.get("net_pnl") is not None
        and r.get("cost_basis")
    }


def collect(
    conn: sqlite3.Connection,
    rows: Sequence[Mapping[str, Any]] | None = None,
    only_linked: bool = False,
) -> tuple[list[rs.ExitRow], list[tuple[str, str, float | None]]]:
    rows = list(rows) if rows is not None else db.list_trades(conn)
    in_rows = {int(r["trade_id"]) for r in rows}
    closed = _closed(rows)
    try:
        plans = conn.execute(
            "SELECT id, followed_plan, exit_reason FROM trade_plans"
            " WHERE kind = 'EXIT' AND status <> 'CANCELLED' ORDER BY id"
        ).fetchall()
        link_rows = conn.execute("SELECT plan_id, trade_id FROM trade_plan_links").fetchall()
    except sqlite3.OperationalError:  # 舊資料庫沒有 trade_plans
        plans, link_rows = [], []
    links: dict[int, list[int]] = {}
    for lk in link_rows:
        links.setdefault(int(lk["plan_id"]), []).append(int(lk["trade_id"]))
    exits = []
    for p in plans:
        mine = links.get(int(p["id"]), [])
        if only_linked and not any(t in in_rows for t in mine):
            continue
        done = [closed[t] for t in mine if t in closed]
        basis = sum(float(t["cost_basis"]) for t in done)
        pct = sum(float(t["net_pnl"]) for t in done) / basis if done and basis else None
        exits.append(rs.ExitRow(p["followed_plan"], p["exit_reason"], pct))
    tags = []
    for t in conn.execute(
        "SELECT tt.trade_id, g.name, g.kind FROM trade_tags tt JOIN tags g ON g.id = tt.tag_id"
        " ORDER BY tt.trade_id, g.name"
    ):
        tid = int(t["trade_id"])
        if tid not in in_rows:
            continue
        c = closed.get(tid)
        tags.append((t["name"], t["kind"], c["return_pct"] if c else None))
    return exits, tags


def summary(
    conn: sqlite3.Connection,
    rows: Sequence[Mapping[str, Any]] | None = None,
    only_linked: bool = False,
) -> dict[str, Any]:
    exits, tags = collect(conn, rows, only_linked)
    return rs.summarize(exits, tags)
