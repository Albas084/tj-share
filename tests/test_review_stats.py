"""賣出檢討統計（tj.core.review_stats、tj.review_data、scripts/review_stats.py）＋
市場想法到期（notes.due_notes、scripts/notes_due.py）＋頁面 AppTest。合成資料，不連網。"""

from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from streamlit.testing.v1 import AppTest

from tj import db, notes, prices, review_data
from tj.core import review_stats as rs

ROOT = Path(__file__).parents[1]


def _script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    db.init_db(c)
    yield c
    c.close()


def _exe(eid, day, sym, side, price):
    return SimpleNamespace(
        external_id=eid,
        executed_at=f"{day}T05:30:00Z",
        local_time=f"{day} 13:30:00",
        symbol=sym,
        currency="TWD",
        side=side,
        quantity=1000,
        price=price,
        comm_fee=0.0,
        proceeds=None,
        basis=None,
        realized_pnl=None,
        code="O",
        market="TW",
    )


def round_trip(conn, sym, buy, sell=None, account="元大-測試"):
    """買 1000 股（可再賣出），回傳 trade_id。"""
    exes = [_exe(f"{sym}-b", "2026-12-01", sym, "BUY", buy)]
    if sell is not None:
        exes.append(_exe(f"{sym}-s", "2026-12-10", sym, "SELL", sell))
    db.import_broker_records(
        conn,
        account=account,
        source="yuanta",
        executions=exes,
        market="TW",
        exchange_tz="Asia/Taipei",
    )
    return conn.execute(
        "SELECT t.id FROM trades t JOIN instruments i ON i.id = t.instrument_id WHERE i.symbol = ?",
        (sym,),
    ).fetchone()[0]


def exit_plan(conn, followed, reason, trade_id=None, status="MATCHED"):
    with conn:
        cur = conn.execute(
            "INSERT INTO trade_plans (kind, created_at, symbol, market, exit_reason,"
            " followed_plan, status) VALUES ('EXIT', '2026-12-10T08:00:00Z', 'X', 'TW', ?, ?, ?)",
            (reason, followed, status),
        )
        if trade_id is not None:
            conn.execute(
                "INSERT INTO trade_plan_links (plan_id, trade_id, timing) VALUES (?, ?, 'AFTER')",
                (cur.lastrowid, trade_id),
            )
    return cur.lastrowid


# ---------- 純計算 ----------


@pytest.mark.parametrize(
    ("reason", "group"),
    [
        ("STOP", "停損"),
        ("TARGET", "停利"),
        ("OTHER", "其他"),
        (None, rs.NO_REASON),
        ("  ", rs.NO_REASON),
        ("跌破季線先出", "停損"),
        ("財報不如預期", "消息／財報"),
        ("想去買別檔所以先賣掉看看", "想去買別檔所以先賣掉"),  # 沒命中 → 前 10 字
    ],
)
def test_reason_group(reason, group):
    assert rs.reason_group(reason) == group


def test_followed_and_reason_stats():
    rows = [
        rs.ExitRow("YES", "STOP", -0.05),
        rs.ExitRow("YES", "TARGET", 0.15),
        rs.ExitRow("NO", "STOP", -0.10),
        rs.ExitRow("PARTIAL", "STOP", None),  # 沒平倉：只算筆數
        rs.ExitRow("YES", "EMOTION", None),
    ]
    s = rs.summarize(rows)
    assert s["total"] == 5 and s["enough"]
    f = {b["label"]: b for b in s["followed"]}
    assert list(f) == ["有照計畫", "部分照計畫", "沒照計畫"]  # 沒填 0 筆就不列
    assert (f["有照計畫"]["count"], f["有照計畫"]["with_pnl"]) == (3, 2)
    assert f["有照計畫"]["avg_pct"] == pytest.approx(0.05)
    assert f["部分照計畫"]["avg_pct"] is None
    assert s["reasons"][0]["label"] == "停損" and s["reasons"][0]["count"] == 3
    assert s["reasons"][0]["avg_pct"] == pytest.approx(-0.075)
    assert s["tag_total"] == 0
    text = rs.render(s)
    assert "有照計畫：3 筆（有損益 2），平均 +5.00%" in text and "標籤" not in text


def test_too_few_and_missing_followed():
    s = rs.summarize([rs.ExitRow(None, "STOP", 0.1)] * 4, [("回檔", "STRATEGY", 0.1)])
    assert not s["enough"]
    text = rs.render(s)
    assert rs.TOO_FEW in text and "有沒有照計畫" not in text
    assert "標籤（1 個交易×標籤）" in text
    assert any(b["label"] == "沒填" for b in s["followed"])


# ---------- 資料庫 ----------


