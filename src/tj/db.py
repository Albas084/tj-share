"""SQLite 存取：唯一直接寫 SQL 的地方。

- init_db()：依序套用 migrations/NNN_*.sql，版本記在 schema_version。
- add_trade_with_fills()：新增一筆交易與其成交。
- list_trades()：列出交易與損益（損益由 tj.core.pnl 計算）。
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from tj import config
from tj.core.daytrade import DAYTRADE_TAG
from tj.core.fx import FX_SOURCE_CBC, FX_SOURCE_CBC_CARRIED, FxTable, fx_source_label
from tj.core.lots import EPS, fifo_allocate, qty_sub, split_adjust, split_amount
from tj.core.plan import (
    EquitySnapshot,
    auto_flags,
    exact_amount,
    holding_days,
    pct_of_equity,
    pick_snapshot,
    snapshot_dict,
)
from tj.core.pnl import FillLeg, compute_pnl, return_pct
from tj.core.review import (
    EXIT_REASONS,
    FOLLOWED_PLAN,
    dump_emotions,
    initial_risk,
    parse_emotions,
    r_multiple,
    validate_choice,
)
from tj.models import FillInput
from tj.timeutil import local_date

if TYPE_CHECKING:
    from tj.importers.ibkr import CashEvent, Execution
    from tj.trade_plans import PlanMatches

_MIGRATION_RE = re.compile(r"^(\d{3})_.+\.sql$")


def connect(
    path: str | Path | None = None, *, check_same_thread: bool = True
) -> sqlite3.Connection:
    """開啟連線（自動建立資料夾、開啟外鍵）。

    Streamlit 用 st.cache_resource 共用一條連線，而每次 rerun 可能在不同執行緒，
    所以 UI 要傳 check_same_thread=False（單人本機使用，寫入都包在 `with conn:` 交易內）。
    """
    p = Path(path) if path is not None else config.db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def current_version(conn: sqlite3.Connection) -> int:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'"
    ).fetchone()
    if not exists:
        return 0
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return int(row[0] or 0)


def _migrations(migrations_dir: Path) -> list[tuple[int, Path]]:
    found = []
    for f in sorted(migrations_dir.glob("*.sql")):
        m = _MIGRATION_RE.match(f.name)
        if m:
            found.append((int(m.group(1)), f))
    return found


def init_db(conn: sqlite3.Connection, migrations_dir: str | Path | None = None) -> int:
    """套用尚未套用的 migration，回傳目前 schema 版本。每個 migration 一個交易。"""
    mdir = Path(migrations_dir) if migrations_dir is not None else config.MIGRATIONS_DIR
    version = current_version(conn)
    for num, path in _migrations(mdir):
        if num <= version:
            continue
        sql = path.read_text(encoding="utf-8")
        try:
            conn.executescript(
                "BEGIN;\n"
                + sql
                + f"\nINSERT INTO schema_version (version) VALUES ({num});\nCOMMIT;"
            )
        except sqlite3.Error:
            if conn.in_transaction:
                conn.rollback()
            raise
        version = num
    return version


_ACCOUNT_NUMBER_RE = re.compile(r"\d{7,}")


def validate_account_name(name: str) -> str:
    """帳戶名稱只能是券商名稱或分類名（元大、IBKR-短期…）。

    看起來像帳號（連續 7 碼以上數字，忽略連字號與空白）就拒絕。
    """
    name = (name or "").strip()
    if not name:
        raise ValueError("帳戶名稱不可空白")
    if _ACCOUNT_NUMBER_RE.search(name.replace("-", "").replace(" ", "")):
        raise ValueError("帳戶名稱看起來像帳號（連續 7 碼以上數字）；請只填券商名稱或分類名")
    return name


def get_or_create_account(conn: sqlite3.Connection, name: str) -> int:
    row = conn.execute("SELECT id FROM accounts WHERE name = ?", (name,)).fetchone()
    if row:
        return int(row["id"])
    name = validate_account_name(name)
    return int(conn.execute("INSERT INTO accounts (name) VALUES (?)", (name,)).lastrowid)


def create_account(conn: sqlite3.Connection, name: str) -> int:
    with conn:
        return get_or_create_account(conn, validate_account_name(name))


def list_accounts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """帳戶（依名稱排序），含風險上限設定。不含 broker／note 以外的個資（本來就不存帳號）。"""
    rows = conn.execute(
        "SELECT id, name, base_ccy, max_risk_pct, max_position_pct, stop_tolerance_pct"
        " FROM accounts ORDER BY name"
    ).fetchall()
    return [dict(r) for r in rows]


def account_names(conn: sqlite3.Connection) -> list[str]:
    return [a["name"] for a in list_accounts(conn)]


def _account_id(conn: sqlite3.Connection, account: str) -> int:
    row = conn.execute("SELECT id FROM accounts WHERE name = ?", (account,)).fetchone()
    if row is None:
        raise ValueError(f"找不到帳戶 {account!r}")
    return int(row["id"])


def _opt_pct(value: float | None, name: str) -> float | None:
    if value is None or value == 0:
        return None
    if value < 0 or value > 100:
        raise ValueError(f"{name} 必須在 0～100 之間")
    return float(value)


def update_account_limits(
    conn: sqlite3.Connection,
    account: str,
    *,
    max_risk_pct: float | None = None,
    max_position_pct: float | None = None,
    stop_tolerance_pct: float | None = 0.0,
) -> None:
    """整組覆寫帳戶的上限設定（單位 %；None／0 = 未設）。容許值 None 視為 0。"""
    tol = float(stop_tolerance_pct or 0.0)
    if tol < 0 or tol > 100:
        raise ValueError("停損容許值必須在 0～100 之間")
    values = (
        _opt_pct(max_risk_pct, "單筆風險上限 %"),
        _opt_pct(max_position_pct, "單一倉位上限 %"),
        tol,
    )
    with conn:
        aid = _account_id(conn, account)
        conn.execute(
            "UPDATE accounts SET max_risk_pct = ?, max_position_pct = ?, stop_tolerance_pct = ?"
            " WHERE id = ?",
            (*values, aid),
        )


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def set_equity_snapshot(
    conn: sqlite3.Connection, account: str, as_of: str, equity: float, currency: str
) -> None:
    """新增或覆寫某帳戶某日的權益快照（同帳戶同日只留一筆）。"""
    if not _DATE_RE.match(as_of or ""):
        raise ValueError("日期格式應為 YYYY-MM-DD")
    if equity is None or equity <= 0:
        raise ValueError("帳戶權益必須大於 0")
    currency = (currency or "").strip().upper()
    if currency not in ("TWD", "USD"):
        raise ValueError("幣別目前只支援 TWD、USD")
    with conn:
        aid = _account_id(conn, account)
        conn.execute(
            "INSERT INTO account_equity (account_id, as_of, equity, currency) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (account_id, as_of) DO UPDATE SET"
            " equity = excluded.equity, currency = excluded.currency",
            (aid, as_of, float(equity), currency),
        )


def delete_equity_snapshot(conn: sqlite3.Connection, account: str, as_of: str) -> None:
    with conn:
        aid = _account_id(conn, account)
        conn.execute("DELETE FROM account_equity WHERE account_id = ? AND as_of = ?", (aid, as_of))


def list_equity_snapshots(conn: sqlite3.Connection, account: str | None = None) -> list[dict]:
    """權益快照（新到舊）。account 省略 = 全部帳戶。"""
    sql = (
        "SELECT a.name AS account, e.as_of, e.equity, e.currency FROM account_equity e"
        " JOIN accounts a ON a.id = e.account_id"
    )
    params: tuple = ()
    if account is not None:
        sql += " WHERE a.name = ?"
        params = (account,)
    sql += " ORDER BY e.as_of DESC, a.name"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _snapshots_by_account(conn: sqlite3.Connection) -> dict[int, list[EquitySnapshot]]:
    out: dict[int, list[EquitySnapshot]] = {}
    for r in conn.execute("SELECT account_id, as_of, equity, currency FROM account_equity"):
        out.setdefault(int(r["account_id"]), []).append(
            EquitySnapshot(r["as_of"], float(r["equity"]), r["currency"])
        )
    return out


def get_or_create_instrument(
    conn: sqlite3.Connection,
    symbol: str,
    market: str,
    currency: str = "TWD",
    asset_type: str = "STOCK",
    name: str | None = None,
    *,
    multiplier: float = 1.0,
    underlying: str | None = None,
    expiry: str | None = None,
    strike: float | None = None,
    put_call: str | None = None,
) -> int:
    """取得或新增標的。選擇權（asset_type='OPTION'）另存乘數、標的、到期日、履約價、C/P（014）。"""
    row = conn.execute(
        "SELECT id FROM instruments WHERE symbol = ? AND market = ?", (symbol, market)
    ).fetchone()
    if row:
        if name:  # 補上原本沒有的名稱（對帳單描述）；已有名稱不覆蓋
            conn.execute(
                "UPDATE instruments SET name = ? WHERE id = ? AND (name IS NULL OR name = '')",
                (name, row["id"]),
            )
        return int(row["id"])
    if asset_type != "OPTION":
        # 股票只寫舊欄位：014 之前的資料庫（升級途中）也能用；乘數等走預設值
        cur = conn.execute(
            "INSERT INTO instruments (symbol, market, name, asset_type, currency)"
            " VALUES (?, ?, ?, ?, ?)",
            (symbol, market, name, asset_type, currency),
        )
        return int(cur.lastrowid)
    cur = conn.execute(
        "INSERT INTO instruments (symbol, market, name, asset_type, currency,"
        " multiplier, underlying, expiry, strike, put_call)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            symbol,
            market,
            name,
            asset_type,
            currency,
            multiplier,
            underlying,
            expiry,
            strike,
            put_call,
        ),
    )
    return int(cur.lastrowid)


MARKET_CURRENCY = {"TW": "TWD", "TWO": "TWD", "US": "USD"}

# 交易來源：由成交的 fills.source 判斷（008 說明）
SOURCE_LABELS = {"manual": "手動", "ibkr": "IBKR 匯入", "yuanta": "元大匯入"}
_TRADE_SOURCE_SQL = (
    "COALESCE((SELECT f.source FROM fills f WHERE f.trade_id = t.id"
    " ORDER BY f.executed_at, f.id LIMIT 1), 'manual')"
)


def stock_label(symbol: str, name: str | None) -> str:
    """列表與摘要裡的股票一律「代號＋名稱」；沒有名稱才只寫代號。"""
    name = (name or "").strip()
    return f"{symbol} {name}" if name and name != symbol else symbol


def fx_note(currency: str, fills: Sequence[Any]) -> str:
    """台幣損益旁的匯率來源說明：台幣交易空字串；外幣依每筆成交的 fx_source 列出（去重）。"""
    if currency == "TWD":
        return ""
    parts: list[str] = []
    for f in fills:
        if f["fx_to_twd"] is None:
            label = "缺匯率"
        else:
            label = fx_source_label(f["fx_source"], f["fx_date"])
        side = "買" if f["side"] == "BUY" else "賣"
        text = f"{side}：{label}"
        if text not in parts:
            parts.append(text)
    return "；".join(parts)


def source_label(source: str) -> str:
    return SOURCE_LABELS.get(source, source)


def fee_source_label(source: str, fee_manual: bool) -> str:
    """交易列表「費用來源」：匯入的＝對帳單實際費用；自己 key 的分「手動」（覆寫）／「試算」。"""
    if source != "manual":
        return "對帳單"
    return "手動" if fee_manual else "試算"


def instrument_names(conn: sqlite3.Connection) -> dict[str, str]:
    """{代號: 名稱}（標的資料裡有名稱的）。同代號多個市場時取第一個有名稱的。"""
    names: dict[str, str] = {}
    for r in conn.execute(
        "SELECT symbol, name FROM instruments WHERE name IS NOT NULL AND name <> '' ORDER BY id"
    ):
        names.setdefault(r["symbol"], r["name"])
    return names


def set_possible_duplicate(conn: sqlite3.Connection, trade_ids: Sequence[int], value: bool) -> int:
    """手動設定／清除「可能重複」標記，回傳更新筆數。"""
    ids = [int(i) for i in trade_ids]
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    with conn:
        cur = conn.execute(
            f"UPDATE trades SET possible_duplicate = ?, updated_at = datetime('now')"
            f" WHERE id IN ({marks})",
            (1 if value else 0, *ids),
        )
    return cur.rowcount


def _check_fills(fills: Sequence[FillInput], market: str, currency: str) -> None:
    if market not in MARKET_CURRENCY:
        raise ValueError(f"不支援的市場 {market!r}（目前支援 TW、TWO、US）")
    if MARKET_CURRENCY[market] != currency:
        raise ValueError(f"市場 {market} 的幣別應為 {MARKET_CURRENCY[market]}，收到 {currency}")
    for f in fills:
        if f.currency != currency:
            raise ValueError(f"成交幣別 {f.currency} 與商品幣別 {currency} 不一致")
        if currency == "TWD":
            if f.fx_to_twd not in (None, 1, 1.0):
                raise ValueError("台幣交易的 fx_to_twd 必須是 1")
        elif f.fx_to_twd is None or f.fx_to_twd <= 0:
            raise ValueError(f"{currency} 交易必須填成交日匯率 fx_to_twd（> 0）")


def add_trade_with_fills(
    conn: sqlite3.Connection,
    *,
    account: str,
    symbol: str,
    market: str,
    fills: Sequence[FillInput],
    asset_type: str = "STOCK",
    currency: str | None = None,
    planned_stop: float | None = None,
    setup_note: str | None = None,
    dividend: float = 0.0,
    planned_target: float | None = None,
    planned_entry: float | None = None,
    invalidation: str | None = None,
    planned_holding_days: int | None = None,
    commit: bool = True,
) -> int:
    """新增一筆做多交易（一買＋選填一賣），回傳 trade_id。整筆在同一交易中寫入。

    commit=False：不自己開交易／commit，由呼叫端的 ``with conn`` 包住（和其他寫入同一交易）。

    currency 省略時依市場決定（TW/TWO → TWD、US → USD）。dividend 為配息總額（原幣）。
    計畫欄位（停損、目標、計畫進場價、失效條件、預計持有天數）都選填；0／空白 = 未填。
    """
    plan = (
        _opt_positive(planned_stop, "計畫停損價"),
        _opt_positive(planned_target, "計畫目標價"),
        _opt_positive(planned_entry, "計畫進場價"),
        (invalidation or "").strip() or None,
        _opt_days(planned_holding_days),
    )
    symbol = symbol.strip().upper()
    if not symbol:
        raise ValueError("symbol 不可空白")
    market = market.strip().upper()
    currency = currency or MARKET_CURRENCY.get(market, "TWD")
    _check_fills(fills, market, currency)
    if dividend is None or dividend < 0:
        raise ValueError("配息不可為負數")
    # 先用核心邏輯驗證（M1：一買一賣、數量相同），不合法就不寫入
    pnl = compute_pnl(
        FillLeg(f.side, f.quantity, f.price, f.fee, f.tax, f.other_cost, f.fx_to_twd) for f in fills
    )
    if fills[0].side.upper() != "BUY":
        raise ValueError("M1 只支援做多：第一筆必須是買進")
    buy_times = [f.executed_at for f in fills if f.side.upper() == "BUY"]
    sell_times = [f.executed_at for f in fills if f.side.upper() == "SELL"]
    if sell_times and min(sell_times) < max(buy_times):
        raise ValueError("賣出時間早於買進時間")
    status = "OPEN" if pnl is None else "CLOSED"

    with conn if commit else nullcontext():
        account_id = get_or_create_account(conn, account)
        instrument_id = get_or_create_instrument(conn, symbol, market, currency, asset_type)
        trade_id = int(
            conn.execute(
                "INSERT INTO trades (account_id, instrument_id, direction, status,"
                " planned_stop, planned_target, planned_entry, invalidation,"
                " planned_holding_days, setup_note, dividend)"
                " VALUES (?, ?, 'LONG', ?, ?, ?, ?, ?, ?, ?, ?)",
                (account_id, instrument_id, status, *plan, setup_note, dividend),
            ).lastrowid
        )
        conn.executemany(
            "INSERT INTO fills (trade_id, account_id, instrument_id, executed_at, exchange_tz,"
            " side, quantity, price, currency, fee, tax, other_cost, fx_to_twd, source,"
            " external_id, fee_manual)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    trade_id,
                    account_id,
                    instrument_id,
                    f.executed_at,
                    f.exchange_tz,
                    f.side.upper(),
                    f.quantity,
                    f.price,
                    f.currency,
                    f.fee,
                    f.tax,
                    f.other_cost,
                    1.0 if currency == "TWD" else f.fx_to_twd,
                    f.source,
                    f.external_id,
                    int(f.fee_manual),
                )
                for f in fills
            ],
        )
    return trade_id


def leg_quantity(legs: Sequence[Any]) -> float | None:
    """多筆成交腿的總股數；沒有腿回 None。只有一筆時直接回原值。"""
    if not legs:
        return None
    if len(legs) == 1:
        return legs[0]["quantity"]
    return sum(leg["quantity"] for leg in legs)


def leg_average(legs: Sequence[Any], key: str) -> float | None:
    """多筆成交腿依股數加權的平均（價格、匯率）；沒有腿或任一筆缺值回 None。

    只有一筆時直接回原值、不經乘除，一開一平的交易結果和逐筆取值完全相同。
    """
    if not legs:
        return None
    if len(legs) == 1:
        return legs[0][key]
    if any(leg[key] is None for leg in legs):
        return None
    qty = sum(leg["quantity"] for leg in legs)
    if not qty:
        return None
    return sum(leg[key] * leg["quantity"] for leg in legs) / qty


def _times(amount: float | None, mult: float) -> float | None:
    return amount * mult if amount is not None and mult != 1 else amount


def list_trades(conn: sqlite3.Connection, account: str | None = None) -> list[dict[str, Any]]:
    """列出交易（新到舊），含原幣與台幣損益、報酬率（不含息／含息）。未平倉損益為 None。

    account 有給時只列該帳戶。配息換算台幣用賣出那筆的匯率（未平倉用買進那筆）——暫定做法。
    數量＝開倉腿總股數；進場／出場價與匯率＝開倉／平倉腿依股數加權平均（leg_average）。
    另含計畫欄位、倉位 %／風險 %（依權益快照，算不出來為 None）與自動檢查標記（tj.core.plan）。
    """
    sql = (
        "SELECT t.id, t.direction, t.status, t.planned_stop, t.planned_target,"
        " t.planned_entry, t.invalidation, t.planned_holding_days, t.setup_note, t.dividend,"
        " t.dividend_tax, t.initial_risk, t.exit_reason, t.emotion_entry, t.emotion_exit,"
        " t.emotion_score,"
        " t.followed_plan, t.rating, t.review, t.account_id, t.possible_duplicate,"
        f" {_TRADE_SOURCE_SQL} AS source,"
        " i.symbol, i.name AS instrument_name, i.market, i.asset_type, i.currency,"
        " i.multiplier,"
        " a.name AS account,"
        " a.max_risk_pct, a.max_position_pct, a.stop_tolerance_pct"
        " FROM trades t"
        " JOIN instruments i ON i.id = t.instrument_id"
        " JOIN accounts a ON a.id = t.account_id"
    )
    params: tuple = ()
    if account is not None:
        sql += " WHERE a.name = ?"
        params = (account,)
    trades = conn.execute(sql + " ORDER BY t.id DESC", params).fetchall()
    snapshots = _snapshots_by_account(conn)
    result = []
    for t in trades:
        fills = conn.execute(
            "SELECT * FROM fills WHERE trade_id = ? ORDER BY executed_at, id", (t["id"],)
        ).fetchall()
        mult = float(t["multiplier"] or 1.0)  # 選擇權每口股數（股票 1）
        legs = [
            FillLeg(
                f["side"],
                f["quantity"],
                f["price"],
                f["fee"],
                f["tax"],
                f["other_cost"],
                f["fx_to_twd"],
                multiplier=mult,
            )
            for f in fills
        ]
        pnl = compute_pnl(legs) if legs else None
        buys = [f for f in fills if f["side"] == "BUY"]
        sells = [f for f in fills if f["side"] == "SELL"]
        # 開倉／平倉腿：空單是先賣後買
        opens, closes = (sells, buys) if t["direction"] == "SHORT" else (buys, sells)
        qty = leg_quantity(opens)
        entry_price = leg_average(opens, "price")
        exit_price = leg_average(closes, "price")
        dividend = float(t["dividend"] or 0.0)
        div_fx = (sells or buys or [None])[-1]
        div_fx = div_fx["fx_to_twd"] if div_fx is not None else None
        dividend_twd = dividend * div_fx if div_fx is not None else None
        div_net = dividend - float(t["dividend_tax"] or 0.0)  # 含息口徑用稅後股利
        div_net_twd = div_net * div_fx if div_fx is not None else None
        net_twd = pnl.net_pnl_twd if pnl else None
        risk = initial_risk(
            entry_price,
            t["planned_stop"],
            qty * mult if qty is not None else None,
            override=t["initial_risk"],
            direction=t["direction"],
        )
        closed_at = closes[-1]["executed_at"] if closes else None
        tz = fills[0]["exchange_tz"] if fills else config.DEFAULT_TZ
        entry_day = local_date(opens[0]["executed_at"], opens[0]["exchange_tz"]) if opens else None
        exit_day = (
            local_date(closes[-1]["executed_at"], closes[-1]["exchange_tz"]) if closes else None
        )
        snap = pick_snapshot(snapshots.get(int(t["account_id"]), []), entry_day)
        fx_buy = leg_average(opens, "fx_to_twd")
        position_value = _times(exact_amount(entry_price, qty), mult)
        entry_fees = sum(f["fee"] + f["tax"] + f["other_cost"] for f in opens)
        position_pct = pct_of_equity(position_value, t["currency"], snap, fx_buy)
        risk_pct = pct_of_equity(risk, t["currency"], snap, fx_buy)
        held = holding_days(entry_day, exit_day)
        flags = auto_flags(
            direction=t["direction"],
            status=t["status"],
            exit_price=exit_price,
            planned_stop=t["planned_stop"],
            stop_tolerance_pct=t["stop_tolerance_pct"],
            risk_pct=risk_pct,
            max_risk_pct=t["max_risk_pct"],
            position_pct=position_pct,
            max_position_pct=t["max_position_pct"],
            holding=held,
            planned_holding_days=t["planned_holding_days"],
        )
        fill_rows = [
            {
                "side": f["side"],
                "executed_at": f["executed_at"],
                "exchange_tz": f["exchange_tz"],
                "price": f["price"],
                "quantity": f["quantity"],
                "amount": _times(exact_amount(f["price"], f["quantity"]), mult),
                "currency": f["currency"],
                "fee": f["fee"],
                "tax": f["tax"],
                "other_cost": f["other_cost"],
                "fx_to_twd": f["fx_to_twd"],
                "fx_source": f["fx_source"],
                "fx_date": f["fx_date"],
                "fee_manual": bool(f["fee_manual"]),
            }
            for f in fills
        ]
        result.append(
            {
                "trade_id": t["id"],
                "account": t["account"],
                "symbol": t["symbol"],
                "name": t["instrument_name"],
                "label": stock_label(t["symbol"], t["instrument_name"]),
                "source": t["source"],
                "source_label": source_label(t["source"]),
                "possible_duplicate": bool(t["possible_duplicate"]),
                "market": t["market"],
                "asset_type": t["asset_type"],
                "multiplier": mult,
                "entry_fees": entry_fees,
                "currency": t["currency"],
                "direction": t["direction"],
                "status": t["status"],
                "opened_at": fills[0]["executed_at"] if fills else None,
                "closed_at": closes[-1]["executed_at"] if closes else None,
                "exchange_tz": tz,
                "quantity": qty,
                "entry_price": entry_price,
                "exit_price": exit_price,
                "gross_pnl": pnl.gross_pnl if pnl else None,
                "total_cost": pnl.total_cost if pnl else None,
                "net_pnl": pnl.net_pnl if pnl else None,
                "cost_basis": pnl.cost_basis if pnl else None,
                "dividend": dividend,
                "dividend_tax": float(t["dividend_tax"] or 0.0),
                "return_pct": return_pct(pnl.net_pnl, pnl.cost_basis) if pnl else None,
                "return_pct_with_div": (
                    return_pct(pnl.net_pnl, pnl.cost_basis, div_net) if pnl else None
                ),
                "fx_buy": leg_average(buys, "fx_to_twd"),
                "fx_sell": leg_average(sells, "fx_to_twd"),
                "fx_note": fx_note(t["currency"], fills),
                "net_pnl_twd": net_twd,
                "dividend_twd": dividend_twd,
                "dividend_net_twd": div_net_twd,
                "net_pnl_twd_with_div": (
                    net_twd + div_net_twd
                    if net_twd is not None and div_net_twd is not None
                    else None
                ),
                "fee_manual": any(f["fee_manual"] for f in fills),
                "fee_source": fee_source_label(t["source"], any(f["fee_manual"] for f in fills)),
                "setup_note": t["setup_note"],
                # 檢討欄位（M2）
                "planned_stop": t["planned_stop"],
                "initial_risk": risk,
                "initial_risk_override": t["initial_risk"],
                "r_multiple": r_multiple(pnl.net_pnl, risk) if pnl else None,
                "closed_local_date": local_date(closed_at) if closed_at else None,
                "exit_reason": t["exit_reason"],
                "emotion_entry": parse_emotions(t["emotion_entry"]),
                "emotion_exit": parse_emotions(t["emotion_exit"]),
                "emotion_score": t["emotion_score"],
                "followed_plan": t["followed_plan"],
                "rating": t["rating"],
                "review": t["review"],
                "strategy_tags": trade_tags(conn, t["id"], "STRATEGY"),
                "daytrade": DAYTRADE_TAG in trade_tags(conn, t["id"], "CUSTOM"),
                # 計畫欄位與自動檢查（004）
                "planned_target": t["planned_target"],
                "planned_entry": t["planned_entry"],
                "invalidation": t["invalidation"],
                "planned_holding_days": t["planned_holding_days"],
                "opened_local_date": entry_day,
                "exit_local_date": exit_day,
                "holding_days": held,
                "position_value": position_value,
                "position_pct": position_pct,
                "risk_pct": risk_pct,
                "equity_snapshot": snapshot_dict(snap),
                "max_risk_pct": t["max_risk_pct"],
                "max_position_pct": t["max_position_pct"],
                "stop_tolerance_pct": t["stop_tolerance_pct"],
                "flags": flags,
                "fills": fill_rows,
            }
        )
    return result


# ---------------------------------------------------------------- 檢討（M2）
TAG_KINDS = ("STRATEGY", "MISTAKE", "CUSTOM")


def trade_tags(conn: sqlite3.Connection, trade_id: int, kind: str = "STRATEGY") -> list[str]:
    rows = conn.execute(
        "SELECT g.name FROM trade_tags tt JOIN tags g ON g.id = tt.tag_id"
        " WHERE tt.trade_id = ? AND g.kind = ? ORDER BY g.name",
        (trade_id, kind),
    ).fetchall()
    return [r["name"] for r in rows]


def list_tags(conn: sqlite3.Connection, kind: str = "STRATEGY") -> list[str]:
    rows = conn.execute("SELECT name FROM tags WHERE kind = ? ORDER BY name", (kind,)).fetchall()
    return [r["name"] for r in rows]


def _set_trade_tags(
    conn: sqlite3.Connection, trade_id: int, names: Sequence[str], kind: str
) -> None:
    """在呼叫端的交易內，把某類標籤整組換成 names（去空白、去重）。"""
    if kind not in TAG_KINDS:
        raise ValueError(f"標籤種類必須是 {TAG_KINDS} 之一")
    clean = sorted({n.strip() for n in names if n and n.strip()})
    conn.execute(
        "DELETE FROM trade_tags WHERE trade_id = ?"
        " AND tag_id IN (SELECT id FROM tags WHERE kind = ?)",
        (trade_id, kind),
    )
    for name in clean:
        conn.execute("INSERT OR IGNORE INTO tags (name, kind) VALUES (?, ?)", (name, kind))
        tag_id = conn.execute(
            "SELECT id FROM tags WHERE name = ? AND kind = ?", (name, kind)
        ).fetchone()["id"]
        conn.execute(
            "INSERT OR IGNORE INTO trade_tags (trade_id, tag_id) VALUES (?, ?)", (trade_id, tag_id)
        )


def _add_trade_tag(conn: sqlite3.Connection, trade_id: int, name: str, kind: str) -> None:
    """在呼叫端的交易內加一個標籤（不動同類其他標籤）。"""
    conn.execute("INSERT OR IGNORE INTO tags (name, kind) VALUES (?, ?)", (name, kind))
    tag_id = conn.execute(
        "SELECT id FROM tags WHERE name = ? AND kind = ?", (name, kind)
    ).fetchone()[0]
    conn.execute(
        "INSERT OR IGNORE INTO trade_tags (trade_id, tag_id) VALUES (?, ?)", (trade_id, tag_id)
    )


def _opt_range(value: int | None, name: str, lo: int = 1, hi: int = 5) -> int | None:
    if value is None:
        return None
    if int(value) != value or not lo <= value <= hi:
        raise ValueError(f"{name} 必須是 {lo}～{hi} 的整數")
    return int(value)


def _opt_positive(value: float | None, name: str) -> float | None:
    if value is None or value == 0:
        return None
    if value < 0:
        raise ValueError(f"{name} 不可為負數")
    return float(value)


def _opt_days(value: int | None) -> int | None:
    if value is None or value == 0:
        return None
    if int(value) != value or value < 0:
        raise ValueError("預計持有天數必須是正整數")
    return int(value)


def update_trade_review(
    conn: sqlite3.Connection,
    trade_id: int,
    *,
    planned_stop: float | None = None,
    planned_target: float | None = None,
    planned_entry: float | None = None,
    invalidation: str | None = None,
    planned_holding_days: int | None = None,
    initial_risk_override: float | None = None,
    exit_reason: str | None = None,
    emotion_entry: Sequence[str] | None = None,
    emotion_exit: Sequence[str] | None = None,
    emotion_score: int | None = None,
    followed_plan: str | None = None,
    rating: int | None = None,
    review: str | None = None,
    strategy_tags: Sequence[str] | None = None,
) -> None:
    """整組覆寫一筆交易的檢討欄位（表單送出的值；None／0／空白 = 清空）。

    strategy_tags 為 None 時不動標籤；傳 [] 會清空。情緒只接受 tj.core.review.EMOTIONS 的代碼。
    """
    row = conn.execute("SELECT id FROM trades WHERE id = ?", (trade_id,)).fetchone()
    if row is None:
        raise ValueError(f"找不到交易 #{trade_id}")
    values = (
        _opt_positive(planned_stop, "計畫停損價"),
        _opt_positive(planned_target, "計畫目標價"),
        _opt_positive(planned_entry, "計畫進場價"),
        (invalidation or "").strip() or None,
        _opt_days(planned_holding_days),
        _opt_positive(initial_risk_override, "初始風險"),
        validate_choice(exit_reason or None, EXIT_REASONS, "出場理由"),
        dump_emotions(emotion_entry),
        dump_emotions(emotion_exit),
        _opt_range(emotion_score, "情緒強度"),
        validate_choice(followed_plan or None, FOLLOWED_PLAN, "是否遵守計畫"),
        _opt_range(rating, "執行品質自評"),
        (review or "").strip() or None,
    )
    with conn:
        conn.execute(
            "UPDATE trades SET planned_stop = ?, planned_target = ?, planned_entry = ?,"
            " invalidation = ?, planned_holding_days = ?, initial_risk = ?, exit_reason = ?,"
            " emotion_entry = ?, emotion_exit = ?, emotion_score = ?, followed_plan = ?,"
            " rating = ?, review = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
            " WHERE id = ?",
            (*values, trade_id),
        )
        if strategy_tags is not None:
            _set_trade_tags(conn, trade_id, strategy_tags, "STRATEGY")


# ---------------------------------------------------------------- 對帳單匯入（M5）
_NOW_Z = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"


@dataclass
class Unmatched:
    """平倉成交找不到（足夠的）未平倉部位，剩下的股數沒有建立交易。"""

    external_id: str
    symbol: str
    local_time: str
    side: str
    quantity: float  # 沒配到的股數
    recorded: bool  # True = 部分有配到，已記成已匯入；False = 全部沒配到，下次匯入會再試
    fee: float = 0.0  # 沒配到那部分的手續費（沒進任何 fill，要列出來，避免費用消失）
    tax: float = 0.0  # 沒配到那部分的稅


def unmatched_cost_note(u: Unmatched) -> str:
    """報表用：沒配到股數的費用／稅（沒進日誌）；兩者都是 0 就回空字串。"""
    if not (u.fee or u.tax):
        return ""
    return f"；這部分的手續費 {u.fee:,.2f}、稅 {u.tax:,.2f} 沒有記進日誌"


@dataclass(frozen=True)
class PossibleDuplicate:
    """匯入時被標成「可能重複」的手動交易（和某筆匯入成交同帳戶、同日、同代號、同方向、同股數）。"""

    trade_id: int
    symbol: str
    name: str | None
    local_date: str  # 'YYYY-MM-DD'（交易所當地日期）
    side: str
    quantity: float

    @property
    def label(self) -> str:
        return stock_label(self.symbol, self.name)


@dataclass
class ImportOutcome:
    new_executions: list[str] = field(default_factory=list)
    dup_executions: list[str] = field(default_factory=list)
    unsupported: list[tuple[str, str]] = field(default_factory=list)  # (external_id, 原因)
    unmatched: list[Unmatched] = field(default_factory=list)
    new_cash: list[str] = field(default_factory=list)
    dup_cash: list[str] = field(default_factory=list)
    trades_opened: int = 0
    trades_closed: int = 0
    lots_split: int = 0
    out_of_order: set[str] = field(default_factory=set)  # 比資料庫已有成交更早的代號
    daytrade_trades: list[int] = field(default_factory=list)  # 這次標「當沖」的交易 id
    symbol_changes: list[tuple[str, str, str, int]] = field(default_factory=list)
    # （日期, 舊代號, 新代號, 移轉的未平倉筆數），只列真的有移轉的
    splits: list[SplitResult] = field(default_factory=list)  # 只列真的有調整批次的分割
    possible_duplicates: list[PossibleDuplicate] = field(default_factory=list)  # 這次新標的
    warnings: list[str] = field(default_factory=list)  # 需要人工處理的提醒（例：換代號市場不明）
    dividends: DividendOutcome | None = None  # 股利／預扣稅分配結果（#43A）
    plans: PlanMatches | None = None  # 交易計畫配對結果（015）


@dataclass(frozen=True)
class SplitAction:
    """分割／反向分割公司行動（同一個 key 的多列已合併）。

    new/old：「新 for 舊」，例 1 for 10 → new=1, old=10。
    event_time：對帳單當地時間；None 時以 event_date 00:00 為分割時點。
    stmt_qty_change：對帳單上這個分割各列股數變動的合計（分割後股數 − 分割前股數），沒有則 None。
    cash_in_lieu：零股折現金額（對帳單有才有）。
    """

    key: str
    event_date: str
    symbol: str
    new: float
    old: float
    name: str | None = None
    event_time: str | None = None
    stmt_qty_change: float | None = None
    cash_in_lieu: float | None = None


@dataclass
class SplitLot:
    trade_id: int
    opened_at: str  # 開倉成交 UTC 時間
    direction: str
    qty_before: float
    qty_after: float
    price_before: float
    price_after: float


@dataclass
class SplitResult:
    action: SplitAction
    lots: list[SplitLot] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # 零股處理說明（保留小數、cash in lieu 等）
    cash_in_lieu_qty: float = 0.0


def split_cutoff_utc(action: SplitAction, exchange_tz: str) -> str:
    """分割時點（UTC ISO）：此時間之前開倉的批次要調整，之後（含）的成交以分割後股數處理。"""
    local = action.event_time or f"{action.event_date} 00:00:00"
    dt = datetime.strptime(local, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo(exchange_tz))
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_whole(x: float) -> bool:
    return abs(x - round(x)) < 1e-6


# 對帳單股數只到小數四位：分割後合計和對帳單差在這個範圍內＝同一個持股（捨入誤差），以對帳單為準
STMT_QTY_TOL = 5e-4


def _stmt_mismatch_note(action: SplitAction, net_before: float, net_after: float) -> str:
    """分割後股數和對帳單對不上時的說明：列出對帳單分割前股數與未平倉批次合計，方便查原因。"""
    stmt_post = net_before + (action.stmt_qty_change or 0.0)
    head = (
        f"分割後合計 {net_after:g} 股不是整數，對帳單分割後 {stmt_post:g} 股對不上"
        if not _is_whole(net_after)
        else f"分割後合計 {net_after:g} 股，對帳單分割後 {stmt_post:g} 股對不上"
    )
    ratio = action.new / action.old
    detail = ""
    if action.stmt_qty_change is not None and abs(ratio - 1) > EPS:
        stmt_pre = action.stmt_qty_change / (ratio - 1)
        detail = (
            f"（對帳單分割前 {stmt_pre:g} 股、未平倉批次合計 {net_before:g} 股，"
            f"差 {stmt_pre - net_before:g} 股；常見原因：分割自動調整上線前已匯入、"
            "分割後的成交配到分割前的批次）"
        )
    return f"{head}{detail}，保留小數" if not _is_whole(net_after) else f"{head}{detail}"


def _apply_split(
    conn: sqlite3.Connection,
    out: ImportOutcome,
    *,
    account_id: int,
    action: SplitAction,
    market: str,
    source: str,
    exchange_tz: str,
) -> None:
    """把分割套用到「分割時點前開倉、尚未平倉、本匯入來源、只有一筆開倉成交」的批次（多空都算）。

    股數 × 新/舊、每股成本 ÷ 新/舊（費用不變，總成本不變）；手動交易不動。
    每一筆調整過的開倉成交記在 import_split_lots，同一個分割不會再調整同一筆（冪等）。
    零股：分割後合計不是整數時，只在「第一次套用」且對帳單的股數變動與 cash in lieu 都對得上時，
    把零股當作以 cash in lieu 賣出（FIFO 平倉）；否則保留小數並在摘要列出。
    """
    row = conn.execute(
        "SELECT id, currency FROM instruments WHERE symbol = ? AND market = ?",
        (action.symbol, market),
    ).fetchone()
    if row is None:
        return
    iid = int(row["id"])
    cutoff = split_cutoff_utc(action, exchange_tz)
    first_time = (
        conn.execute(
            "SELECT 1 FROM import_split_lots WHERE source = ? AND account_id = ? AND split_key = ?",
            (source, account_id, action.key),
        ).fetchone()
        is None
    )
    lots = conn.execute(
        "SELECT t.id AS trade_id, t.direction, f.id AS fill_id, f.quantity, f.price,"
        " f.executed_at FROM trades t JOIN fills f ON f.trade_id = t.id"
        " WHERE t.account_id = ? AND t.instrument_id = ? AND t.status = 'OPEN'"
        " AND f.source = ? AND f.executed_at < ?"
        " AND (SELECT COUNT(*) FROM fills f2 WHERE f2.trade_id = t.id) = 1"
        " AND NOT EXISTS (SELECT 1 FROM import_split_lots s"
        "                 WHERE s.fill_id = f.id AND s.split_key = ?)"
        " ORDER BY f.executed_at, f.id",
        (account_id, iid, source, cutoff, action.key),
    ).fetchall()
    if not lots:
        return
    res = SplitResult(action)
    net_before = net_after = 0.0
    for lot in lots:
        q0, p0 = float(lot["quantity"]), float(lot["price"])
        q1, p1 = split_adjust(q0, p0, action.new, action.old)
        conn.execute(
            "UPDATE fills SET quantity = ?, price = ? WHERE id = ?", (q1, p1, lot["fill_id"])
        )
        conn.execute(f"UPDATE trades SET updated_at = {_NOW_Z} WHERE id = ?", (lot["trade_id"],))
        conn.execute(
            "INSERT INTO import_split_lots (source, split_key, account_id, fill_id, qty_before,"
            " qty_after, price_before, price_after) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (source, action.key, account_id, lot["fill_id"], q0, q1, p0, p1),
        )
        sign = 1 if lot["direction"] == "LONG" else -1
        net_before += sign * q0
        net_after += sign * q1
        res.lots.append(
            SplitLot(int(lot["trade_id"]), lot["executed_at"], lot["direction"], q0, q1, p0, p1)
        )
    out.splits.append(res)
    stmt_post = (
        net_before + action.stmt_qty_change
        if first_time and action.stmt_qty_change is not None
        else None
    )
    if stmt_post is not None and abs(net_after - stmt_post) <= STMT_QTY_TOL:
        # 和對帳單一致（只差小數四位捨入）：差額調在最後一筆批次，總成本不變，不留極小零股
        diff = stmt_post - net_after
        last, sl = lots[-1], res.lots[-1]
        sign = 1 if last["direction"] == "LONG" else -1
        q1 = sl.qty_after + sign * diff
        if abs(diff) > EPS and q1 > EPS:
            p1 = sl.qty_before * sl.price_before / q1
            conn.execute(
                "UPDATE fills SET quantity = ?, price = ? WHERE id = ?", (q1, p1, last["fill_id"])
            )
            conn.execute(
                "UPDATE import_split_lots SET qty_after = ?, price_after = ?"
                " WHERE fill_id = ? AND split_key = ?",
                (q1, p1, last["fill_id"], action.key),
            )
            res.lots[-1] = SplitLot(
                sl.trade_id, sl.opened_at, sl.direction, sl.qty_before, q1, sl.price_before, p1
            )
        return
    if _is_whole(net_after):
        if stmt_post is not None:
            res.notes.append(_stmt_mismatch_note(action, net_before, net_after))
        return
    if not first_time:
        res.notes.append(f"分割後合計 {net_after:g} 股不是整數（補套用的批次），保留小數")
        return
    if stmt_post is None:
        res.notes.append(f"分割後合計 {net_after:g} 股不是整數，對帳單沒有股數變動，保留小數")
        return
    excess = net_after - stmt_post
    if not (_is_whole(stmt_post) and net_after > 0 and EPS < excess < 1):
        res.notes.append(_stmt_mismatch_note(action, net_before, net_after))
        return
    if not action.cash_in_lieu or action.cash_in_lieu <= 0:
        res.notes.append(
            f"分割後合計 {net_after:g} 股，對帳單 {stmt_post:g} 股；對帳單沒有 cash in lieu 金額，"
            "保留小數"
        )
        return
    # 零股以 cash in lieu 賣出：建一筆合成的平倉成交（FIFO，只平倉不開倉）
    x = float(round(excess, 10))
    fake = SimpleNamespace(
        external_id=f"split-cil:{action.key}",
        executed_at=cutoff,
        local_time=action.event_time or f"{action.event_date} 00:00:00",
        symbol=action.symbol,
        currency=row["currency"],
        side="SELL",
        quantity=x,
        price=float(round(action.cash_in_lieu / x, 10)),
        comm_fee=0.0,
        tax=0.0,
        code="C",
    )
    _apply_execution(
        conn,
        out,
        account_id=account_id,
        instrument_id=iid,
        e=fake,
        source=source,
        exchange_tz=exchange_tz,
    )
    res.cash_in_lieu_qty = x
    res.notes.append(
        f"零股 {x:g} 股以 cash in lieu {action.cash_in_lieu:g} 結清（FIFO 平倉），"
        f"分割後剩 {stmt_post:g} 股"
    )


@dataclass(frozen=True)
class SymbolChange:
    """換代號公司行動：event_date（對帳單當地日期 'YYYY-MM-DD'）起，舊代號的未平倉改成新代號。"""

    event_date: str
    old: str
    new: str
    market: str | None = None  # 紀錄自帶的市場；None＝不確定（台股時上市、上櫃都試）


_TW_MARKETS = ("TW", "TWO")


def _apply_symbol_change(
    conn: sqlite3.Connection,
    out: ImportOutcome,
    *,
    account_id: int,
    change: SymbolChange,
    market: str,
    source: str,
) -> None:
    """把舊代號、本匯入來源、尚未平倉的批次（多空都算）整筆改掛到新代號。

    只動「只有一筆開倉成交且來自本來源」的交易（和 FIFO 可沖銷的範圍一樣），手動交易不動。
    重複套用不會有作用（舊代號已經沒有未平倉）。
    市場用紀錄自己的（change.market）；沒有時台股上市、上櫃都試，兩邊都有未平倉就不動、
    只加警告（out.warnings）。
    """
    if change.market:
        markets: tuple[str, ...] = (change.market,)
    elif market in _TW_MARKETS:
        markets = _TW_MARKETS
    else:
        markets = (market,)
    hits = []
    for mkt in markets:
        row = conn.execute(
            "SELECT id, currency, asset_type FROM instruments WHERE symbol = ? AND market = ?",
            (change.old, mkt),
        ).fetchone()
        if row is None:
            continue
        lots = [
            r
            for d in ("LONG", "SHORT")
            for r in _open_import_lots(conn, account_id, int(row["id"]), d, source)
        ]
        if lots:
            hits.append((mkt, row, lots))
    if not hits:
        return
    if len(hits) > 1:
        out.warnings.append(
            f"換代號 {change.event_date} {change.old} → {change.new}："
            + "、".join(m for m, _, _ in hits)
            + " 都有未平倉，無法判斷是哪一檔，未移轉（請手動處理）"
        )
        return
    mkt, row, lots = hits[0]
    new_iid = get_or_create_instrument(
        conn, change.new, mkt, row["currency"], asset_type=row["asset_type"]
    )
    ids = [int(r["trade_id"]) for r in lots]
    marks = ",".join("?" * len(ids))
    conn.execute(
        f"UPDATE trades SET instrument_id = ?, updated_at = {_NOW_Z} WHERE id IN ({marks})",
        (new_iid, *ids),
    )
    conn.execute(f"UPDATE fills SET instrument_id = ? WHERE trade_id IN ({marks})", (new_iid, *ids))
    out.symbol_changes.append((change.event_date, change.old, change.new, len(ids)))


def _closing_only(code: str) -> bool:
    """IBKR Code 有 C（Closing）而沒有 O（Opening）＝這筆只能平倉，不能反向開新倉。"""
    tokens = {t.strip().upper() for t in (code or "").split(";")}
    return "C" in tokens and "O" not in tokens


def _next_fill_eid(conn: sqlite3.Connection, source: str, eid: str) -> str:
    """一筆原始成交拆成多筆 fills 時的 external_id：雜湊、雜湊#2、雜湊#3…"""
    base = eid.split("#", 1)[0]
    n = conn.execute(
        "SELECT COUNT(*) FROM fills WHERE source = ? AND (external_id = ? OR external_id LIKE ?)",
        (source, base, base + "#%"),
    ).fetchone()[0]
    return base if n == 0 else f"{base}#{n + 1}"


