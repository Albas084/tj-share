from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from tj.core.fees import (
    Rounding,
    TwFeeProfile,
    calc_fee,
    load_profile,
    round_to_dollar,
    tw_cost,
)

D = date(2026, 11, 28)
DEFAULT = TwFeeProfile()
FLOOR = replace(DEFAULT, fee_rounding=Rounding.FLOOR, tax_rounding=Rounding.FLOOR)


# ---- 捨入規則兩種 ----------------------------------------------------------
def test_round_half_up_vs_floor():
    assert round_to_dollar(883.5, Rounding.HALF_UP) == 884
    assert round_to_dollar(883.5, Rounding.FLOOR) == 883
    assert round_to_dollar(883.49, Rounding.HALF_UP) == 883
    assert round_to_dollar(883.99, Rounding.FLOOR) == 883


def test_sell_fee_half_up_gives_884():
    """M1 驗收例：賣 1000@620，0.1425% = 883.5 → 四捨五入 884。"""
    assert tw_cost("SELL", 620, 1000, DEFAULT, D) == (884, 1860)


def test_sell_fee_floor_gives_883():
    """backtest 草稿的無條件捨去 → 883（淨損益會變 16402）。"""
    assert tw_cost("SELL", 620, 1000, FLOOR, D) == (883, 1860)


def test_m1_net_pnl_under_both_rules():
    for profile, expected in ((DEFAULT, 16_401), (FLOOR, 16_402)):
        buy = tw_cost("BUY", 600, 1000, profile, D)
        sell = tw_cost("SELL", 620, 1000, profile, D)
        net = (620 - 600) * 1000 - (buy.fee + sell.fee + sell.tax)
        assert net == expected


def test_decimal_avoids_float_error_at_half():
    # 1001 股 @ 10.05 = 10060.05；× 0.001425 = 14.33557125 → 14（任何規則）
    assert tw_cost("BUY", 10.05, 1001, replace(DEFAULT, fee_min=0), D).fee == 14
    # 浮點下 0.1425% × 600000 × 0.6 可能出現 512.9999…；Decimal 必須得到 513
    assert calc_fee(600_000, replace(DEFAULT, fee_discount=0.6, fee_rounding="floor")) == 513


# ---- 費率、折扣、最低手續費 ------------------------------------------------
def test_buy_fee_no_tax():
    assert tw_cost("BUY", 600, 1000, DEFAULT, D) == (855, 0)


def test_discount_m2_example():
    """04 M2 驗收：600,000 × 0.1425% × 0.6 → 513。"""
    assert calc_fee(600_000, replace(DEFAULT, fee_discount=0.6)) == 513


def test_minimum_fee_applies():
    # 100 股 @ 50 = 5000 × 0.1425% = 7.125 → 低於 20 元，收 20
    assert tw_cost("BUY", 50, 100, DEFAULT, D).fee == 20


def test_minimum_fee_after_discount():
    # 10,000 × 0.1425% × 0.28 = 3.99 → 最低 20
    assert calc_fee(10_000, replace(DEFAULT, fee_discount=0.28)) == 20


def test_minimum_fee_configurable():
    assert tw_cost("BUY", 50, 100, replace(DEFAULT, fee_min=1), D).fee == 7


def test_fee_above_minimum_not_raised():
    # 20,000 × 0.1425% = 28.5 → 29（四捨五入）／28（捨去）
    assert calc_fee(20_000, DEFAULT) == 29
    assert calc_fee(20_000, FLOOR) == 28


def test_zero_amount_zero_fee():
    assert calc_fee(0, DEFAULT) == 0


# ---- 證交稅 ----------------------------------------------------------------
def test_sell_tax_normal_stock():
    assert tw_cost("SELL", 600, 1000, DEFAULT, D).tax == 1800


def test_daytrade_tax_rate():
    """04 M2 驗收：當沖 0.15% → 900。"""
    assert tw_cost("SELL", 600, 1000, DEFAULT, D, is_daytrade=True).tax == 900


def test_daytrade_rate_last_valid_day():
    assert tw_cost("SELL", 600, 1000, DEFAULT, date(2027, 12, 31), is_daytrade=True).tax == 900


def test_daytrade_rate_expires_after_2027():
    assert tw_cost("SELL", 600, 1000, DEFAULT, date(2028, 1, 3), is_daytrade=True).tax == 1800


def test_daytrade_tax_rounding_rules():
    # 1001 股 @ 33.3 = 33333.3 × 0.0015 = 49.99995 → 50（四捨五入）／49（捨去）
    assert tw_cost("SELL", 33.3, 1001, DEFAULT, D, is_daytrade=True).tax == 50
    assert tw_cost("SELL", 33.3, 1001, FLOOR, D, is_daytrade=True).tax == 49


def test_etf_sell_tax():
    assert tw_cost("SELL", 150, 1000, DEFAULT, D, asset_type="ETF").tax == 150


def test_invalid_side():
    with pytest.raises(ValueError):
        tw_cost("SHORT", 1, 1, DEFAULT, D)


# ---- 設定檔 ----------------------------------------------------------------
def test_load_profile_from_toml(tmp_path: Path):
    p = tmp_path / "fees.toml"
    p.write_text(
        '[tw]\nfee_discount = 0.6\nfee_min = 1\nfee_rounding = "floor"\n'
        "daytrade_tax_until = 2026-12-31\n",
        encoding="utf-8",
    )
    prof = load_profile(p)
    assert prof.fee_discount == 0.6
    assert prof.fee_min == 1
    assert prof.fee_rounding is Rounding.FLOOR
    assert prof.daytrade_tax_until == date(2026, 12, 31)
    assert prof.fee_rate == DEFAULT.fee_rate  # 未給的欄位沿用預設


def test_load_profile_missing_file_uses_default(tmp_path: Path):
    assert load_profile(tmp_path / "nope.toml") == DEFAULT


def test_load_profile_unknown_key_rejected(tmp_path: Path):
    p = tmp_path / "fees.toml"
    p.write_text("[tw]\nfee_rat = 0.001\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_profile(p)


YUANTA = replace(DEFAULT, fee_discount=0.6)


def test_project_fees_toml_matches_defaults():
    """專案的 config/fees.toml = 程式預設值，只差元大實際規則（避免兩邊漂移）。

    程式預設（TwFeeProfile）保留法定上限、不打折，當作與券商無關的通用值；
    設定檔另外寫捨去規則與零股最低；折扣預設 1.0（不打折），由使用的人自己改。
    改設定檔時要一起改這個測試。
    """
    root = Path(__file__).resolve().parents[1]
    expected = replace(
        YUANTA, fee_discount=1.0, fee_rounding="floor", tax_rounding="floor", odd_lot_fee_min=1.0
    )
    assert load_profile(root / "config" / "fees.toml") == expected


def test_synthetic_round_trip_fees():
    """合成數字：買 1000@100、賣 1000@110，六折、無條件捨去。"""
    prof = replace(YUANTA, fee_rounding="floor", tax_rounding="floor")
    assert tw_cost("BUY", 100, 1000, prof, date(2025, 1, 2)) == (85, 0)  # 85.5
    assert tw_cost("SELL", 110, 1000, prof, date(2025, 2, 3)) == (94, 330)  # 94.05
