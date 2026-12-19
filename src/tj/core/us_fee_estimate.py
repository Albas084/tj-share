"""手動輸入美股交易的費用估算：資料庫取歷史樣本＋明細文字。

計算全在 ``tj.core.us_fees``（``exchange_fee_history``、``us_estimate``）；本模組只負責
從資料庫取出已匯入的 IBKR 成交當樣本，以及把估算結果寫成 UI 顯示的拆解文字。

樣本口徑：
- 只取 ``source = 'ibkr'``、幣別 USD 的成交（手動輸入的不算，避免估算值回頭影響估算）。
- 匯入時一筆成交可能被拆成多筆 fills（外部編號「雜湊」「雜湊#2」…），先依原始編號加總
  股數與費用，還原成對帳單上的一筆成交再套規則（最低佣金是每筆算的）。
- 實際費用 = fee + other_cost（IBKR 對帳單 Comm/Fee 只有合計）；合計 ≤ 0 的略過。
- 分割產生的零股現金（外部編號 ``split-``）不是交易，略過。
"""

from __future__ import annotations

import sqlite3

from tj.core.us_fees import ExchangeFeeHistory, UsEstimate, UsFeeProfile, exchange_fee_history

_SAMPLE_SQL = """
SELECT side, MAX(price) AS price, SUM(quantity) AS qty, SUM(fee + other_cost) AS actual
FROM (
    SELECT side, price, quantity, fee, other_cost,
           CASE WHEN instr(external_id, '#') > 0
                THEN substr(external_id, 1, instr(external_id, '#') - 1)
                ELSE external_id END AS base_id
    FROM fills
    WHERE source = 'ibkr' AND currency = 'USD'
      AND external_id IS NOT NULL AND external_id NOT LIKE 'split-%'
)
GROUP BY base_id, side
HAVING SUM(fee + other_cost) > 0 AND SUM(quantity) > 0
"""


def ibkr_fee_samples(conn: sqlite3.Connection) -> list[tuple[str, float, float, float]]:
    """已匯入 IBKR 成交的 (side, price, qty, 實際費用合計)。"""
    return [(r[0], float(r[1]), float(r[2]), float(r[3])) for r in conn.execute(_SAMPLE_SQL)]


def ibkr_exchange_history(conn: sqlite3.Connection, profile: UsFeeProfile) -> ExchangeFeeHistory:
    """交易所費用每股歷史平均（沒有樣本時 per_share 為 None）。"""
    return exchange_fee_history(ibkr_fee_samples(conn), profile)


def source_label(est: UsEstimate) -> str:
    if est.exchange_source == "history":
        return f"歷史平均（{est.samples} 筆 IBKR 對帳單，每股 ${est.exchange_per_share}）"
    return f"設定檔估計值（每股 ${est.exchange_per_share}，無歷史資料；估計，非官方）"


def breakdown_text(est: UsEstimate) -> str:
    """一行拆解：佣金（規則）／交易所等費用（來源）／監管費。"""
    c = est.cost
    rule = "規則：股息再投資最低佣金取低" if est.drip else "規則"
    other = c.clearing + c.exchange + c.pass_through
    parts = [
        f"佣金 ${c.commission}（{rule}）",
        f"交易所等費用 ${other}（交易所 ${c.exchange}：{source_label(est)}；"
        f"清算 ${c.clearing}、轉嫁 ${c.pass_through}：規則）",
    ]
    if c.regulatory_fees:
        parts.append(
            f"監管費 ${c.regulatory_fees}（SEC ${c.sec_fee}＋FINRA TAF ${c.finra_taf}：規則）"
        )
    return "；".join(parts) + f"；合計 ${c.total}"