def _insert_import_trade(
    conn: sqlite3.Connection, account_id: int, instrument_id: int, direction: str
) -> int:
    return int(
        conn.execute(
            "INSERT INTO trades (account_id, instrument_id, direction, status, created_at,"
            f" updated_at) VALUES (?, ?, ?, 'OPEN', {_NOW_Z}, {_NOW_Z})",
            (account_id, instrument_id, direction),
        ).lastrowid
    )


def _insert_import_fill(
    conn: sqlite3.Connection,
    *,
    trade_id: int,
    account_id: int,
    instrument_id: int,
    e: Execution,
    quantity: float,
    fee: float,
    source: str,
    exchange_tz: str,
    tax: float = 0.0,
    fx_table: FxTable | None = None,
) -> None:
    # 台幣成交匯率固定 1（_check_fills 的規則）；美元依成交當地日期查央行收盤匯率（#43C），
    # 查不到（沒有匯率檔、日期超出範圍）就留空，之後用 scripts/backfill_fx.py 補
    fx = fx_source = fx_date = None
    if e.currency == "TWD":
        fx = 1.0
    elif e.currency == "USD" and fx_table is not None:
        q = fx_table.lookup(_execution_local_date(e, exchange_tz))
        if q is not None:
            fx, fx_source, fx_date = q.rate, q.source, q.rate_date.isoformat()
    conn.execute(
        "INSERT INTO fills (trade_id, account_id, instrument_id, executed_at, exchange_tz,"
        " side, quantity, price, currency, fee, tax, other_cost, fx_to_twd, source,"
        " external_id, fee_manual, fx_source, fx_date)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, 1, ?, ?)",
        (
            trade_id,
            account_id,
            instrument_id,
            e.executed_at,
            exchange_tz,
            e.side,
            quantity,
            e.price,
            e.currency,
            fee,
            tax,
            fx,
            source,
            _next_fill_eid(conn, source, e.external_id),
            fx_source,
            fx_date,
        ),
    )


