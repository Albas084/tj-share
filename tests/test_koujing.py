"""口徑專屬測試：每個測試守住 一條口徑（合成資料，不碰真實 DB）。

測試名稱 test_koujing_<區段>_<口徑> 對應口徑表那一列；改口徑先改這裡。
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import yuanta_synth as S

from tj import db
from tj.core.daytrade import daytrade_quantities
from tj.core.fees import TwFeeProfile, tw_cost
from tj.core.tw_fee_check import TwFeeSample, check_tw_fees
from tj.importers import yuanta
from tj.importers.yuanta_run import PasswordSource, run_import
from tj.models import FillInput

PROFILE = TwFeeProfile(fee_discount=0.6)
CREATED = datetime.fromisoformat("2026-12-04T09:30:00+08:00")  # 紐約是 12/3 20:30


def _mem() -> sqlite3.Connection:
    conn = db.connect(":memory:")
    db.init_db(conn)
    return conn


# ================================================================== 元大對帳單匯入（#44）
def test_koujing_yuanta_symbol_00_prefix_is_etf():
    """代號 00 開頭當 ETF，其他都是 STOCK。"""
    assert yuanta.asset_type_of("0050") == "ETF"
    assert yuanta.asset_type_of("00999A") == "ETF"
    assert yuanta.asset_type_of("2330") == "STOCK"
    assert yuanta.asset_type_of("1008") == "STOCK"  # 只有一個 0 開頭不算
    execs, _ = yuanta.to_executions(yuanta.parse_pages(S.to_words(S.statement_pages())))
    kinds = {e.symbol: e.asset_type for e in execs}
    assert kinds["00999A"] == "ETF" and kinds["2603"] == "STOCK"


@pytest.fixture
def ydb(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path / "data"))
    return tmp_path, tmp_path / "data" / "journal.db"


def _yrun(pdf: Path, dbp: Path, **kw):
    return run_import(
        pdf,
        account="元大",
        passwords=PasswordSource(prompt=lambda _: ""),
        db_path=dbp,
        fee_profile=PROFILE,
        **kw,
    )


def _snap_rows(dbp: Path) -> list[tuple[str, float]]:
    conn = db.connect(dbp)
    try:
        return [
            (s["symbol"], s["quantity"]) for s in db.list_holding_snapshot(conn, "元大", "2026-10")
        ]
    finally:
        conn.close()


def test_koujing_yuanta_snapshot_month_overwrite_and_all_or_nothing(ydb):
    """持股快照整個月份覆寫；任一檔解析有問題就整份不寫。"""
    tmp, dbp = ydb
    _yrun(S.write_pdf(tmp / "a.pdf", S.statement_pages()), dbp, commit=True)
    assert [s for s, _ in _snap_rows(dbp)] == ["00999A", "2101", "6401"]

    # 同月份第二份只剩一檔 → 整個月份換成新的（舊的 2101、6401 不留）
    one = S.statement_pages(
        holdings=[S.HOLDINGS[0]], asof_line="※截至1151031股票庫存市值：(TWD)6,250"
    )
    rep = _yrun(S.write_pdf(tmp / "b.pdf", one), dbp, commit=True)
    assert rep.files[0].snapshot_replaced
    assert _snap_rows(dbp) == [("00999A", 500)]

    # 有一檔市值對不上（解析有問題）→ 整份不寫，原本的快照不動
    bad = S.HOLDINGS + [S.H("2330", "台積電", "1,000", "900.0000", "123")]
    rep = _yrun(S.write_pdf(tmp / "c.pdf", S.statement_pages(holdings=bad)), dbp, commit=True)
    assert any("整份庫存快照沒有寫入" in w for w in rep.warnings)
    assert rep.files[0].snapshot_rows == 0
    assert _snap_rows(dbp) == [("00999A", 500)]


# ================================================================== 元大當沖辨識（#70）
def _e(eid: str, side: str, qty: float, day: str = "2026-03-10", sym: str = "9999"):
    return SimpleNamespace(
        external_id=eid, local_time=f"{day} 13:30:00", symbol=sym, side=side, quantity=qty
    )


def test_koujing_daytrade_overlap_goes_to_earlier_rows_first():
    """重疊股數依對帳單順序先分給前面的賣出列（買進列同理）。"""
    execs = [_e("b1", "BUY", 1000), _e("s1", "SELL", 600), _e("s2", "SELL", 600)]
    assert daytrade_quantities(execs) == {"b1": 1000, "s1": 600, "s2": 400}
    execs = [_e("s1", "SELL", 300), _e("s2", "SELL", 900), _e("b1", "BUY", 1000)]
    assert daytrade_quantities(execs) == {"b1": 1000, "s1": 300, "s2": 700}
    buys = [_e("b1", "BUY", 500), _e("b2", "BUY", 500), _e("s1", "SELL", 600)]
    assert daytrade_quantities(buys) == {"b1": 500, "b2": 100, "s1": 600}


def _sell(tax: int, dt_qty: int, asset_type: str) -> TwFeeSample:
    return TwFeeSample(
        side="SELL",
        quantity=Decimal(1000),
        price=Decimal(100),
        amount=Decimal(100000),
        fee=Decimal(85),
        tax=Decimal(tax),
        trade_date=date(2026, 3, 10),
        asset_type=asset_type,
        daytrade_qty=Decimal(dt_qty),
    )


def test_koujing_daytrade_etf_no_daytrade_rate_no_warning():
    """ETF 不套當沖稅率、也不做 ⚠。"""
    d = date(2026, 3, 10)
    etf_dt = tw_cost("SELL", 100, 1000, PROFILE, d, is_daytrade=True, asset_type="ETF").tax
    etf = tw_cost("SELL", 100, 1000, PROFILE, d, asset_type="ETF").tax
    assert etf_dt == etf  # ETF 當沖不降稅
    # 推測為當沖的 ETF 賣出：預期稅額＝一般 ETF 稅額，不標 ⚠
    c = check_tw_fees([_sell(int(etf), 1000, "ETF")], PROFILE)
    assert c.daytrade_warn == 0 and c.tax["ETF"].exact == 1
    # 沒推測為當沖、稅額剛好等於股票當沖稅率：ETF 不算「疑似當沖」
    stock_dt = int(tw_cost("SELL", 100, 1000, PROFILE, d, is_daytrade=True).tax)
    c = check_tw_fees([_sell(stock_dt, 0, "ETF")], PROFILE)
    assert c.daytrade_rate_matches == 0 and c.daytrade_warn == 0
    # 對照：股票同樣情況會被抓出來
    c = check_tw_fees([_sell(stock_dt, 0, "STOCK")], PROFILE)
    assert c.daytrade_rate_matches == 1


# ================================================================== 元大定期定額＋庫存調整（#74）
DCA = S.T(
    "2026/10/06",
    "2330",
    "台積電",
    "集中",
    "買",
    "18",
    "1,000.0000",
    "18,000",
    "1",
    "",
    "(18,001)",
    "2026/10/08",
)


def test_koujing_dca_excluded_from_fee_check(ydb):
    """定期定額不做費用核對：只有一般成交進樣本。"""
    tmp, dbp = ydb
    pages = S.statement_pages(trades=[S.TRADES[0]], total_line=None, dca_section=[DCA])
    rep = _yrun(S.write_pdf(tmp / "d.pdf", pages), dbp, fee_report=tmp / "fee.md")
    assert rep.files[0].new == 2
    assert rep.fee_check is not None and rep.fee_check.fee["全部"].count == 1
    assert rep.fee_check.fee["零股買"].count == 0  # 定期定額那筆零股買沒進樣本


# ================================================================== 央行匯率（#58）
def test_koujing_fx_dividend_uses_sell_fill_rate():
    """配息換台幣沿用賣出那筆的匯率；還沒賣用買進那筆（暫定）。"""
    conn = _mem()
    us = {"exchange_tz": "America/New_York", "currency": "USD"}
    db.add_trade_with_fills(
        conn,
        account="IBKR",
        symbol="TESTA",
        market="US",
        dividend=10.0,
        fills=[
            FillInput("2026-03-02T15:00:00Z", "BUY", 10, 100, fx_to_twd=30.0, **us),
            FillInput("2026-03-20T15:00:00Z", "SELL", 10, 110, fx_to_twd=32.0, **us),
        ],
    )
    db.add_trade_with_fills(
        conn,
        account="IBKR",
        symbol="TESTB",
        market="US",
        dividend=10.0,
        fills=[FillInput("2026-03-02T15:00:00Z", "BUY", 10, 100, fx_to_twd=30.0, **us)],
    )
    by = {t["symbol"]: t["dividend_twd"] for t in db.list_trades(conn)}
    assert by == {"TESTA": pytest.approx(320.0), "TESTB": pytest.approx(300.0)}
