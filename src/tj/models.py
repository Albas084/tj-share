"""資料類別：寫入資料庫用的成交輸入。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FillInput:
    """一筆手動輸入的成交。executed_at 必須是 UTC ISO 8601 字串（結尾 Z）。

    金額欄位（price、fee、tax、other_cost）都是原幣；fx_to_twd 為成交日「1 單位原幣 = 幾台幣」。
    美股慣例：fee = 券商費用（佣金＋清算＋交易所），tax = 0，other_cost = 監管費（SEC＋FINRA TAF）。
    """

    executed_at: str
    side: str  # 'BUY' / 'SELL'
    quantity: float
    price: float
    fee: float = 0.0
    tax: float = 0.0
    other_cost: float = 0.0
    exchange_tz: str = "Asia/Taipei"
    currency: str = "TWD"
    fx_to_twd: float | None = 1.0
    source: str = "manual"
    external_id: str | None = None
    fee_manual: bool = False  # True = 費用為手動輸入（以對帳單為準）