def _open_import_lots(
    conn: sqlite3.Connection, account_id: int, instrument_id: int, direction: str, source: str
) -> list[sqlite3.Row]:
    """可被沖銷的未平倉批次：同帳戶同商品同方向、OPEN、只有一筆開倉成交且來自本匯入來源。

    手動輸入的交易不會被動到。先進先出（依開倉時間、id）。
    """
    return conn.execute(
        "SELECT t.id AS trade_id, f.id AS fill_id, f.quantity, f.fee, f.tax, f.external_id,"
        " f.executed_at"
        " FROM trades t JOIN fills f ON f.trade_id = t.id"
        " WHERE t.account_id = ? AND t.instrument_id = ? AND t.direction = ?"
        " AND t.status = 'OPEN' AND f.source = ?"
        " AND (SELECT COUNT(*) FROM fills f2 WHERE f2.trade_id = t.id) = 1"
        " ORDER BY f.executed_at, f.id",
        (account_id, instrument_id, direction, source),
    ).fetchall()


def _apply_execution(
    conn: sqlite3.Connection,
    out: ImportOutcome,
    *,
    account_id: int,
    instrument_id: int,
    e: Execution,
    source: str,
    exchange_tz: str,
    fx_table: FxTable | None = None,
    daytrade: bool = False,
) -> bool:
    """用 FIFO 把一筆成交配進交易。回傳 False = 全部沒配到且不能開新倉（不記成已匯入）。

    daytrade：這筆成交被推測含當沖（tj.core.daytrade）——同一當地日期開倉的批次排最前面
    （其餘仍依 FIFO），配到同日批次的交易加上 CUSTOM 標籤「當沖」。
    """
    closing_dir = "LONG" if e.side == "SELL" else "SHORT"
    lots = _open_import_lots(conn, account_id, instrument_id, closing_dir, source)
    same_day: set[int] = set()
    if daytrade:
        day = _execution_local_date(e, exchange_tz)
        same_day = {
            r["fill_id"]
            for r in lots
            if local_date(r["executed_at"], exchange_tz).isoformat() == day
        }
        lots = sorted(lots, key=lambda r: r["fill_id"] not in same_day)  # 穩定排序
    takes, leftover = fifo_allocate([float(r["quantity"]) for r in lots], e.quantity)
    qty_left, fee_left = e.quantity, e.comm_fee
    tax_left = float(getattr(e, "tax", 0.0) or 0.0)
    closing_leftover = leftover > 0 and _closing_only(e.code)
    if closing_leftover and not takes:
        out.unmatched.append(
            Unmatched(
                e.external_id, e.symbol, e.local_time, e.side, leftover, False, fee_left, tax_left
            )
        )
        return False
    common = dict(
        account_id=account_id, instrument_id=instrument_id, e=e, source=source, fx_table=fx_table
    )
    for lot, take in zip(lots, takes, strict=False):
        fee_part, fee_left = split_amount(fee_left, take, qty_left)
        tax_part, tax_left = split_amount(tax_left, take, qty_left)
        qty_left = qty_sub(qty_left, take)
        lot_qty = float(lot["quantity"])
        if take < lot_qty - EPS:
            # 部分平倉：原交易留 take 股並平倉，剩下的股數變成一筆新的未平倉交易
            keep_fee, rest_fee = split_amount(float(lot["fee"]), take, lot_qty)
            keep_tax, rest_tax = split_amount(float(lot["tax"]), take, lot_qty)
            conn.execute(
                "UPDATE fills SET quantity = ?, fee = ?, tax = ? WHERE id = ?",
                (take, keep_fee, keep_tax, lot["fill_id"]),
            )
            new_tid = _insert_import_trade(conn, account_id, instrument_id, closing_dir)
            cur = conn.execute(
                "INSERT INTO fills (trade_id, account_id, instrument_id, executed_at,"
                " exchange_tz, side, quantity, price, currency, fee, tax, other_cost,"
                " fx_to_twd, source, external_id, fee_manual)"
                " SELECT ?, account_id, instrument_id, executed_at, exchange_tz, side, ?,"
                " price, currency, ?, ?, other_cost, fx_to_twd, source, ?, fee_manual"
                " FROM fills WHERE id = ?",
                (
                    new_tid,
                    qty_sub(lot_qty, take),
                    rest_fee,
                    rest_tax,
                    _next_fill_eid(conn, source, lot["external_id"]),
                    lot["fill_id"],
                ),
            )
            # 拆出來的剩餘批次繼承「已套用哪些分割」，避免之後被重複調整
            conn.execute(
                "INSERT INTO import_split_lots (source, split_key, account_id, fill_id,"
                " qty_before, qty_after, price_before, price_after, inherited)"
                " SELECT source, split_key, account_id, ?, qty_before, qty_after, price_before,"
                " price_after, 1 FROM import_split_lots WHERE fill_id = ?",
                (cur.lastrowid, lot["fill_id"]),
            )
            _split_lot_dividends(conn, lot["trade_id"], new_tid, take, lot_qty)
            out.lots_split += 1
        _insert_import_fill(
            conn,
            trade_id=lot["trade_id"],
            quantity=take,
            fee=fee_part,
            tax=tax_part,
            exchange_tz=exchange_tz,
            **common,
        )
        conn.execute(
            f"UPDATE trades SET status = 'CLOSED', updated_at = {_NOW_Z} WHERE id = ?",
            (lot["trade_id"],),
        )
        out.trades_closed += 1
        if lot["fill_id"] in same_day:
            _add_trade_tag(conn, lot["trade_id"], DAYTRADE_TAG, "CUSTOM")
            out.daytrade_trades.append(lot["trade_id"])
    if closing_leftover:
        # 配完後剩下的費用和稅屬於沒配到的股數：不建交易，但列在報表，不讓它無聲消失
        out.unmatched.append(
            Unmatched(
                e.external_id, e.symbol, e.local_time, e.side, leftover, True, fee_left, tax_left
            )
        )
    if leftover > 0 and not _closing_only(e.code):
        direction = "LONG" if e.side == "BUY" else "SHORT"
        tid = _insert_import_trade(conn, account_id, instrument_id, direction)
        _insert_import_fill(
            conn,
            trade_id=tid,
            quantity=leftover,
            fee=fee_left,
            tax=tax_left,
            exchange_tz=exchange_tz,
            **common,
        )
        out.trades_opened += 1
    return True


