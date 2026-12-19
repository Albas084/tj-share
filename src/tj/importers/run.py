"""IBKR 匯入流程：讀檔 → 解析 → 寫入（或預演）→ 摘要與費用核對報表。

預演（預設）：把資料庫複製到記憶體再匯入，真實資料庫完全不動（也不套用新 migration）。
寫入（commit=True）：先用 tj.backup 備份資料庫，再匯入。
輸出一律不含帳號：檔名中像帳號的字串會遮罩，Account 欄位在解析時就丟掉。
"""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from tj import config, db, prices
from tj.backup import backup_db
from tj.core.fee_check import FeeSample, FeeStats, compare_fees
from tj.core.fx import load_fx_table
from tj.core.us_fees import UsFeeProfile
from tj.importers import ibkr
from tj.importers.cash_match import adopt_ids
from tj.trade_plans import summary_lines


@dataclass
class FileSummary:
    label: str  # 「檔案 1（遮罩後檔名）」
    new: int = 0
    duplicate: int = 0
    unsupported: int = 0
    unmatched_retry: int = 0  # 全部沒配到、沒記成已匯入（下次會再試）
    cash_new: int = 0
    cash_duplicate: int = 0
    problems: list[ibkr.Problem] = field(default_factory=list)
    skipped: Counter = field(default_factory=Counter)
    unknown_sections: Counter = field(default_factory=Counter)
    read_error: str | None = None
    snapshot_month: str | None = None  # 期末持股快照寫入的月份（YYYY-MM）
    snapshot_rows: int = 0
    option_prices: int = 0  # 寫進 daily_prices 的選擇權期末標價筆數
    option_warnings: list[str] = field(default_factory=list)  # 被指派／履約（未匯入）


@dataclass
class RunReport:
    committed: bool
    account: str
    files: list[FileSummary]
    outcome: db.ImportOutcome
    fee_stats: dict[str, FeeStats]
    dividends: dict[tuple[str, str], dict[str, float]]  # (代號, 幣別) → {DIVIDEND, WITHHOLDING}
    corporate_actions: list[ibkr.CashEvent]
    backup_path: Path | None = None
    fee_report_path: Path | None = None
    unsupported_reasons: Counter = field(default_factory=Counter)
    names: dict[str, str] = field(default_factory=dict)  # 代號 → 名稱（標的資料＋公司行動描述）
    fx_rows: int = 0  # 央行匯率檔筆數（0 = 沒有匯率檔）
    fx_last: str | None = None  # 匯率檔最後日期
    inspected: Any = None  # run_import(inspect=…) 的回傳值


def collect_files(target: Path) -> list[Path]:
    """單一檔案，或資料夾內所有 *.csv（不含子資料夾，依檔名排序）。"""
    if target.is_file():
        return [target]
    if target.is_dir():
        return sorted(p for p in target.glob("*.csv") if p.is_file())
    raise FileNotFoundError("找不到指定的檔案或資料夾")


def collect_symbol_changes(
    conn: sqlite3.Connection, account: str, cash_events: list[ibkr.CashEvent]
) -> list[db.SymbolChange]:
    """這次的公司行動＋之前匯入過的（同帳戶、IBKR 來源）裡的換代號。"""
    found = {(c.event_date, *c.symbol_change) for c in cash_events if c.symbol_change}
    rows = conn.execute(
        "SELECT e.event_date, e.description FROM import_cash_events e"
        " JOIN accounts a ON a.id = e.account_id"
        " WHERE e.source = ? AND a.name = ? AND e.kind = 'CORP_ACTION'",
        (ibkr.SOURCE, account),
    ).fetchall()
    for r in rows:
        ch = ibkr.symbol_change(r["description"])
        if ch:
            found.add((r["event_date"], *ch))
    return [db.SymbolChange(d, old, new) for d, old, new in sorted(found)]


