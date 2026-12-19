"""美股（IBKR Pro、股票階梯式 Tiered）費用估算 —— 只用標準函式庫。

⚠ 所有預設值都是「估算用」，**不是 IBKR 官方現值**，待使用者用 IBKR Activity Statement 確認。
自動讀取 IBKR 官方價目頁時被網站拒絕（HTTP 403），因此無法自動查證。
實際交易請以對帳單為準。

計算方式（金額單位 USD，內部用 Decimal）：
- 佣金 = clamp(股數 × 每股佣金, 每筆最低, 交易金額 × 上限比例)
  （上限比最低還小時，以上限為準 —— 這個優先順序待確認）
  股息再投資（drip=True）的零股買進：每筆最低改為 min(每筆最低, 交易金額 × drip 最低比例)
- 清算費 = 股數 × 每股清算費
- 交易所費用 = 股數 × 每股交易所費用（依路由而異，預設 0）
- 轉嫁費 = 佣金 × 比例（預設 0）
- 只在賣出時：SEC fee = 賣出金額 × 費率；FINRA TAF = min(股數 × 每股, 每筆上限)
每一項各自捨入到分（0.01）。

手動輸入交易的估算（``us_estimate``）：交易所費用改用「歷史平均」——
``exchange_fee_history`` 從已匯入的對帳單實際費用（Comm/Fee 合計）扣掉依規則算出的
佣金、清算、轉嫁費、監管費，剩下的視為交易所費用，取每股平均（Σ剩餘 ÷ Σ股數）；
沒有歷史資料時用 ``exchange_per_share_fallback``（估計值，非官方）。
``us_cost`` 本身仍用 ``exchange_per_share``（預設 0），回測與費用核對行為不變。
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, replace
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, NamedTuple

__all__ = [
    "CENT",
    "CentRounding",
    "ExchangeFeeHistory",
    "UsCost",
    "UsEstimate",
    "UsFeeProfile",
    "calc_commission",
    "exchange_fee_history",
    "load_us_profile",
    "round_cents",
    "us_cost",
    "us_estimate",
    "us_profile_from_mapping",
]

CENT = Decimal("0.01")


class CentRounding(StrEnum):
    """捨入到「分」的方式。"""

    HALF_UP = "half_up"
    FLOOR = "floor"
    CEIL = "ceil"


_MODES = {
    CentRounding.HALF_UP: ROUND_HALF_UP,
    CentRounding.FLOOR: ROUND_FLOOR,
    CentRounding.CEIL: ROUND_CEILING,
}


@dataclass(frozen=True)
class UsFeeProfile:
    """IBKR Pro Tiered 美股費率（全部待使用者用 IBKR Activity Statement 確認）。"""

    commission_per_share: float = 0.0035
    commission_min: float = 0.35
    commission_max_pct: float = 0.01
    clearing_per_share: float = 0.0002
    exchange_per_share: float = 0.0
    pass_through_pct_of_commission: float = 0.0
    sec_fee_rate: float = 0.0000278
    finra_taf_per_share: float = 0.000166
    finra_taf_max: float = 8.30
    commission_rounding: CentRounding = CentRounding.HALF_UP
    regulatory_rounding: CentRounding = CentRounding.CEIL
    # 股息再投資零股買進：最低佣金 = min(commission_min, 交易金額 × 此比例)
    drip_commission_min_pct: float = 0.001
    # 手動估算時、沒有歷史平均可用的交易所費用每股估計值（估計，非官方）
    exchange_per_share_fallback: float = 0.003


class UsCost(NamedTuple):
    """單筆美股成交的費用明細（USD）。"""

    commission: Decimal
    clearing: Decimal
    exchange: Decimal
    pass_through: Decimal
    sec_fee: Decimal
    finra_taf: Decimal

    @property
    def broker_fees(self) -> Decimal:
        """券商收的費用（日誌存進 fills.fee）：佣金＋清算＋交易所＋轉嫁費。"""
        return self.commission + self.clearing + self.exchange + self.pass_through

    @property
    def regulatory_fees(self) -> Decimal:
        """監管費（日誌存進 fills.other_cost）：SEC fee＋FINRA TAF。"""
        return self.sec_fee + self.finra_taf

    @property
    def total(self) -> Decimal:
        return self.broker_fees + self.regulatory_fees


def _dec(x: float | int | str | Decimal) -> Decimal:
    return x if isinstance(x, Decimal) else Decimal(str(x))


def round_cents(value: float | Decimal, rule: CentRounding | str) -> Decimal:
    return _dec(value).quantize(CENT, rounding=_MODES[CentRounding(rule)])


def calc_commission(
    price: float, qty: float, profile: UsFeeProfile, *, drip: bool = False
) -> Decimal:
    """佣金（未含清算、交易所、監管費）。數量或金額為 0 時回傳 0。

    drip=True（股息再投資）：最低佣金取 min(commission_min, 交易金額 × drip_commission_min_pct)。
    """
    q, amount = _dec(qty), _dec(price) * _dec(qty)
    if q <= 0 or amount <= 0:
        return Decimal("0.00")
    minimum = _dec(profile.commission_min)
    if drip:
        minimum = min(minimum, amount * _dec(profile.drip_commission_min_pct))
    raw = q * _dec(profile.commission_per_share)
    raw = max(raw, minimum)
    raw = min(raw, amount * _dec(profile.commission_max_pct))
    return round_cents(raw, profile.commission_rounding)


def us_cost(
    side: str, price: float, qty: float, profile: UsFeeProfile, *, drip: bool = False
) -> UsCost:
    """估算一筆美股成交的費用明細（監管費只在賣出時收；drip 見 ``calc_commission``）。"""
    side = side.upper()
    if side not in ("BUY", "SELL"):
        raise ValueError(f"side 必須是 BUY 或 SELL，收到 {side!r}")
    q, amount = _dec(qty), _dec(price) * _dec(qty)
    cr, rr = profile.commission_rounding, profile.regulatory_rounding
    commission = calc_commission(price, qty, profile, drip=drip)
    clearing = round_cents(q * _dec(profile.clearing_per_share), cr)
    exchange = round_cents(q * _dec(profile.exchange_per_share), cr)
    pass_through = round_cents(commission * _dec(profile.pass_through_pct_of_commission), cr)
    sec_fee = taf = Decimal("0.00")
    if side == "SELL":
        sec_fee = round_cents(amount * _dec(profile.sec_fee_rate), rr)
        taf = round_cents(
            min(q * _dec(profile.finra_taf_per_share), _dec(profile.finra_taf_max)), rr
        )
    return UsCost(commission, clearing, exchange, pass_through, sec_fee, taf)


class ExchangeFeeHistory(NamedTuple):
    """由對帳單實際費用反推的交易所費用每股平均。"""

    per_share: Decimal | None  # 沒有樣本時為 None
    samples: int
    shares: Decimal


PER_SHARE_Q = Decimal("0.000001")


def exchange_fee_history(
    samples: Iterable[tuple[str, float, float, float]], profile: UsFeeProfile
) -> ExchangeFeeHistory:
    """samples = (side, price, qty, 對帳單實際費用合計)；回傳交易所費用每股平均。

    每筆：剩餘 = 實際 − 規則算出的(佣金＋清算＋轉嫁＋監管費)；平均 = Σ剩餘 ÷ Σ股數，
    取到 0.000001。可能為負（交易所回扣）。數量 ≤ 0 的樣本略過。
    """
    base = replace(profile, exchange_per_share=0.0)
    total, shares, n = Decimal(0), Decimal(0), 0
    for side, price, qty, actual in samples:
        q = _dec(qty)
        if q <= 0:
            continue
        total += _dec(actual) - us_cost(side, price, qty, base).total
        shares += q
        n += 1
    if n == 0:
        return ExchangeFeeHistory(None, 0, Decimal(0))
    return ExchangeFeeHistory((total / shares).quantize(PER_SHARE_Q, ROUND_HALF_UP), n, shares)


class UsEstimate(NamedTuple):
    """手動輸入交易的費用估算：明細＋交易所費用的來源。"""

    cost: UsCost
    exchange_per_share: Decimal
    exchange_source: str  # "history"（歷史平均）或 "fallback"（設定檔估計值）
    samples: int  # 歷史平均的樣本數（fallback 時為 0）
    drip: bool


def us_estimate(
    side: str,
    price: float,
    qty: float,
    profile: UsFeeProfile,
    *,
    drip: bool = False,
    history: ExchangeFeeHistory | None = None,
) -> UsEstimate:
    """手動輸入交易用的估算：交易所費用用歷史平均，沒有時用 exchange_per_share_fallback。"""
    if history is not None and history.per_share is not None:
        eps, src, n = history.per_share, "history", history.samples
    else:
        eps, src, n = _dec(profile.exchange_per_share_fallback), "fallback", 0
    cost = us_cost(side, price, qty, replace(profile, exchange_per_share=float(eps)), drip=drip)
    return UsEstimate(cost, eps, src, n, drip)


_ROUNDING_KEYS = ("commission_rounding", "regulatory_rounding")


def us_profile_from_mapping(data: dict[str, Any], base: UsFeeProfile | None = None) -> UsFeeProfile:
    """由 dict（例如 TOML 的 [us_ibkr_tiered] 區段）建立設定；未給的欄位沿用 base。"""
    base = base or UsFeeProfile()
    unknown = set(data) - set(UsFeeProfile.__dataclass_fields__)
    if unknown:
        raise ValueError(f"美股費率設定有未知欄位：{sorted(unknown)}")
    kwargs: dict[str, Any] = {
        k: CentRounding(v) if k in _ROUNDING_KEYS else float(v) for k, v in data.items()
    }
    return replace(base, **kwargs)


def load_us_profile(path: str | Path, section: str = "us_ibkr_tiered") -> UsFeeProfile:
    """從 TOML 檔讀取美股費率；檔案不存在時回傳預設值。"""
    p = Path(path)
    if not p.exists():
        return UsFeeProfile()
    with p.open("rb") as f:
        data = tomllib.load(f)
    return us_profile_from_mapping(data.get(section, {}))