# ------------------------------------------------------------------ 股利分配（#43A）
@dataclass(frozen=True)
class DividendIssue:
    """摘要用：一筆股利／預扣稅（不含帳號）。"""

    kind: str  # 'DIVIDEND'｜'WITHHOLDING'
    symbol: str | None
    ex_date: str
    pay_date: str
    currency: str
    amount: float


@dataclass
class DividendOutcome:
    events_allocated: int = 0  # 這次分配的現金事件數
    allocations: int = 0  # 寫入的分配列數（事件 × 交易）
    trades_touched: set[int] = field(default_factory=set)
    unmatched: list[DividendIssue] = field(default_factory=list)  # 找不到持股（未分配，下次再試）
    payment_date_used: list[DividendIssue] = field(default_factory=list)  # 沒有除息日，用付款日
    # (代號, 幣別) → {'DIVIDEND': 已分配股利, 'WITHHOLDING': 已分配預扣稅（負數 = 扣稅）}
    totals: dict[tuple[str, str], dict[str, float]] = field(default_factory=dict)


def _split_lot_dividends(
    conn: sqlite3.Connection, old_tid: int, new_tid: int, keep_qty: float, whole_qty: float
) -> None:
    """部分平倉拆批：已分配的股利／預扣稅依股數比例移一部分到新批次。"""
    t = conn.execute(
        "SELECT dividend, dividend_tax FROM trades WHERE id = ?", (old_tid,)
    ).fetchone()
    keep_div, rest_div = split_amount(float(t["dividend"] or 0.0), keep_qty, whole_qty)
    keep_tax, rest_tax = split_amount(float(t["dividend_tax"] or 0.0), keep_qty, whole_qty)
    if rest_div or rest_tax:
        conn.execute(
            "UPDATE trades SET dividend = ?, dividend_tax = ? WHERE id = ?",
            (max(keep_div, 0.0), keep_tax, old_tid),
        )
        conn.execute(
            "UPDATE trades SET dividend = ?, dividend_tax = ? WHERE id = ?",
            (max(rest_div, 0.0), rest_tax, new_tid),
        )
    for r in conn.execute(
        "SELECT id, cash_event_id, quantity, amount FROM import_dividend_allocations"
        " WHERE trade_id = ?",
        (old_tid,),
    ).fetchall():
        kq, rq = split_amount(float(r["quantity"]), keep_qty, whole_qty)
        ka, ra = split_amount(float(r["amount"]), keep_qty, whole_qty)
        conn.execute(
            "UPDATE import_dividend_allocations SET quantity = ?, amount = ? WHERE id = ?",
            (kq, ka, r["id"]),
        )
        conn.execute(
            "INSERT INTO import_dividend_allocations (cash_event_id, trade_id, quantity, amount,"
            " inherited) VALUES (?, ?, ?, ?, 1)",
            (r["cash_event_id"], new_tid, rq, ra),
        )


