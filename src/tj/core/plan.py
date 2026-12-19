"""計畫欄位的計算與自動檢查（純計算，不碰資料庫與 UI）。

定義：
- 倉位金額 = 買進價 × 股數（原幣，不含費用）。
- 倉位 % = 倉位金額 ÷ 帳戶權益 × 100；風險 % = 初始風險 ÷ 帳戶權益 × 100。
- 帳戶權益 = 進場日（交易所當地日期）當天或之前最近一筆權益快照。沒有快照 → None（畫面顯示
  「無法計算」，不猜）。快照幣別和交易幣別不同時：快照是 TWD 就用買進那筆的 fx_to_twd 把交易
  金額換成台幣；其他組合 → None。
- 持有天數 = 出場日 − 進場日（都用交易所當地日期，日曆天）。

自動檢查只描述已發生的事，不是建議：
- STOP_NOT_HONORED 沒守停損：做多且出場價 < 停損價 × (1 − 容許% / 100)（容許值預設 0）。
- RISK_OVER_LIMIT 風險過大：風險 % > 帳戶的單筆風險上限 %。
- POSITION_OVER_LIMIT 倉位過大：倉位 % > 帳戶的單一倉位上限 %。
- HOLDING_OVER_PLAN 超過預計持有時間：已平倉且持有天數 > 預計持有天數。
算不出來（沒停損、沒快照、沒設上限、未平倉）的項目不標記。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

FLAGS: dict[str, str] = {
    "STOP_NOT_HONORED": "沒守停損",
    "RISK_OVER_LIMIT": "風險過大",
    "POSITION_OVER_LIMIT": "倉位過大",
    "HOLDING_OVER_PLAN": "超過預計持有時間",
}


@dataclass(frozen=True)
class EquitySnapshot:
    as_of: str  # 'YYYY-MM-DD'
    equity: float
    currency: str


def exact_amount(price: float | None, quantity: float | None) -> float | None:
    """價格 × 股數，用十進位計算避免 100.05 × 1000 = 100049.99999… 這類浮點誤差。"""
    if price is None or quantity is None:
        return None
    return float(Decimal(repr(float(price))) * Decimal(repr(float(quantity))))


def pick_snapshot(snapshots: list[EquitySnapshot], entry_day: date | None) -> EquitySnapshot | None:
    """進場日當天或之前最近一筆快照；沒有 → None。"""
    if entry_day is None:
        return None
    iso = entry_day.isoformat()
    eligible = [s for s in snapshots if s.as_of <= iso]
    return max(eligible, key=lambda s: s.as_of) if eligible else None


def pct_of_equity(
    amount: float | None,
    trade_currency: str,
    snapshot: EquitySnapshot | None,
    fx_to_twd: float | None = None,
) -> float | None:
    """amount（交易原幣）占快照權益的百分比；算不出來回傳 None。"""
    if amount is None or snapshot is None or snapshot.equity <= 0:
        return None
    if snapshot.currency == trade_currency:
        value = amount
    elif snapshot.currency == "TWD" and fx_to_twd is not None and fx_to_twd > 0:
        value = amount * fx_to_twd
    else:
        return None
    return value / snapshot.equity * 100


def holding_days(entry_day: date | None, exit_day: date | None) -> int | None:
    if entry_day is None or exit_day is None:
        return None
    return (exit_day - entry_day).days


def auto_flags(
    *,
    direction: str,
    status: str,
    exit_price: float | None,
    planned_stop: float | None,
    stop_tolerance_pct: float | None = 0.0,
    risk_pct: float | None = None,
    max_risk_pct: float | None = None,
    position_pct: float | None = None,
    max_position_pct: float | None = None,
    holding: int | None = None,
    planned_holding_days: int | None = None,
) -> list[str]:
    """回傳觸發的標記代碼（依 FLAGS 順序）。"""
    flags: list[str] = []
    tol = stop_tolerance_pct or 0.0
    if (
        direction == "LONG"
        and status == "CLOSED"
        and exit_price is not None
        and planned_stop is not None
        and planned_stop > 0
        and exit_price < planned_stop * (1 - tol / 100)
    ):
        flags.append("STOP_NOT_HONORED")
    if risk_pct is not None and max_risk_pct is not None and risk_pct > max_risk_pct:
        flags.append("RISK_OVER_LIMIT")
    if (
        position_pct is not None
        and max_position_pct is not None
        and position_pct > max_position_pct
    ):
        flags.append("POSITION_OVER_LIMIT")
    if (
        status == "CLOSED"
        and holding is not None
        and planned_holding_days is not None
        and holding > planned_holding_days
    ):
        flags.append("HOLDING_OVER_PLAN")
    return flags


def flag_labels(codes: list[str]) -> list[str]:
    return [FLAGS[c] for c in codes if c in FLAGS]


def pct_text(value: float | None, nd: int = 2) -> str:
    """畫面用：None → 「無法計算」。"""
    return "無法計算" if value is None else f"{value:.{nd}f}%"


def snapshot_dict(s: EquitySnapshot | None) -> dict[str, Any] | None:
    return None if s is None else {"as_of": s.as_of, "equity": s.equity, "currency": s.currency}
