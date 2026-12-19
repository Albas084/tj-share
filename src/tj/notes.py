"""市場想法筆記（market_notes）：沒買賣也能記下對大盤／板塊／個股的看法，之後回頭對照。

- add_note／list_notes／set_review／delete_note：資料庫讀寫。
- with_outcome：每則加上「記錄當時價 → 最新收盤」的漲跌，以及看法是否被走勢支持（只描述過去）。
只描述歷史，不提供投資建議。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

SCOPES = ("大盤", "板塊", "個股")
VIEWS = ("看多", "看空", "中性", "觀察")
MARKETS = ("TW", "TWO", "US")
FLAT_BAND = 0.03  # 中性看法：漲跌在 ±3% 內算「符合」


@dataclass(frozen=True)
class NoteInput:
    note_date: date
    scope: str
    subject: str
    view: str
    body: str
    market: str | None = None
    price_at_note: float | None = None
    review_on: date | None = None


def _validate(n: NoteInput) -> None:
    if n.scope not in SCOPES:
        raise ValueError(f"類型只能是 {SCOPES}")
    if n.view not in VIEWS:
        raise ValueError(f"看法只能是 {VIEWS}")
    if n.market is not None and n.market not in MARKETS:
        raise ValueError(f"市場只能是 {MARKETS} 或空白")
    if not n.subject.strip():
        raise ValueError("請填標的或板塊名稱")
    if not n.body.strip():
        raise ValueError("請填想法內容")
    if n.price_at_note is not None and n.price_at_note <= 0:
        raise ValueError("價格要大於 0（不知道就留空）")
    if n.review_on is not None and n.review_on < n.note_date:
        raise ValueError("回頭檢查日不能早於記錄日")


def add_note(conn: sqlite3.Connection, n: NoteInput) -> int:
    _validate(n)
    subject = n.subject.strip()
    if n.market:
        subject = subject.upper()
    with conn:
        cur = conn.execute(
            "INSERT INTO market_notes (note_date, scope, subject, market, view, price_at_note,"
            " body, review_on) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                n.note_date.isoformat(),
                n.scope,
                subject,
                n.market,
                n.view,
                n.price_at_note,
                n.body.strip(),
                n.review_on.isoformat() if n.review_on else None,
            ),
        )
    return int(cur.lastrowid)


def list_notes(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """新到舊。"""
    out = []
    for r in conn.execute("SELECT * FROM market_notes ORDER BY note_date DESC, id DESC"):
        d = dict(r)
        d["note_date"] = date.fromisoformat(d["note_date"])
        d["review_on"] = date.fromisoformat(d["review_on"]) if d["review_on"] else None
        out.append(d)
    return out


def due_count(conn: sqlite3.Connection, today: date) -> int:
    """到了回頭檢查日、還沒寫檢討的筆數（首頁提醒用）。"""
    row = conn.execute(
        "SELECT COUNT(*) FROM market_notes WHERE review_on IS NOT NULL AND review_on <= ?"
        " AND reviewed_at IS NULL",
        (today.isoformat(),),
    ).fetchone()
    return int(row[0])


def due_notes(
    conn: sqlite3.Connection,
    today: date,
    last_close: Mapping[tuple[str, str], tuple[date, float]],
) -> list[dict[str, Any]]:
    """review_on <= today 且 review 空白的筆記（該看日舊到新），加上 with_outcome 的現價與漲跌。"""
    rows = [
        n
        for n in list_notes(conn)
        if n["review_on"] and n["review_on"] <= today and not (n.get("review") or "").strip()
    ]
    rows.sort(key=lambda n: (n["review_on"], n["id"]))
    return with_outcome(rows, last_close, today)


def set_review(conn: sqlite3.Connection, note_id: int, review: str) -> None:
    text = review.strip()
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if text else None
    with conn:
        cur = conn.execute(
            "UPDATE market_notes SET review = ?, reviewed_at = ? WHERE id = ?",
            (text or None, now, note_id),
        )
    if cur.rowcount == 0:
        raise ValueError(f"找不到筆記 #{note_id}")


def delete_note(conn: sqlite3.Connection, note_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM market_notes WHERE id = ?", (note_id,))


def close_on(
    prices: Mapping[tuple[str, str], Mapping[date, Any]], symbol: str, market: str, d: date
) -> float | None:
    """d 當天或之前最近一個交易日的收盤（prices 的值可以是 PriceBar 或數字）。"""
    bars = prices.get((symbol, market))
    if not bars:
        return None
    days = [x for x in bars if x <= d]
    if not days:
        return None
    b = bars[max(days)]
    return float(getattr(b, "close", b))


def verdict(view: str, change: float | None) -> str:
    """看法 vs 之後走勢（只描述過去）：'符合'｜'不符'｜'—'。"""
    if change is None or view == "觀察":
        return "—"
    if view == "看多":
        return "符合" if change > 0 else "不符"
    if view == "看空":
        return "符合" if change < 0 else "不符"
    return "符合" if abs(change) <= FLAT_BAND else "不符"


def with_outcome(
    notes: Iterable[Mapping[str, Any]],
    last_close: Mapping[tuple[str, str], tuple[date, float]],
    today: date,
) -> list[dict[str, Any]]:
    """每則加上 now_price、now_date、change（小數）、verdict、due（到了回頭檢查日、還沒檢討）。"""
    out = []
    for n in notes:
        d = dict(n)
        now = last_close.get((d["subject"], d["market"])) if d.get("market") else None
        base = d.get("price_at_note")
        d["now_date"], d["now_price"] = now if now else (None, None)
        d["change"] = d["now_price"] / base - 1.0 if now and base else None
        d["verdict"] = verdict(d["view"], d["change"])
        d["due"] = bool(d.get("review_on") and d["review_on"] <= today and not d.get("reviewed_at"))
        out.append(d)
    return out


def hit_rate(rows: Iterable[Mapping[str, Any]]) -> tuple[int, int]:
    """(符合筆數, 可判斷筆數)。"""
    judged = [r for r in rows if r.get("verdict") in ("符合", "不符")]
    return sum(r["verdict"] == "符合" for r in judged), len(judged)
