"""元大月對帳單 PDF 匯入流程：讀 PDF（可有密碼）→ 解析 → 寫入（或預演）→ 摘要、持股核對、費用核對。

- 預演（預設）：把資料庫複製到記憶體再匯入，真實資料庫完全不動（也不套用新 migration）。
- 寫入（commit=True）：先用 tj.backup 備份資料庫，再匯入。
- --check-masked：只解析，印出遮罩後的結果（數字一律 9），不碰資料庫。

密碼：只能由終端機 getpass 輸入（不顯示）或 --password-stdin；不接受命令列參數、不讀環境變數或檔案。
密碼只留在記憶體，不寫檔、不寫 log、不出現在任何訊息裡。檔名一律遮罩（可能含帳號）。

本機快取：PDF 讀成功後，把每頁字元存成 `data/imports/yuanta/.cache/<檔案 sha256>.json`
（data/ 不 commit；路徑可用 TJ_YUANTA_CACHE 改）。下次讀同一份 PDF 直接用快取，不用再輸密碼。
快取只有對帳單內容、沒有密碼；不想留就加 --no-cache 或刪掉該資料夾。
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, TextIO
from zoneinfo import ZoneInfo

from tj import config, db
from tj.backup import backup_db
from tj.core.daytrade import daytrade_quantities
from tj.core.fees import TwFeeProfile
from tj.core.tw_fee_check import TwFeeCheck, TwFeeSample, check_tw_fees, report_markdown
from tj.importers import yuanta
from tj.importers.run import possible_duplicate_lines
from tj.trade_plans import summary_lines

MAX_PASSWORD_TRIES = 3


class PasswordError(ValueError):
    """密碼錯誤或沒有提供密碼（訊息不含密碼）。"""


def mask_filename(name: str) -> str:
    """檔名中 4 碼以上的數字（可能是帳號、日期）一律換成 9。"""
    return re.sub(r"\d{4,}", lambda m: "9" * len(m.group(0)), name)


# ------------------------------------------------------------------ 密碼
class PasswordSource:
    """一次執行內共用的密碼來源（同一資料夾的對帳單通常同一組密碼）。

    - interactive：用 getpass 詢問（不顯示），錯了可以再試，最多 MAX_PASSWORD_TRIES 次。
    - stdin：從 stdin 讀一行（--password-stdin），只用這一組，錯了就失敗。
    """

    def __init__(
        self,
        *,
        stdin: TextIO | None = None,
        prompt: Callable[[str], str] | None = None,
    ) -> None:
        self._stdin = stdin
        self._prompt = prompt or getpass.getpass
        self._cached: str | None = None
        self._stdin_used = False

    @property
    def interactive(self) -> bool:
        return self._stdin is None

    def cached(self) -> str | None:
        return self._cached

    def ask(self, label: str) -> str | None:
        """取得一組新密碼；stdin 模式第二次以後回傳 None。"""
        if self._stdin is not None:
            if self._stdin_used:
                return None
            self._stdin_used = True
            pw = self._stdin.readline().rstrip("\r\n")
        else:
            pw = self._prompt(f"{label} 有密碼，請輸入（不會顯示）：")
        return pw or None

    def remember(self, pw: str) -> None:
        self._cached = pw


def _is_password_error(exc: BaseException) -> bool:
    from pdfminer.pdfdocument import PDFPasswordIncorrect

    seen: set[int] = set()
    stack: list[Any] = [exc]
    while stack:
        e = stack.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        if isinstance(e, PDFPasswordIncorrect):
            return True
        stack.extend([e.__cause__, e.__context__])
        stack.extend(a for a in getattr(e, "args", ()) if isinstance(a, BaseException))
    return False


def _extract_pages(pdf: Any) -> list[list[yuanta.Word]]:
    pages = []
    for page in pdf.pages:
        pages.append(
            [
                yuanta.Word(c["text"], float(c["x0"]), float(c["x1"]), float(c["top"]))
                for c in page.chars
            ]
        )
    return pages


# ------------------------------------------------------------------ 本機快取
CACHE_VERSION = 1


def cache_dir() -> Path:
    env = os.environ.get("TJ_YUANTA_CACHE")
    return Path(env) if env else config.data_dir() / "imports" / "yuanta" / ".cache"


def _cache_path(path: Path, directory: Path) -> Path:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return directory / f"{digest}.json"


def load_cached_words(path: Path, directory: Path | None = None) -> list[list[yuanta.Word]] | None:
    """有這份 PDF（依內容 sha256）的快取就回傳每頁字元；沒有或壞掉回傳 None。"""
    p = _cache_path(path, directory or cache_dir())
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if data.get("version") != CACHE_VERSION:
            return None
        return [
            [yuanta.Word(str(t), float(a), float(b), float(c)) for t, a, b, c in page]
            for page in data["pages"]
        ]
    except ValueError, KeyError, TypeError, AttributeError:
        return None


def save_cached_words(
    path: Path, pages: list[list[yuanta.Word]], directory: Path | None = None
) -> Path:
    """存快取（先寫暫存檔再改名；權限只有自己能讀寫）。"""
    d = directory or cache_dir()
    d.mkdir(parents=True, exist_ok=True)
    p = _cache_path(path, d)
    payload = {
        "version": CACHE_VERSION,
        "pages": [[[w.text, w.x0, w.x1, w.top] for w in page] for page in pages],
    }
    tmp = p.with_suffix(".tmp")
    tmp.touch(mode=0o600)
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(p)
    return p


def read_pdf_words(
    path: Path, passwords: PasswordSource, label: str, *, use_cache: bool = True
) -> list[list[yuanta.Word]]:
    """讀 PDF 每頁的字元。先看本機快取；沒有才讀 PDF（有密碼時先試記住的密碼，再詢問），
    讀成功就寫快取。"""
    if use_cache:
        cached = load_cached_words(path)
        if cached is not None:
            return cached
    pages = _read_pdf_words_uncached(path, passwords, label)
    if use_cache:
        try:
            save_cached_words(path, pages)
        except OSError:
            print(f"{label}：快取寫入失敗（不影響這次匯入）", file=sys.stderr)
    return pages


def _read_pdf_words_uncached(
    path: Path, passwords: PasswordSource, label: str
) -> list[list[yuanta.Word]]:
    import pdfplumber

    def attempt(pw: str | None) -> list[list[yuanta.Word]] | None:
        try:
            with pdfplumber.open(path, password=pw or "") as pdf:
                return _extract_pages(pdf)
        except Exception as e:  # pdfplumber 會包成 PdfminerException
            if _is_password_error(e):
                return None
            raise ValueError(f"{label} 無法讀取（{type(e).__name__}）") from None

    pages = attempt(None)
    if pages is not None:
        return pages
    if passwords.cached():
        pages = attempt(passwords.cached())
        if pages is not None:
            return pages
    tries = MAX_PASSWORD_TRIES if passwords.interactive else 1
    for _ in range(tries):
        pw = passwords.ask(label)
        if pw is None:
            break
        pages = attempt(pw)
        if pages is not None:
            passwords.remember(pw)
            return pages
        if passwords.interactive:
            print("密碼不對。", file=sys.stderr)
    raise PasswordError(f"{label}：密碼錯誤或沒有提供密碼")


def collect_files(target: Path) -> list[Path]:
    """單一檔案，或資料夾內所有 *.pdf（不含子資料夾，依檔名排序）。"""
    if target.is_file():
        return [target]
    if target.is_dir():
        return sorted(p for p in target.iterdir() if p.is_file() and p.suffix.lower() == ".pdf")
    raise FileNotFoundError("找不到指定的檔案或資料夾")


# ------------------------------------------------------------------ 流程
@dataclass
class FileResult:
    label: str
    statement: yuanta.Statement | None = None
    error: str | None = None
    new: int = 0
    duplicate: int = 0
    unmatched_retry: int = 0
    unsupported: list[tuple[yuanta.TradeRow, str]] = field(default_factory=list)
    snapshot_rows: int = 0
    snapshot_replaced: bool = False


@dataclass
class HoldingDiff:
    symbol: str
    statement_qty: float | None
    journal_qty: float | None


@dataclass
class MonthCheck:
    month: str
    as_of: str
    diffs: list[HoldingDiff]
    matched: int
    market_value: Decimal
    equity_written: bool = False


@dataclass
class RunReport:
    committed: bool
    account: str
    files: list[FileResult]
    outcome: db.ImportOutcome | None = None
    months: list[MonthCheck] = field(default_factory=list)
    fee_check: TwFeeCheck | None = None
    fee_report_path: Path | None = None
    backup_path: Path | None = None
    warnings: list[str] = field(default_factory=list)
    names: dict[str, str] = field(default_factory=dict)  # 代號 → 名稱（對帳單＋標的資料）
    daytrade: dict[str, float] = field(default_factory=dict)  # external_id → 推測當沖股數


def _statement_names(files: list[FileResult]) -> dict[str, str]:
    names: dict[str, str] = {}
    for r in files:
        st = r.statement
        if st is None:
            continue
        for x in [*st.trades, *st.holdings]:
            if x.symbol and x.name:
                names.setdefault(x.symbol, x.name)
    return names


def parse_files(
    target: Path, passwords: PasswordSource, *, use_cache: bool = True
) -> list[FileResult]:
    out: list[FileResult] = []
    for i, path in enumerate(collect_files(target), start=1):
        r = FileResult(label=f"檔案 {i}（{mask_filename(path.name)}）")
        try:
            pages = read_pdf_words(path, passwords, r.label, use_cache=use_cache)
            r.statement = yuanta.parse_pages(pages)
        except (ValueError, OSError) as e:
            r.error = str(e) if isinstance(e, ValueError) else f"讀檔失敗：{type(e).__name__}"
        out.append(r)
    return out


def check_masked(target: Path, passwords: PasswordSource, *, use_cache: bool = True) -> str:
    parts = []
    for r in parse_files(target, passwords, use_cache=use_cache):
        if r.error or r.statement is None:
            parts.append(f"== {r.label}\n{r.error}")
            continue
        parts.append(yuanta.format_masked(r.statement, r.label))
    return "\n\n".join(parts)


def _open_target_db(db_path: Path, commit: bool) -> tuple[sqlite3.Connection, Path | None]:
    """commit：備份後開真實資料庫；預演：複製到記憶體。"""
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


def _month_check(conn: sqlite3.Connection, account: str, st: yuanta.Statement) -> MonthCheck:
    assert st.as_of is not None
    as_of = st.as_of.isoformat()
    journal = db.journal_positions(conn, account, as_of)
    stmt = {h.symbol: float(h.quantity) for h in st.holdings if h.quantity is not None}
    diffs, matched = [], 0
    for sym in sorted(set(journal) | set(stmt)):
        a, b = stmt.get(sym), journal.get(sym)
        if a is not None and b is not None and abs(a - b) < 1e-9:
            matched += 1
        else:
            diffs.append(HoldingDiff(sym, a, b))
    return MonthCheck(st.month or "", as_of, diffs, matched, st.holdings_market_value)


def run_import(
    target: Path,
    *,
    account: str,
    passwords: PasswordSource,
    commit: bool = False,
    equity_snapshot: bool = False,
    db_path: Path | None = None,
    fee_profile: TwFeeProfile | None = None,
    fee_report: Path | None = None,
    use_cache: bool = True,
) -> RunReport:
    account = db.validate_account_name(account)
    files = parse_files(target, passwords, use_cache=use_cache)
    report = RunReport(committed=commit, account=account, files=files)

    first: dict[str, int] = {}
    executions: list[yuanta.Execution] = []
    per_file: list[list[yuanta.Execution]] = []
    for i, r in enumerate(files):
        execs: list[yuanta.Execution] = []
        if r.statement is not None:
            execs, r.unsupported = yuanta.to_executions(r.statement)
            for p in r.statement.problems:
                report.warnings.append(f"{r.label}：{p}")
            for k, ok in r.statement.totals_check().items():
                if ok is False:
                    report.warnings.append(f"{r.label}：{k} 和逐筆加總不符")
        per_file.append(execs)
        for e in execs:
            if e.external_id not in first:
                first[e.external_id] = i
                executions.append(e)

    report.daytrade = daytrade_quantities(executions)
    conn, report.backup_path = _open_target_db(Path(db_path or config.db_path()), commit)
    try:
        report.outcome = db.import_broker_records(
            conn,
            account=account,
            source=yuanta.SOURCE,
            executions=executions,
            market="TW",
            exchange_tz=yuanta.EXCHANGE_TZ,
            daytrade=report.daytrade,
        )
        new = set(report.outcome.new_executions)
        retry = {u.external_id for u in report.outcome.unmatched if not u.recorded}
        for i, (r, execs) in enumerate(zip(files, per_file, strict=True)):
            for e in execs:
                if first[e.external_id] == i and e.external_id in new:
                    r.new += 1
                elif first[e.external_id] == i and e.external_id in retry:
                    r.unmatched_retry += 1
                else:
                    r.duplicate += 1
        for r in files:
            st = r.statement
            if st is None or not st.holdings:
                continue
            if st.as_of is None:
                report.warnings.append(f"{r.label}：找不到對帳單月份，庫存快照沒有寫入")
                continue
            bad = [h for h in st.holdings if h.problems or h.quantity is None]
            if bad:
                report.warnings.append(
                    f"{r.label}：庫存有 {len(bad)} 檔解析有問題，整份庫存快照沒有寫入"
                )
                continue
            r.snapshot_rows, r.snapshot_replaced = db.replace_holding_snapshot(
                conn,
                account=account,
                source=yuanta.SOURCE,
                month=st.month or "",
                as_of=st.as_of.isoformat(),
                holdings=[
                    db.HoldingInput(
                        symbol=h.symbol,
                        name=h.name or None,
                        quantity=float(h.quantity or 0),
                        ref_price=float(h.ref_price) if h.ref_price is not None else None,
                        market_value=float(h.market_value) if h.market_value is not None else None,
                    )
                    for h in st.holdings
                ],
            )
            mc = _month_check(conn, account, st)
            if equity_snapshot and mc.market_value > 0:
                db.set_equity_snapshot(conn, account, mc.as_of, float(mc.market_value), "TWD")
                mc.equity_written = True
            report.months.append(mc)
        report.names = {**db.instrument_names(conn), **_statement_names(files)}
    finally:
        conn.close()

    samples = [
        TwFeeSample(
            side=e.side,
            quantity=Decimal(str(e.quantity)),
            price=Decimal(str(e.price)),
            amount=Decimal(str(e.proceeds)),
            fee=Decimal(str(e.comm_fee)),
            tax=Decimal(str(e.tax)),
            trade_date=datetime.fromisoformat(e.local_time).date(),
            asset_type=e.asset_type,
            daytrade_qty=Decimal(str(report.daytrade.get(e.external_id, 0.0))),
        )
        for e in executions
        if e.proceeds is not None and not e.dca  # 定期定額手續費另計（費率不同），不納入核對
    ]
    if samples:
        profile = fee_profile or config.fee_profile()
        report.fee_check = check_tw_fees(samples, profile)
        out = fee_report or (config.data_dir() / "reports" / "yuanta_fee_check.md")
        out.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.now(ZoneInfo("Asia/Taipei")).strftime("%Y-%m-%d %H:%M")
        out.write_text(report_markdown(report.fee_check, profile, now), encoding="utf-8")
        report.fee_report_path = out
    return report


# ------------------------------------------------------------------ 輸出
def _q(x: float | None) -> str:
    return "—" if x is None else f"{x:,.0f}"


def format_report(report: RunReport) -> str:
    mode = "已寫入資料庫" if report.committed else "預演（沒有寫入；確認後加 --commit）"
    lines = [f"== 元大對帳單匯入：{mode}", f"帳戶分類：{report.account}"]
    if report.backup_path:
        lines.append(f"寫入前備份：{report.backup_path}")
    lines.append("")
    for r in report.files:
        lines.append(f"-- {r.label}")
        if r.error:
            lines.append(f"   {r.error}")
            continue
        st = r.statement
        assert st is not None
        lines.append(f"   月份：{st.month or '（未偵測到）'}（來源：{st.month_source or '—'}）")
        lines.append(
            f"   成交：解析 {len(st.trades)} 筆；新增 {r.new}、略過（重複）{r.duplicate}、"
            f"不能匯入 {len(r.unsupported)}、賣出找不到買進待重試 {r.unmatched_retry}"
        )
        for t in st.trades:
            side = {"BUY": "買", "SELL": "賣"}.get(t.side or "", t.side_text or "?")
            lines.append(
                f"   {t.trade_date} {t.symbol} {t.name} {side} {_q(float(t.quantity or 0))} 股"
                f" @ {t.price} 金額 {_q(float(t.amount or 0))} 手續費 {t.fee} 稅 {t.tax}"
                + ("（零股）" if t.is_odd_lot else "")
                + ("（定期定額）" if t.dca else "")
            )
        for t, reason in r.unsupported:
            label = db.stock_label(t.symbol or "（未知）", t.name or report.names.get(t.symbol))
            lines.append(f"   ⚠ 不能匯入：{t.trade_date} {label}：{reason}")
        if st.holdings:
            state = "（覆寫同月份舊快照）" if r.snapshot_replaced else ""
            lines.append(
                f"   庫存：{len(st.holdings)} 檔，市值合計 {_q(float(st.holdings_market_value))}；"
                f"快照寫入 {r.snapshot_rows} 檔{state}"
            )
    o = report.outcome
    names = report.names

    def label(sym: str) -> str:
        return db.stock_label(sym, names.get(sym))

    if o is not None:
        lines += [
            "",
            f"交易：新開 {o.trades_opened}、平倉 {o.trades_closed}、部分平倉拆批 {o.lots_split}",
        ]
        lines += possible_duplicate_lines(o)
        lines += summary_lines(o.plans)
        n_dt = len(report.daytrade)
        if n_dt:
            lines.append(
                f"當沖辨識（同日同代號有買有賣，推測）：{n_dt} 筆成交含當沖；"
                f"這次標「當沖」的交易 {len(o.daytrade_trades)} 筆"
            )
        if o.out_of_order:
            lines.append(
                "⚠ 這些代號有比資料庫既有成交更早的新成交，FIFO 配對可能不正確"
                "（請依月份順序匯入）：" + "、".join(label(s) for s in sorted(o.out_of_order))
            )
        for u in o.unmatched:
            state = "已記錄，剩餘股數未建交易" if u.recorded else "未記錄，下次匯入會再試"
            lines.append(
                f"⚠ 賣出找不到買進（可能是日誌開始前就持有）：{label(u.symbol)} {u.local_time[:10]}"
                f" 剩 {u.quantity:g} 股（{state}）{db.unmatched_cost_note(u)}"
            )
    for mc in report.months:
        lines += ["", f"持股核對（{mc.month}，截至 {mc.as_of}）：相符 {mc.matched} 檔"]
        for d in mc.diffs:
            lines.append(
                f"   {label(d.symbol)}：對帳單 {_q(d.statement_qty)} 股、"
                f"日誌 {_q(d.journal_qty)} 股"
            )
        if mc.equity_written:
            lines.append(
                f"   已寫入帳戶權益快照 {mc.as_of}：{_q(float(mc.market_value))} TWD"
                "（只含股票市值）"
            )
    c = report.fee_check
    if c is not None:
        f = c.fee["全部"]
        lines += [
            "",
            f"費用核對：手續費 {f.count} 筆，完全相符 {f.exact}，差異合計 {f.diff_total}；"
            f"交易稅 {c.tax['全部賣出'].count} 筆，完全相符 {c.tax['全部賣出'].exact}"
            + (f"；⚠ 推測當沖但稅額符合一般稅率 {c.daytrade_warn} 筆" if c.daytrade_warn else ""),
            f"完整報表：{report.fee_report_path}",
        ]
    for w in report.warnings:
        lines.append(f"⚠ {w}")
    return "\n".join(lines)
