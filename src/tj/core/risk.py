"""風險儀表（純函式，不 import streamlit）：集中度、台美比例（台幣計）、回撤、超限判斷、
帳戶熔斷（使用者自己訂的規則：淨值回撤到門檻 → 部位減半，站回 N 日均線才恢復）。

只描述現況，不給投資建議。上限預設見 `Limits`，可在 config/portfolio.toml 的 [risk] 改。

"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date

import pandas as pd

from tj.core import portfolio as pf

# 帳戶熔斷規則的出處
RULE_SRC = "2026-12-12 回測：全期 +161 萬、最大回撤 −50.8%→−39.6%"


@dataclass(frozen=True)
class Limits:
    single: float = 0.25  # 單一標的占總市值上限
    market: float = 0.70  # 單一市場（台股／美股）占總市值上限
    drawdown: float = -0.20  # 目前回撤下限（距前高）
    breaker_dd: float = -0.20  # 帳戶熔斷：淨值距前高 ≤ 這個值就觸發（含等於）
    breaker_ma: int = 50  # 帳戶熔斷：淨值站回幾日均線（嚴格大於）才解除


@dataclass(frozen=True)
class Gauge:
    name: str
    value: float | None
    limit: float | None  # None＝只顯示、不判斷
    breach: bool
    note: str
    alert: str = "超過上限"  # breach 時頁面標紅的前綴


@dataclass(frozen=True)
class Breaker:
    """帳戶熔斷狀態（最後一天）。since＝這一輪觸發日；released＝最後一天剛解除時的日期。"""

    on: bool
    since: date | None
    released: date | None
    dd: float  # 最後一天淨值距前高
    gap_ma: float  # 最後一天淨值 ÷ N 日均線 − 1
    ma_days: int


@dataclass
class RiskReport:
    as_of: date | None
    top: list[tuple[str, str, float]]  # (代號, 台股／美股, 占總市值比)
    markets: dict[str, float]  # 台股／美股 → 占總市值比
    current_dd: float | None
    max_dd: float | None
    gauges: list[Gauge] = field(default_factory=list)
    breaker: Breaker | None = None

    @property
    def breaches(self) -> list[Gauge]:
        return [g for g in self.gauges if g.breach]


def _last_twd(daily: pd.DataFrame, fx: Mapping[date, float]) -> pd.DataFrame:
    """最後一天、市值不為 0 的列，美股市值乘當天匯率換成台幣（沒匯率的列丟掉）。"""
    if daily.empty:
        return daily
    last = daily[daily["date"] == daily["date"].max()]
    last = last[last["value"].abs() > pf.EPS]
    twd = pf.to_currency(last, fx, "TWD")
    return twd[twd["value"].notna()]


def concentration(
    daily: pd.DataFrame, fx: Mapping[date, float], n: int = 5
) -> list[tuple[str, str, float]]:
    """前 n 大單一標的占總市值比（台幣計；同代號跨帳戶合併）。總市值 ≤0 回空。"""
    last = _last_twd(daily, fx)
    if last.empty:
        return []
    pos = last.groupby(["symbol", "market"], as_index=False)["value"].sum()
    tot = float(pos["value"].sum())
    if tot <= pf.EPS:
        return []
    pos = pos.sort_values("value", ascending=False).head(n)
    return [(r.symbol, pf.market_group(r.market), float(r.value) / tot) for r in pos.itertuples()]


def market_split(daily: pd.DataFrame, fx: Mapping[date, float]) -> dict[str, float]:
    """台股／美股占總市值比（台幣計）。總市值 ≤0 回空。"""
    last = _last_twd(daily, fx)
    if last.empty:
        return {}
    by = last.groupby(last["market"].map(pf.market_group))["value"].sum()
    tot = float(by.sum())
    if tot <= pf.EPS:
        return {}
    return {k: float(v) / tot for k, v in by.items()}


def drawdowns(agg: pd.DataFrame) -> tuple[float | None, float | None]:
    """(目前回撤, 最大回撤)：用每日合計算 TWR 淨值（扣掉買賣現金流），再算距前高。"""
    if agg.empty:
        return None, None
    idx = pf.cumulative_index(pf.daily_returns(agg))
    mdd, dd = pf.max_drawdown(idx)
    return float(dd.iloc[-1]), mdd


def breaker_state(agg: pd.DataFrame, limits: Limits) -> Breaker | None:
    """在 TWR 淨值上逐日跑熔斷狀態機（同 reports/tj-compare 回測）：

    未觸發時淨值距前高 ≤ breaker_dd → 觸發；觸發中淨值 > breaker_ma 日均線（含當天，
    資料不足 N 天就用現有天數）→ 解除。前高不因解除重設，所以解除後回撤仍 ≤ 門檻會再觸發。
    """
    if agg.empty:
        return None
    idx = pf.cumulative_index(pf.daily_returns(agg))
    ma_days = int(limits.breaker_ma)
    ma = idx.rolling(ma_days, min_periods=1).mean()
    _, dd = pf.max_drawdown(idx)
    on, since, released = False, None, None
    for d in idx.index:
        released = None
        if not on and dd[d] <= limits.breaker_dd + 1e-9:  # 容浮點誤差，剛好 −20% 也算
            on, since = True, d
        elif on and idx[d] > ma[d]:
            on, released = False, d
    if not on and released is None:
        since = None
    last = idx.index[-1]
    return Breaker(on, since, released, float(dd[last]), float(idx[last] / ma[last] - 1.0), ma_days)


def _breaker_gauge(b: Breaker | None, limits: Limits) -> Gauge:
    name = "帳戶熔斷"
    if b is None:
        return Gauge(name, None, limits.breaker_dd, False, "沒有每日市值")
    rule = (
        f"你設定的規則：淨值距前高 ≤ {limits.breaker_dd:.0%} 時部位減半，"
        f"站回 {b.ma_days} 日均線才恢復"
    )
    if b.on:
        note = (
            f"自 {b.since} 起：距前高 {b.dd:.1%}，淨值在 {b.ma_days} 日均線"
            f"{'上' if b.gap_ma > 0 else '下'} {abs(b.gap_ma):.1%}｜{rule}（{RULE_SRC}）"
        )
        return Gauge(name, b.dd, limits.breaker_dd, True, note, "熔斷觸發中")
    if b.released is not None:
        note = (
            f"今天剛解除（{b.since} 觸發）：淨值站回 {b.ma_days} 日均線（高 {b.gap_ma:.1%}），"
            f"距前高 {b.dd:.1%}｜{rule}（{RULE_SRC}）"
        )
        return Gauge(name, b.dd, limits.breaker_dd, False, note)
    return Gauge(
        name,
        b.dd,
        limits.breaker_dd,
        False,
        f"未觸發：距前高 {b.dd:.1%}，觸發線 {limits.breaker_dd:.0%}｜{rule}",
    )


def evaluate(
    top: list[tuple[str, str, float]],
    markets: dict[str, float],
    current_dd: float | None,
    max_dd: float | None,
    limits: Limits,
    breaker: Breaker | None = None,
) -> list[Gauge]:
    """超限判斷＋一句現況描述（不給建議）。沒資料的指標 breach=False。"""
    out: list[Gauge] = []
    if top:
        sym, _, w = top[0]
        hit = w > limits.single
        rel = "高於" if hit else "在"
        tail = "" if hit else "內"
        out.append(
            Gauge(
                "單一標的最大占比",
                w,
                limits.single,
                hit,
                f"{sym} 占總市值 {w:.1%}，{rel}上限 {limits.single:.0%}{tail}",
            )
        )
    else:
        out.append(Gauge("單一標的最大占比", None, limits.single, False, "沒有持股市值"))
    if markets:
        mkt, w = max(markets.items(), key=lambda kv: kv[1])
        hit = w > limits.market
        rel = "高於" if hit else "在"
        tail = "" if hit else "內"
        out.append(
            Gauge(
                "單一市場最大占比",
                w,
                limits.market,
                hit,
                f"{mkt}占總市值 {w:.1%}，{rel}上限 {limits.market:.0%}{tail}",
            )
        )
    else:
        out.append(Gauge("單一市場最大占比", None, limits.market, False, "沒有持股市值"))
    if current_dd is not None:
        hit = current_dd < limits.drawdown
        rel = "超過" if hit else "在"
        tail = "" if hit else "內"
        out.append(
            Gauge(
                "目前回撤",
                current_dd,
                limits.drawdown,
                hit,
                f"目前距前高 {current_dd:.1%}，{rel}回撤上限 {limits.drawdown:.0%}{tail}",
            )
        )
        out.append(
            Gauge(
                "最大回撤（歷史）",
                max_dd,
                None,
                False,
                f"全期間最深 {max_dd:.1%}（只顯示，不判斷）",
            )
        )
    else:
        out.append(Gauge("目前回撤", None, limits.drawdown, False, "沒有每日市值"))
    out.append(_breaker_gauge(breaker, limits))
    return out


def risk_report(
    daily: pd.DataFrame,
    fx: Mapping[date, float],
    agg: pd.DataFrame,
    limits: Limits | None = None,
    n: int = 5,
) -> RiskReport:
    """daily＝原幣長表（rebuild.daily），agg＝全帳戶台幣每日合計（Comparison.agg）。"""
    limits = limits or Limits()
    top = concentration(daily, fx, n)
    markets = market_split(daily, fx)
    cur, mdd = drawdowns(agg)
    brk = breaker_state(agg, limits)
    as_of = daily["date"].max() if not daily.empty else None
    gauges = evaluate(top, markets, cur, mdd, limits, brk)
    return RiskReport(as_of, top, markets, cur, mdd, gauges, brk)
