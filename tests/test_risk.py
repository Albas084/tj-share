"""風險儀表（tj.core.risk）：合成資料。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from tj import config
from tj.core import risk

D1, D2 = date(2026, 1, 5), date(2026, 1, 6)
COLS = ["date", "account", "symbol", "market", "qty", "price", "value", "buy", "sell", "div"]


def daily(rows):
    return pd.DataFrame(
        [(d, a, s, m, 1.0, v, v, 0.0, 0.0, 0.0) for d, a, s, m, v in rows],
        columns=COLS,
    )


def agg(values, buys=None):
    idx = [date(2026, 1, i + 1) for i in range(len(values))]
    b = buys or [0.0] * len(values)
    return pd.DataFrame({"value": values, "buy": b, "sell": 0.0, "div": 0.0}, index=idx)


def test_concentration_uses_last_day_merges_accounts_and_fx():
    d = daily(
        [
            (D1, "元大", "0050", "TW", 999_999.0),  # 前一天不算
            (D2, "元大", "0050", "TW", 300_000.0),
            (D2, "元大", "2330", "TW", 100_000.0),
            (D2, "IBKR", "QQQ", "US", 10_000.0),  # × 30 = 300,000
            (D2, "IBKR-長期", "QQQ", "US", 10_000.0),  # 同代號跨帳戶合併
            (D2, "IBKR", "OLD", "US", 0.0),  # 0 市值排除
        ]
    )
    fx = {D1: 31.0, D2: 30.0}
    top = risk.concentration(d, fx, n=2)
    assert [(s, m) for s, m, _ in top] == [("QQQ", "美股"), ("0050", "台股")]
    assert top[0][2] == pytest.approx(600_000 / 1_000_000)
    assert top[1][2] == pytest.approx(0.3)


def test_market_split_converts_usd_to_twd():
    d = daily([(D2, "元大", "0050", "TW", 400_000.0), (D2, "IBKR", "SPY", "US", 20_000.0)])
    split = risk.market_split(d, {D2: 30.0})
    assert split == pytest.approx({"台股": 0.4, "美股": 0.6})
    # 沒換匯率會變成台股 400,000 vs 美股 20,000：確認確實有乘
    assert split["美股"] > 0.5


def test_drawdown_uses_twr_not_raw_value():
    # 100 → 120 → 90：回撤 −25%；第 4 天加碼 100 讓市值變 190，但淨值沒漲，回撤仍 −25%
    a = agg([100.0, 120.0, 90.0, 190.0], buys=[100.0, 0.0, 0.0, 100.0])
    cur, mdd = risk.drawdowns(a)
    assert cur == pytest.approx(-0.25)
    assert mdd == pytest.approx(-0.25)
    cur2, _ = risk.drawdowns(agg([100.0, 120.0, 132.0], buys=[100.0, 0.0, 0.0]))
    assert cur2 == pytest.approx(0.0)


def test_evaluate_flags_breaches_with_description():
    lim = risk.Limits(single=0.25, market=0.70, drawdown=-0.20)
    g = risk.evaluate([("QQQ", "美股", 0.6)], {"台股": 0.2, "美股": 0.8}, -0.25, -0.3, lim)
    by = {x.name: x for x in g}
    assert (
        by["單一標的最大占比"].breach
        and "QQQ 占總市值 60.0%，高於上限 25%" in by["單一標的最大占比"].note
    )
    assert by["單一市場最大占比"].breach and "美股" in by["單一市場最大占比"].note
    assert by["目前回撤"].breach and "超過回撤上限 -20%" in by["目前回撤"].note
    assert not by["最大回撤（歷史）"].breach and by["最大回撤（歷史）"].limit is None
    ok = risk.evaluate([("0050", "台股", 0.25)], {"台股": 0.7, "美股": 0.3}, -0.2, -0.2, lim)
    assert not any(x.breach for x in ok)  # 剛好等於上限不算超限
    assert "在上限 25%內" in ok[0].note
    for x in g + ok:  # 只描述現況，不給建議
        assert not any(w in x.note for w in ("建議", "應該", "減碼", "賣出"))


def test_empty_data():
    empty = pd.DataFrame(columns=COLS)
    rep = risk.risk_report(empty, {}, pd.DataFrame(columns=["value", "buy", "sell", "div"]))
    assert rep.top == [] and rep.markets == {} and rep.current_dd is None and rep.as_of is None
    assert rep.breaches == []
    assert [g.note for g in rep.gauges] == [
        "沒有持股市值",
        "沒有持股市值",
        "沒有每日市值",
        "沒有每日市值",
    ]
    assert rep.breaker is None


def test_risk_report_end_to_end_and_limits_from_config(tmp_path, monkeypatch):
    p = tmp_path / "portfolio.toml"
    p.write_text("risk_free_rate = 0.0\n[risk]\nsingle = 0.5\n", encoding="utf-8")
    monkeypatch.setenv("TJ_PORTFOLIO_CONFIG", str(p))
    lim = risk.Limits(**config.risk_limits())
    assert lim == risk.Limits(single=0.5, market=0.70, drawdown=-0.20)  # 沒寫的用預設
    d = daily([(D2, "元大", "0050", "TW", 600_000.0), (D2, "IBKR", "SPY", "US", 13_333.333)])
    rep = risk.risk_report(d, {D2: 30.0}, agg([100.0, 110.0], buys=[100.0, 0.0]), lim)
    assert rep.as_of == D2
    assert [g.name for g in rep.breaches] == ["單一標的最大占比"]  # 0050 60% > 50%；台股 60% < 70%
    monkeypatch.setenv("TJ_PORTFOLIO_CONFIG", str(tmp_path / "missing.toml"))
    assert risk.Limits(**config.risk_limits()) == risk.Limits()


# ---------------------------------------------------------------- 帳戶熔斷
# 第一天 buy＝市值、之後沒現金流 → TWR 淨值 = 市值，好算。均線用 3 日讓資料短一點。
LIM3 = risk.Limits(breaker_dd=-0.20, breaker_ma=3)


def nav(values):
    return agg(values, buys=[values[0]] + [0.0] * (len(values) - 1))


def breaker_gauge(values, lim=LIM3):
    b = risk.breaker_state(nav(values), lim)
    g = next(x for x in risk.evaluate([], {}, None, None, lim, b) if x.name == "帳戶熔斷")
    return b, g


def test_breaker_triggers_at_threshold_and_stays_on():
    b, g = breaker_gauge([100.0, 100.0, 80.0])  # 剛好 −20% 就觸發（同回測：回撤 ≥ 20%）
    assert b.on and b.since == date(2026, 1, 3) and b.dd == pytest.approx(-0.20)
    assert g.breach and g.value == pytest.approx(-0.20)
    assert g.alert == "熔斷觸發中" and "自 2026-01-03 起" in g.note and "部位減半" in g.note
    # 跌更深、反彈但沒站上 3 日均線 → 維持；since 不變
    b, g = breaker_gauge([100.0, 100.0, 75.0, 70.0, 72.0])  # 均線 (75+70+72)/3=72.33
    assert b.on and b.since == date(2026, 1, 3) and b.released is None
    assert b.gap_ma == pytest.approx(72.0 / (217.0 / 3) - 1)
    assert "50 日" not in g.note and "3 日均線" in g.note  # 文字跟著設定的天數
    _, ok = breaker_gauge([100.0, 100.0, 81.0])  # −19% 未觸發
    assert not ok.breach and "未觸發" in ok.note


def test_breaker_releases_when_nav_back_above_ma():
    b, g = breaker_gauge([100.0, 100.0, 75.0, 70.0, 72.0, 80.0])  # 均線 74，80 > 74 → 解除
    assert not b.on and b.released == date(2026, 1, 6) and b.since == date(2026, 1, 3)
    assert not g.breach and "今天剛解除" in g.note
    # 隔天：已解除、回撤 −18% 沒再到 −20% → 回到未觸發
    b, g = breaker_gauge([100.0, 100.0, 75.0, 70.0, 72.0, 80.0, 82.0])
    assert not b.on and b.released is None and "未觸發" in g.note
    # 解除後回撤仍 ≤ −20% → 隔天再觸發（同回測的狀態機），since 換成新的一天
    b, _ = breaker_gauge([100.0, 100.0, 60.0, 50.0, 52.0, 70.0, 70.0])  # 70>(50+52+70)/3 解除
    assert b.on and b.since == date(2026, 1, 7)


def test_breaker_uses_twr_not_raw_value():
    # 加碼讓市值變大不算「站回」：淨值 100→75 → 75（加碼 100 後市值 175）
    b = risk.breaker_state(agg([100.0, 75.0, 175.0], buys=[100.0, 0.0, 100.0]), LIM3)
    assert b.on and b.dd == pytest.approx(-0.25)


def test_breaker_no_data_and_wording():
    empty = pd.DataFrame(columns=["value", "buy", "sell", "div"])
    assert risk.breaker_state(empty, LIM3) is None
    g = risk.evaluate([], {}, None, None, LIM3, None)
    assert g[-1].name == "帳戶熔斷" and g[-1].note == "沒有每日市值" and not g[-1].breach
    for vals in ([100.0, 100.0, 80.0], [100.0, 100.0, 75.0, 70.0, 72.0, 80.0], [100.0, 99.0]):
        _, x = breaker_gauge(vals)
        assert "你設定的規則" in x.note  # 寫成使用者自己訂的規則，不是建議
        assert not any(w in x.note for w in ("建議", "應該", "賣出"))


def test_breaker_in_report_and_config(tmp_path, monkeypatch):
    p = tmp_path / "portfolio.toml"
    p.write_text("[risk]\nbreaker_dd = -0.3\nbreaker_ma = 3\n", encoding="utf-8")
    monkeypatch.setenv("TJ_PORTFOLIO_CONFIG", str(p))
    lim = risk.Limits(**config.risk_limits())
    assert lim.breaker_dd == -0.3 and lim.breaker_ma == 3
    assert risk.Limits().breaker_dd == -0.20 and risk.Limits().breaker_ma == 50
    d = daily([(D2, "元大", f"X{i}", "TW", 100.0) for i in range(5)])
    rep = risk.risk_report(d, {D2: 30.0}, nav([100.0, 100.0, 75.0]), lim)
    assert rep.breaker is not None and not rep.breaker.on  # −25% 沒到 −30%
    assert rep.gauges[-1].name == "帳戶熔斷"
    rep = risk.risk_report(d, {D2: 30.0}, nav([100.0, 100.0, 70.0]), lim)
    assert rep.breaker.on and "帳戶熔斷" in [g.name for g in rep.breaches]