def _ex_date_of(row: sqlite3.Row, div_ex: dict[tuple, str]) -> tuple[str, str]:
    """除息日與來源：對帳單欄位 → 描述解析 → 同日股利（預扣稅）→ 付款日。"""
    from tj.importers.ibkr import ex_date_from_description  # 避免循環 import

    from_desc = ex_date_from_description(row["description"] or "")
    if row["ex_date"]:
        return row["ex_date"], "DESCRIPTION" if from_desc == row["ex_date"] else "COLUMN"
    if from_desc:
        return from_desc, "DESCRIPTION"
    if row["kind"] == "WITHHOLDING":
        key = (row["account_id"], row["symbol"], row["currency"], row["event_date"])
        if key in div_ex:
            return div_ex[key], "DIVIDEND"
    return row["event_date"], "PAYMENT"


def _held_at_ex(
    conn: sqlite3.Connection, account_id: int, symbol: str, currency: str, ex: str, source: str
) -> list[tuple[int, float]]:
    """除息日當天持有的多單批次（交易 id, 股數）。

    股數 = 當地日期早於除息日的買進 − 早於除息日的賣出（除息日當天或之後賣出仍領息）。
    只看全部成交都來自本匯入來源的交易（手動交易可能已手動填配息，不動）。
    分割：成交股數是分割調整後的；除息日在分割之前時換回分割前股數（qty_before／qty_after）。
    """
    held: dict[int, float] = {}
    for f in conn.execute(
        "SELECT t.id AS trade_id, f.id AS fill_id, f.side, f.quantity, f.executed_at,"
        " f.exchange_tz FROM trades t JOIN instruments i ON i.id = t.instrument_id"
        " JOIN fills f ON f.trade_id = t.id"
        " WHERE t.account_id = ? AND i.symbol = ? AND i.currency = ? AND t.direction = 'LONG'"
        " AND NOT EXISTS (SELECT 1 FROM fills f2 WHERE f2.trade_id = t.id AND f2.source != ?)"
        " ORDER BY t.id, f.executed_at, f.id",
        (account_id, symbol, currency, source),
    ):
        if local_date(f["executed_at"], f["exchange_tz"]).isoformat() >= ex:
            continue
        qty = float(f["quantity"])
        for s in conn.execute(
            "SELECT split_key, qty_before, qty_after FROM import_split_lots WHERE fill_id = ?",
            (f["fill_id"],),
        ):
            if s["split_key"][:10] > ex and s["qty_after"]:
                qty *= float(s["qty_before"]) / float(s["qty_after"])
        sign = 1.0 if f["side"] == "BUY" else -1.0
        held[f["trade_id"]] = held.get(f["trade_id"], 0.0) + sign * qty
    return [(tid, round(q, 8)) for tid, q in held.items() if q > EPS]