def test_collect_from_db(conn):
    a = round_trip(conn, "2330", 100, 110)
    b = round_trip(conn, "2317", 100, 90)
    c = round_trip(conn, "2454", 100)  # 未平倉
    exit_plan(conn, "YES", "TARGET", a)
    exit_plan(conn, "NO", "STOP", b)
    exit_plan(conn, "PARTIAL", "STOP", c)
    exit_plan(conn, "YES", "STOP", status="PENDING")  # 還沒配到
    exit_plan(conn, "NO", "EMOTION", status="CANCELLED")  # 取消不算
    with conn:
        conn.execute("INSERT INTO tags (name, kind) VALUES ('回檔', 'STRATEGY')")
        conn.execute("INSERT INTO trade_tags (trade_id, tag_id) VALUES (?, 1), (?, 1)", (a, c))
    exits, tags = review_data.collect(conn)
    assert len(exits) == 4
    by = {(e.followed, e.reason): e.pct for e in exits}
    assert by[("YES", "TARGET")] == pytest.approx(0.10, abs=0.005)  # 合成資料費用 0
    assert by[("NO", "STOP")] == pytest.approx(-0.10, abs=0.005)
    assert by[("PARTIAL", "STOP")] is None and by[("YES", "STOP")] is None
    assert len(tags) == 2 and tags[0][0] == "回檔"
    assert sorted(t[2] is None for t in tags) == [False, True]
    # 帳戶篩選：沒配到交易的不算
    rows = [r for r in db.list_trades(conn) if r["trade_id"] in (a, b)]
    exits2, tags2 = review_data.collect(conn, rows, only_linked=True)
    assert len(exits2) == 2 and len(tags2) == 1


def test_collect_old_db_without_plans(tmp_path):
    import sqlite3

    c = sqlite3.connect(tmp_path / "old.db")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT, kind TEXT)")
    c.execute("CREATE TABLE trade_tags (trade_id INTEGER, tag_id INTEGER)")
    assert review_data.collect(c, []) == ([], [])
    c.close()


# ---------- 市場想法到期 ----------


def _price(conn, sym, market, d, close):
    with conn:
        conn.execute(
            "INSERT INTO daily_prices (symbol, market, date, close, currency) VALUES (?,?,?,?,?)",
            (sym, market, d.isoformat(), close, "USD" if market == "US" else "TWD"),
        )


def _add(conn, subject, review_on, price=None, market="US", view="看多"):
    return notes.add_note(
        conn,
        notes.NoteInput(
            note_date=date(2026, 11, 2),
            scope="個股",
            subject=subject,
            view=view,
            body="營收成長，想看三個月後" * 3,
            market=market,
            price_at_note=price,
            review_on=review_on,
        ),
    )


def test_due_notes(conn):
    _price(conn, "AAA", "US", date(2026, 12, 15), 110.0)
    _add(conn, "AAA", date(2026, 12, 1), price=100.0)
    _add(conn, "BBB", date(2026, 11, 20), price=50.0)  # 沒有現價
    _add(conn, "CCC", date(2026, 12, 31))  # 還沒到
    _add(conn, "DDD", None)  # 沒設該看日
    done = _add(conn, "EEE", date(2026, 11, 10))
    notes.set_review(conn, done, "看錯了")
    out = notes.due_notes(conn, date(2026, 12, 18), prices.latest_closes(conn))
    assert [n["subject"] for n in out] == ["BBB", "AAA"]  # 該看日舊到新
    assert out[1]["change"] == pytest.approx(0.10) and out[0]["change"] is None


# ---------- 頁面 ----------


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    c = db.connect(tmp_path / "journal.db")
    db.init_db(c)
    yield c
    c.close()


def test_review_page_section(env):
    t = round_trip(env, "2330", 100, 110)
    exit_plan(env, "YES", "TARGET", t)
    page = str(ROOT / "app" / "pages" / "1_交易檢討.py")
    at = AppTest.from_file(page, default_timeout=60)
    at.run()
    assert not at.exception
    assert "賣出檢討統計" in [h.value for h in at.subheader]
    assert any(rs.TOO_FEW in i.value for i in at.info)
    for _ in range(4):
        exit_plan(env, "NO", "STOP", t)
    at.run()
    assert not at.exception
    assert not any(rs.TOO_FEW in i.value for i in at.info)
    labels = set()
    for df in at.dataframe:
        if "類別" in df.value.columns:
            labels |= set(df.value["類別"])
    assert {"有照計畫", "沒照計畫", "停損", "停利"} <= labels


def test_home_shows_due_notes(env):
    _price(env, "AAA", "US", date(2026, 12, 15), 110.0)
    _add(env, "AAA", date(2026, 12, 1), price=100.0)
    at = AppTest.from_file(str(ROOT / "app" / "Home.py"), default_timeout=60)
    at.run()
    assert not at.exception
    assert any(e.label.startswith("⏰ 到期的市場想法（1）") for e in at.expander)
    df = next(d.value for d in at.dataframe if "主題" in d.value.columns)
    assert list(df["主題"]) == ["AAA"] and df["漲跌%"].iloc[0] == pytest.approx(10.0)
