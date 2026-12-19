"""台股配股／減資：日誌的 0 元股數調整和價格庫的分割比例，同一次只能調一次。"""

from datetime import date

import pytest

from tj import portfolio_data as pdata
from tj.core import portfolio as pf

ACCT = "元大"
CAL = [
    date(2025, 1, 2),
    date(2025, 2, 3),
    date(2025, 3, 3),
    date(2025, 4, 1),
    date(2025, 5, 2),
    date(2025, 6, 30),
    date(2025, 10, 31),
]
BUY_DAY, EX_DAY = CAL[0], CAL[2]


def _fill(day, side, qty, price=0.0, symbol="TEST", account=ACCT, market="TW"):
    return pf.Fill(day, account, symbol, market, side, qty, price)


def _prices(splits, symbol="TEST", market="TW"):
    return {(symbol, market): {d: pf.PriceBar(100.0, 0.0, splits.get(d, 1.0)) for d in CAL}}


def _qty(fills, prices):
    """照 build() 的順序跑一次，回傳 {(帳戶, 日期): 股數}。"""
    fixed, rule, skipped = pdata.match_tw_adjustments(fills, prices)
    openings = pf.infer_openings(fixed, prices, rule)
    reb = pf.rebuild_daily(fixed + openings, prices, CAL, apply_split=rule)
    q = {(r.account, r.date): r.qty for r in reb.daily.itertuples()}
    return q, skipped


@pytest.mark.parametrize(
    ("held", "ratio", "side", "adj", "after"),
    [
        (6000, 1.05, "BUY", 300, 6300),  # 配股
        (4000, 0.92, "SELL", 320, 3680),  # 減資
        (1000, 1.0267, "BUY", 26, 1026),  # 不足 1 股捨去（理論 26.7 股）
    ],
)
@pytest.mark.parametrize("adj_day", [CAL[3], CAL[5]])  # 除權後 29 天、119 天
def test_month_end_adjustment_counts_once_on_ex_day(held, ratio, side, adj, after, adj_day):
    fills = [_fill(BUY_DAY, "BUY", held, 100.0), _fill(adj_day, side, adj)]
    q, skipped = _qty(fills, _prices({EX_DAY: ratio}))
    assert q[ACCT, CAL[1]] == held
    assert q[ACCT, EX_DAY] == after  # 除權日當天就調好，不等到月底
    assert q[ACCT, CAL[-1]] == after  # 只調一次
    assert skipped == ["TEST"]


def test_adjustment_split_into_several_lots_is_summed():
    fills = [
        _fill(BUY_DAY, "BUY", 4000, 100.0),
        _fill(CAL[5], "SELL", 200),
        _fill(CAL[5], "SELL", 120),
    ]
    q, _ = _qty(fills, _prices({EX_DAY: 0.92}))
    assert q[ACCT, EX_DAY] == q[ACCT, CAL[-1]] == 3680


def test_sell_between_ex_day_and_adjustment_uses_holding_before_ex_day():
    fills = [
        _fill(BUY_DAY, "BUY", 6000, 100.0),
        _fill(CAL[3], "SELL", 5000, 100.0),
        _fill(CAL[5], "BUY", 300),
    ]
    q, _ = _qty(fills, _prices({EX_DAY: 1.05}))
    assert q[ACCT, EX_DAY] == 6300 and q[ACCT, CAL[-1]] == 1300


@pytest.mark.parametrize(
    ("side", "adj", "adj_day"),
    [
        ("BUY", 50, CAL[3]),  # 股數對不上（理論 300 股），就算只差 29 天也不配
        ("SELL", 300, CAL[3]),  # 方向相反
        ("BUY", 300, CAL[6]),  # 隔 242 天，太久
    ],
)
def test_unrelated_adjustment_is_not_matched(side, adj, adj_day):
    fills = [_fill(BUY_DAY, "BUY", 6000, 100.0), _fill(adj_day, side, adj)]
    q, skipped = _qty(fills, _prices({EX_DAY: 1.05}))
    assert q[ACCT, EX_DAY] == pytest.approx(6300)  # 價格庫的配股照算
    assert q[ACCT, CAL[-1]] == pytest.approx(6300 + (adj if side == "BUY" else -adj))
    assert skipped == []


def test_one_adjustment_matches_only_one_split():
    """前一次配股日誌沒記、後一次有記：各調一次，不會一筆調整擋掉兩次配股。"""
    fills = [_fill(BUY_DAY, "BUY", 1000, 100.0), _fill(CAL[5], "BUY", 220)]
    q, _ = _qty(fills, _prices({EX_DAY: 1.1, CAL[4]: 1.2}))
    assert q[ACCT, EX_DAY] == pytest.approx(1100)
    assert q[ACCT, CAL[4]] == pytest.approx(1320)
    assert q[ACCT, CAL[-1]] == pytest.approx(1320)


def test_other_account_and_us_splits_are_untouched():
    fills = [
        _fill(BUY_DAY, "BUY", 6000, 100.0),
        _fill(CAL[5], "BUY", 300),
        _fill(BUY_DAY, "BUY", 2000, 100.0, account="別家"),
    ]
    q, _ = _qty(fills, _prices({EX_DAY: 1.05}))
    assert q[ACCT, CAL[-1]] == 6300
    assert q["別家", CAL[-1]] == pytest.approx(2100)  # 這個帳戶沒記調整 → 照價格庫

    us = [_fill(BUY_DAY, "BUY", 10, 100.0, market="US"), _fill(CAL[3], "BUY", 10, market="US")]
    q, _ = _qty(us, _prices({EX_DAY: 2.0}, market="US"))
    assert q[ACCT, EX_DAY] == 20 and q[ACCT, CAL[-1]] == 30


def test_opening_holding_is_included_when_matching():
    """日誌開始前就持有的股數（推算期初）也算進除權日前的持股。"""
    fills = [
        _fill(BUY_DAY, "BUY", 1000, 100.0),
        _fill(CAL[5], "BUY", 300),
        _fill(CAL[6], "SELL", 6300, 100.0),
    ]
    q, _ = _qty(fills, _prices({EX_DAY: 1.05}))
    assert q[ACCT, CAL[1]] == 6000 and q[ACCT, EX_DAY] == 6300 and q[ACCT, CAL[-1]] == 0