def _allocate_dividends(
    conn: sqlite3.Connection, *, source: str, account_id: int | None = None
) -> DividendOutcome:
    """把還沒分配的股利／預扣稅依除息日持股、按股數比例分配到交易（呼叫端負責交易）。

    - 股利加到 trades.dividend；預扣稅另列 trades.dividend_tax（正數 = 被扣的稅），不從股利扣。
    - 每筆現金事件分配完記 import_cash_events.allocated_at，重複匯入不會再加。
    - 找不到持股：不分配、留著下次再試，列在 unmatched。
    """
    out = DividendOutcome()
    acct_sql, acct_args = ("AND account_id = ?", (account_id,)) if account_id else ("", ())
    rows = conn.execute(
        "SELECT id, account_id, kind, symbol, event_date, ex_date, currency, amount,"
        " description, allocated_at FROM import_cash_events"
        f" WHERE source = ? AND kind IN ('DIVIDEND', 'WITHHOLDING') {acct_sql}"
        " ORDER BY event_date, CASE kind WHEN 'DIVIDEND' THEN 0 ELSE 1 END, amount DESC, id",
        (source, *acct_args),
    ).fetchall()
    div_ex: dict[tuple, str] = {}
    for r in rows:
        if r["kind"] == "DIVIDEND":
            ex, how = _ex_date_of(r, {})
            if how != "PAYMENT":
                div_ex[(r["account_id"], r["symbol"], r["currency"], r["event_date"])] = ex
    for r in rows:
        if r["allocated_at"] is not None:
            continue
        ex, how = _ex_date_of(r, div_ex)
        issue = DividendIssue(
            r["kind"], r["symbol"], ex, r["event_date"], r["currency"], float(r["amount"])
        )
        if how == "PAYMENT":
            out.payment_date_used.append(issue)
        lots = (
            _held_at_ex(conn, r["account_id"], r["symbol"], r["currency"], ex, source)
            if r["symbol"]
            else []
        )
        if not lots:
            out.unmatched.append(issue)
            continue
        amount_left, qty_left = float(r["amount"]), sum(q for _, q in lots)
        for tid, q in lots:
            part, amount_left = split_amount(amount_left, q, qty_left)
            qty_left = qty_sub(qty_left, q)
            if r["kind"] == "DIVIDEND":
                conn.execute(
                    "UPDATE trades SET dividend = MAX(0, dividend + ?),"
                    f" updated_at = {_NOW_Z} WHERE id = ?",
                    (part, tid),
                )
            else:  # 預扣稅金額為負（退稅為正）→ dividend_tax 存正的稅額
                conn.execute(
                    f"UPDATE trades SET dividend_tax = dividend_tax - ?, updated_at = {_NOW_Z}"
                    " WHERE id = ?",
                    (part, tid),
                )
            conn.execute(
                "INSERT INTO import_dividend_allocations (cash_event_id, trade_id, quantity,"
                " amount) VALUES (?, ?, ?, ?)",
                (r["id"], tid, q, part),
            )
            out.allocations += 1
            out.trades_touched.add(tid)
        conn.execute(
            f"UPDATE import_cash_events SET allocated_at = {_NOW_Z}, ex_date = ?,"
            " ex_date_source = ? WHERE id = ?",
            (ex, how, r["id"]),
        )
        out.events_allocated += 1
        t = out.totals.setdefault(
            (r["symbol"], r["currency"]), {"DIVIDEND": 0.0, "WITHHOLDING": 0.0}
        )
        t[r["kind"]] += float(r["amount"])
    return out


