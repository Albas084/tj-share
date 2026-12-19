"""交易計畫短表單：新增、取消、列出，以及和成交自動配對。

- 只填空白欄位，絕不覆蓋使用者已有的停損、標籤、出場理由、是否照計畫。
- 每個（計畫, 交易）只套用一次；之後使用者自己改掉的值不會被填回。
- 只描述紀錄，不建議股數、不下單。
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from tj import db
from tj.core import plan_match as pm
from tj.core.review import EXIT_REASONS, FOLLOWED_PLAN, validate_choice
from tj.timeutil import TAIPEI, from_utc_iso, local_date, to_utc_iso

DEDUPE_SECONDS = 120  # 連點兩次送出同樣內容，視為同一筆
MAX_STOP = 10_000_000
BACKFILL_LABEL = "事後補填"
BACKFILL_NOTE = f"{BACKFILL_LABEL}，不是事前停損"
_NOW_Z = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"


@dataclass
class PlanMatches:
    """一次配對的結果（只列這次新配到的）。"""

    entries: list[str] = field(default_factory=list)
    exits: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Lot:
    """一筆可配對的交易（做多、非選擇權、沒被標可能重複）。"""

    trade_id: int
    market: str  # 'TW'／'US'
    symbols: frozenset[str]  # 目前代號＋匯入時的原始代號
    fill_id: int
    buy_at: str
    buy_date: date
    price: float
    quantity: float
    source: str
    execution: str  # 同一筆原始成交拆出的批次相同（external_id 去掉 #n）
    sell_at: str | None
    sell_date: date | None


def has_tables(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trade_plans'"
        ).fetchone()
        is not None
    )


# ---------------------------------------------------------------- 新增、取消、指定
def _insert(conn: sqlite3.Connection, now: datetime, values: dict[str, Any]) -> int:
    """寫入一筆；DEDUPE_SECONDS 內有一模一樣且沒取消的，就回傳原本那筆。"""
    cols = list(values)
    same = " AND ".join(f"{c} IS ?" for c in cols)
    row = conn.execute(
        f"SELECT id FROM trade_plans WHERE {same} AND status <> 'CANCELLED' AND created_at >= ?"
        " ORDER BY id DESC LIMIT 1",
        (*values.values(), to_utc_iso(now - timedelta(seconds=DEDUPE_SECONDS))),
    ).fetchone()
    if row:
        return int(row["id"])
    return int(
        conn.execute(
            f"INSERT INTO trade_plans (created_at, {', '.join(cols)})"
            f" VALUES (?, {', '.join('?' * len(cols))})",
            (to_utc_iso(now), *values.values()),
        ).lastrowid
    )


def _stop_value(stop: Any) -> float:
    try:
        value = float(str(stop).replace(",", "").strip())
    except ValueError:
        raise ValueError("停損價必須是數字") from None
    if not math.isfinite(value) or not 0 < value < MAX_STOP:
        raise ValueError("停損價必須大於 0")
    return value


def add_entry(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    setup: str,
    stop: Any,
    backfill: bool = False,
    note: str | None = None,
    now: datetime | None = None,
) -> tuple[int, PlanMatches]:
    """買進前的計畫；backfill＝已經買了才補填。市場由代號判斷，方向由招式決定。"""
    sym, market = pm.parse_symbol(symbol)
    if setup not in pm.SETUPS:
        raise ValueError("請選一個招式")
    values = {
        "kind": "ENTRY",
        "symbol": sym,
        "market": market,
        "setup": setup,
        "direction": pm.SETUPS[setup][1],
        "stop": _stop_value(stop),
        "backfill": int(backfill),
        "note": note or None,
    }
    with conn:
        pid = _insert(conn, now or datetime.now(UTC), values)
        return pid, match_plans(conn)


def add_exit(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    exit_reason: str,
    followed_plan: str,
    now: datetime | None = None,
) -> tuple[int, PlanMatches]:
    """賣出後的紀錄。沒有事前計畫的舊持股也可以填。"""
    sym, market = pm.parse_symbol(symbol)
    if not exit_reason or not followed_plan:
        raise ValueError("請選賣出理由和有沒有照計畫")
    values = {
        "kind": "EXIT",
        "symbol": sym,
        "market": market,
        "exit_reason": validate_choice(exit_reason, EXIT_REASONS, "出場理由"),
        "followed_plan": validate_choice(followed_plan, FOLLOWED_PLAN, "是否照計畫"),
    }
    with conn:
        pid = _insert(conn, now or datetime.now(UTC), values)
        return pid, match_plans(conn)


def _pending(conn: sqlite3.Connection, plan_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM trade_plans WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        raise ValueError(f"找不到計畫 #{plan_id}")
    if row["status"] != "PENDING":
        raise ValueError(f"計畫 #{plan_id} 已配對或已取消，不能再改")
    return row


def cancel(conn: sqlite3.Connection, plan_id: int) -> None:
    with conn:
        _pending(conn, plan_id)
        conn.execute("UPDATE trade_plans SET status = 'CANCELLED' WHERE id = ?", (plan_id,))


def resolve(conn: sqlite3.Connection, plan_id: int, day: str) -> PlanMatches:
    """賣出紀錄或補填的買進不能自動配時，由使用者指定是哪一天。"""
    out = PlanMatches()
    with conn:
        plan = _pending(conn, plan_id)
        entry = plan["kind"] == "ENTRY"
        if entry and not (_is_backfill(plan) and plan["direction"] == "LONG"):
            raise ValueError("只有賣出紀錄和補填的買進可以指定日期")
        found = _candidates(plan, _load_lots(conn), _linked(conn, plan["kind"]))
        lots = [x for x in found if _event_day(plan, x).isoformat() == day]
        if not lots:
            raise ValueError(f"{day} 沒有可以配對的{'買進' if entry else '賣出'}")
        (_link_entry if entry else _link_exit)(conn, plan, lots, out)
    return out


# ---------------------------------------------------------------- 配對
def match_plans(conn: sqlite3.Connection) -> PlanMatches:
    """把計畫和成交配對。在呼叫端的交易內執行，不自己 commit；可重複執行。"""
    out = PlanMatches()
    if not has_tables(conn):
        return out
    # 配到的交易被刪掉（例如刪除後重新匯入）→ 回到待配對，重新配
    conn.execute(
        "UPDATE trade_plans SET status = 'PENDING', matched_date = NULL WHERE status = 'MATCHED'"
        " AND NOT EXISTS (SELECT 1 FROM trade_plan_links l WHERE l.plan_id = trade_plans.id)"
    )
    plans = conn.execute(
        "SELECT * FROM trade_plans WHERE status <> 'CANCELLED' AND direction = 'LONG'"
        " ORDER BY created_at, id"
    ).fetchall()
    if not plans:
        return out
    lots = _load_lots(conn)
    covered = _covered_until(conn)
    _match_entries(conn, [p for p in plans if p["kind"] == "ENTRY"], lots, covered, out)
    _follow_splits(conn)
    _match_exits(conn, [p for p in plans if p["kind"] == "EXIT"], lots, covered, out)
    return out


def _load_lots(conn: sqlite3.Connection) -> list[_Lot]:
    rows = conn.execute(
        "SELECT t.id AS trade_id, t.status, i.symbol, i.market, f.id AS fill_id, f.executed_at,"
        " f.price, f.quantity, f.source, f.external_id, f.exchange_tz,"
        " (SELECT MAX(s.executed_at) FROM fills s WHERE s.trade_id = t.id AND s.side = 'SELL')"
        "   AS sell_at"
        " FROM trades t JOIN instruments i ON i.id = t.instrument_id"
        " JOIN fills f ON f.id = (SELECT b.id FROM fills b WHERE b.trade_id = t.id"
        "   AND b.side = 'BUY' ORDER BY b.executed_at, b.id LIMIT 1)"
        " WHERE t.direction = 'LONG' AND t.possible_duplicate = 0 AND i.asset_type <> 'OPTION'"
        " ORDER BY f.executed_at, f.id"
    ).fetchall()
    original = {
        (r["source"], r["external_id"]): r["symbol"]
        for r in conn.execute(
            "SELECT e.source, e.external_id, i.symbol FROM import_executions e"
            " JOIN instruments i ON i.id = e.instrument_id"
        )
    }
    out = []
    for r in rows:
        base = (r["external_id"] or "").split("#", 1)[0]
        names = {r["symbol"], original.get((r["source"], base), r["symbol"])}
        sell_at = r["sell_at"] if r["status"] == "CLOSED" else None
        out.append(
            _Lot(
                trade_id=int(r["trade_id"]),
                market=pm.market_group(r["market"]),
                symbols=frozenset(pm.normalize_symbol(n) for n in names),
                fill_id=int(r["fill_id"]),
                buy_at=r["executed_at"],
                buy_date=local_date(r["executed_at"], r["exchange_tz"]),
                price=float(r["price"]),
                quantity=float(r["quantity"]),
                source=r["source"],
                execution=f"{r['source']}:{base}" if base else f"trade:{r['trade_id']}",
                sell_at=sell_at,
                sell_date=local_date(sell_at, r["exchange_tz"]) if sell_at else None,
            )
        )
    return out


def _covered_until(conn: sqlite3.Connection) -> dict[str, date]:
    """每個市場的對帳單成交匯入到哪一天（用來判斷「還沒匯入」還是「真的沒有」）。"""
    out: dict[str, date] = {}
    for r in conn.execute(
        "SELECT i.market, MAX(e.executed_at) AS last FROM import_executions e"
        " JOIN instruments i ON i.id = e.instrument_id GROUP BY i.market"
    ):
        mkt = pm.market_group(r["market"])
        if mkt in pm.PLAN_TZ:
            day = local_date(r["last"], pm.PLAN_TZ[mkt])
            out[mkt] = max(out.get(mkt, day), day)
    return out


def _linked(conn: sqlite3.Connection, kind: str) -> dict[int, int]:
    """已連到某類計畫的交易：trade_id → plan_id。"""
    return {
        int(r["trade_id"]): int(r["plan_id"])
        for r in conn.execute(
            "SELECT l.trade_id, l.plan_id FROM trade_plan_links l"
            " JOIN trade_plans p ON p.id = l.plan_id WHERE p.kind = ?",
            (kind,),
        )
    }


def _is_backfill(plan: sqlite3.Row) -> bool:
    """還沒升級到 016 的資料庫（list 唯讀，不會升級）沒有這個欄位，所以先看 keys()。"""
    return "backfill" in plan.keys() and bool(plan["backfill"])  # noqa: SIM118


def _same_stock(plan: sqlite3.Row, lot: _Lot) -> bool:
    return lot.market == plan["market"] and plan["symbol"] in lot.symbols


def _match_entries(
    conn: sqlite3.Connection,
    plans: list[sqlite3.Row],
    lots: list[_Lot],
    covered: dict[str, date],
    out: PlanMatches,
) -> None:
    linked = _linked(conn, "ENTRY")
    by_execution = {x.execution: linked[x.trade_id] for x in lots if x.trade_id in linked}
    owned: dict[int, list[_Lot]] = {}  # 計畫 → 買進不早於計畫的批次
    late: dict[int, list[_Lot]] = {}  # 計畫 → 計畫當天、但計畫前就買了的批次
    for lot in lots:
        if lot.trade_id in linked:
            continue
        owner = None
        for p in plans:  # 依填寫時間由舊到新，最後符合的就是最新的計畫
            if not _same_stock(p, lot):
                continue
            if by_execution.get(lot.execution) == p["id"]:
                owner = p  # 同一筆成交之後才拆出的批次：跟著原本的計畫
                break
            if _is_backfill(p):
                continue  # 補填的另外配，見 _match_backfills
            if not pm.in_entry_window(pm.plan_date(p["created_at"], p["market"]), lot.buy_date):
                continue
            if pm.timing_of(p["created_at"], lot.buy_at, lot.source, p["market"]) == pm.AFTER:
                late.setdefault(p["id"], []).append(lot)
            else:
                owner = p
        if owner is not None:
            owned.setdefault(owner["id"], []).append(lot)
    taken = {x.trade_id for group in owned.values() for x in group}

    for p in plans:
        mine = owned.get(p["id"], [])
        if p["status"] == "MATCHED":
            day = p["matched_date"]
            same_day = [x for x in mine if x.buy_date.isoformat() == day]
        elif mine:
            first = min(x.buy_date for x in mine)
            same_day = [x for x in mine if x.buy_date == first]
        else:
            continue
        if same_day:
            _link_entry(conn, p, same_day, out)
            linked |= {x.trade_id: p["id"] for x in same_day}

    taken |= _match_backfills(conn, plans, lots, linked, covered, out)

    for p in plans:
        if p["status"] == "MATCHED" or p["id"] in owned or _is_backfill(p):
            continue
        # 只有計畫前的買進：等對帳單涵蓋完 7 天、確定之後沒買，才當成事後才填
        end = pm.plan_date(p["created_at"], p["market"]) + timedelta(days=pm.ENTRY_WINDOW_DAYS)
        if covered.get(p["market"], date.min) < end:
            continue
        same_day = [x for x in late.get(p["id"], []) if x.trade_id not in taken]
        taken |= {x.trade_id for x in same_day}
        if same_day:
            _link_entry(conn, p, same_day, out)


def _backfill_lots(plan: sqlite3.Row, lots: list[_Lot]) -> list[_Lot]:
    """補填可能在說的買進：填寫日往前 7 天內，且不是確定「填寫之後才買」的。"""
    day = pm.plan_date(plan["created_at"], plan["market"])
    return [
        x
        for x in lots
        if _same_stock(plan, x)
        and pm.in_backfill_window(day, x.buy_date)
        and pm.timing_of(plan["created_at"], x.buy_at, x.source, plan["market"]) != pm.BEFORE
    ]


def _match_backfills(
    conn: sqlite3.Connection,
    plans: list[sqlite3.Row],
    lots: list[_Lot],
    linked: dict[int, int],
    covered: dict[str, date],
    out: PlanMatches,
) -> set[int]:
    """配「已經買了，補填」的計畫，回傳這次配掉的交易。不能確定是哪一天就留給使用者點選。"""
    mine = [p for p in plans if _is_backfill(p)]
    ids = {p["id"] for p in mine}
    used: set[int] = set()
    # 已配對的先補同一天的新批次；其餘由新到舊（重填一次時，以新的為準）
    for p in sorted(reversed(mine), key=lambda p: p["status"] != "MATCHED"):
        found = _backfill_lots(p, lots)
        free = [x for x in found if x.trade_id not in linked]
        if not free:
            continue
        if p["status"] == "MATCHED":
            hit = [x for x in free if x.buy_date.isoformat() == p["matched_date"]]
        else:
            last = max(x.buy_date for x in free)
            recorded = pm.plan_date(p["created_at"], p["market"])
            # 較早的買進：成交紀錄要涵蓋到填寫日，否則真正那筆可能還沒匯入
            if last != recorded and covered.get(p["market"], date.min) < recorded:
                continue
            # 更近的買進已配給另一筆補填：可能是同一筆重填，不往更早的日子猜
            if any(x.buy_date > last and linked.get(x.trade_id) in ids for x in found):
                continue
            hit = [x for x in free if x.buy_date == last]
        if hit:
            _link_entry(conn, p, hit, out)
            linked |= {x.trade_id: p["id"] for x in hit}
            used |= {x.trade_id for x in hit}
    return used


def _split_ratios(conn: sqlite3.Connection, fill_id: int, plan: sqlite3.Row) -> list[float]:
    """停損要跟著調整的分割。補填時已經分割完的不算：使用者填的就是分割後的價格。"""
    since = (
        pm.plan_date(plan["created_at"], plan["market"]).isoformat() if _is_backfill(plan) else ""
    )
    return [
        float(r["price_after"]) / float(r["price_before"])
        for r in conn.execute(
            "SELECT price_before, price_after FROM import_split_lots WHERE fill_id = ?"
            " AND price_before > 0 AND split_key >= ? ORDER BY id",  # split_key 開頭是分割日期
            (fill_id, since),
        )
    ]


def _link_entry(
    conn: sqlite3.Connection, plan: sqlite3.Row, lots: list[_Lot], out: PlanMatches
) -> None:
    day = lots[0].buy_date.isoformat()
    head = f"#{plan['id']} {plan['symbol']} {day} 買進"
    label = pm.SETUPS[plan["setup"]][0]
    notes: list[str] = []
    timings: set[str] = set()
    backfill = _is_backfill(plan)
    for lot in lots:
        timing = (
            pm.AFTER
            if backfill
            else pm.timing_of(plan["created_at"], lot.buy_at, lot.source, plan["market"])
        )
        timings.add(timing)
        applied = note = None
        current = conn.execute(
            "SELECT planned_stop FROM trades WHERE id = ?", (lot.trade_id,)
        ).fetchone()["planned_stop"]
        stop = pm.adjusted_stop(float(plan["stop"]), _split_ratios(conn, lot.fill_id, plan))
        if timing == pm.AFTER and not backfill:
            note = "買進後才填，停損沒有寫入"
        elif current:
            note = "交易已有停損，保留原值"
        elif stop >= lot.price:
            note = f"停損 {stop:g} 不低於買價 {lot.price:g}，沒有寫入"
        else:
            applied = stop
            note = BACKFILL_NOTE if backfill else None
            conn.execute(
                f"UPDATE trades SET planned_stop = ?, updated_at = {_NOW_Z} WHERE id = ?",
                (stop, lot.trade_id),
            )
        if plan["setup"] != "OTHER" and not db.trade_tags(conn, lot.trade_id):
            db._add_trade_tag(conn, lot.trade_id, label, "STRATEGY")
        conn.execute(
            "INSERT INTO trade_plan_links (plan_id, trade_id, timing, applied_stop, note)"
            " VALUES (?, ?, ?, ?, ?)",
            (plan["id"], lot.trade_id, timing, applied, note),
        )
        if note and note != BACKFILL_NOTE and note not in notes:
            notes.append(note)
    _set_matched(conn, plan, day)
    marks = BACKFILL_LABEL if backfill else "、".join(pm.TIMING_LABELS[t] for t in sorted(timings))
    out.entries.append(f"{head} {len(lots)} 筆（{marks}）")
    out.warnings += [f"{head}：{n}" for n in notes]


def _set_matched(conn: sqlite3.Connection, plan: sqlite3.Row, day: str) -> None:
    conn.execute(
        "UPDATE trade_plans SET status = 'MATCHED', matched_date = ? WHERE id = ?",
        (day, plan["id"]),
    )


def _follow_splits(conn: sqlite3.Connection) -> None:
    """配對之後才分割的：停損跟著調整；使用者自己改過停損的不動。"""
    for r in conn.execute(
        "SELECT l.id AS link_id, l.trade_id, l.applied_stop, t.planned_stop, p.*,"
        " (SELECT f.id FROM fills f WHERE f.trade_id = t.id AND f.side = 'BUY'"
        "  ORDER BY f.executed_at, f.id LIMIT 1) AS fill_id"
        " FROM trade_plan_links l JOIN trade_plans p ON p.id = l.plan_id"
        " JOIN trades t ON t.id = l.trade_id"
        " WHERE p.kind = 'ENTRY' AND l.applied_stop IS NOT NULL"
    ).fetchall():
        if r["fill_id"] is None or r["planned_stop"] != r["applied_stop"]:
            continue
        stop = pm.adjusted_stop(float(r["stop"]), _split_ratios(conn, r["fill_id"], r))
        if stop != r["applied_stop"]:
            conn.execute(
                f"UPDATE trades SET planned_stop = ?, updated_at = {_NOW_Z} WHERE id = ?",
                (stop, r["trade_id"]),
            )
            conn.execute(
                "UPDATE trade_plan_links SET applied_stop = ? WHERE id = ?", (stop, r["link_id"])
            )


def _exit_candidates(plan: sqlite3.Row, lots: list[_Lot], linked: dict[int, int]) -> list[_Lot]:
    day = pm.plan_date(plan["created_at"], plan["market"])
    return [
        x
        for x in lots
        if x.sell_date is not None
        and x.trade_id not in linked
        and _same_stock(plan, x)
        and pm.in_exit_window(day, x.sell_date)
    ]


def _event_day(plan: sqlite3.Row, lot: _Lot) -> date:
    return lot.buy_date if plan["kind"] == "ENTRY" else lot.sell_date


def _candidates(plan: sqlite3.Row, lots: list[_Lot], linked: dict[int, int]) -> list[_Lot]:
    """可以讓使用者點選的成交；linked 是同一類計畫已連到的交易。"""
    if plan["kind"] == "EXIT":
        return _exit_candidates(plan, lots, linked)
    return [x for x in _backfill_lots(plan, lots) if x.trade_id not in linked]


def _match_exits(
    conn: sqlite3.Connection,
    plans: list[sqlite3.Row],
    lots: list[_Lot],
    covered: dict[str, date],
    out: PlanMatches,
) -> None:
    linked = _linked(conn, "EXIT")
    for p in plans:
        found = _exit_candidates(p, lots, linked)
        # 確定「填寫之後才賣」的不算這筆紀錄說的賣出
        sold = [
            x
            for x in found
            if pm.timing_of(p["created_at"], x.sell_at, x.source, p["market"]) != pm.BEFORE
        ]
        day = pm.plan_date(p["created_at"], p["market"])
        if p["status"] == "MATCHED":
            hit = [x for x in sold if x.sell_date.isoformat() == p["matched_date"]]
        else:
            hit = [x for x in sold if x.sell_date == day]
            if (
                not hit
                and len({x.sell_date for x in found}) == 1
                and covered.get(p["market"], date.min) >= day
            ):
                hit = found
        if hit:
            _link_exit(conn, p, hit, out)
            linked |= {x.trade_id: p["id"] for x in hit}


def _link_exit(
    conn: sqlite3.Connection, plan: sqlite3.Row, lots: list[_Lot], out: PlanMatches
) -> None:
    day = lots[0].sell_date.isoformat()
    kept = False
    for lot in lots:
        t = conn.execute(
            "SELECT exit_reason, followed_plan FROM trades WHERE id = ?", (lot.trade_id,)
        ).fetchone()
        keep = any(t[c] and t[c] != plan[c] for c in ("exit_reason", "followed_plan"))
        kept |= keep
        conn.execute(
            "UPDATE trades SET exit_reason = COALESCE(NULLIF(exit_reason, ''), ?),"
            f" followed_plan = COALESCE(followed_plan, ?), updated_at = {_NOW_Z} WHERE id = ?",
            (plan["exit_reason"], plan["followed_plan"], lot.trade_id),
        )
        conn.execute(
            "INSERT INTO trade_plan_links (plan_id, trade_id, timing, note) VALUES (?, ?, ?, ?)",
            (
                plan["id"],
                lot.trade_id,
                pm.timing_of(plan["created_at"], lot.sell_at, lot.source, plan["market"]),
                "交易已有檢討內容，保留原值" if keep else None,
            ),
        )
    _set_matched(conn, plan, day)
    head = f"#{plan['id']} {plan['symbol']} {day} 賣出"
    out.exits.append(f"{head} {len(lots)} 筆")
    if kept:
        out.warnings.append(f"{head}：交易已有檢討內容，保留原值")


# ---------------------------------------------------------------- 列出
def list_plans(
    conn: sqlite3.Connection, *, now: datetime | None = None, recent: int = 10
) -> list[dict[str, Any]]:
    """全部待配對＋最近 recent 筆已配對（新到舊）。唯讀；還沒升級的資料庫回空清單。"""
    if not has_tables(conn):
        return []
    now = now or datetime.now(UTC)
    rows = conn.execute(
        "SELECT * FROM trade_plans WHERE status = 'PENDING' OR id IN (SELECT id FROM trade_plans"
        " WHERE status = 'MATCHED' ORDER BY created_at DESC, id DESC LIMIT ?)"
        " ORDER BY created_at DESC, id DESC",
        (recent,),
    ).fetchall()

    def selectable(r: sqlite3.Row) -> bool:
        return r["status"] == "PENDING" and (
            r["kind"] == "EXIT" or (_is_backfill(r) and r["direction"] == "LONG")
        )

    need_lots = any(selectable(r) for r in rows)
    lots = _load_lots(conn) if need_lots else []
    linked = {k: _linked(conn, k) if need_lots else {} for k in ("ENTRY", "EXIT")}
    out = []
    for r in rows:
        days: dict[str, float] = {}
        used = False  # 補填：這幾天的買進都已配到別的計畫
        if selectable(r):
            for x in _candidates(r, lots, linked[r["kind"]]):
                key = _event_day(r, x).isoformat()
                days[key] = days.get(key, 0.0) + x.quantity
            used = r["kind"] == "ENTRY" and not days and bool(_backfill_lots(r, lots))
        created = from_utc_iso(r["created_at"]).astimezone(ZoneInfo(TAIPEI))
        links = conn.execute(
            "SELECT timing, note FROM trade_plan_links WHERE plan_id = ? ORDER BY id", (r["id"],)
        ).fetchall()
        out.append(
            {
                "id": r["id"],
                "kind": r["kind"],
                "created": f"{created:%Y-%m-%d %H:%M}",  # 台北時間
                "symbol": r["symbol"],
                "market": r["market"],
                "setup": pm.SETUPS[r["setup"]][0] if r["setup"] in pm.SETUPS else None,
                "direction": r["direction"],
                "stop": r["stop"],
                "backfill": _is_backfill(r),
                "exit_reason": EXIT_REASONS.get(r["exit_reason"]),
                "followed_plan": FOLLOWED_PLAN.get(r["followed_plan"]),
                "status": r["status"],
                "matched_date": r["matched_date"],
                "trades": len(links),
                "state": _state_text(conn, r, links, days, used, now),
                "candidates": [{"date": d, "quantity": q} for d, q in sorted(days.items())],
            }
        )
    return out


def _state_text(
    conn: sqlite3.Connection,
    r: sqlite3.Row,
    links: list[sqlite3.Row],
    days: dict[str, float],
    used: bool,
    now: datetime,
) -> str:
    entry = r["kind"] == "ENTRY"
    if r["status"] == "MATCHED":
        text = f"已配到 {r['matched_date']} 的{'買進' if entry else '賣出'}（{len(links)} 筆）"
        notes = {x["note"] for x in links if x["note"]}
        extra = []
        if _is_backfill(r):
            extra = [BACKFILL_NOTE]
        elif entry:
            extra = [pm.TIMING_LABELS[t] for t in sorted({x["timing"] for x in links})]
        extra += sorted(notes - {BACKFILL_NOTE})
        return "；".join([text, *extra])
    if r["direction"] == "SHORT":
        return "放空計畫目前只留紀錄，不會自動配對"
    if not entry:
        if days:
            return "找到可能的賣出，請點選是哪一天" if len(days) > 1 else "找到一天的賣出，請確認"
        return "等對帳單匯入賣出"
    if _is_backfill(r):
        if days:
            return "找到可能的買進，請點選是哪一天；都不是就等對帳單匯入"
        if used:
            return "這幾天的買進已配到別的計畫，這筆沒用到可以取消"
        last = pm.plan_date(r["created_at"], r["market"])
        first = last - timedelta(days=pm.BACKFILL_DAYS)
        return f"補填：等對帳單匯入買進（{first:%m/%d}～{last:%m/%d} 買的才算）"
    newer = conn.execute(
        "SELECT 1 FROM trade_plans WHERE kind = 'ENTRY' AND status = 'MATCHED' AND symbol = ?"
        " AND market = ? AND direction = 'LONG' AND (created_at, id) > (?, ?)",
        (r["symbol"], r["market"], r["created_at"], r["id"]),
    ).fetchone()
    if newer:
        return "買進已配到較新的計畫，這筆沒用到可以取消"
    last = pm.plan_date(r["created_at"], r["market"]) + timedelta(days=pm.ENTRY_WINDOW_DAYS)
    if local_date(to_utc_iso(now), pm.PLAN_TZ[r["market"]]) > last:
        return "超過 7 天沒買到，或對帳單還沒匯入"
    return f"等對帳單匯入買進（{last:%m/%d} 前買的都算）"


def summary_lines(m: PlanMatches | None) -> list[str]:
    """對帳單匯入摘要（IBKR、元大共用）；這次沒配到就不印。"""
    if m is None or not (m.entries or m.exits or m.warnings):
        return []
    lines = [f"交易計畫配對：買進 {len(m.entries)}、賣出 {len(m.exits)}"]
    lines += [f"   {x}" for x in (*m.entries, *m.exits)]
    lines += [f"   ⚠ {w}" for w in m.warnings]
    return lines