def split_key(event_date: str, symbol: str, new: float, old: float) -> str:
    return f"{event_date}|{symbol}|{new:g}:{old:g}"


def collect_splits(
    conn: sqlite3.Connection, account: str, cash_events: list[ibkr.CashEvent]
) -> list[db.SplitAction]:
    """這次的公司行動＋之前匯入過的（同帳戶、IBKR 來源）裡的分割，同一個分割的多列合併。

    合併：同日期、同代號（.OLD 列歸到原代號）、同比例＝同一個分割；股數變動加總；
    cash in lieu 取同日期同代號「in lieu」列的金額，加上分割列本身的 Proceeds。
    """
    rows: dict[str, tuple[str, str | None, str, float | None, float]] = {}
    for r in conn.execute(
        "SELECT e.external_id, e.event_date, e.event_time, e.description, e.quantity, e.amount"
        " FROM import_cash_events e JOIN accounts a ON a.id = e.account_id"
        " WHERE e.source = ? AND a.name = ? AND e.kind = 'CORP_ACTION'",
        (ibkr.SOURCE, account),
    ).fetchall():
        rows[r["external_id"]] = (
            r["event_date"],
            r["event_time"],
            r["description"] or "",
            r["quantity"],
            float(r["amount"] or 0),
        )
    for c in cash_events:  # 這次解析的優先（有時間）
        if c.kind == "CORP_ACTION":
            rows[c.external_id] = (c.event_date, c.event_time, c.description, c.quantity, c.amount)

    groups: dict[str, dict] = {}
    in_lieu: dict[tuple[str, str], float] = defaultdict(float)
    for day, when, desc, qty, amount in rows.values():
        info = ibkr.split_info(desc)
        if info is None:
            if ibkr.is_cash_in_lieu(desc):
                sym = ibkr.symbol_from_description(desc)
                if sym:
                    in_lieu[(day, sym.removesuffix(".OLD"))] += amount
            continue
        sym, new, old, is_old = info
        key = split_key(day, sym, new, old)
        g = groups.setdefault(
            key,
            dict(day=day, sym=sym, new=new, old=old, name=None, when=None, qty=None, cash=0.0),
        )
        if when and not g["when"]:
            g["when"] = when
        if qty is not None:
            g["qty"] = (g["qty"] or 0.0) + qty
        g["cash"] += amount
        name = ibkr.description_name(desc)
        if name and (not is_old or not g["name"]):
            g["name"] = name
    out = []
    for key, g in sorted(groups.items()):
        cash = g["cash"] + in_lieu.get((g["day"], g["sym"]), 0.0)
        out.append(
            db.SplitAction(
                key=key,
                event_date=g["day"],
                symbol=g["sym"],
                new=g["new"],
                old=g["old"],
                name=g["name"],
                event_time=g["when"],
                stmt_qty_change=g["qty"],
                cash_in_lieu=cash if abs(cash) > 1e-9 else None,
            )
        )
    return out


def _write_snapshots(
    conn: sqlite3.Connection,
    account: str,
    parsed: list[ibkr.ParseResult | None],
    summaries: list[FileSummary],
) -> None:
    """每份對帳單的期末股票持股 → holding_snapshots（月份＝Period 結束日的月份，整月覆寫）。

    同一個月份有多份檔案時，結束日較晚的那份為準。沒有 Period 或沒有持股的檔案不寫。
    """
    best: dict[str, int] = {}
    for i, r in enumerate(parsed):
        if r is None or r.period_end is None or not r.positions:
            continue
        month = r.period_end.strftime("%Y-%m")
        j = best.get(month)
        if j is None or parsed[j].period_end < r.period_end:  # type: ignore[union-attr,operator]
            best[month] = i
    for month, i in sorted(best.items()):
        r = parsed[i]
        assert r is not None and r.period_end is not None
        n, _ = db.replace_holding_snapshot(
            conn,
            account=account,
            source=ibkr.SOURCE,
            month=month,
            as_of=r.period_end.isoformat(),
            holdings=[
                db.HoldingInput(
                    symbol=p.symbol,
                    name=None,
                    quantity=p.quantity,
                    ref_price=p.close_price,
                    market_value=p.value,
                    currency=p.currency,
                )
                for p in r.positions
            ],
        )
        summaries[i].snapshot_month, summaries[i].snapshot_rows = month, n