def allocate_dividends(conn: sqlite3.Connection, *, source: str = "ibkr") -> DividendOutcome:
    """對資料庫裡已匯入、還沒分配的股利／預扣稅跑一次分配（一個交易；失敗全部不寫）。"""
    with conn:
        return _allocate_dividends(conn, source=source)


def import_broker_records(
    conn: sqlite3.Connection,
    *,
    account: str,
    source: str,
    executions: Sequence[Execution],
    cash_events: Sequence[CashEvent] = (),
    market: str = "US",
    exchange_tz: str = "America/New_York",
    symbol_changes: Sequence[SymbolChange] = (),
    splits: Sequence[SplitAction] = (),
    fx_table: FxTable | None = None,
    daytrade: Mapping[str, float] | None = None,
) -> ImportOutcome:
    """把解析好的成交與現金事件寫進資料庫（整批一個交易；失敗全部不寫）。

    - 換代號（symbol_changes）：依日期穿插在成交之間套用——當地日期 ≥ 換代號日的第一筆成交之前，
      把舊代號的未平倉改掛新代號；批次結束時再補套用剩下的（之後的匯入才賣出也能配到）。
    - 分割（splits）：依分割時點穿插在成交之間套用（見 _apply_split）；批次結束時再補套用剩下的。
      每批只調整一次（import_split_lots），所以每次匯入都可以把歷史上的分割全部傳進來。

    - 成交：依 import_executions 去重；新成交依時間排序後用 FIFO 配成 trades
      （每筆交易一開一平、數量相同，部分平倉會拆批）。費用寫進 fills.fee、fee_manual = 1。
      美元成交的 fx_to_twd：有 fx_table 就依成交當地日期查央行收盤匯率（假日沿用前日並標記，
      fills.fx_source／fx_date），查不到留空（#43C）。
    - 現金事件：全部存 import_cash_events。股利與預扣稅在批次最後依除息日持股分配到交易
      （trades.dividend／dividend_tax，見 _allocate_dividends，#43A）；公司行動除分割外只記錄。
    - 帳戶只用使用者給的分類名（validate_account_name），不寫入對帳單上的帳號。
    - daytrade（元大）：external_id → 推測當沖股數（tj.core.daytrade）。有當沖股數的賣出／
      買回優先沖銷同日開倉的批次，配到的交易加標籤「當沖」（#46C）。
    """
    from tj.trade_plans import match_plans  # 避免循環 import

    account = validate_account_name(account)
    if market not in MARKET_CURRENCY:
        raise ValueError(f"不支援的市場 {market!r}")
    out = ImportOutcome()
    with conn:
        aid = get_or_create_account(conn, account)
        for ev in cash_events:
            cur = conn.execute(
                "INSERT OR IGNORE INTO import_cash_events (source, external_id, account_id,"
                " kind, symbol, event_date, currency, amount, quantity, description)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source,
                    ev.external_id,
                    aid,
                    ev.kind,
                    ev.symbol,
                    ev.event_date,
                    ev.currency,
                    ev.amount,
                    ev.quantity,
                    ev.description,
                ),
            )
            (out.new_cash if cur.rowcount == 1 else out.dup_cash).append(ev.external_id)
            ev_time = getattr(ev, "event_time", None)
            if ev_time:  # 舊資料沒有時間：補上（不改其他欄位）
                conn.execute(
                    "UPDATE import_cash_events SET event_time = ?"
                    " WHERE source = ? AND external_id = ? AND event_time IS NULL",
                    (ev_time, source, ev.external_id),
                )
            ev_ex = getattr(ev, "ex_date", None)
            if ev_ex:  # 對帳單有除息日：記下（已分配過的不改）
                conn.execute(
                    "UPDATE import_cash_events SET ex_date = ?"
                    " WHERE source = ? AND external_id = ? AND ex_date IS NULL"
                    " AND allocated_at IS NULL",
                    (ev_ex, source, ev.external_id),
                )

        pending = sorted(set(symbol_changes), key=lambda c: (c.event_date, c.old, c.new))
        pending_splits = sorted(
            ((split_cutoff_utc(s, exchange_tz), s) for s in splits), key=lambda p: (p[0], p[1].key)
        )

        def apply_changes_until(day: str | None) -> None:
            while pending and (day is None or pending[0].event_date <= day):
                _apply_symbol_change(
                    conn, out, account_id=aid, change=pending.pop(0), market=market, source=source
                )

        def apply_splits_until(when_utc: str | None) -> None:
            while pending_splits and (when_utc is None or pending_splits[0][0] <= when_utc):
                _apply_split(
                    conn,
                    out,
                    account_id=aid,
                    action=pending_splits.pop(0)[1],
                    market=market,
                    source=source,
                    exchange_tz=exchange_tz,
                )

        seen: set[str] = set()
        for e in sorted(executions, key=lambda x: x.executed_at):  # 穩定排序：同秒維持輸入順序
            apply_changes_until((getattr(e, "local_time", None) or e.executed_at)[:10])
            apply_splits_until(e.executed_at)
            exists = conn.execute(
                "SELECT 1 FROM import_executions WHERE source = ? AND external_id = ?",
                (source, e.external_id),
            ).fetchone()
            if exists or e.external_id in seen:
                out.dup_executions.append(e.external_id)
                continue
            seen.add(e.external_id)
            mkt = getattr(e, "market", None) or market  # 元大：每筆自帶 TW／TWO
            if mkt not in MARKET_CURRENCY or e.currency != MARKET_CURRENCY[mkt]:
                out.unsupported.append((e.external_id, f"幣別 {e.currency} 不是 {mkt} 市場"))
                continue
            iid = get_or_create_instrument(
                conn,
                e.symbol,
                mkt,
                e.currency,
                asset_type=getattr(e, "asset_type", "STOCK"),
                name=getattr(e, "name", None) or None,
                multiplier=getattr(e, "multiplier", 1.0) or 1.0,
                underlying=getattr(e, "underlying", None),
                expiry=getattr(e, "expiry", None),
                strike=getattr(e, "strike", None),
                put_call=getattr(e, "put_call", None),
            )
            latest = conn.execute(
                "SELECT MAX(executed_at) FROM import_executions"
                " WHERE source = ? AND account_id = ? AND instrument_id = ?",
                (source, aid, iid),
            ).fetchone()[0]
            if latest is not None and e.executed_at < latest:
                out.out_of_order.add(e.symbol)
            ok = _apply_execution(
                conn,
                out,
                account_id=aid,
                instrument_id=iid,
                e=e,
                source=source,
                exchange_tz=exchange_tz,
                fx_table=fx_table,
                daytrade=bool(daytrade and daytrade.get(e.external_id, 0) > EPS),
            )
            if not ok:
                continue
            conn.execute(
                "INSERT INTO import_executions (source, external_id, account_id, instrument_id,"
                " executed_at, side, quantity, price, currency, comm_fee, proceeds, basis,"
                " realized_pnl, code, tax) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source,
                    e.external_id,
                    aid,
                    iid,
                    e.executed_at,
                    e.side,
                    e.quantity,
                    e.price,
                    e.currency,
                    e.comm_fee,
                    e.proceeds,
                    e.basis,
                    e.realized_pnl,
                    e.code,
                    float(getattr(e, "tax", 0.0) or 0.0),
                ),
            )
            out.new_executions.append(e.external_id)
        apply_changes_until(None)
        apply_splits_until(None)
        supported = [
            e
            for e in executions
            if e.currency == MARKET_CURRENCY.get(getattr(e, "market", None) or market)
        ]
        out.possible_duplicates = _flag_possible_duplicates(
            conn, aid, supported, exchange_tz, market
        )
        out.dividends = _allocate_dividends(conn, source=source, account_id=aid)
        out.plans = match_plans(conn)
    return out


