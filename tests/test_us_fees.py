"""美股 IBKR Pro Tiered 費用估算。

⚠ 這裡驗證的是「公式」，用的是 UsFeeProfile 預設值（待使用者用 IBKR Activity Statement 確認），
不是在驗證 IBKR 的實際收費。
"""

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from tj.core.us_fees import (
    CentRounding,
    UsFeeProfile,
    calc_commission,
    load_us_profile,
    round_cents,
    us_cost,
)

P = UsFeeProfile()
D = Decimal


def test_small_order_hits_minimum_commission():
    """10 股 × 0.0035 = 0.035 < 最低 0.35 → 收 0.35；清算 0.002 → 0.00。"""
    c = us_cost("BUY", 100, 10, P)
    assert c.commission == D("0.35")
    assert c.clearing == D("0.00")
    assert c.broker_fees == D("0.35")
    assert c.regulatory_fees == D("0.00")  # 買進不收監管費


def test_normal_order_per_share():
    """1000 股 × 0.0035 = 3.50；清算 1000 × 0.0002 = 0.20。"""
    c = us_cost("BUY", 50, 1000, P)
    assert c.commission == D("3.50")
    assert c.clearing == D("0.20")
    assert c.total == D("3.70")


def test_sell_regulatory_fees():
    """賣 1000 股 @55 = 55,000：SEC 1.529 → 進位 1.53；TAF 0.166 → 進位 0.17。"""
    c = us_cost("SELL", 55, 1000, P)
    assert c.commission == D("3.50")
    assert c.sec_fee == D("1.53")
    assert c.finra_taf == D("0.17")
    assert c.regulatory_fees == D("1.70")
    assert c.total == D("5.40")


def test_finra_taf_capped_per_trade():
    """100,000 股 × 0.000166 = 16.6 → 上限 8.30。"""
    assert us_cost("SELL", 1, 100_000, P).finra_taf == D("8.30")


def test_commission_capped_by_pct_of_trade_value():
    """1000 股 @0.20 = 200：每股算 3.50，但上限 1% = 2.00（上限優先於最低 —— 待確認）。"""
    assert calc_commission(0.20, 1000, P) == D("2.00")


def test_exchange_fee_default_zero_but_configurable():
    assert us_cost("BUY", 50, 1000, P).exchange == D("0.00")
    p = replace(P, exchange_per_share=0.003)
    assert us_cost("BUY", 50, 1000, p).exchange == D("3.00")


def test_pass_through_pct_of_commission():
    p = replace(P, pass_through_pct_of_commission=0.1)
    assert us_cost("BUY", 50, 1000, p).pass_through == D("0.35")


def test_regulatory_rounding_configurable():
    p = replace(P, regulatory_rounding=CentRounding.HALF_UP)
    c = us_cost("SELL", 55, 1000, p)
    assert c.sec_fee == D("1.53")  # 1.529 → 1.53
    assert c.finra_taf == D("0.17")  # 0.166 → 0.17
    assert round_cents(0.161, "ceil") == D("0.17")
    assert round_cents(0.161, "half_up") == D("0.16")
    assert round_cents(0.169, "floor") == D("0.16")


def test_zero_qty_zero_commission():
    assert calc_commission(10, 0, P) == D("0")


def test_invalid_side():
    with pytest.raises(ValueError):
        us_cost("SHORT", 1, 1, P)


def test_load_us_profile_and_unknown_key(tmp_path: Path):
    p = tmp_path / "fees.toml"
    p.write_text(
        '[us_ibkr_tiered]\ncommission_min = 1.0\nregulatory_rounding = "floor"\n',
        encoding="utf-8",
    )
    prof = load_us_profile(p)
    assert prof.commission_min == 1.0
    assert prof.regulatory_rounding is CentRounding.FLOOR
    assert prof.commission_per_share == P.commission_per_share
    p.write_text("[us_ibkr_tiered]\ncomission_min = 1\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_us_profile(p)
    assert load_us_profile(tmp_path / "nope.toml") == P


def test_project_fees_toml_us_matches_defaults():
    """config/fees.toml 的 [us_ibkr_tiered] 與程式預設一致（防漂移）。"""
    root = Path(__file__).resolve().parents[1]
    assert load_us_profile(root / "config" / "fees.toml") == P