def _write_option_prices(
    conn: sqlite3.Connection,
    parsed: list[ibkr.ParseResult | None],
    summaries: list[FileSummary],
) -> None:
    """每份對帳單的選擇權期末標價 → daily_prices（日期＝Period 結束日）。

    source='ibkr_statement'，之後 yfinance 不會覆寫。
    """
    for i, r in enumerate(parsed):
        if r is None or r.period_end is None:
            continue
        rows = [
            (p.symbol, "US", r.period_end, p.close_price, p.currency)
            for p in r.option_positions
            if p.close_price is not None and p.close_price > 0
        ]
        if rows:
            summaries[i].option_prices = prices.upsert_statement_prices(conn, rows)


def _open_target_db(db_path: Path, commit: bool) -> tuple[sqlite3.Connection, Path | None]:
    """commit：備份後開真實資料庫；預演：複製到記憶體。回傳（連線, 備份檔路徑）。"""
    if commit:
        backup = None
        if db_path.is_file():
            backup = backup_db(db_path, config.data_dir() / "backups").path
        conn = db.connect(db_path)
        db.init_db(conn)
        return conn, backup
    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    if db_path.is_file():
        src = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
        try:
            src.backup(mem)
        finally:
            src.close()
    mem.execute("PRAGMA foreign_keys = ON")
    db.init_db(mem)
    return mem, None


def _existing_cash(conn: sqlite3.Connection, account: str) -> list[ibkr.CashEvent]:
    """這個帳戶已匯入的 IBKR 現金事件（給 adopt_ids 對應用）。"""
    return [
        ibkr.CashEvent(
            external_id=r["external_id"],
            kind=r["kind"],
            symbol=r["symbol"],
            event_date=r["event_date"],
            currency=r["currency"],
            amount=float(r["amount"] or 0),
            quantity=r["quantity"],
            description=r["description"] or "",
            line_no=0,
        )
        for r in conn.execute(
            "SELECT e.* FROM import_cash_events e JOIN accounts a ON a.id = e.account_id"
            " WHERE e.source = ? AND a.name = ? ORDER BY e.external_id",
            (ibkr.SOURCE, account),
        )
    ]


