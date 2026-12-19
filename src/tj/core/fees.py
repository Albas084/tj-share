"""台股手續費與證交稅試算 —— 只用標準函式庫。

⚠ 所有預設值（費率、最低手續費、ETF 稅率、捨入規則）都「待使用者對帳單確認」。
自己的折扣寫在 ``config/fees.toml``，程式預設維持法定上限、不打折。
計算一律用 Decimal（由輸入值的字串表示建立），避免 883.5 這類邊界被浮點誤差捨錯。
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, NamedTuple

__all__ = [
    "Rounding",
    "TwCost",
    "TwFeeProfile",
    "calc_fee",
    "is_odd_lot",
    "load_profile",
    "profile_from_mapping",
    "round_to_dollar",
    "sell_tax_rate",
    "tw_cost",
]


class Rounding(StrEnum):
    """金額捨入到「元」的方式。"""

    HALF_UP = "half_up"  # 四捨五入
    FLOOR = "floor"  # 無條件捨去


@dataclass(frozen=True)
class TwFeeProfile:
    """台股費率設定（欄位名稱與整合藍圖 §3.1、fee_profiles 表一致）。"""

    fee_rate: float = 0.001425
    fee_discount: float = 1.0  # 通用預設不打折，自己的折扣寫在 config/fees.toml
    fee_min: float = 20.0  # 整股最低手續費（待確認）
    odd_lot_fee_min: float | None = None  # 零股（非 1000 股倍數）最低手續費；None＝沿用 fee_min
    sell_tax_rate: float = 0.003
    etf_sell_tax_rate: float = 0.001  # 待確認
    daytrade_tax_rate: float = 0.0015
    daytrade_tax_until: date = date(2027, 12, 31)
    fee_rounding: Rounding = Rounding.HALF_UP  # 待確認
    tax_rounding: Rounding = Rounding.HALF_UP  # 待確認


class TwCost(NamedTuple):
    """單筆成交的費用（元，整數）。可當 (fee, tax) tuple 解包。"""

    fee: int
    tax: int


def _dec(x: float | int | str | Decimal) -> Decimal:
    return x if isinstance(x, Decimal) else Decimal(str(x))


def round_to_dollar(value: float | Decimal, rule: Rounding | str) -> int:
    """依規則把金額捨入到整數元。"""
    mode = {Rounding.HALF_UP: ROUND_HALF_UP, Rounding.FLOOR: ROUND_FLOOR}[Rounding(rule)]
    return int(_dec(value).quantize(Decimal("1"), rounding=mode))


def is_odd_lot(qty: float | Decimal) -> bool:
    """股數不是 1000 的倍數＝零股。"""
    return _dec(qty) % 1000 != 0


def calc_fee(amount: float | Decimal, profile: TwFeeProfile, *, odd_lot: bool = False) -> int:
    """手續費 = max(捨入(成交金額 × 費率 × 折扣), 最低手續費)。成交金額為 0 時回傳 0。

    ``odd_lot=True`` 時最低手續費用 ``odd_lot_fee_min``（沒設就沿用 ``fee_min``）。
    """
    amt = _dec(amount)
    if amt <= 0:
        return 0
    raw = amt * _dec(profile.fee_rate) * _dec(profile.fee_discount)
    fee = round_to_dollar(raw, profile.fee_rounding)
    floor_min = profile.fee_min
    if odd_lot and profile.odd_lot_fee_min is not None:
        floor_min = profile.odd_lot_fee_min
    return max(fee, round_to_dollar(floor_min, Rounding.HALF_UP))


def sell_tax_rate(
    profile: TwFeeProfile,
    trade_date: date,
    *,
    is_daytrade: bool = False,
    asset_type: str = "STOCK",
) -> float:
    """賣出證交稅率。

    - ETF：``etf_sell_tax_rate``（當沖減半是否適用於 ETF：不確定，這裡不套用）。
    - 股票當沖且在期限內：``daytrade_tax_rate``；否則 ``sell_tax_rate``。
    """
    if asset_type.upper() == "ETF":
        return profile.etf_sell_tax_rate
    if is_daytrade and trade_date <= profile.daytrade_tax_until:
        return profile.daytrade_tax_rate
    return profile.sell_tax_rate


def tw_cost(
    side: str,
    price: float,
    qty: float,
    profile: TwFeeProfile,
    trade_date: date,
    *,
    is_daytrade: bool = False,
    asset_type: str = "STOCK",
) -> TwCost:
    """計算一筆台股成交的手續費與證交稅（只在賣出時課稅）。"""
    side = side.upper()
    if side not in ("BUY", "SELL"):
        raise ValueError(f"side 必須是 BUY 或 SELL，收到 {side!r}")
    amount = _dec(price) * _dec(qty)
    fee = calc_fee(amount, profile, odd_lot=is_odd_lot(qty))
    tax = 0
    if side == "SELL":
        rate = sell_tax_rate(profile, trade_date, is_daytrade=is_daytrade, asset_type=asset_type)
        tax = round_to_dollar(amount * _dec(rate), profile.tax_rounding)
    return TwCost(fee=fee, tax=tax)


def profile_from_mapping(data: dict[str, Any], base: TwFeeProfile | None = None) -> TwFeeProfile:
    """由 dict（例如 TOML 的 [tw] 區段）建立設定；未給的欄位沿用 base（預設值）。"""
    base = base or TwFeeProfile()
    known = set(TwFeeProfile.__dataclass_fields__)
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"費率設定有未知欄位：{sorted(unknown)}")
    kwargs: dict[str, Any] = {}
    for key, value in data.items():
        if key in ("fee_rounding", "tax_rounding"):
            kwargs[key] = Rounding(value)
        elif key == "daytrade_tax_until":
            kwargs[key] = value if isinstance(value, date) else date.fromisoformat(str(value))
        else:
            kwargs[key] = float(value)
    return replace(base, **kwargs)


def load_profile(path: str | Path, section: str = "tw") -> TwFeeProfile:
    """從 TOML 檔讀取費率設定；檔案不存在時回傳預設值。"""
    p = Path(path)
    if not p.exists():
        return TwFeeProfile()
    with p.open("rb") as f:
        data = tomllib.load(f)
    return profile_from_mapping(data.get(section, {}))
