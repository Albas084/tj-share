"""現金事件對應：同一筆股利在 CSV 與 Flex 的說明文字可能不同（大小寫、縮寫），雜湊就不同。

類別、日期、代號、幣別、金額（公司行動另加股數）都一樣時視為同一筆，沿用既有的 external_id，
避免重複記一次。一筆既有紀錄只能對應一次；雜湊本來就相同的優先，不會被別筆搶走。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import replace

from tj.importers.ibkr import CashEvent

TOLERANCE = 0.005


def _key(e: CashEvent) -> tuple:
    return (e.kind, e.event_date, e.symbol or "", e.currency)


def _same(a: CashEvent, b: CashEvent) -> bool:
    if _key(a) != _key(b) or abs(a.amount - b.amount) > TOLERANCE:
        return False
    if a.kind != "CORP_ACTION":
        return True
    return abs((a.quantity or 0.0) - (b.quantity or 0.0)) <= TOLERANCE


def _text(e: CashEvent) -> str:
    return "".join(c for c in e.description.casefold() if c.isalnum())


def adopt_ids(
    events: Sequence[CashEvent], existing: Iterable[CashEvent]
) -> tuple[list[CashEvent], int]:
    """回傳（換好 external_id 的事件, 靠內容對上的筆數）。說明文字相同的優先配對。"""
    old = list(existing)
    known = {e.external_id for e in old}
    batch = {e.external_id for e in events}
    free = [e for e in old if e.external_id not in batch]
    out = list(events)
    pending = [i for i, e in enumerate(out) if e.external_id not in known]
    adopted = 0
    for need_text in (True, False):
        for i in list(pending):
            e = out[i]
            match = next(
                (o for o in free if _same(e, o) and (not need_text or _text(e) == _text(o))), None
            )
            if match is None:
                continue
            free.remove(match)
            pending.remove(i)
            out[i] = replace(e, external_id=match.external_id)
            adopted += 1
    return out, adopted