def run_import(
    target: Path,
    *,
    account: str,
    commit: bool = False,
    db_path: Path | None = None,
    tz: str = ibkr.DEFAULT_TZ,
    fee_profile: UsFeeProfile | None = None,
    fee_report: Path | None = None,
    fx_csv: Path | None = None,
    parse: Callable[[str], ibkr.ParseResult] | None = None,
    adopt_cash: bool = False,
    inspect: Callable[[sqlite3.Connection, db.ImportOutcome], Any] | None = None,
) -> RunReport:
    """parse：換掉預設的 CSV 解析（Flex XML 用）。
    adopt_cash：說明文字不同但內容相同的現金事件視為重複（CSV 與 Flex 混用時要開）。
    inspect：匯入後、關閉連線前呼叫，回傳值放在 report.inspected（預演時看到的是記憶體複本）。
    """
    account = db.validate_account_name(account)
    # 匯率檔不存在 → 照舊留空；格式錯誤 → 丟 ValueError，不匯入（不要寫進錯的匯率）
    fx_table = load_fx_table(Path(fx_csv or config.fx_csv_path()))
    try:
        ZoneInfo(tz)
    except (KeyError, ValueError) as e:
        raise ValueError(f"不認得的時區 {tz!r}") from e
    files = collect_files(target)
    summaries: list[FileSummary] = []
    parsed: list[ibkr.ParseResult | None] = []
    for i, path in enumerate(files, start=1):
        s = FileSummary(label=f"檔案 {i}（{ibkr.mask(path.name)}）")
        try:
            text = path.read_bytes().decode("utf-8-sig")
        except (OSError, UnicodeDecodeError) as e:
            s.read_error = f"讀檔失敗：{type(e).__name__}"
            summaries.append(s)
            parsed.append(None)
            continue
        r = parse(text) if parse else ibkr.parse_text(text, tz=tz)
        s.problems, s.skipped, s.unknown_sections = r.problems, r.skipped, r.unknown_sections
        s.option_warnings = r.option_warnings
        summaries.append(s)
        parsed.append(r)

    # 同一批多個檔案重疊（例如年度＋YTD）：只算第一次出現的檔案
    first_exec: dict[str, int] = {}
    first_cash: dict[str, int] = {}
    executions: list[ibkr.Execution] = []
    cash_events: list[ibkr.CashEvent] = []
    for i, r in enumerate(parsed):
        if r is None:
            continue
        for e in r.executions:
            if e.external_id not in first_exec:
                first_exec[e.external_id] = i
                executions.append(e)
        for c in r.cash_events:
            if c.external_id not in first_cash:
                first_cash[c.external_id] = i
                cash_events.append(c)

    conn, backup = _open_target_db(Path(db_path or config.db_path()), commit)
    try:
        if adopt_cash:
            cash_events, _ = adopt_ids(cash_events, _existing_cash(conn, account))
        outcome = db.import_broker_records(
            conn,
            account=account,
            source=ibkr.SOURCE,
            executions=executions,
            cash_events=cash_events,
            market="US",
            exchange_tz=tz,
            symbol_changes=collect_symbol_changes(conn, account, cash_events),
            splits=collect_splits(conn, account, cash_events),
            fx_table=fx_table,
        )
        _write_snapshots(conn, account, parsed, summaries)
        _write_option_prices(conn, parsed, summaries)
        names = db.instrument_names(conn)
        inspected = inspect(conn, outcome) if inspect else None
    finally:
        conn.close()

    new_exec, new_cash = set(outcome.new_executions), set(outcome.new_cash)
    unsupported = dict(outcome.unsupported)
    retry = {u.external_id for u in outcome.unmatched if not u.recorded}
    for i, r in enumerate(parsed):
        if r is None:
            continue
        s = summaries[i]
        for e in r.executions:
            eid = e.external_id
            if first_exec[eid] != i:
                s.duplicate += 1
            elif eid in new_exec:
                s.new += 1
            elif eid in unsupported:
                s.unsupported += 1
            elif eid in retry:
                s.unmatched_retry += 1
            else:
                s.duplicate += 1
        for c in r.cash_events:
            if first_cash[c.external_id] == i and c.external_id in new_cash:
                s.cash_new += 1
            else:
                s.cash_duplicate += 1

    # 費用核對只算股票（選擇權費率另計，混進來會讓股票的估算差異失真）
    usd = [e for e in executions if e.currency == "USD" and e.asset_type == "STOCK"]
    fee_stats = compare_fees(
        (FeeSample(e.side, e.quantity, e.price, e.comm_fee) for e in usd),
        fee_profile or config.us_fee_profile(),
    )
    dividends: dict[tuple[str, str], dict[str, float]] = defaultdict(
        lambda: {"DIVIDEND": 0.0, "WITHHOLDING": 0.0}
    )
    for c in cash_events:
        if c.kind in ("DIVIDEND", "WITHHOLDING"):
            dividends[(c.symbol or "（未知）", c.currency)][c.kind] += c.amount
    report = RunReport(
        committed=commit,
        account=account,
        files=summaries,
        outcome=outcome,
        fee_stats=fee_stats,
        dividends=dict(dividends),
        corporate_actions=[c for c in cash_events if c.kind == "CORP_ACTION"],
        backup_path=backup,
        fx_rows=len(fx_table) if fx_table else 0,
        fx_last=max(fx_table.rates).isoformat() if fx_table and len(fx_table) else None,
        unsupported_reasons=Counter(unsupported.values()),
        names={**_names_from_corporate_actions(cash_events), **names},
        inspected=inspected,
    )
    report.fee_report_path = write_fee_report(report, fee_report)
    return report


