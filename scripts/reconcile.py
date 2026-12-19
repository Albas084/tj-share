"""每月對帳卡（終端機版）。uv run python scripts/reconcile.py [--month 2026-11] [--account IBKR]

- 只讀資料庫。預設只印百分比差與可能原因，不印金額；要金額加 --amounts。
- 只描述歷史數字，不是投資建議。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tj import config, db
from tj.core import reconcile as rc
from tj.reconcile import build_cards, reconcile_accounts


def card_lines(card: rc.Card, amounts: bool = False) -> list[str]:
    head = (
        f"{rc.STATUS_ICON[card.status]} {card.account} {card.month}：{rc.STATUS_TEXT[card.status]}"
    )
    lines = [head]
    if not card.has_statement:
        return lines
    reasons = card.reasons()
    for i in card.items:
        if i.status == rc.NA:
            continue
        line = f"  {rc.STATUS_ICON[i.status]} {i.label} 差 {rc.fmt_pct(i.pct)}"
        if amounts:
            line += f"（日誌 {i.journal:,.2f}／對帳單 {i.broker:,.2f} {i.unit}）"
        if i.key in reasons:
            line += " ← " + "；".join(reasons[i.key])
        lines.append(line)
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="每月對帳卡")
    ap.add_argument("--db", type=Path, default=None)
    ap.add_argument("--month", default=None, help="YYYY-MM；不給＝全部月份")
    ap.add_argument("--account", default=None, help="帳戶名稱；不給＝全部帳戶")
    ap.add_argument("--amounts", action="store_true", help="也印金額")
    args = ap.parse_args(argv)
    conn = db.connect(str(args.db or config.db_path()))
    db.init_db(conn)
    accounts = [args.account] if args.account else reconcile_accounts(conn)
    for acct in accounts:
        for card in build_cards(conn, acct):
            if args.month and card.month != args.month:
                continue
            print("\n".join(card_lines(card, args.amounts)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
