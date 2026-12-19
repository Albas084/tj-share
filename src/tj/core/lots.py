"""FIFO 配對的純計算（匯入券商成交時用）。

現有損益計算（``tj.core.pnl.compute_pnl``）一筆交易只接受「一買一賣、數量相同」，
所以匯入時用 FIFO 把成交拆成一批一批：每批 = 一筆開倉成交（或其一部分）＋一筆等量平倉成交。
費用依股數比例分攤，最後一份拿餘數，總和不變。
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

EPS = 1e-9


def split_amount(total: float, part_qty: float, whole_qty: float) -> tuple[float, float]:
    """把 total 依 part_qty / whole_qty 拆成（這份, 剩下），兩份加起來剛好等於 total。

    用十進位計算，捨入到 1e-8，避免浮點誤差累積。
    """
    if whole_qty <= 0:
        raise ValueError("whole_qty 必須大於 0")
    if part_qty >= whole_qty - EPS:
        return float(total), 0.0
    t = Decimal(str(total))
    part = (t * Decimal(str(part_qty)) / Decimal(str(whole_qty))).quantize(Decimal("1e-8"))
    return float(part), float(t - part)


def split_adjust(qty: float, price: float, new: float, old: float) -> tuple[float, float]:
    """分割「新 for 舊」後的（股數, 每股成本）：股數 × 新/舊、每股成本 ÷ 新/舊，總成本不變。

    用十進位計算；股數保留小數（除不盡的零股由呼叫端依對帳單處理），價格捨入到 1e-10。
    例 1 for 10：1000 股 @5 → 100 股 @50；4 for 1：100 股 @10 → 400 股 @2.5。
    """
    if new <= 0 or old <= 0:
        raise ValueError("分割比例必須大於 0")
    n, o = Decimal(str(new)), Decimal(str(old))
    q = (Decimal(str(qty)) * n / o).quantize(Decimal("1e-10")).normalize()
    p = (Decimal(str(price)) * o / n).quantize(Decimal("1e-10"))
    return float(q), float(p)


def fifo_allocate(lot_qtys: Sequence[float], qty: float) -> tuple[list[float], float]:
    """用 qty 依序沖銷各批未平倉數量（先進先出）。

    回傳（每批沖銷量，只列到用完為止；沒沖完的剩餘量）。剩餘量 > 0 代表要開新倉（反向）。
    """
    if qty <= 0:
        raise ValueError("qty 必須大於 0")
    # 用十進位相減：碎股（如 0.0881）用浮點連減會變成 0.08809999999999928，
    # 之後跟買進股數對不上，損益計算會報「買賣數量不同」
    takes: list[float] = []
    remaining = Decimal(str(qty))
    for lot in lot_qtys:
        if remaining <= Decimal(str(EPS)):
            break
        take = min(remaining, Decimal(str(lot)))
        takes.append(float(take))
        remaining -= take
    return takes, (float(remaining) if remaining > Decimal(str(EPS)) else 0.0)


def qty_sub(a: float, b: float) -> float:
    """股數相減（十進位，捨入到 1e-10），避免碎股浮點誤差。"""
    return float((Decimal(str(a)) - Decimal(str(b))).quantize(Decimal("1e-10")).normalize())