# ------------------------------------------------------------------ 輸出
stock_label = db.stock_label  # 摘要裡的股票一律「代號＋名稱」（沒有名稱才只寫代號）


def possible_duplicate_lines(o: db.ImportOutcome) -> list[str]:
    """匯入摘要：這次新標成「可能重複」的手動交易（IBKR、元大共用）。"""
    lines = [
        f"可能重複的手動交易：{len(o.possible_duplicates)} 筆"
        "（和匯入成交同帳戶、同日、同代號、同方向、同股數；只做標記，不會刪除）"
    ]
    for d in o.possible_duplicates:
        side = "買" if d.side == "BUY" else "賣"
        lines.append(f"   交易 #{d.trade_id}：{d.local_date} {d.label} {side} {d.quantity:g} 股")
    if o.possible_duplicates:
        lines.append("   → 到交易列表勾選「只看可能重複」檢查，確認重複再用「刪除勾選」刪掉")
    return lines


def _names_from_corporate_actions(events: list[ibkr.CashEvent]) -> dict[str, str]:
    """公司行動描述最後一組括號（代號, 名稱, …）→ {代號: 名稱}；.OLD 列歸到原代號。"""
    names: dict[str, str] = {}
    for c in events:
        name = ibkr.description_name(c.description)
        last = ibkr.last_paren_symbol(c.description)
        if name and last:
            names.setdefault(last.removesuffix(".OLD"), name)
    return names


def dividend_lines(d: db.DividendOutcome | None, names: dict[str, str]) -> list[str]:
    """股利分配摘要（#43A）：分配筆數、預扣稅另列、付款日代替除息日 ⚠、找不到持股 ⚠。"""
    if d is None or not (d.events_allocated or d.unmatched or d.payment_date_used):
        return []
    lines = [
        "",
        f"股利分配（依除息日持股、按股數比例）：分配 {d.events_allocated} 筆現金事件 →"
        f" {d.allocations} 列、{len(d.trades_touched)} 筆交易",
    ]
    for (sym, ccy), v in sorted(d.totals.items()):
        lines.append(
            f"   {stock_label(sym, names.get(sym))} {ccy}：股利 {_f(v['DIVIDEND'])}、"
            f"預扣稅（另列）{_f(-v['WITHHOLDING'])}"
        )
    for i in d.payment_date_used:
        kind = "股利" if i.kind == "DIVIDEND" else "預扣稅"
        lines.append(
            f"⚠ 沒有除息日，用付款日 {i.pay_date} 判斷持股："
            f"{stock_label(i.symbol or '（未知）', names.get(i.symbol or ''))} {kind}"
        )
    for i in d.unmatched:
        kind = "股利" if i.kind == "DIVIDEND" else "預扣稅"
        lines.append(
            f"⚠ 找不到除息日 {i.ex_date} 的持股（未分配，下次匯入再試）："
            f"{stock_label(i.symbol or '（未知）', names.get(i.symbol or ''))} {kind}"
            f" {i.currency} {_f(i.amount)}"
        )
    return lines


def _f(x: float | None, nd: int = 2) -> str:
    return "—" if x is None else f"{x:,.{nd}f}"


