"""碎股浮點誤差回歸測試：0.0881 FIFO 連減後變 0.08809999999999928，交易列表整頁報錯。"""

from tj.core.lots import fifo_allocate, qty_sub
from tj.core.pnl import FillLeg, compute_pnl


def test_fifo_fractional_no_float_residue():
    takes, left = fifo_allocate([0.2, 0.0881], 0.2881)
    assert takes == [0.2, 0.0881]
    assert left == 0.0


def test_qty_sub_exact():
    assert qty_sub(0.3, 0.2) == 0.1  # 浮點直接減是 0.09999999999999998
    assert qty_sub(5.2992, 5.2992) == 0.0


def test_pnl_tolerates_old_float_residue():
    legs = [FillLeg("BUY", 0.0881, 57.08), FillLeg("SELL", 0.08809999999999928, 56.47)]
    assert compute_pnl(legs) is not None
