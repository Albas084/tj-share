"""交易計畫短表單：填計畫 → 匯入 → 自動配對。全部用合成資料。"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from tj import db, trade_plans
from tj.core import plan_match as pm
from tj.importers import ibkr
from tj.timeutil import to_utc_iso

NY = "America/New_York"


def at(text: str) -> datetime:
    """'2026-03-02 15:00'（UTC）。"""
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=UTC)


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    db.init_db(c)
    yield c
    c.close()


def ex(eid, when, side, qty, price, sym="NVDA", code="O") -> ibkr.Execution:
    """IBKR 成交；when 是 UTC 'YYYY-MM-DD HH:MM'（測試日期都在冬令，紐約＝UTC−5）。"""
    utc = at(when)
    return ibkr.Execution(
        external_id=eid,
        executed_at=to_utc_iso(utc),
        local_time=f"{utc.astimezone(pm.ZoneInfo(NY)):%Y-%m-%d %H:%M:%S}",
        symbol=sym,
        currency="USD",
        side=side,
        quantity=qty,
        price=price,
        comm_fee=0.0,
        proceeds=None,
        basis=None,
        realized_pnl=None,
        code=code,
        line_no=0,
    )


def load(conn, *execs, **kw):
    return db.import_broker_records(
        conn, account="IBKR-測試", source="ibkr", executions=list(execs), **kw
    )


def load_tw(conn, eid, day, side, qty, price, sym="2330", market="TW"):
    e = SimpleNamespace(
        external_id=eid,
        executed_at=f"{day}T05:30:00Z",  # 元大固定記 13:30
        local_time=f"{day} 13:30:00",
        symbol=sym,
        currency="TWD",
        side=side,
        quantity=qty,
        price=price,
        comm_fee=0.0,
        proceeds=None,
        basis=None,
        realized_pnl=None,
        code="O",
        market=market,
    )
    return db.import_broker_records(
        conn,
        account="元大-測試",
        source="yuanta",
        executions=[e],
        market="TW",
        exchange_tz="Asia/Taipei",
    )


def plan(conn, when, sym="NVDA", setup="PULLBACK", stop=90):
    return trade_plans.add_entry(conn, symbol=sym, setup=setup, stop=stop, now=at(when))[0]


def sold(conn, when, sym="NVDA", reason="STOP", followed="YES"):
    return trade_plans.add_exit(
        conn, symbol=sym, exit_reason=reason, followed_plan=followed, now=at(when)
    )[0]


def stops(conn):
    return [r[0] for r in conn.execute("SELECT planned_stop FROM trades ORDER BY id")]


def status(conn, pid):
    return conn.execute("SELECT status FROM trade_plans WHERE id = ?", (pid,)).fetchone()[0]


def timings(conn, pid):
    return [
        r[0]
        for r in conn.execute(
            "SELECT timing FROM trade_plan_links WHERE plan_id = ? ORDER BY id", (pid,)
        )
    ]


# ------------------------------------------------------------------ 純計算
@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("2330", ("2330", "TW")),
        ("２３３０", ("2330", "TW")),
        ("00631l", ("00631L", "TW")),
        ("2330.TW", ("2330", "TW")),
        (" nvda ", ("NVDA", "US")),
        ("brk.b", ("BRK B", "US")),
        ("BRK-B", ("BRK B", "US")),
    ],
)
def test_parse_symbol(text, want):
    assert pm.parse_symbol(text) == want


@pytest.mark.parametrize("text", ["", "台積電", "12", "NVDA;rm", "$(id)", "ABCDEFGH"])
def test_parse_symbol_rejects(text):
    with pytest.raises(ValueError):
        pm.parse_symbol(text)


@pytest.mark.parametrize(
    ("created", "executed", "source", "market", "want"),
    [
        ("2026-03-02T14:59:00Z", "2026-03-02T15:00:00Z", "ibkr", "US", "BEFORE"),
        ("2026-03-02T15:01:00Z", "2026-03-02T15:00:00Z", "ibkr", "US", "AFTER"),
        ("2026-03-02T00:59:00Z", "2026-03-02T05:30:00Z", "yuanta", "TW", "BEFORE"),  # 08:59
        ("2026-03-02T01:00:00Z", "2026-03-02T05:30:00Z", "yuanta", "TW", "UNSURE"),  # 09:00
        ("2026-03-02T06:30:00Z", "2026-03-02T05:30:00Z", "yuanta", "TW", "AFTER"),  # 14:30
        ("2026-03-01T12:00:00Z", "2026-03-02T05:30:00Z", "yuanta", "TW", "BEFORE"),
        ("2026-03-03T00:00:00Z", "2026-03-02T05:30:00Z", "yuanta", "TW", "AFTER"),
        ("2026-03-02T08:59:00Z", "2026-03-02T15:00:00Z", "manual", "US", "BEFORE"),  # 03:59
        ("2026-03-02T15:00:00Z", "2026-03-02T16:00:00Z", "manual", "US", "UNSURE"),
        ("2026-03-03T01:00:00Z", "2026-03-02T16:00:00Z", "manual", "US", "AFTER"),  # 20:00
    ],
)
def test_timing(created, executed, source, market, want):
    assert pm.timing_of(created, executed, source, market) == want


# ------------------------------------------------------------------ 端對端
def test_end_to_end_r(conn):
    p = plan(conn, "2026-03-02 14:00", stop=90)
    out = load(conn, ex("b1", "2026-03-02 15:00", "BUY", 10, 100))
    assert len(out.plans.entries) == 1 and not out.plans.warnings
    assert status(conn, p) == "MATCHED" and timings(conn, p) == ["BEFORE"]
    load(conn, ex("s1", "2026-03-05 15:00", "SELL", 10, 130, code="C"))
    x = sold(conn, "2026-03-05 15:30", reason="TARGET")
    assert status(conn, x) == "MATCHED"
    row = db.list_trades(conn)[0]
    assert row["r_multiple"] == pytest.approx(3.0)  # 賺 300 ÷ 風險 (100−90)×10
    assert (row["exit_reason"], row["followed_plan"]) == ("TARGET", "YES")
    assert db.trade_tags(conn, row["trade_id"]) == ["回檔買進"]


def test_exit_filled_before_import(conn):
    """先填賣出、之後才匯入對帳單也要配得到。"""
    x = sold(conn, "2026-03-05 15:30")
    assert status(conn, x) == "PENDING"
    out = load(
        conn,
        ex("b1", "2026-03-02 15:00", "BUY", 10, 100),
        ex("s1", "2026-03-05 15:00", "SELL", 10, 95, code="C"),
    )
    assert len(out.plans.exits) == 1 and status(conn, x) == "MATCHED"


def test_reimport_does_not_rematch_or_refill(conn):
    plan(conn, "2026-03-02 14:00")
    e = ex("b1", "2026-03-02 15:00", "BUY", 10, 100)
    load(conn, e)
    conn.execute("UPDATE trades SET planned_stop = NULL")  # 使用者自己清空
    conn.commit()
    out = load(conn, e)
    assert out.plans.entries == [] and stops(conn) == [None]
    assert conn.execute("SELECT COUNT(*) FROM trade_plan_links").fetchone()[0] == 1


def test_existing_values_are_kept(conn):
    load(conn, ex("b1", "2026-03-02 15:00", "BUY", 10, 100))
    tid = conn.execute("SELECT id FROM trades").fetchone()[0]
    db.update_trade_review(conn, tid, planned_stop=80, strategy_tags=["自訂"])
    p = plan(conn, "2026-03-02 14:00", stop=90)
    assert status(conn, p) == "MATCHED"
    assert stops(conn) == [80] and db.trade_tags(conn, tid) == ["自訂"]
    load(conn, ex("s1", "2026-03-03 15:00", "SELL", 10, 95, code="C"))
    conn.execute("UPDATE trades SET exit_reason = 'TIME', followed_plan = 'NO'")
    conn.commit()
    assert status(conn, sold(conn, "2026-03-03 16:00")) == "MATCHED"
    row = conn.execute("SELECT exit_reason, followed_plan FROM trades").fetchone()
    assert tuple(row) == ("TIME", "NO")


def test_window_is_seven_days(conn):
    a = plan(conn, "2026-03-02 14:00", sym="AAA")
    b = plan(conn, "2026-03-02 14:00", sym="BBB")
    load(
        conn,
        ex("a", "2026-03-09 15:00", "BUY", 1, 100, sym="AAA"),
        ex("b", "2026-03-10 15:00", "BUY", 1, 100, sym="BBB"),
    )
    assert (status(conn, a), status(conn, b)) == ("MATCHED", "PENDING")
    late = trade_plans.list_plans(conn, now=at("2026-03-12 15:00"))
    assert "超過 7 天" in next(p for p in late if p["id"] == b)["state"]


def test_cancelled_plan_is_ignored(conn):
    p = plan(conn, "2026-03-02 14:00")
    trade_plans.cancel(conn, p)
    load(conn, ex("b1", "2026-03-02 15:00", "BUY", 10, 100))
    assert status(conn, p) == "CANCELLED" and stops(conn) == [None]
    with pytest.raises(ValueError):
        trade_plans.cancel(conn, p)


def test_matched_plan_cannot_be_cancelled(conn):
    p = plan(conn, "2026-03-02 14:00")
    load(conn, ex("b1", "2026-03-02 15:00", "BUY", 10, 100))
    with pytest.raises(ValueError):
        trade_plans.cancel(conn, p)


def test_newer_plan_wins_and_only_first_buy_day(conn):
    old = plan(conn, "2026-03-02 14:00", stop=80)
    new = plan(conn, "2026-03-03 14:00", stop=90)
    load(
        conn,
        ex("b1", "2026-03-03 15:00", "BUY", 10, 100),
        ex("b2", "2026-03-03 16:00", "BUY", 5, 101),
        ex("b3", "2026-03-04 15:00", "BUY", 5, 102),
    )
    assert (status(conn, old), status(conn, new)) == ("PENDING", "MATCHED")
    assert stops(conn) == [90, 90, None]
    state = {p["id"]: p["state"] for p in trade_plans.list_plans(conn)}
    assert "較新的計畫" in state[old]


def test_plan_filled_after_buy_never_writes_stop(conn):
    load(conn, ex("b1", "2026-03-02 15:00", "BUY", 10, 100))
    p = plan(conn, "2026-03-02 16:00")
    assert status(conn, p) == "PENDING"  # 對帳單還沒涵蓋 7 天：可能之後才買
    load(conn, ex("z", "2026-03-10 15:00", "BUY", 1, 50, sym="ZZZ"))
    assert status(conn, p) == "MATCHED" and timings(conn, p) == ["AFTER"]
    assert stops(conn) == [None, None]
    assert db.trade_tags(conn, 1) == ["回檔買進"]


def test_earlier_buy_does_not_steal_plan(conn):
    load(conn, ex("b1", "2026-03-02 15:00", "BUY", 10, 100))
    p = plan(conn, "2026-03-02 16:00")
    load(conn, ex("b2", "2026-03-03 15:00", "BUY", 10, 101))
    assert status(conn, p) == "MATCHED" and stops(conn) == [None, 90]


def test_stop_above_price_is_not_applied(conn):
    p = plan(conn, "2026-03-02 14:00", stop=100)
    out = load(conn, ex("b1", "2026-03-02 15:00", "BUY", 10, 100))
    assert status(conn, p) == "MATCHED" and stops(conn) == [None]
    assert any("不低於買價" in w for w in out.plans.warnings)


def test_partial_sell_new_lot_gets_plan(conn):
    p = plan(conn, "2026-03-02 14:00")
    load(conn, ex("b1", "2026-03-02 15:00", "BUY", 10, 100))
    load(conn, ex("s1", "2026-03-04 15:00", "SELL", 4, 120, code="C"))
    assert stops(conn) == [90, 90] and timings(conn, p) == ["BEFORE", "BEFORE"]


def test_partial_sell_after_late_plan_stays_late(conn):
    load(conn, ex("b1", "2026-03-02 15:00", "BUY", 10, 100))
    p = plan(conn, "2026-03-02 16:00")
    load(conn, ex("z", "2026-03-10 15:00", "BUY", 1, 50, sym="ZZZ"))
    load(conn, ex("s1", "2026-03-11 15:00", "SELL", 4, 120, code="C"))
    assert timings(conn, p) == ["AFTER", "AFTER"]
    assert set(stops(conn)) == {None}


def split(day="2026-03-04"):
    return db.SplitAction(
        key=f"{day}|NVDA|10:1",
        event_date=day,
        event_time=f"{day} 20:25:00",
        symbol="NVDA",
        new=10,
        old=1,
    )


def test_split_before_and_after_matching(conn):
    plan(conn, "2026-03-02 14:00")
    buy = ex("b1", "2026-03-02 15:00", "BUY", 10, 100)
    load(conn, buy)
    load(conn, buy, splits=[split()])  # 配對後才分割
    assert stops(conn) == pytest.approx([9.0])
    load(conn, buy, splits=[split()])
    assert stops(conn) == pytest.approx([9.0])


def test_split_already_applied_when_matching(conn):
    load(conn, ex("b1", "2026-03-02 15:00", "BUY", 10, 100), splits=[split()])
    plan(conn, "2026-03-02 14:00")
    assert stops(conn) == pytest.approx([9.0])


def test_split_keeps_user_edited_stop(conn):
    plan(conn, "2026-03-02 14:00")
    buy = ex("b1", "2026-03-02 15:00", "BUY", 10, 100)
    load(conn, buy)
    conn.execute("UPDATE trades SET planned_stop = 95")
    conn.commit()
    load(conn, buy, splits=[split()])
    assert stops(conn) == [95]


@pytest.mark.parametrize("sym", ["OLD", "NEW"])
def test_symbol_change(conn, sym):
    p = plan(conn, "2026-03-02 14:00", sym=sym)
    load(
        conn,
        ex("b1", "2026-03-02 15:00", "BUY", 10, 100, sym="OLD"),
        symbol_changes=[db.SymbolChange("2026-03-04", "OLD", "NEW")],
    )
    assert status(conn, p) == "MATCHED" and stops(conn) == [90]


def test_short_plan_stays_pending(conn):
    p = plan(conn, "2026-03-02 14:00", setup="SHORT_BOUNCE", stop=110)
    load(conn, ex("b1", "2026-03-02 15:00", "BUY", 10, 100))
    assert status(conn, p) == "PENDING"
    assert "放空" in trade_plans.list_plans(conn)[0]["state"]


def test_other_setup_adds_no_tag(conn):
    plan(conn, "2026-03-02 14:00", setup="OTHER")
    load(conn, ex("b1", "2026-03-02 15:00", "BUY", 10, 100))
    assert stops(conn) == [90] and db.trade_tags(conn, 1) == []


def test_option_and_possible_duplicate_are_excluded(conn):
    load(conn, ex("b1", "2026-03-02 15:00", "BUY", 10, 100))
    conn.execute("UPDATE trades SET possible_duplicate = 1")
    conn.commit()
    p = plan(conn, "2026-03-02 14:00")
    assert status(conn, p) == "PENDING"
    conn.execute("UPDATE trades SET possible_duplicate = 0")
    conn.execute("UPDATE instruments SET asset_type = 'OPTION'")
    assert trade_plans.match_plans(conn).entries == []


def test_yuanta_same_day_is_unsure_and_twse_tpex_both_match(conn):
    a = plan(conn, "2026-03-02 02:00", sym="2330", stop=900)  # 台北 10:00
    b = plan(conn, "2026-03-01 12:00", sym="6401", stop=400)
    load_tw(conn, "t1", "2026-03-02", "BUY", 1000, 1000)
    load_tw(conn, "t2", "2026-03-02", "BUY", 1000, 500, sym="6401", market="TWO")
    assert timings(conn, a) == ["UNSURE"] and timings(conn, b) == ["BEFORE"]
    assert stops(conn) == [900, 400]
    state = {p["id"]: p["state"] for p in trade_plans.list_plans(conn)}
    assert "無法確認" in state[a]


def test_deleted_trade_goes_back_to_pending_then_rematches(conn):
    p = plan(conn, "2026-03-02 14:00")
    buy = ex("b1", "2026-03-02 15:00", "BUY", 10, 100)
    load(conn, buy)
    conn.execute("DELETE FROM trades")
    conn.execute("DELETE FROM import_executions")
    conn.commit()
    trade_plans.match_plans(conn)
    assert status(conn, p) == "PENDING"
    load(conn, buy)
    assert status(conn, p) == "MATCHED" and stops(conn) == [90]


# ------------------------------------------------------------------ 已經買了，補填
def backfill(conn, when, sym="2330", setup="PULLBACK", stop=900):
    return trade_plans.add_entry(
        conn, symbol=sym, setup=setup, stop=stop, backfill=True, now=at(when)
    )


def matched_day(conn, pid):
    return conn.execute("SELECT matched_date FROM trade_plans WHERE id = ?", (pid,)).fetchone()[0]


def item(conn, pid):
    return next(p for p in trade_plans.list_plans(conn) if p["id"] == pid)


@pytest.mark.parametrize("when", ["2026-03-02 04:30", "2026-03-02 12:00"])  # 台北 12:30、20:00
@pytest.mark.parametrize("import_first", [True, False])
def test_backfill_same_day_writes_stop_and_r(conn, when, import_first):
    """台股中午買，當下或晚上補填；先匯入或後匯入都要算得出 R，並標明事後補填。"""
    if import_first:
        load_tw(conn, "t1", "2026-03-02", "BUY", 1000, 1000)
        p, m = backfill(conn, when)
    else:
        p, _ = backfill(conn, when)
        assert status(conn, p) == "PENDING"
        m = load_tw(conn, "t1", "2026-03-02", "BUY", 1000, 1000).plans
    assert status(conn, p) == "MATCHED" and timings(conn, p) == ["AFTER"]
    assert stops(conn) == [900] and db.trade_tags(conn, 1) == ["回檔買進"]
    assert m.warnings == [] and "事後補填" in m.entries[0]
    got = item(conn, p)
    assert got["backfill"] is True and got["state"].count("事後補填，不是事前停損") == 1
    load_tw(conn, "t2", "2026-03-05", "SELL", 1000, 1200)
    assert db.list_trades(conn)[0]["r_multiple"] == pytest.approx(2.0)


def test_backfill_next_day_waits_for_coverage(conn):
    p, _ = backfill(conn, "2026-03-03 12:00")
    load_tw(conn, "t1", "2026-03-02", "BUY", 1000, 1000)
    assert status(conn, p) == "PENDING" and stops(conn) == [None]  # 3/3 的成交可能還沒匯入
    assert item(conn, p)["candidates"] == [{"date": "2026-03-02", "quantity": 1000}]
    load_tw(conn, "z", "2026-03-03", "BUY", 1000, 50, sym="1101")
    assert status(conn, p) == "MATCHED" and stops(conn) == [900, None]


def test_backfill_month_end_import(conn):
    """月底一次匯入：每筆補填配到自己那次買進。"""
    a, _ = backfill(conn, "2026-03-02 12:00", stop=900)
    b, _ = backfill(conn, "2026-03-05 12:00", stop=950)
    load(conn)  # 還沒有任何成交也不會出錯
    for n, day in enumerate(["2026-03-02", "2026-03-04", "2026-03-20", "2026-03-31"]):
        load_tw(conn, f"t{n}", day, "BUY", 1000, 1000)
    assert (matched_day(conn, a), matched_day(conn, b)) == ("2026-03-02", "2026-03-04")
    assert stops(conn) == [900, 950, None, None]


def test_backfill_does_not_take_old_buy(conn):
    """先匯入的舊買進不搶；真正那筆匯入後才配。"""
    load_tw(conn, "t1", "2026-02-27", "BUY", 1000, 1000)
    p, _ = backfill(conn, "2026-03-02 12:00")
    assert status(conn, p) == "PENDING"
    load_tw(conn, "t2", "2026-03-02", "BUY", 1000, 1010)
    assert matched_day(conn, p) == "2026-03-02" and stops(conn) == [None, 900]


def test_backfill_keeps_existing_stop(conn):
    load_tw(conn, "t1", "2026-03-02", "BUY", 1000, 1000)
    db.update_trade_review(conn, 1, planned_stop=880)
    p, m = backfill(conn, "2026-03-02 12:00")
    assert status(conn, p) == "MATCHED" and stops(conn) == [880]
    assert any("已有停損" in w for w in m.warnings)
    assert "保留原值" in item(conn, p)["state"]


def test_backfill_stop_above_price_is_not_applied(conn):
    load_tw(conn, "t1", "2026-03-02", "BUY", 1000, 900)
    _, m = backfill(conn, "2026-03-02 12:00", stop=900)
    assert stops(conn) == [None] and any("不低於買價" in w for w in m.warnings)


def test_backfill_ignores_buys_after_filling_and_outside_window(conn):
    load(conn, ex("b1", "2026-03-02 16:00", "BUY", 10, 100))  # 填寫之後才買
    load(conn, ex("b2", "2026-02-22 15:00", "BUY", 10, 100))  # 8 天前
    p, _ = backfill(conn, "2026-03-02 15:30", sym="NVDA", stop=90)
    load(conn, ex("b3", "2026-03-03 15:00", "BUY", 10, 100))
    assert status(conn, p) == "PENDING" and stops(conn) == [None] * 3
    assert item(conn, p)["candidates"] == []
    load_tw(conn, "t1", "2026-03-04", "BUY", 1000, 1000)
    q, _ = backfill(conn, "2026-03-04 00:30")  # 台北 08:30，還沒開盤
    assert status(conn, q) == "PENDING"


def test_backfill_resolve_by_date(conn):
    load_tw(conn, "t1", "2026-03-02", "BUY", 1000, 1000)
    load_tw(conn, "t2", "2026-03-03", "BUY", 2000, 1010)
    p, _ = backfill(conn, "2026-03-04 12:00")  # 3/4 的成交還沒匯入，不自動配
    assert [c["date"] for c in item(conn, p)["candidates"]] == ["2026-03-02", "2026-03-03"]
    with pytest.raises(ValueError):
        trade_plans.resolve(conn, p, "2026-03-04")
    assert trade_plans.resolve(conn, p, "2026-03-02").entries
    assert timings(conn, p) == ["AFTER"] and stops(conn) == [900, None]


def test_plain_plan_cannot_be_resolved_by_date(conn):
    load(conn, ex("b1", "2026-03-02 15:00", "BUY", 10, 100))
    p = plan(conn, "2026-03-02 16:00")
    with pytest.raises(ValueError):
        trade_plans.resolve(conn, p, "2026-03-02")


def test_backfill_partial_sell_follows(conn):
    load_tw(conn, "t1", "2026-03-02", "BUY", 2000, 1000)
    p, _ = backfill(conn, "2026-03-02 12:00")
    newer = plan(conn, "2026-03-03 00:00", sym="2330", stop=950)
    load_tw(conn, "t2", "2026-03-04", "SELL", 1000, 1200)
    assert timings(conn, p) == ["AFTER", "AFTER"] and stops(conn) == [900, 900]
    assert status(conn, newer) == "PENDING"


def test_backfill_split_after_and_before_filling(conn):
    buy = ex("b1", "2026-03-02 15:00", "BUY", 10, 100)
    load(conn, buy)
    backfill(conn, "2026-03-02 22:00", sym="NVDA", stop=90)
    load(conn, buy, splits=[split()])  # 補填之後才分割：停損跟著調整
    assert stops(conn) == pytest.approx([9.0])


def test_backfill_filled_after_split_uses_new_price(conn):
    buy = ex("b1", "2026-03-02 15:00", "BUY", 10, 100)
    load(conn, buy, splits=[split()])
    load(conn, ex("z", "2026-03-05 15:00", "BUY", 1, 50, sym="ZZZ"))
    p, _ = backfill(conn, "2026-03-05 22:00", sym="NVDA", stop=9)  # 看到的已是分割後的價格
    assert status(conn, p) == "MATCHED" and stops(conn) == [9, None]
    load(conn, buy, splits=[split()])
    assert stops(conn) == [9, None]


def test_before_plan_wins_then_backfill_for_extra_buy(conn):
    """買前計畫照舊優先；同一檔之後加碼才補填的，配到加碼那天。"""
    a = plan(conn, "2026-03-02 00:00", sym="2330", stop=900)
    load_tw(conn, "t1", "2026-03-02", "BUY", 1000, 1000)
    unused, _ = backfill(conn, "2026-03-02 12:00", stop=800)
    assert status(conn, a) == "MATCHED" and status(conn, unused) == "PENDING"
    assert "已配到別的計畫" in item(conn, unused)["state"]
    load_tw(conn, "t2", "2026-03-04", "BUY", 1000, 1010)
    b, _ = backfill(conn, "2026-03-04 12:00", stop=950)
    assert matched_day(conn, b) == "2026-03-04" and stops(conn) == [900, 950]


def test_backfill_refilled_newest_wins_and_old_buy_is_not_guessed(conn):
    old, _ = backfill(conn, "2026-03-04 12:00", stop=800)
    new, _ = backfill(conn, "2026-03-04 12:10", stop=900)
    load_tw(conn, "t1", "2026-03-02", "BUY", 1000, 1000)
    load_tw(conn, "t2", "2026-03-04", "BUY", 1000, 1010)
    assert matched_day(conn, new) == "2026-03-04" and stops(conn) == [None, 900]
    assert status(conn, old) == "PENDING"
    assert [c["date"] for c in item(conn, old)["candidates"]] == ["2026-03-02"]


def test_backfill_beats_unticked_plan_filled_after_buy(conn):
    """忘了勾選、再勾選重填一次：以補填為準。"""
    load_tw(conn, "t1", "2026-03-02", "BUY", 1000, 1000)
    plain = plan(conn, "2026-03-02 12:00", sym="2330", stop=900)
    p, _ = backfill(conn, "2026-03-02 12:01", stop=900)
    assert p != plain and status(conn, p) == "MATCHED" and stops(conn) == [900]


def test_backfill_reimport_does_not_refill(conn):
    load_tw(conn, "t1", "2026-03-02", "BUY", 1000, 1000)
    backfill(conn, "2026-03-02 12:00")
    conn.execute("UPDATE trades SET planned_stop = NULL")
    conn.commit()
    assert load_tw(conn, "t1", "2026-03-02", "BUY", 1000, 1000).plans.entries == []
    assert stops(conn) == [None]


def test_backfill_short_stays_pending(conn):
    load(conn, ex("b1", "2026-03-02 15:00", "BUY", 10, 100))
    p, _ = backfill(conn, "2026-03-02 22:00", sym="NVDA", setup="SHORT_BOUNCE", stop=90)
    assert status(conn, p) == "PENDING" and item(conn, p)["candidates"] == []
    with pytest.raises(ValueError):
        trade_plans.resolve(conn, p, "2026-03-02")


def test_upgrade_from_015_keeps_plans(tmp_path):
    """015 的資料庫：唯讀列表照樣能看，升級後舊計畫都不是補填。"""
    root = Path(__file__).parents[1] / "migrations"
    old = tmp_path / "m15"
    old.mkdir()
    for f in root.glob("*.sql"):
        if f.name < "016":
            (old / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    c = db.connect(tmp_path / "old.db")
    assert db.init_db(c, old) == 15
    c.execute(
        "INSERT INTO trade_plans (kind, created_at, symbol, market, setup, stop)"
        " VALUES ('ENTRY', '2026-03-02T14:00:00Z', 'NVDA', 'US', 'EP', 90)"
    )
    c.commit()
    assert trade_plans.list_plans(c)[0]["backfill"] is False
    assert db.init_db(c) == 16
    assert trade_plans.list_plans(c)[0]["backfill"] is False
    c.close()


# ------------------------------------------------------------------ 賣出
def two_sales(conn):
    load(
        conn,
        ex("b1", "2026-03-02 15:00", "BUY", 10, 100),
        ex("s1", "2026-03-03 15:00", "SELL", 4, 110, code="C"),
        ex("s2", "2026-03-04 15:00", "SELL", 6, 120, code="C"),
    )


def test_exit_ambiguous_then_resolved(conn):
    two_sales(conn)
    load(conn, ex("z", "2026-03-06 15:00", "BUY", 1, 50, sym="ZZZ"))
    x = sold(conn, "2026-03-05 15:00")
    assert status(conn, x) == "PENDING"
    item = trade_plans.list_plans(conn)[0]
    assert item["candidates"] == [
        {"date": "2026-03-03", "quantity": 4},
        {"date": "2026-03-04", "quantity": 6},
    ]
    with pytest.raises(ValueError):
        trade_plans.resolve(conn, x, "2026-03-01")
    trade_plans.resolve(conn, x, "2026-03-04")
    assert status(conn, x) == "MATCHED"
    got = conn.execute(
        "SELECT t.exit_reason FROM trades t JOIN fills f ON f.trade_id = t.id"
        " WHERE f.side = 'SELL' ORDER BY f.executed_at"
    ).fetchall()
    assert [r[0] for r in got] == [None, "STOP"]


def test_exit_same_day_wins_over_other_days(conn):
    two_sales(conn)
    x = sold(conn, "2026-03-04 16:00")
    assert status(conn, x) == "MATCHED"
    assert len(timings(conn, x)) == 1


def test_exit_other_day_needs_statement_coverage(conn):
    load(
        conn,
        ex("b1", "2026-03-02 15:00", "BUY", 10, 100),
        ex("s1", "2026-03-03 15:00", "SELL", 4, 110, code="C"),
    )
    x = sold(conn, "2026-03-05 16:00")  # 對帳單只到 3/3，3/5 的賣出可能還沒匯入
    assert status(conn, x) == "PENDING"
    load(conn, ex("s2", "2026-03-05 15:00", "SELL", 6, 120, code="C"))
    assert status(conn, x) == "MATCHED"
    assert conn.execute("SELECT matched_date FROM trade_plans").fetchone()[0] == "2026-03-05"


def test_two_exit_records_same_day(conn):
    load(
        conn,
        ex("b1", "2026-03-02 15:00", "BUY", 10, 100),
        ex("s1", "2026-03-04 15:00", "SELL", 4, 110, code="C"),
        ex("s2", "2026-03-04 18:00", "SELL", 6, 120, code="C"),
    )
    a = sold(conn, "2026-03-04 15:10", reason="TARGET")
    b = sold(conn, "2026-03-04 18:10", reason="SIGNAL")
    assert len(timings(conn, a)) == len(timings(conn, b)) == 1


# ------------------------------------------------------------------ 輸入與指令
def test_double_submit_returns_same_plan(conn):
    a = plan(conn, "2026-03-02 14:00")
    assert plan(conn, "2026-03-02 14:01") == a
    assert plan(conn, "2026-03-02 14:01", stop=91) != a
    assert plan(conn, "2026-03-02 14:05") != a


@pytest.mark.parametrize("stop", [0, -1, "abc", "nan", "inf", None, ""])
def test_bad_stop(conn, stop):
    with pytest.raises(ValueError):
        trade_plans.add_entry(conn, symbol="NVDA", setup="EP", stop=stop)
    assert conn.execute("SELECT COUNT(*) FROM trade_plans").fetchone()[0] == 0


def test_bad_choices(conn):
    with pytest.raises(ValueError):
        trade_plans.add_entry(conn, symbol="NVDA", setup="X", stop=1)
    for reason, followed in [("", "YES"), ("STOP", ""), ("X", "YES"), ("STOP", "X")]:
        with pytest.raises(ValueError):
            trade_plans.add_exit(conn, symbol="NVDA", exit_reason=reason, followed_plan=followed)


def test_list_on_old_database():
    old = sqlite3.connect(":memory:")
    old.row_factory = sqlite3.Row
    assert trade_plans.list_plans(old) == []
    assert trade_plans.match_plans(old).entries == []
    old.close()
