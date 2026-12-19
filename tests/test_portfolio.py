"""資產成長計算（tj.core.portfolio）與價格抓取（tj.prices）：手算小例子，合成資料。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from tj import db
from tj.core import portfolio as pf
from tj.prices import Target, alternate_ticker, fetch_all, load_prices, yahoo_ticker

D1, D2, D3, D4 = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7), date(2026, 1, 8)
CAL = [D1, D2, D3, D4]


def bars(*closes, div=None, split=None):
    div, split = div or {}, split or {}
    return {
        d: pf.PriceBar(c, div.get(i, 0.0), split.get(i, 1.0))
        for i, (d, c) in enumerate(zip(CAL, closes, strict=False))
        if c is not None
    }


def test_unadjust_multiplies_back_later_splits():
    # yfinance：D3 一拆四，之前的 Close 已除以 4
    raw = [(D1, 25.0, 0.0, 0.0), (D2, 26.0, 0.5, 0.0), (D3, 27.0, 0.0, 4.0)]
    out = dict(pf.unadjust(raw))
    assert out[D1].close == 100.0 and out[D2].close == 104.0 and out[D3].close == 27.0
    assert out[D2].dividend == 2.0 and out[D3].split == 4.0 and out[D1].split == 1.0


def test_rebuild_twr_and_cost_hand_calc():
    # D1 買 10 股 @100 費 1；收盤 100、110、121、121；D4 賣 5 股 @121 費稅 2
    fills = [
        pf.Fill(D1, "元大", "A", "TW", "BUY", 10, 100, 1),
        pf.Fill(D4, "元大", "A", "TW", "SELL", 5, 121, 2),
    ]
    reb = pf.rebuild_daily(fills, {("A", "TW"): bars(100, 110, 121, 121)}, CAL)
    agg = pf.aggregate(reb.daily, CAL)
    assert list(agg["value"]) == [1000, 1100, 1210, 605]
    r = pf.daily_returns(agg)
    # D1：1000/(0+1001) − 1；D2：+10%；D3：+10%；D4：(605+603)/1210 − 1
    assert r.iloc[0] == pytest.approx(1000 / 1001 - 1)
    assert r.iloc[1] == pytest.approx(0.1) and r.iloc[2] == pytest.approx(0.1)
    assert r.iloc[3] == pytest.approx(1208 / 1210 - 1)
    # 平均成本：成本 1001，賣一半 → 已實現 603 − 500.5，剩餘成本 500.5
    key = ("元大", "A", "TW")
    assert reb.realized[key] == pytest.approx(102.5)
    assert reb.cost_basis[key] == pytest.approx(500.5)


def test_split_scales_holdings_and_price_dividend_counts_as_return():
    # D3 一拆二，收盤 100→50；D4 除息每股 1（持股 20）
    fills = [pf.Fill(D1, "元大", "B", "TW", "BUY", 10, 100)]
    pb = bars(100, 100, 50, 50, div={3: 1.0}, split={2: 2.0})
    reb = pf.rebuild_daily(fills, {("B", "TW"): pb}, CAL)
    d = reb.daily.set_index("date")
    assert d.loc[D3, "qty"] == 20 and d.loc[D3, "value"] == 1000
    assert d.loc[D4, "div"] == 20
    r = pf.daily_returns(pf.aggregate(reb.daily, CAL))
    assert r.iloc[2] == pytest.approx(0.0) and r.iloc[3] == pytest.approx(0.02)
    # 基準含息報酬同一口徑
    br = pf.bar_returns(pb, CAL)
    assert br[D3] == pytest.approx(0.0) and br[D4] == pytest.approx(0.02)


def test_explicit_dividends_and_split_guard():
    fills = [pf.Fill(D1, "IBKR", "C", "US", "BUY", 10, 10)]
    pb = bars(10, 10, 5, 5, div={3: 9.0}, split={2: 2.0})
    divs = [pf.Dividend(D4, "IBKR", "C", "US", 3.5)]
    reb = pf.rebuild_daily(
        fills,
        {("C", "US"): pb},
        CAL,
        dividends=divs,
        explicit_div_accounts=["IBKR"],
        apply_split=lambda k, d: False,
    )
    d = reb.daily.set_index("date")
    assert d.loc[D3, "qty"] == 10  # 分割被規則擋下
    assert d.loc[D4, "div"] == 3.5  # 用對帳單股利，不用價格表的 9


def test_missing_price_falls_back_to_fill_price():
    fills = [pf.Fill(D2, "IBKR", "X", "US", "BUY", 3, 7.0)]
    reb = pf.rebuild_daily(fills, {}, CAL)
    assert list(reb.daily["value"]) == [21.0, 21.0, 21.0]
    assert ("IBKR", "X", "US") in reb.no_price


def test_infer_openings_for_oversold_position():
    fills = [
        pf.Fill(D1, "元大", "E", "TW", "BUY", 100, 50),
        pf.Fill(D2, "元大", "E", "TW", "SELL", 300, 55),
    ]
    op = pf.infer_openings(fills, {("E", "TW"): bars(52, 55, 55, 55)})
    assert len(op) == 1 and op[0].quantity == 200 and op[0].price == 52 and op[0].opening


def test_xirr_simple_year():
    # 投入 100、一年後拿回 110 → 10%
    assert pf.xirr([(date(2025, 1, 1), -100), (date(2026, 1, 1), 110)]) == pytest.approx(
        0.1, abs=1e-6
    )
    assert pf.xirr([(date(2025, 1, 1), 100)]) is None


def test_benchmark_values_same_flows():
    agg = pd.DataFrame(
        {"value": [100, 100, 100], "buy": [100, 0, 0], "sell": [0, 0, 50], "div": [0, 0, 0]},
        index=[D1, D2, D3],
    )
    rb = pd.Series([0.5, 0.1, 0.0], index=[D1, D2, D3])
    # 第一天收盤投入（不吃當天報酬）：100 → 110 → 110 − 50
    assert list(pf.benchmark_values(agg, rb)) == pytest.approx([100, 110, 60])


def test_blend_uses_previous_day_weights():
    agg = pd.DataFrame({"value_tw": [75.0, 75.0], "value_us": [25.0, 25.0]}, index=[D1, D2])
    r = pf.blend_returns(
        agg, pd.Series([0.0, 0.04], index=[D1, D2]), pd.Series([0.0, 0.08], index=[D1, D2])
    )
    assert r[D2] == pytest.approx(0.75 * 0.04 + 0.25 * 0.08)


def test_slice_period_starts_from_previous_close():
    agg = pd.DataFrame(
        {"value": [100.0, 110.0, 121.0], "buy": [100.0, 0, 0], "sell": [0.0] * 3, "div": [0.0] * 3},
        index=[D1, D2, D3],
    )
    part = pf.slice_period(agg, D3)
    r = pf.daily_returns(part)
    assert list(part.index) == [D2, D3] and r.iloc[0] == 0 and r.iloc[1] == pytest.approx(0.1)
    assert pf.xirr_flows(part)[0] == (D2, -110.0)


def test_risk_metrics_drawdown_beta_capture():
    idx = pd.bdate_range("2025-01-01", periods=60).date
    rb = pd.Series([0.0] + [0.01, -0.01] * 29 + [0.01], index=idx)
    rp = 2 * rb
    m = pf.risk_metrics(rp, rb)
    assert m["beta"] == pytest.approx(2.0) and m["correlation"] == pytest.approx(1.0)
    assert m["up_capture"] == pytest.approx(m["up_capture"]) and m["max_drawdown"] < 0
    mdd, dd = pf.max_drawdown(pd.Series([100, 120, 90, 130]))
    assert mdd == pytest.approx(-0.25) and dd.iloc[3] == 0


def test_allocation_and_contribution():
    fills = [
        pf.Fill(D1, "元大", "A", "TW", "BUY", 10, 100),
        pf.Fill(D1, "IBKR", "U", "US", "BUY", 1, 300),
    ]
    prices = {("A", "TW"): bars(100, 100, 100, 120), ("U", "US"): bars(300, 300, 300, 270)}
    daily = pf.rebuild_daily(fills, prices, CAL).daily
    by_mkt, top = pf.allocation(daily)
    assert by_mkt == {"台股": 1200, "美股": 270}
    assert list(top["symbol"]) == ["A", "U"]
    c = pf.contribution(daily).set_index("symbol")
    assert c.loc["A", "pnl"] == 200 and c.loc["U", "pnl"] == -30
    assert pf.reconcile_pct(103, 100) == pytest.approx(0.03)


# ---------------------------------------------------------------- 價格抓取（假下載器）
def test_yahoo_ticker():
    assert yahoo_ticker("2330", "TW") == "2330.TW"
    assert yahoo_ticker("6403", "TWO") == "6403.TWO"
    assert yahoo_ticker("BRK.B", "US") == "BRK-B"


def test_fetch_all_caches_and_skips_empty(tmp_path):
    conn = db.connect(tmp_path / "j.db")
    db.init_db(conn)
    calls = []

    def fake(ticker, start, end):
        calls.append((ticker, start))
        if ticker == "NONE":
            return []
        return [(D1, 50.0, 0.0, 0.0), (D2, 52.0, 0.0, 2.0)]

    targets = [Target("AAA", "US", "USD", D1), Target("NONE", "US", "USD", D1)]
    sleeps = []
    s = fetch_all(conn, today=D4, download=fake, sleep=sleeps.append, targets=targets)
    assert (s.ok, s.empty, s.rows) == (1, 1, 2) and sleeps == [1.0]
    p = load_prices(conn)[("AAA", "US")]
    assert p[D1].close == 100.0 and p[D2].split == 2.0
    # 第二次：AAA 只從最後一天往前 3 天抓；NONE 30 天內不重抓
    calls.clear()
    s2 = fetch_all(conn, today=D4, download=fake, sleep=sleeps.append, targets=targets)
    assert [c[0] for c in calls] == ["AAA"] and calls[0][1] < D2 and s2.skipped == 1


def test_fetch_all_tries_other_tw_suffix_and_remembers(tmp_path):
    conn = db.connect(tmp_path / "j.db")
    db.init_db(conn)
    calls = []

    def fake(ticker, start, end):
        calls.append(ticker)
        return [(D1, 50.0, 0.0, 0.0)] if ticker == "6402.TW" else []

    targets = [Target("6402", "TWO", "TWD", D1), Target("9999", "TW", "TWD", D1)]
    s = fetch_all(conn, today=D4, download=fake, sleep=lambda x: None, targets=targets)
    assert calls == ["6402.TWO", "6402.TW", "9999.TW", "9999.TWO"]
    assert (s.ok, s.empty) == (1, 1)
    assert load_prices(conn)[("6402", "TWO")][D1].close == 50.0  # 仍存在原本的 market
    row = conn.execute("SELECT ticker FROM price_fetch_status WHERE symbol = '6402'").fetchone()
    assert row["ticker"] == "6402.TW"
    calls.clear()
    fetch_all(conn, today=D4, download=fake, sleep=lambda x: None, targets=targets[:1])
    assert calls == ["6402.TW"]  # 第二次直接用抓到的後綴
    assert alternate_ticker("AAPL", "US") is None


def test_fetch_all_does_not_refetch_when_start_was_a_holiday(tmp_path):
    conn = db.connect(tmp_path / "j.db")
    db.init_db(conn)
    starts = []

    def fake(ticker, start, end):
        starts.append(start)
        return [(D2, 50.0, 0.0, 0.0), (D3, 51.0, 0.0, 0.0)]

    # 目標起點 D1（假日、沒有價格），第一筆價格 D2
    targets = [Target("AAA", "US", "USD", D1)]
    fetch_all(conn, today=D4, download=fake, sleep=lambda x: None, targets=targets)
    starts.clear()
    fetch_all(conn, today=D4, download=fake, sleep=lambda x: None, targets=targets)
    assert starts and starts[0] < D3 and starts[0] != D1  # 增量（最後一天往前 3 天），不是從頭
