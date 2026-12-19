"""選擇權代號（IBKR 對帳單 Trades 寫法）解析與 yfinance／OCC 代號轉換（純計算）。

對帳單寫法：'NVDA 17DEC27 100 C' = 標的 NVDA、2027-12-17 到期、履約價 100、Call。
OCC 代號（yfinance 用）：'NVDA271217C00100000' = 標的＋YYMMDD＋C/P＋履約價×1000 補滿 8 碼。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

_MONTHS = {
    m: i
    for i, m in enumerate(
        ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"),
        start=1,
    )
}
_SYMBOL_RE = re.compile(
    r"^\s*([A-Z0-9.\-/]+)\s+(\d{2})([A-Z]{3})(\d{2})\s+(\d+(?:\.\d+)?)\s+([CP])\s*$"
)
DEFAULT_MULTIPLIER = 100.0


@dataclass(frozen=True)
class OptionSymbol:
    underlying: str
    expiry: date
    strike: float
    put_call: str  # 'C' / 'P'


def parse(symbol: str | None) -> OptionSymbol | None:
    """'NVDA 17DEC27 100 C' → OptionSymbol；不是選擇權寫法回傳 None。"""
    m = _SYMBOL_RE.match((symbol or "").upper())
    if not m:
        return None
    under, dd, mon, yy, strike, pc = m.groups()
    month = _MONTHS.get(mon)
    if month is None:
        return None
    try:
        expiry = date(2000 + int(yy), month, int(dd))
    except ValueError:
        return None
    return OptionSymbol(under, expiry, float(strike), pc)


def occ_ticker(symbol: str | None) -> str | None:
    """'NVDA 17DEC27 100 C' → 'NVDA271217C00100000'（yfinance 代號）；不是選擇權回傳 None。"""
    o = parse(symbol)
    if o is None:
        return None
    strike = round(o.strike * 1000)
    return f"{o.underlying}{o.expiry:%y%m%d}{o.put_call}{strike:08d}"


def is_assignment_or_exercise(code: str | None) -> bool:
    """對帳單 Code（以 ; 分隔）含 A（被指派）或 Ex（履約）。Ep（到期作廢）不算。"""
    return any(c.strip() in ("A", "Ex") for c in (code or "").split(";"))
