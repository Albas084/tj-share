import pytest

from tj.core.pnl import FillLeg, compute_pnl, return_pct, summarize


def test_profit_without_fees():
    pnl = compute_pnl([FillLeg("BUY", 1000, 100), FillLeg("SELL", 1000, 110)])
    assert pnl.gross_pnl == 10_000
    assert pnl.total_cost == 0
    assert pnl.net_pnl == 10_000


def test_loss_without_fees():
    pnl = compute_pnl([FillLeg("BUY", 1000, 100), FillLeg("SELL", 1000, 95)])
    assert pnl.gross_pnl == -5_000
    assert pnl.net_pnl == -5_000


def test_with_fees_m1_acceptance_example():
    """04-MVP計畫 M1 驗收：買 2330 1000@600、賣 @620、手續費 855+884、稅 1860 → 16401。"""
    pnl = compute_pnl(
        [
            FillLeg("BUY", 1000, 600, fee=855),
            FillLeg("SELL", 1000, 620, fee=884, tax=1860),
        ]
    )
    assert pnl.gross_pnl == 20_000
    assert pnl.total_cost == 3_599
    assert pnl.net_pnl == 16_401


def test_fees_turn_small_profit_into_loss():
    pnl = compute_pnl(
        [FillLeg("BUY", 1000, 50, fee=71), FillLeg("SELL", 1000, 50.1, fee=71, tax=150)]
    )
    assert pnl.gross_pnl == pytest.approx(100)
    assert pnl.net_pnl == pytest.approx(-192)


def test_other_cost_included():
    pnl = compute_pnl(
        [FillLeg("BUY", 10, 100, other_cost=5), FillLeg("SELL", 10, 100, other_cost=-2)]
    )
    assert pnl.total_cost == 3
    assert pnl.net_pnl == -3


def test_open_trade_returns_none():
    assert compute_pnl([FillLeg("BUY", 1000, 600, fee=855)]) is None


def test_quantity_mismatch_rejected():
    with pytest.raises(ValueError):
        compute_pnl([FillLeg("BUY", 1000, 600), FillLeg("SELL", 500, 620)])


def test_multiple_buys_rejected_in_m1():
    with pytest.raises(ValueError):
        compute_pnl([FillLeg("BUY", 500, 600), FillLeg("BUY", 500, 610)])


def test_invalid_side_rejected():
    with pytest.raises(ValueError):
        compute_pnl([FillLeg("HOLD", 1, 1)])


def test_return_pct_none_cases():
    assert return_pct(None, 100) is None
    assert return_pct(10, 0) is None


# ---- 美股：匯率換算 ----------------------------------------------------------
def test_usd_trade_twd_conversion_includes_fx_change():
    """買 10@100 匯率 32、賣 10@110 匯率 30；費用 1＋1、監管費 0.05。"""
    pnl = compute_pnl(
        [
            FillLeg("BUY", 10, 100, fee=1, fx_to_twd=32),
            FillLeg("SELL", 10, 110, fee=1, other_cost=0.05, fx_to_twd=30),
        ]
    )
    assert pnl.net_pnl == pytest.approx(97.95)
    assert pnl.cost_basis_twd == pytest.approx(1001 * 32)
    # (1100 − 1.05) × 30 − 1001 × 32 = 32968.5 − 32032 = 936.5（美元賺、台幣升值吃掉一部分）
    assert pnl.net_pnl_twd == pytest.approx(936.5)


def test_missing_fx_gives_no_twd():
    pnl = compute_pnl([FillLeg("BUY", 1, 10, fx_to_twd=None), FillLeg("SELL", 1, 11, fx_to_twd=30)])
    assert pnl.net_pnl == 1
    assert pnl.net_pnl_twd is None


def test_summarize_by_currency_then_twd_total():
    rows = [
        {"status": "CLOSED", "currency": "TWD", "net_pnl": 16401, "dividend": 0,
         "net_pnl_twd": 16401, "dividend_twd": 0},
        {"status": "CLOSED", "currency": "USD", "net_pnl": 97.95, "dividend": 5,
         "net_pnl_twd": 936.5, "dividend_twd": 150},
        {"status": "OPEN", "currency": "USD", "net_pnl": None},
        {"status": "CLOSED", "currency": "USD", "net_pnl": 10, "dividend": 0,
         "net_pnl_twd": None, "dividend_twd": None},
    ]  # fmt: skip
    s = summarize(rows)
    assert set(s.by_currency) == {"TWD", "USD"}
    usd = s.by_currency["USD"]
    assert usd.count == 2
    assert usd.net_pnl == pytest.approx(107.95)
    assert usd.net_with_dividend == pytest.approx(112.95)
    assert usd.missing_fx == 1
    assert s.twd_net == pytest.approx(17_337.5)
    assert s.twd_net_with_dividend == pytest.approx(17_487.5)


def test_summarize_with_dividend_uses_after_tax():
    """#106：首頁含息合計和單筆一樣用稅後股利（淨損益 100、股利 10、稅 3 → 107）。"""
    rows = [
        {"status": "CLOSED", "currency": "USD", "net_pnl": 100, "dividend": 10,
         "dividend_tax": 3, "net_pnl_twd": 3000, "dividend_twd": 300,
         "dividend_net_twd": 210},
    ]  # fmt: skip
    s = summarize(rows)
    assert s.by_currency["USD"].net_with_dividend == pytest.approx(107)
    assert s.twd_net_with_dividend == pytest.approx(3210)


def test_synthetic_round_trip_pnl_and_returns():
    """合成數字：報酬率分「不含息」與「含息」兩種。"""
    pnl = compute_pnl(
        [FillLeg("BUY", 1000, 100, fee=85), FillLeg("SELL", 1000, 110, fee=94, tax=330)]
    )
    assert pnl.cost_basis == 100_085
    assert pnl.net_pnl == 9_491
    assert pnl.net_pnl_twd == 9_491
    assert round(return_pct(pnl.net_pnl, pnl.cost_basis) * 100, 2) == 9.48
    assert round(return_pct(pnl.net_pnl, pnl.cost_basis, 1000) * 100, 2) == 10.48
