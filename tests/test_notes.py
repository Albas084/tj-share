"""市場想法筆記（tj.notes）＋頁面 AppTest＋首頁提醒：合成資料，不連網。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from tj import db, notes, prices
from tj.prices import latest_closes

ROOT = Path(__file__).resolve().parents[1]
PAGE = str(ROOT / "app" / "pages" / "5_市場想法.py")
D0 = date(2026, 11, 2)


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "journal.db")
    db.init_db(c)
    yield c
    c.close()


def _note(**kw) -> notes.NoteInput:
    base = {
        "note_date": D0,
        "scope": "個股",
        "subject": "aaa",
        "view": "看多",
        "body": "財報好",
        "market": "US",
        "price_at_note": 100.0,
        "review_on": date(2026, 12, 1),
    }
    return notes.NoteInput(**(base | kw))


def _price(conn, sym, mkt, d, close):
    with conn:
        conn.execute(
            "INSERT INTO daily_prices (symbol, market, date, close, currency) VALUES (?,?,?,?,?)",
            (sym, mkt, d.isoformat(), close, "USD" if mkt == "US" else "TWD"),
        )


def test_add_list_review_delete(conn):
    nid = notes.add_note(conn, _note())
    n2 = notes.add_note(
        conn,
        _note(
            scope="大盤",
            subject="台股大盤",
            market=None,
            price_at_note=None,
            view="觀察",
            note_date=date(2026, 11, 5),
            review_on=None,
        ),
    )
    rows = notes.list_notes(conn)
    assert [r["id"] for r in rows] == [n2, nid]  # 新到舊
    assert rows[1]["subject"] == "AAA"  # 有市場 → 代號轉大寫
    assert rows[0]["subject"] == "台股大盤" and rows[0]["review_on"] is None
    assert notes.due_count(conn, date(2026, 11, 30)) == 0
    assert notes.due_count(conn, date(2026, 12, 1)) == 1  # 到期當天就算
    notes.set_review(conn, nid, "  看對方向  ")
    r = next(x for x in notes.list_notes(conn) if x["id"] == nid)
    assert r["review"] == "看對方向" and r["reviewed_at"]
    assert notes.due_count(conn, date(2026, 12, 31)) == 0  # 寫了檢討就不再提醒
    notes.set_review(conn, nid, "")  # 清空 → 回到未檢討
    assert notes.due_count(conn, date(2026, 12, 31)) == 1
    with pytest.raises(ValueError):
        notes.set_review(conn, 999, "x")
    notes.delete_note(conn, n2)
    assert [r["id"] for r in notes.list_notes(conn)] == [nid]


@pytest.mark.parametrize(
    "kw",
    [
        {"scope": "期貨"},
        {"view": "買進"},
        {"market": "HK"},
        {"subject": "  "},
        {"body": ""},
        {"price_at_note": 0.0},
        {"review_on": date(2026, 11, 1)},
    ],
)
def test_validation(conn, kw):
    with pytest.raises(ValueError):
        notes.add_note(conn, _note(**kw))


def test_verdict_and_hit_rate():
    assert notes.verdict("看多", 0.05) == "符合" and notes.verdict("看多", -0.01) == "不符"
    assert notes.verdict("看空", -0.05) == "符合" and notes.verdict("看空", 0.0) == "不符"
    assert notes.verdict("中性", 0.02) == "符合" and notes.verdict("中性", -0.04) == "不符"
    assert notes.verdict("觀察", 0.5) == "—" and notes.verdict("看多", None) == "—"
    rows = [{"verdict": v} for v in ("符合", "不符", "符合", "—")]
    assert notes.hit_rate(rows) == (2, 3)


def test_close_on_and_with_outcome(conn):
    _price(conn, "AAA", "US", date(2026, 11, 2), 100.0)
    _price(conn, "AAA", "US", date(2026, 11, 20), 110.0)
    p = prices.load_prices(conn)
    assert notes.close_on(p, "AAA", "US", date(2026, 11, 10)) == 100.0  # 當天或之前最近
    assert notes.close_on(p, "AAA", "US", date(2026, 11, 1)) is None
    assert notes.close_on(p, "ZZZ", "US", D0) is None
    assert notes.close_on({("X", "TW"): {D0: 5}}, "X", "TW", D0) == 5.0  # 值是數字也行

    notes.add_note(conn, _note())
    notes.add_note(conn, _note(subject="BBB", price_at_note=None))
    last = latest_closes(conn)
    assert last[("AAA", "US")] == (date(2026, 11, 20), 110.0)
    out = notes.with_outcome(notes.list_notes(conn), last, date(2026, 12, 2))
    a = next(r for r in out if r["subject"] == "AAA")
    assert a["change"] == pytest.approx(0.10) and a["verdict"] == "符合" and a["due"]
    b = next(r for r in out if r["subject"] == "BBB")
    assert b["change"] is None and b["verdict"] == "—"


def test_fetch_targets_include_note_symbols(conn):
    notes.add_note(conn, _note(subject="NVDA"))
    t = {(x.symbol, x.market) for x in prices.fetch_targets(conn)}
    assert ("NVDA", "US") in t
    # 新基準也在抓取名單
    assert {("00631L", "TW"), ("SOXX", "US")} <= {(s, m) for s, m, _ in prices.BENCHMARKS}


# ---------------------------------------------------------------- 頁面
@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    c = db.connect(tmp_path / "journal.db")
    db.init_db(c)
    _price(c, "AAA", "US", D0, 100.0)
    _price(c, "AAA", "US", date(2026, 11, 20), 90.0)
    c.close()
    return tmp_path


def _by_label(widgets, prefix):
    return next(w for w in widgets if w.label.startswith(prefix))


def test_page_add_note_auto_price_and_review(env):
    at = AppTest.from_file(PAGE, default_timeout=60)
    at.run()
    assert not at.exception
    assert any("還沒有想法紀錄" in i.value for i in at.info)
    _by_label(at.text_input, "標的").set_value("aaa")
    _by_label(at.selectbox, "市場").set_value("US")
    _by_label(at.selectbox, "看法").set_value("看空")
    _by_label(at.text_area, "想法").set_value("估值太高")
    _by_label(at.date_input, "記錄日").set_value(D0)
    _by_label(at.date_input, "回頭檢查日").set_value(date(2026, 11, 3))
    at.button[0].click()
    at.run()
    assert not at.exception
    assert any("已儲存" in s.value for s in at.success)
    conn = db.connect(env / "journal.db")
    r = notes.list_notes(conn)[0]
    assert r["subject"] == "AAA" and r["price_at_note"] == 100.0  # 價格 0 → 帶入當天收盤
    labels = {m.label: m.value for m in at.metric}
    assert labels["想法總數"] == "1" and labels["該回頭看了"] == "1"
    assert labels["看法與之後走勢一致"] == "1/1"  # 看空、之後跌 10%
    assert "⏰ 該回頭看了" in [h.value for h in at.subheader]
    _by_label(at.text_area, "檢討：").set_value("跌了，但理由不同")
    next(b for b in at.button if b.label == "儲存檢討").click()
    at.run()
    assert not at.exception
    assert notes.due_count(conn, date(2026, 12, 31)) == 0
    conn.close()


def test_page_rejects_invalid(env):
    at = AppTest.from_file(PAGE, default_timeout=60)
    at.run()
    at.button[0].click()  # 標的、內容都空白
    at.run()
    assert not at.exception
    assert any("沒有儲存" in e.value for e in at.error)
