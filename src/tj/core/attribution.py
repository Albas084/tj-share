"""報酬拆解：把一段期間的總損益（組合幣別）拆成 股利／匯率／大盤／時機／選股。

純函式（只吃 pandas 與數字），不讀資料庫、不 import streamlit。

輸入 agg 是 tj.core.portfolio.aggregate 的每日合計（已用 slice_period 切好期間：
期初市值當成第一天的一筆買進）。定義：

- 總損益 = 期末市值 − Σ買進 + Σ賣出 + Σ股利
- 股利 = Σ股利（淨額：IBKR 已扣預扣稅；台股用除息日股數 × 每股股利）
- 匯率 = Σ_t 前一天美股市值（台幣）× 當天 USD/TWD 變動率（只在組合幣別是台幣時有）
  → 美股的台幣損益 = 原幣損益（用當天匯率換）＋ 匯率，兩者相加剛好等於台幣損益
- 基準只用「不含息」價格報酬（股利已單獨列，基準股利不能再算一次）、不含匯率
- 同現金流基準損益 B = 你的每筆買進／賣出同一天投進／取出基準，到期末的損益
- 大盤 = 期初一次投入「淨投入金額（Σ買進 − Σ賣出）」到基準、抱到期末的損益
- 時機 = B − 大盤（你實際的進出時點 vs 期初一次投入）
- 選股 = 總損益 − 股利 − 匯率 − B（你的持股 vs 同一組現金流買基準）
- 殘差 = 總損益 − 五塊合計（依定義應趨近 0；列出來當檢查）
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

import pandas as pd

EPS = 1e-9
PARTS = ("股利", "匯率", "大盤", "時機", "選股")


@dataclass(frozen=True)
class Attribution:
    total: float
    dividend: float
    fx: float
    market: float
    timing: float
    selection: float

    @property
    def parts(self) -> dict[str, float]:
        return dict(
            zip(
                PARTS,
                (self.dividend, self.fx, self.market, self.timing, self.selection),
                strict=True,
            )
        )

    @property
    def residual(self) -> float:
        return self.total - sum(self.parts.values())

    def shares(self) -> dict[str, float | None]:
        """各塊占總損益的比例（總損益 ≈ 0 時回 None）。"""
        if abs(self.total) < EPS:
            return {k: None for k in PARTS}
        return {k: v / self.total for k, v in self.parts.items()}


def price_returns(bars: Mapping[date, object], calendar: Sequence[date]) -> pd.Series:
    """不含息日報酬（未還原價格＋分割，不加股利）；calendar 上沒交易的日子 = 0。

    bars 是 {日期: PriceBar}（有 close、split 屬性）。
    """
    days = sorted(bars)
    r: dict[date, float] = {}
    for prev, d in zip(days, days[1:], strict=False):
        b0, b1 = bars[prev], bars[d]
        if b0.close > 0:
            r[d] = b1.split * b1.close / b0.close - 1.0
    idx = sorted(set(calendar))
    return pd.Series([r.get(d, 0.0) for d in idx], index=idx, dtype=float)


def _flow_pnl(agg: pd.DataFrame, rb: pd.Series) -> float:
    """同現金流投進基準的損益。

    B_t = (B_{t-1} + 買進_t)(1 + r_t) − 賣出_t（買進視為開盤投入、賣出收盤取出，同 TWR）；
    損益 = B_end − Σ買 + Σ賣。
    """
    b = 0.0
    for d in agg.index:
        b = (b + float(agg.at[d, "buy"])) * (1.0 + float(rb[d])) - float(agg.at[d, "sell"])
    return b - float(agg["buy"].sum()) + float(agg["sell"].sum())


def attribute(
    agg: pd.DataFrame,
    bench_price: pd.Series | None,
    r_fx: pd.Series | None = None,
) -> Attribution | None:
    """agg：已切期間的每日合計；bench_price：基準不含息日報酬（組合本身幣別、不含匯率）；
    r_fx：USD/TWD 日變動率（組合幣別是台幣才給；美元組合給 None → 匯率 = 0）。"""
    if agg is None or agg.empty:
        return None
    buy = float(agg["buy"].sum())
    sell = float(agg["sell"].sum())
    div = float(agg["div"].sum())
    total = float(agg["value"].iloc[-1]) - buy + sell + div

    fx = 0.0
    if r_fx is not None and "value_us" in agg:
        rf = r_fx.reindex(agg.index).fillna(0.0)
        prev_us = agg["value_us"].astype(float).shift(1).fillna(0.0)
        fx = float((prev_us * rf).iloc[1:].sum())

    if bench_price is None:
        rb = pd.Series(0.0, index=agg.index)
    else:
        rb = bench_price.reindex(agg.index).fillna(0.0).astype(float)
    if len(rb):
        rb.iloc[0] = 0.0  # 第一天以收盤投入（和 TWR、benchmark_values 一致）
    flow = _flow_pnl(agg, rb)
    growth = float((1.0 + rb).prod()) - 1.0
    market = (buy - sell) * growth
    timing = flow - market
    selection = total - div - fx - flow
    return Attribution(total, div, fx, market, timing, selection)


def describe(a: Attribution | None) -> str:
    """一句話描述（只描述過去，不給建議）。"""
    if a is None or abs(a.total) < EPS:
        return "這段期間沒有損益可拆。"
    parts = a.parts
    big = max(parts, key=lambda k: abs(parts[k]))
    sign = "正" if a.total > 0 else "負"
    share = abs(parts[big] / a.total)
    direction = "同方向" if parts[big] * a.total > 0 else "反方向"
    return (
        f"這段期間總損益為{sign}，影響最大的是「{big}」"
        f"（跟總損益{direction}，金額約為總損益的 {share:.0%}）。"
    )