def _execution_local_date(e: Execution, exchange_tz: str) -> str:
    local = getattr(e, "local_time", None)
    if local and len(local) >= 10:
        return local[:10]
    return local_date(e.executed_at, exchange_tz).isoformat()


def _flag_possible_duplicates(
    conn: sqlite3.Connection,
    account_id: int,
    executions: Sequence[Execution],
    exchange_tz: str,
    market: str = "US",
) -> list[PossibleDuplicate]:
    """把和這份對帳單成交「同帳戶、同日、同代號、同方向、同股數」的手動交易標成可能重複。

    只比對這次傳進來的對帳單成交（含之前匯入過、這次判為重複的），所以對帳單還沒涵蓋的日期
    不會有任何手動交易被標。只看全部成交都是手動輸入的交易；已標過的不重複計算。
    """
    keys: set[tuple[str, str, str, str, float]] = set()
    for e in executions:
        mkt = getattr(e, "market", None) or market  # 同代號不同市場不算重複
        day = _execution_local_date(e, exchange_tz)
        keys.add((mkt, e.symbol.upper(), day, e.side, round(e.quantity, 6)))
    if not keys:
        return []
    rows = conn.execute(
        "SELECT f.trade_id, f.executed_at, f.exchange_tz, f.side, f.quantity, i.symbol, i.name,"
        " i.market"
        " FROM fills f JOIN trades t ON t.id = f.trade_id"
        " JOIN instruments i ON i.id = t.instrument_id"
        " WHERE t.account_id = ? AND t.possible_duplicate = 0 AND f.source = 'manual'"
        " AND NOT EXISTS (SELECT 1 FROM fills f2 WHERE f2.trade_id = t.id"
        " AND f2.source <> 'manual')"
        " ORDER BY f.trade_id, f.executed_at, f.id",
        (account_id,),
    ).fetchall()
    found: dict[int, PossibleDuplicate] = {}
    for r in rows:
        if r["trade_id"] in found:
            continue
        day = local_date(r["executed_at"], r["exchange_tz"]).isoformat()
        key = (r["market"], r["symbol"].upper(), day, r["side"], round(float(r["quantity"]), 6))
        if key in keys:
            found[r["trade_id"]] = PossibleDuplicate(
                int(r["trade_id"]), r["symbol"], r["name"], day, r["side"], float(r["quantity"])
            )
    for tid in found:
        conn.execute(
            f"UPDATE trades SET possible_duplicate = 1, updated_at = {_NOW_Z} WHERE id = ?",
            (tid,),
        )
    return list(found.values())


# ---------------------------------------------------------------- 月底持股快照（元大庫存明細）
@dataclass(frozen=True)
class HoldingInput:
    symbol: str
    name: str | None
    quantity: float
    ref_price: float | None
    market_value: float | None
    currency: str = "TWD"


_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


def replace_holding_snapshot(
    conn: sqlite3.Connection,
    *,
    account: str,
    source: str,
    month: str,
    as_of: str,
    holdings: Sequence[HoldingInput],
) -> tuple[int, bool]:
    """寫入某帳戶某月份的持股快照（整個月份覆寫）。回傳（筆數, 是否原本就有這個月份）。"""
    if not _MONTH_RE.match(month or ""):
        raise ValueError("月份格式應為 YYYY-MM")
    if not _DATE_RE.match(as_of or ""):
        raise ValueError("日期格式應為 YYYY-MM-DD")
    account = validate_account_name(account)
    with conn:
        aid = get_or_create_account(conn, account)
        existed = (
            conn.execute(
                "SELECT COUNT(*) FROM holding_snapshots WHERE account_id = ? AND month = ?",
                (aid, month),
            ).fetchone()[0]
            > 0
        )
        conn.execute(
            "DELETE FROM holding_snapshots WHERE account_id = ? AND month = ?", (aid, month)
        )
        for h in holdings:
            conn.execute(
                "INSERT INTO holding_snapshots (source, account_id, month, as_of, symbol, name,"
                " quantity, ref_price, market_value, currency)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source,
                    aid,
                    month,
                    as_of,
                    h.symbol,
                    h.name,
                    h.quantity,
                    h.ref_price,
                    h.market_value,
                    h.currency,
                ),
            )
    return len(holdings), existed


def list_holding_snapshot(conn: sqlite3.Connection, account: str, month: str) -> list[dict]:
    rows = conn.execute(
        "SELECT h.month, h.as_of, h.symbol, h.name, h.quantity, h.ref_price, h.market_value,"
        " h.currency FROM holding_snapshots h JOIN accounts a ON a.id = h.account_id"
        " WHERE a.name = ? AND h.month = ? ORDER BY h.symbol",
        (account, month),
    ).fetchall()
    return [dict(r) for r in rows]


def journal_positions(
    conn: sqlite3.Connection, account: str, as_of: str, markets: Sequence[str] = ("TW", "TWO")
) -> dict[str, float]:
    """日誌在 as_of（交易所當地日期，含當天）收盤時的持股：代號 → 淨股數（買 − 賣，含手動輸入）。"""
    row = conn.execute("SELECT id FROM accounts WHERE name = ?", (account,)).fetchone()
    if row is None:
        return {}
    marks = ",".join("?" for _ in markets)
    pos: dict[str, float] = {}
    for r in conn.execute(
        "SELECT i.symbol, f.side, f.quantity, f.executed_at, f.exchange_tz FROM fills f"
        " JOIN instruments i ON i.id = f.instrument_id"
        f" WHERE f.account_id = ? AND i.market IN ({marks})"
        " AND i.asset_type <> 'OPTION'",  # 持股核對只比股票（對帳單快照也只收股票）
        (int(row["id"]), *markets),
    ):
        if local_date(r["executed_at"], r["exchange_tz"]).isoformat() > as_of:
            continue
        sign = 1 if r["side"] == "BUY" else -1
        pos[r["symbol"]] = pos.get(r["symbol"], 0.0) + sign * float(r["quantity"])
    return {k: v for k, v in pos.items() if abs(v) > EPS}


# ---------------------------------------------------------------- 匯率補登（#43C）
@dataclass(frozen=True)
class FxFill:
    fill_id: int
    label: str  # 代號＋名稱
    side: str
    local_date: str  # 成交當地日期
    rate: float | None
    rate_date: str | None
    carried: bool


@dataclass
class FxBackfill:
    planned: list[FxFill] = field(default_factory=list)  # 查得到匯率、會寫入的
    missing: list[FxFill] = field(default_factory=list)  # 查不到匯率、維持空白的
    updated: int = 0  # 實際寫入筆數（預演為 0）


def backfill_fx(
    conn: sqlite3.Connection, table: FxTable, *, commit: bool = False, source: str | None = None
) -> FxBackfill:
    """把美元成交空白的 fx_to_twd 依成交當地日期補上央行收盤匯率。

    只動 currency = 'USD' 且 fx_to_twd IS NULL 的成交（手動輸入過的不覆蓋）；source 有給時只補該來源
    （例如 'ibkr'）。commit=False 只回傳預計內容，不寫入；commit=True 在一個交易內更新。
    """
    sql = (
        "SELECT f.id, f.side, f.executed_at, f.exchange_tz, i.symbol, i.name"
        " FROM fills f JOIN instruments i ON i.id = f.instrument_id"
        " WHERE f.currency = 'USD' AND f.fx_to_twd IS NULL"
    )
    params: tuple = ()
    if source is not None:
        sql += " AND f.source = ?"
        params = (source,)
    out = FxBackfill()
    for r in conn.execute(sql + " ORDER BY f.executed_at, f.id", params).fetchall():
        day = local_date(r["executed_at"], r["exchange_tz"]).isoformat()
        q = table.lookup(day)
        item = FxFill(
            int(r["id"]),
            stock_label(r["symbol"], r["name"]),
            r["side"],
            day,
            q.rate if q else None,
            q.rate_date.isoformat() if q else None,
            bool(q and q.carried),
        )
        (out.planned if q else out.missing).append(item)
    if commit and out.planned:
        with conn:
            for p in out.planned:
                src = FX_SOURCE_CBC_CARRIED if p.carried else FX_SOURCE_CBC
                cur = conn.execute(
                    "UPDATE fills SET fx_to_twd = ?, fx_source = ?, fx_date = ?"
                    " WHERE id = ? AND fx_to_twd IS NULL",
                    (p.rate, src, p.rate_date, p.fill_id),
                )
                out.updated += cur.rowcount
    return out
