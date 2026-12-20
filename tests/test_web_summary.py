"""網頁版一頁結果的計算（只用合成資料）。"""

from __future__ import annotations

import pytest
from test_import_ibkr import statement, trade

from tj import db, web_summary
from tj.core.fx import load_fx_table
from tj.importers import run
from tj.web_summary import HoldStat, hold_verdict

FX = {"2024-03-01": 31.0, "2024-03-11": 32.0}


def load(tmp_path, monkeypatch, *lines, fx=FX):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path / "data"))
    source = tmp_path / "in"
    source.mkdir()
    (source / "a.csv").write_text(statement(*lines), "utf-8")
    csv = tmp_path / "fx.csv"
    csv.write_text("date,usd_twd\n" + "".join(f"{d},{r}\n" for d, r in fx.items()), "utf-8")
    assert load_fx_table(csv).rates
    path = tmp_path / "data" / "journal.db"
    run.run_import(source, account="IBKR", commit=True, db_path=path, fx_csv=csv)
    conn = db.connect(path)
    try:
        return db.list_trades(conn)
    finally:
        conn.close()


def test_one_page_converts_fees_and_pnl(tmp_path, monkeypatch):
    rows = load(
        tmp_path,
        monkeypatch,
        trade("AAA", "2024-03-01, 10:00:00", 100, 10, 1),
        trade("AAA", "2024-03-11, 10:00:00", -100, 12, 2, code="C"),
        trade("CCC", "2024-03-11, 11:00:00", 10, 10, 1),
    )
    page = web_summary.one_page(rows)
    assert (page.closed, page.counted, page.open) == (1, 1, 1)
    # 買 (1000+1)×31、賣 (1200−2)×32，各用當天匯率
    assert page.net_twd == pytest.approx(1198 * 32 - 1001 * 31)
    assert page.fee_twd == pytest.approx(1 * 31 + 2 * 32)  # 還沒賣的 CCC 不算
    assert page.tax_twd == 0
    assert page.monthly == {"2024-03": pytest.approx(page.net_twd)}
    assert (page.winners.count, page.winners.median_days) == (1, 10)
    assert page.losers == HoldStat(0, None, None)


def test_one_page_lists_trades_without_fx(tmp_path, monkeypatch):
    rows = load(
        tmp_path,
        monkeypatch,
        trade("OLD", "2019-03-01, 10:00:00", 100, 10, 1),
        trade("OLD", "2019-03-11, 10:00:00", -100, 12, 1, code="C"),
        trade("AAA", "2024-03-01, 10:00:00", 100, 10, 1),
        trade("AAA", "2024-03-11, 10:00:00", -100, 12, 1, code="C"),
    )
    page = web_summary.one_page(rows)
    assert (page.closed, page.counted) == (2, 1)
    assert [(m["代號"], m["原幣損益"]) for m in page.missing] == [("OLD", 198.0)]
    assert page.fee_twd == pytest.approx(31 + 32)  # 缺匯率那筆的費用也不算
    assert page.winners.count == 2  # 抱幾天不需要匯率


def test_one_page_empty():
    page = web_summary.one_page([])
    assert (page.closed, page.open, page.net_twd, page.monthly) == (0, 0, 0, {})


@pytest.mark.parametrize(
    ("win", "lose", "expected"),
    [
        ((4, 10), (9, 70), "筆數還太少"),
        ((9, 10), (4, 70), "筆數還太少"),
        ((5, 10), (5, 16), "賠錢的抱得比賺錢的久很多"),
        ((5, 10), (5, 15), "差不多"),
        ((5, 16), (5, 10), "賺錢的抱得比賠錢的久"),
        ((5, 0), (5, 1), "差不多"),  # 當沖：天數都很短，不下結論
    ],
)
def test_hold_verdict(win, lose, expected):
    assert expected in hold_verdict(HoldStat(*win, 0.1), HoldStat(*lose, -0.1))
