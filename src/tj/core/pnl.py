"""單筆交易損益（M1：只支援「一買一賣、數量相同」的做多來回）。

定義：
- gross_pnl  = 賣出金額 − 買進金額
- total_cost = Σ(fee + tax + other_cost)
- net_pnl    = gross_pnl − total_cost
- cost_basis = 買進金額 + 買進那筆的 fee + tax + other_cost（= 券商「持有成本」）
- 報酬率（不含息）= net_pnl / cost_basis
- 報酬率（含息）  = (net_pnl + 配息) / cost_basis
  元大對帳單顯示的報酬率是「不含息」。

台幣換算：每一筆成交用自己的 fx_to_twd 換成台幣，
所以美股的台幣損益同時包含價差與匯差：
- net_pnl_twd = Σ賣出(金額 − 費用)×fx − Σ買進(金額 + 費用)×fx
任何一筆缺 fx 時台幣欄位為 None。

部分平倉、加權平均成本、放空在 M3 實作。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class FillLeg:
    """計算損益需要的成交欄位。"""

    side: str  # 'BUY' / 'SELL'
    quantity: float
    price: float
    fee: float = 0.0
    tax: float = 0.0
    other_cost: float = 0.0
    fx_to_twd: float | None = 1.0
    multiplier: float = 1.0  # 每單位代表的股數：股票 1、選擇權通常 100

    @property
    def cost(self) -> float:
        return self.fee + self.tax + self.other_cost

    @property
    def amount(self) -> float:
        """成交金額（原幣）＝價格 × 數量 × 乘數。"""
        return self.price * self.quantity * self.multiplier


@dataclass(frozen=True)
class TradePnl:
    gross_pnl: float
    total_cost: float
    net_pnl: float
    cost_basis: float = 0.0
    net_pnl_twd: float | None = None
    cost_basis_twd: float | None = None


def _validate(legs: list[FillLeg]) -> tuple[FillLeg | None, FillLeg | None]:
    buys = [f for f in legs if f.side.upper() == "BUY"]
    sells = [f for f in legs if f.side.upper() == "SELL"]
    if len(buys) + len(sells) != len(legs):
        raise ValueError("side 必須是 BUY 或 SELL")
    if not buys and len(sells) == 1:
        return None, sells[0]  # 只有賣出＝未平倉空單（例如賣出選擇權開倉）
    if len(buys) != 1 or len(sells) > 1:
        raise ValueError("M1 只支援一筆買進＋最多一筆賣出（多次進出在 M3 實作）")
    sell = sells[0] if sells else None
    # 容許 1e-9 以內的浮點誤差（舊資料的碎股可能是 0.0881 vs 0.08809999999999928）
    if sell is not None and abs(buys[0].quantity - sell.quantity) > 1e-9:
        raise ValueError("M1 只支援買賣數量相同（部分平倉在 M3 實作）")
    return buys[0], sell


def cost_basis(buy: FillLeg) -> float:
    """持有成本（原幣）＝買進金額（價格 × 數量 × 乘數）＋買進費用。"""
    return buy.amount + buy.cost


def compute_pnl(fills: Iterable[FillLeg]) -> TradePnl | None:
    """計算一筆交易的損益；只有買進或只有賣出（未平倉）時回傳 None。

    M1 限制：最多一筆 BUY、一筆 SELL，且數量相同；不符合時丟 ValueError。
    空單（第一筆是 SELL）：持有成本改用賣出開倉那筆的金額＋費用；損益公式相同。
    """
    legs = list(fills)
    buy, sell = _validate(legs)
    if buy is None or sell is None:
        return None
    gross = sell.amount - buy.amount
    cost = sum(f.cost for f in legs)
    opening = sell if legs[0].side.upper() == "SELL" else buy
    basis = cost_basis(opening)
    net_twd = basis_twd = None
    if buy.fx_to_twd is not None and sell.fx_to_twd is not None:
        basis_twd = basis * opening.fx_to_twd
        net_twd = (sell.amount - sell.cost) * sell.fx_to_twd - cost_basis(buy) * buy.fx_to_twd
    return TradePnl(
        gross_pnl=gross,
        total_cost=cost,
        net_pnl=gross - cost,
        cost_basis=basis,
        net_pnl_twd=net_twd,
        cost_basis_twd=basis_twd,
    )


def return_pct(net_pnl: float | None, basis: float | None, dividend: float = 0.0) -> float | None:
    """報酬率（小數，-0.267 = -26.7%）。dividend=0 為不含息；傳配息總額為含息。"""
    if net_pnl is None or not basis:
        return None
    return (net_pnl + (dividend or 0.0)) / basis


@dataclass
class CurrencyTotal:
    """某一幣別的已平倉合計。"""

    currency: str
    count: int = 0
    net_pnl: float = 0.0
    dividend: float = 0.0
    net_pnl_twd: float = 0.0
    dividend_twd: float = 0.0
    missing_fx: int = 0  # 缺匯率、沒算進台幣總計的筆數

    @property
    def net_with_dividend(self) -> float:
        return self.net_pnl + self.dividend


@dataclass
class Summary:
    by_currency: dict[str, CurrencyTotal] = field(default_factory=dict)

    @property
    def twd_net(self) -> float:
        return sum(t.net_pnl_twd for t in self.by_currency.values())

    @property
    def twd_dividend(self) -> float:
        return sum(t.dividend_twd for t in self.by_currency.values())

    @property
    def twd_net_with_dividend(self) -> float:
        return self.twd_net + self.twd_dividend


@dataclass
class OpenTotal:
    """某一幣別未平倉的估計未實現損益（最新收盤價 × 數量 × 乘數 − 買進金額 − 買進費用）。

    空單：market_value 記 −收盤 × 數量 × 乘數、cost 記 −賣出金額＋賣出費用，
    相減後＝賣出金額 − 費用 − 現值（價格下跌為正）。
    """

    currency: str
    count: int = 0
    market_value: float = 0.0
    cost: float = 0.0
    no_price: list[str] = field(default_factory=list)  # 沒有收盤價、沒算進去的代號
    as_of: Any = None  # 用到的收盤價裡最舊的一天

    @property
    def unrealized(self) -> float:
        return self.market_value - self.cost


def unrealized_by_currency(
    rows: Iterable[Mapping[str, Any]],
    last_close: Mapping[tuple[str, str], tuple[Any, float]],
) -> dict[str, OpenTotal]:
    """未平倉交易分幣別的未實現損益。

    rows 需要的鍵：status、currency、symbol、market、quantity、entry_price；
    選用：multiplier（預設 1）、entry_fees（開倉費用，預設 0）、direction（'SHORT' 反向）。
    last_close：(symbol, market) → (日期, 未還原收盤價)。
    """
    out: dict[str, OpenTotal] = {}
    for r in rows:
        if r.get("status") != "OPEN" or not r.get("quantity") or r.get("entry_price") is None:
            continue
        ccy = r.get("currency") or "TWD"
        t = out.setdefault(ccy, OpenTotal(ccy))
        hit = last_close.get((r["symbol"], r["market"]))
        if hit is None:
            t.no_price.append(r["symbol"])
            continue
        d, px = hit
        t.count += 1
        units = r["quantity"] * (r.get("multiplier") or 1.0)
        sign = -1.0 if r.get("direction") == "SHORT" else 1.0
        t.market_value += sign * px * units
        t.cost += sign * r["entry_price"] * units + (r.get("entry_fees") or 0.0)
        t.as_of = d if t.as_of is None else min(t.as_of, d)
    return out


def summarize(rows: Iterable[Mapping[str, Any]]) -> Summary:
    """已平倉交易分幣別合計，再加總成台幣。

    rows 需要的鍵：status、currency、net_pnl、dividend、net_pnl_twd、dividend_twd；
    有 dividend_tax／dividend_net_twd 時，配息一律用稅後（口徑：含息報酬用稅後股利）。
    """
    s = Summary()
    for r in rows:
        if r.get("status") != "CLOSED" or r.get("net_pnl") is None:
            continue
        ccy = r.get("currency") or "TWD"
        t = s.by_currency.setdefault(ccy, CurrencyTotal(ccy))
        t.count += 1
        t.net_pnl += r["net_pnl"]
        t.dividend += (r.get("dividend") or 0.0) - (r.get("dividend_tax") or 0.0)
        if r.get("net_pnl_twd") is None:
            t.missing_fx += 1
        else:
            t.net_pnl_twd += r["net_pnl_twd"]
            div_twd = r.get("dividend_net_twd", r.get("dividend_twd"))
            t.dividend_twd += div_twd or 0.0
    return s
