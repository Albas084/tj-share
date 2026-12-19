"""報酬拆解（tj.core.attribution）：合成資料手算。"""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import pytest

from tj.core import attribution as attr
from tj.core import portfolio as pf

D0 = date(2025, 1, 6)


def _agg(value, buy=None, sell=None, div=None, value_us=None) -> pd.DataFrame:
    n = len(value)
    idx = [D0 + timedelta(days=i) for i in range(n)]
    z = [0.0] * n
    value_us = value_us or z
    return pd.DataFrame(
        {
            "value": value,
            "buy": buy or z,
            "sell": sell or z,
            "div": div or z,
            "value_tw": [v - u for v, u in zip(value, value_us, strict=True)],
            "value_us": value_us,
        },
        index=idx,
    )


def _ser(vals) -> pd.Series:
    return pd.Series(vals, index=[D0 + timedelta(days=i) for i in range(len(vals))], dtype=float)


def _sum_ok(a: attr.Attribution) -> None:
    assert sum(a.parts.values()) == pytest.approx(a.total, abs=1e-6)
    assert a.residual == pytest.approx(0.0, abs=1e-6)


def test_only_dividend():
    agg = _agg([100.0, 100.0, 100.0], buy=[100.0, 0, 0], div=[0, 0, 5.0])
    a = attr.attribute(agg, _ser([0, 0, 0]))
    assert a.total == pytest.approx(5.0)
    assert a.dividend == pytest.approx(5.0)
    assert a.fx == a.market == a.timing == a.selection == pytest.approx(0.0)
    assert a.shares()["股利"] == pytest.approx(1.0)
    _sum_ok(a)


def test_only_fx():
    # 美股 10 股 × US$10 不動，匯率 30 → 31 → 32
    fx = [30.0, 31.0, 32.0]
    vals = [100.0 * f for f in fx]
    agg = _agg(vals, buy=[3000.0, 0, 0], value_us=vals)
    r_fx = _ser([0, 31 / 30 - 1, 32 / 31 - 1])
    a = attr.attribute(agg, _ser([0, 0, 0]), r_fx)
    assert a.total == pytest.approx(200.0)
    assert a.fx == pytest.approx(200.0)
    assert a.dividend == a.market == a.timing == pytest.approx(0.0)
    assert a.selection == pytest.approx(0.0, abs=1e-9)
    _sum_ok(a)


def test_usd_portfolio_has_no_fx():
    agg = _agg([100.0, 110.0], buy=[100.0, 0], value_us=[100.0, 110.0])
    a = attr.attribute(agg, _ser([0, 0.1]), None)
    assert a.fx == 0.0
    assert a.selection == pytest.approx(0.0)


def test_same_as_benchmark_selection_zero_with_flows():
    # 持有的就是基準本身：價格 10, 11, 9, 12；第 0 天買 10 股、第 2 天再買 10 股、第 3 天賣 5 股
    # 買進視為開盤投入（同 TWR）→ 第 2 天以前一天收盤 11 買進，才跟基準完全相同
    px = [10.0, 11.0, 9.0, 12.0]
    qty = [10, 10, 20, 15]
    agg = _agg(
        [q * p for q, p in zip(qty, px, strict=True)],
        buy=[100.0, 0, 110.0, 0],
        sell=[0, 0, 0, 60.0],
    )
    rb = _ser([0] + [px[i] / px[i - 1] - 1 for i in range(1, 4)])
    a = attr.attribute(agg, rb)
    assert a.selection == pytest.approx(0.0, abs=1e-9)
    _sum_ok(a)


def test_timing_hand_calc():
    # 基準第 1 天 +10% 後不動；你第 0 天投 100、漲完（第 2 天）再投 100，持有的跟基準一樣
    agg = _agg([100.0, 110.0, 210.0], buy=[100.0, 0, 100.0])
    a = attr.attribute(agg, _ser([0, 0.1, 0]))
    assert a.total == pytest.approx(10.0)
    assert a.market == pytest.approx(20.0)  # 200 期初一次投入 × 10%
    assert a.timing == pytest.approx(-10.0)  # 實際只有前 100 吃到漲幅
    assert a.selection == pytest.approx(0.0)
    _sum_ok(a)


def test_mixed_sums_to_total_with_slice():
    # 台美混合＋股利＋匯率＋選股，切期間後各塊加總仍等於總損益
    n = 30
    days = [D0 + timedelta(days=i) for i in range(n)]
    tw = [1000.0 + 7 * i + (i % 5) * 3 for i in range(n)]
    us_usd = [50.0 + (i % 7) - 0.2 * i for i in range(n)]
    fx = [30.0 + 0.03 * (i % 9) for i in range(n)]
    us = [u * f for u, f in zip(us_usd, fx, strict=True)]
    buy = [0.0] * n
    sell = [0.0] * n
    div = [0.0] * n
    buy[0] = tw[0] + us[0]
    buy[12] = 300.0
    sell[20] = 150.0
    div[15] = 12.0
    agg = pd.DataFrame(
        {
            "value": [a + b for a, b in zip(tw, us, strict=True)],
            "buy": buy,
            "sell": sell,
            "div": div,
            "value_tw": tw,
            "value_us": us,
        },
        index=days,
    )
    r_fx = pf.fx_returns(dict(zip(days, fx, strict=True)), days)
    rb = pd.Series([0.0] + [0.002 * ((i % 4) - 1.5) for i in range(1, n)], index=days)
    part = pf.slice_period(agg, days[10])
    a = attr.attribute(part, rb, r_fx)
    total = part["value"].iloc[-1] - part["buy"].sum() + part["sell"].sum() + part["div"].sum()
    assert a.total == pytest.approx(total)
    assert a.dividend == pytest.approx(12.0)
    assert a.fx != 0.0
    _sum_ok(a)


def test_fx_matches_twd_minus_usd_pnl():
    # 只有美股：台幣損益 = Σ 原幣損益 × 當天匯率 ＋ 匯率塊
    fx = [30.0, 30.5, 29.8, 31.2]
    usd = [100.0, 104.0, 101.0, 108.0]
    agg = _agg([u * f for u, f in zip(usd, fx, strict=True)], buy=[3000.0, 0, 0, 0])
    agg["value_us"] = agg["value"]
    days = list(agg.index)
    r_fx = pf.fx_returns(dict(zip(days, fx, strict=True)), days)
    a = attr.attribute(agg, None, r_fx)
    local = sum((usd[i] - usd[i - 1]) * fx[i] for i in range(1, 4))
    assert a.total - a.fx == pytest.approx(local)


def test_price_returns_excludes_dividend_and_applies_split():
    days = [D0 + timedelta(days=i) for i in range(3)]
    bars = {
        days[0]: pf.PriceBar(100.0),
        days[1]: pf.PriceBar(98.0, dividend=2.0),
        days[2]: pf.PriceBar(50.0, split=2.0),
    }
    r = attr.price_returns(bars, days)
    assert list(r) == pytest.approx([0.0, -0.02, 2 * 50 / 98 - 1])


def test_empty_and_describe():
    assert attr.attribute(_agg([]), None) is None
    assert attr.describe(None) == "這段期間沒有損益可拆。"
    a = attr.Attribution(total=100.0, dividend=10, fx=-5, market=60, timing=5, selection=30)
    s = attr.describe(a)
    assert "大盤" in s and "60%" in s
    assert "建議" not in s
