"""元大當沖辨識的純計算。

對帳單沒有標當沖，只能推測：同一份匯入（同帳戶）裡，同一天、同一代號有買也有賣，
重疊股數 = min(當日買進合計, 當日賣出合計) 視為當沖（零股照算）。

- 重疊股數依輸入順序分給當日的賣出（和買進）：前面的先分滿。
- 對帳單看不出盤中先後。先買後賣、先賣後買（當天之前沒有持股、現股不放空）都會落在「重疊股數」；
  若當天之前已有持股而實際是「先賣舊股、再買新股」，這裡仍會推測成當沖——
  費用核對用稅額反查：推測為當沖但實際稅額符合一般稅率，就標 ⚠。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from typing import Protocol

from tj.core.lots import EPS

DAYTRADE_TAG = "當沖"  # trade_tags 的 CUSTOM 標籤名


class _Exec(Protocol):
    external_id: str
    local_time: str
    symbol: str
    side: str
    quantity: float


def daytrade_quantities(executions: Iterable[_Exec]) -> dict[str, float]:
    """external_id → 推測為當沖的股數（只列 > 0 的；買賣兩邊都有）。"""
    groups: dict[tuple[str, str], list[_Exec]] = defaultdict(list)
    for e in executions:
        groups[(e.local_time[:10], e.symbol)].append(e)
    out: dict[str, float] = {}
    for execs in groups.values():
        buy = sum(e.quantity for e in execs if e.side == "BUY")
        sell = sum(e.quantity for e in execs if e.side == "SELL")
        overlap = min(buy, sell)
        if overlap <= EPS:
            continue
        for side in ("BUY", "SELL"):
            left = overlap
            for e in execs:
                if e.side != side or left <= EPS:
                    continue
                take = min(e.quantity, left)
                out[e.external_id] = out.get(e.external_id, 0.0) + take
                left -= take
    return out