def fee_report_text(report: RunReport) -> str:
    now = datetime.now(ZoneInfo("Asia/Taipei")).strftime("%Y-%m-%d %H:%M")
    lines = [
        "# IBKR 費用核對（對帳單 Comm/Fee vs tj.core.us_fees 估算）",
        "",
        f"產生時間：{now}（台北）。只在本機，供 使用；不含帳號。",
        "差異 = 實際 − 估算（正值 = 估算偏低）。估算用 config/fees.toml 的 [us_ibkr_tiered]。",
        "",
        "| 範圍 | 筆數 | 實際合計 | 估算合計 | 差異合計 | 平均差異 | 中位數 | 平均絕對差 |"
        " ±0.01 內 | 最小 | 最大 |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for key, label in (("ALL", "全部"), ("BUY", "買進"), ("SELL", "賣出")):
        s = report.fee_stats[key]
        lines.append(
            f"| {label} | {s.count} | {_f(s.actual_total)} | {_f(s.estimate_total)} |"
            f" {_f(s.diff_total)} | {_f(s.mean_diff, 4)} | {_f(s.median_diff, 4)} |"
            f" {_f(s.mean_abs_diff, 4)} | {s.within_cent} | {_f(s.min_diff, 4)} |"
            f" {_f(s.max_diff, 4)} |"
        )
    lines += [
        "",
        "注意：IBKR 的 Comm/Fee 可能已含交易所費／回扣與監管費；Order 列是整張委託的合計，",
        "最低佣金依委託計算。差異大不一定代表費率錯，要對照對帳單明細再決定是否改 fees.toml。",
        "",
    ]
    return "\n".join(lines)


def write_fee_report(report: RunReport, path: Path | None) -> Path | None:
    if report.fee_stats["ALL"].count == 0:
        return None
    out = path or (config.data_dir() / "reports" / "ibkr_fee_check.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(fee_report_text(report), encoding="utf-8")
    return out


def format_report(report: RunReport) -> str:
    o = report.outcome
    mode = "已寫入資料庫" if report.committed else "預演（沒有寫入；確認後加 --commit）"
    lines = [f"== IBKR 匯入：{mode}", f"帳戶分類：{report.account}"]
    if report.backup_path:
        lines.append(f"寫入前備份：{report.backup_path}")
    lines.append("")
    for s in report.files:
        lines.append(f"-- {s.label}")
        if s.read_error:
            lines.append(f"   {s.read_error}")
            continue
        lines.append(
            f"   成交：新增 {s.new}、略過（重複）{s.duplicate}、不支援 {s.unsupported}、"
            f"找不到開倉待重試 {s.unmatched_retry}"
        )
        lines.append(
            f"   股利／預扣稅／公司行動：新增 {s.cash_new}、略過（重複）{s.cash_duplicate}"
        )
        if s.snapshot_month:
            lines.append(
                f"   期末持股快照：{s.snapshot_month} 共 {s.snapshot_rows} 檔股票（持股核對用）"
            )
        if s.option_prices:
            lines.append(f"   選擇權期末標價：{s.option_prices} 檔寫入每日價格（IBKR 標價）")
        for w in s.option_warnings:
            lines.append(f"   ⚠ {w}")
        for reason, n in sorted(s.skipped.items()):
            lines.append(f"   略過：{reason} × {n}")
        for name, n in sorted(s.unknown_sections.items()):
            lines.append(f"   未知段落（未匯入）：{name}（{n} 列）")
        for p in s.problems:
            lines.append(f"   無法解析：[{p.section}] 第 {p.line_no} 行：{p.reason}")
    lines += [
        "",
        f"交易：新開 {o.trades_opened}、平倉 {o.trades_closed}、部分平倉拆批 {o.lots_split}",
    ]
    names = {**_names_from_corporate_actions(report.corporate_actions), **report.names}
    lines += possible_duplicate_lines(o)
    lines += summary_lines(o.plans)
    for reason, n in sorted(report.unsupported_reasons.items()):
        lines.append(f"不支援（未匯入）：{reason} × {n}")
    if o.out_of_order:
        lines.append(
            "⚠ 這些代號有比資料庫既有成交更早的新成交，FIFO 配對可能不正確（請依時間順序匯入）："
            + "、".join(stock_label(s, names.get(s)) for s in sorted(o.out_of_order))
        )
    for day, old, new, n in o.symbol_changes:
        lines.append(
            f"換代號：{day} {stock_label(old, names.get(old))} → {stock_label(new, names.get(new))}"
            f"，{n} 筆未平倉改掛新代號"
        )
    for w in o.warnings:
        lines.append(f"⚠ {w}")
    for sr in o.splits:
        a = sr.action
        when = a.event_time or f"{a.event_date}（無時間，以當日 00:00 為分割時點）"
        lines.append(
            f"分割：{when} {stock_label(a.symbol, a.name)} {a.new:g} for {a.old:g}，"
            f"調整 {len(sr.lots)} 筆未平倉批次"
        )
        for lot in sr.lots:
            side = "多" if lot.direction == "LONG" else "空"
            lines.append(
                f"   交易 #{lot.trade_id}（{side}，{lot.opened_at[:10]} 開倉）："
                f"{lot.qty_before:g} → {lot.qty_after:g} 股，"
                f"每股成本 {lot.price_before:g} → {lot.price_after:g}"
            )
        for note in sr.notes:
            warn = "保留小數" in note or "對不上" in note
            lines.append(f"   ⚠ {note}" if warn else f"   {note}")
    for u in o.unmatched:
        state = "已記錄，剩餘股數未建交易" if u.recorded else "未記錄，下次匯入會再試"
        lines.append(
            f"⚠ 平倉找不到開倉：{stock_label(u.symbol, names.get(u.symbol))} {u.local_time}"
            f" {u.side} 剩 {u.quantity:g} 股（{state}）{db.unmatched_cost_note(u)}"
        )
    lines += dividend_lines(o.dividends, names)
    if report.dividends:
        lines += ["", "對帳單上的股利與預扣稅（這次讀到的合計）："]
        for (sym, ccy), v in sorted(report.dividends.items()):
            lines.append(
                f"   {stock_label(sym, names.get(sym))} {ccy}：股利 {_f(v['DIVIDEND'])}、"
                f"預扣稅 {_f(v['WITHHOLDING'])}、"
                f"淨額 {_f(v['DIVIDEND'] + v['WITHHOLDING'])}"
            )
    if report.corporate_actions:
        lines += ["", "公司行動（分割已自動調整未平倉批次，見上方「分割」；其他只記錄）："]
        for c in report.corporate_actions:
            ratio = c.split_ratio
            tag = f"【分割 {ratio[0]:g} for {ratio[1]:g}】" if ratio else ""
            qty = "" if c.quantity is None else f"，股數變動 {c.quantity:g}"
            label = stock_label(c.symbol or "（未知）", ibkr.description_name(c.description))
            lines.append(f"   {c.event_date} {label}{tag}：{c.description}{qty}")
    s = report.fee_stats["ALL"]
    if s.count:
        lines += [
            "",
            f"費用核對（{s.count} 筆）：實際 {_f(s.actual_total)}、估算 {_f(s.estimate_total)}、"
            f"差異 {_f(s.diff_total)}；平均差異 {_f(s.mean_diff, 4)}；±0.01 內 {s.within_cent} 筆",
            f"完整報表：{report.fee_report_path}",
        ]
    lines += ["", fx_reminder(report)]
    return "\n".join(lines)


def fx_reminder(report: RunReport) -> str:
    if not report.fx_rows:
        return (
            "提醒：沒有央行匯率檔，匯入的美元成交 fx_to_twd 留空；"
            "先跑 scripts/fetch_fx_cbc.py，再用 scripts/backfill_fx.py 補上。"
        )
    return (
        f"匯率：美元成交依成交當地日期查央行收盤匯率（匯率檔 {report.fx_rows} 筆，"
        f"最後 {report.fx_last}；假日沿用前一營業日並標記）。"
        "查不到的留空，更新匯率檔後可用 scripts/backfill_fx.py 補。"
    )
