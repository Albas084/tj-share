"""純瀏覽器網頁版的畫面（web/main.py 呼叫）。

- 資料放在 TJ_WEB_DATA（預設 /tj-data，瀏覽器的 IndexedDB）；示範資料放在不存檔的暫存資料夾。
- 每次改動資料後都自己存一次並等結果，成功才顯示「已存檔」。
- 對帳單只在匯入當下放進記憶體裡的暫存資料夾，匯入完就刪；密碼不存。
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

import streamlit as st

from tj import config, db, web_store, web_summary
from tj.backup import today_taipei
from tj.core.fx import FxTable, load_fx_table
from tj.importers import ibkr, yuanta_run
from tj.importers import run as ibkr_run

SAVE_TIMEOUT = 60
_IBKR_RE = re.compile(r"^\ufeff?\"?(Statement|Trades)\"?,", re.M)  # 英文版 Activity Statement 才有
DEMO_ROOT = Path(tempfile.gettempdir()) / "tj-demo"
SAVE_FAILED = (
    "改動還沒有存進瀏覽器（可能是空間不足，或用了無痕視窗）。"
    "請先到「備份與刪除」下載備份，不然關掉分頁就會不見。"
)


def data_root() -> Path:
    return Path(os.environ.get("TJ_WEB_DATA", "/tj-data"))


def fx_file() -> Path:
    return config.PROJECT_ROOT / "fx" / "usd_twd_cbc.csv"


async def persist() -> bool:
    """把檔案寫進 IndexedDB 並等它完成。不在瀏覽器裡（測試）時檔案本來就在磁碟上。"""
    if sys.platform != "emscripten":
        return True
    import pyodide_js
    from pyodide.ffi import create_once_callable

    done = asyncio.get_running_loop().create_future()

    def finish(err: Any = None) -> None:
        if not done.done():
            done.set_result(not err)  # 成功時 err 是 null

    pyodide_js.FS.syncfs(False, create_once_callable(finish))
    try:
        return await asyncio.wait_for(done, SAVE_TIMEOUT)
    except TimeoutError:
        return False


async def _save_and_rerun(*messages: tuple[str, str]) -> None:
    """存檔，把結果留到重新整理後顯示。messages：(st 的函式名稱, 文字)。"""
    ok = await persist()
    st.session_state["flash"] = [
        *messages,
        ("success", "已存檔（存在這個瀏覽器裡）。") if ok else ("error", SAVE_FAILED),
    ]
    st.session_state["round"] = st.session_state.get("round", 0) + 1  # 換掉上傳欄位，清空檔案
    st.rerun()


def _use(root: Path, fx: Path) -> None:
    """匯入程式從環境變數找資料夾、匯率和費率。"""
    os.environ["TJ_DATA_DIR"] = str(root)
    os.environ["TJ_FX_CSV"] = str(fx)
    os.environ.pop("TJ_DB_PATH", None)
    if (root / "fees.toml").is_file():
        os.environ["TJ_FEES_PATH"] = str(root / "fees.toml")
    else:
        os.environ.pop("TJ_FEES_PATH", None)


def _fx_table() -> FxTable | None:
    try:
        return load_fx_table(config.fx_csv_path())
    except ValueError:
        return None


def _load_trades(root: Path) -> list[dict[str, Any]]:
    path = web_store.db_file(root)
    if not path.is_file():
        return []
    conn = db.connect(path)
    try:
        return db.list_trades(conn)
    finally:
        conn.close()


def _refresh_db(root: Path) -> int:
    """升級舊資料庫，並用最新匯率補上之前查不到的；回傳補了幾筆成交。"""
    path = web_store.db_file(root)
    if not path.is_file():
        return 0
    conn = db.connect(path)
    try:
        before = db.current_version(conn)
        upgraded = db.init_db(conn) != before
        blank = "SELECT COUNT(*) FROM fills WHERE fx_to_twd IS NULL"
        n = conn.execute(blank).fetchone()[0]
        table = _fx_table()
        if table:
            db.backfill_fx(conn, table, commit=True)
        filled = n - conn.execute(blank).fetchone()[0]
        return filled or int(upgraded)
    finally:
        conn.close()


# ------------------------------------------------------------------ 主畫面
async def main() -> None:
    st.set_page_config(page_title="台股＋美股交易日誌", page_icon="📒")
    logging.getLogger("pdfminer").setLevel(logging.WARNING)  # 除錯訊息會印出對帳單內容
    st.title("台股＋美股交易日誌")

    if st.session_state.get("demo"):
        _demo_page()
        return

    root = data_root()
    _use(root, fx_file())
    if not st.session_state.get("ready"):
        st.session_state["ready"] = True
        try:
            changed = _refresh_db(root)
        except Exception as e:  # 資料庫打不開也要能下載備份、還原或刪除
            st.session_state["broken"] = type(e).__name__
            changed = 0
        if changed and not await persist():
            st.session_state["flash"] = [("error", SAVE_FAILED)]

    for kind, text in st.session_state.pop("flash", []):
        getattr(st, kind)(text)

    try:
        rows = _load_trades(root)
    except Exception as e:
        rows = []
        st.error(
            f"存在瀏覽器裡的資料讀不出來（{type(e).__name__}）。"
            "請到「備份與刪除」用之前的備份還原。"
        )
    if rows:
        result, imports, manage = st.tabs(["結果", "匯入對帳單", "備份與刪除"])
        with result:
            _result_page(rows)
    else:
        st.write(
            "匯入元大或 IBKR 的對帳單，看換成台幣賺賠多少、付了多少費用，以及賺的和賠的各抱多久。"
        )
        if st.button("先看示範（全部是假資料）", key="demo_on"):
            st.session_state["demo"] = True
            st.rerun()
        imports, manage = st.tabs(["匯入對帳單", "備份與刪除"])
    with imports:
        await _import_page(root)
    with manage:
        await _manage_page(root, bool(rows))
    st.divider()
    st.caption(
        "對帳單、密碼和交易資料都只在你的瀏覽器裡處理，不會上傳。"
        "這個網頁不下單、不連券商，也不是投資建議。試用版，數字請和對帳單核對。"
    )


def _demo_page() -> None:
    st.warning("示範資料：代號、價格、匯率和損益全部是假的，也不會存檔。")
    if st.button("結束示範，用我的資料", key="demo_off"):
        st.session_state["demo"] = False
        st.rerun()
    _use(DEMO_ROOT, DEMO_ROOT / "fx" / "usd_twd_cbc.csv")
    if not web_store.db_file(DEMO_ROOT).is_file():
        scripts = str(config.PROJECT_ROOT / "scripts")
        if scripts not in sys.path:
            sys.path.append(scripts)
        from demo import build

        build(DEMO_ROOT)
    _result_page(_load_trades(DEMO_ROOT))


def _money(x: float) -> str:
    return f"{round(x):,}"


def _result_page(rows: list[dict[str, Any]]) -> None:
    page = web_summary.one_page(rows)
    if page.missing:
        st.warning(f"有 {len(page.missing)} 筆已賣出的交易查不到匯率，**沒有算進下面的台幣數字**。")
        with st.expander("看是哪幾筆"):
            st.dataframe(page.missing, hide_index=True)
    a, b, c = st.columns(3)
    a.metric("已實現損益（台幣，已扣費用）", _money(page.net_twd))
    b.metric("手續費和稅（台幣）", _money(page.fee_twd + page.tax_twd))
    c.metric("股利（台幣，稅後）", _money(page.dividend_twd))
    st.caption(
        f"算進台幣的已賣出交易 {page.counted} 筆。費用裡手續費 {_money(page.fee_twd)}、"
        f"稅 {_money(page.tax_twd)}。還沒賣的 {page.open} 筆沒有算在裡面。"
    )

    st.subheader("有沒有太早賣、抱太久")
    st.write(web_summary.hold_verdict(page.winners, page.losers))
    st.dataframe(
        [
            {
                "": name,
                "筆數": s.count,
                "抱幾天（中位數）": "—" if s.median_days is None else f"{s.median_days:g}",
                "平均報酬率": "—" if s.avg_return is None else f"{s.avg_return:+.1%}",
            }
            for name, s in (("賺錢的", page.winners), ("賠錢的", page.losers))
        ],
        hide_index=True,
    )
    st.caption("只比較抱的天數，沒有看賣掉之後的股價，所以不代表晚一點賣會比較好。")

    if page.monthly:
        st.subheader("每月損益")
        st.dataframe(
            [{"月份（賣出日）": m, "台幣損益": _money(v)} for m, v in page.monthly.items()],
            hide_index=True,
        )
    table = _fx_table()
    if table and not st.session_state.get("demo"):
        st.caption(f"美元匯率：中央銀行收盤匯率，資料到 {max(table.rates)}。")


# ------------------------------------------------------------------ 匯入
def _write_uploads(folder: Path, uploads: list[Any], suffix: str) -> None:
    for i, f in enumerate(uploads, start=1):
        stem = Path(f.name).stem.replace("/", "_")[:60]
        (folder / f"{i:03d}-{stem}{suffix}").write_bytes(f.getvalue())


async def _import_page(root: Path) -> None:
    n = st.session_state.get("round", 0)
    st.subheader("元大")
    discount = web_store.read_discount(root)
    if discount is None or st.session_state.get("edit_discount"):
        await _discount_form(root, discount)
    else:
        left, right = st.columns([3, 1])
        left.caption(f"你的手續費折扣：{discount:g}（只用來核對費用，損益用對帳單上的實際金額）")
        if right.button("改折扣", key="discount_edit"):
            st.session_state["edit_discount"] = True
            st.rerun()
        with st.form(f"yuanta{n}", clear_on_submit=True):
            files = st.file_uploader(
                "證券電子綜合月對帳單（PDF，可以一次選很多個月）",
                type="pdf",
                accept_multiple_files=True,
                key=f"yuanta_files{n}",
            )
            account = st.text_input("帳戶名稱（自己取，不要填帳號）", "元大", key="yuanta_account")
            password = st.text_input(
                "PDF 密碼（只在這次匯入用，不會存）",
                type="password",
                autocomplete="off",
                key=f"yuanta_password{n}",
            )
            go = st.form_submit_button("匯入元大")
        if go:
            await _run_import(root, files, ".pdf", lambda d: _yuanta(root, d, account, password))

    st.subheader("IBKR")
    with st.form(f"ibkr{n}", clear_on_submit=True):
        files = st.file_uploader(
            "Activity Statement（CSV）。有好幾個年份請一次全選，買賣才配得起來",
            type="csv",
            accept_multiple_files=True,
            key=f"ibkr_files{n}",
        )
        account = st.text_input("帳戶名稱（自己取，不要填帳號）", "IBKR", key="ibkr_account")
        go = st.form_submit_button("匯入 IBKR")
    if go:
        await _run_import(root, files, ".csv", lambda d: _ibkr(root, d, account))


async def _discount_form(root: Path, current: float | None) -> None:
    with st.form("discount"):
        value = st.number_input(
            "你的元大手續費打幾折？（六折填 0.6，不打折或不知道填 1）",
            min_value=0.01,
            max_value=1.0,
            value=current or 1.0,
            step=0.05,
            key="discount_value",
        )
        st.caption("只用來核對對帳單上的手續費，不影響損益。之後可以改。")
        if st.form_submit_button("記住折扣"):
            web_store.save_discount(root, value)
            st.session_state["edit_discount"] = False
            await _save_and_rerun()


def _none_read(errors: list[str]) -> ValueError:
    """一個檔案都讀不出來：不算匯入，畫面也不能說「已存檔」。"""
    more = f"（另外還有 {len(errors) - 5} 個檔案也讀不出來）" if len(errors) > 5 else ""
    return ValueError("；".join(errors[:5]) + more)


async def _run_import(root: Path, files: list[Any], suffix: str, work: Any) -> None:
    if not files:
        st.error("還沒有選檔案。")
        return
    with st.spinner("匯入中…檔案多的話要等一下，請不要關掉分頁"):
        existed = web_store.db_file(root).is_file()
        await asyncio.sleep(0.1)  # 先讓「匯入中」顯示出來，解析時畫面不會更新
        try:
            with tempfile.TemporaryDirectory() as tmp:
                _write_uploads(Path(tmp), files, suffix)
                messages = work(Path(tmp))
        except Exception as e:
            if not existed:  # 第一次匯入就失敗：不留空的資料庫
                web_store.db_file(root).unlink(missing_ok=True)
            if isinstance(e, ValueError):
                st.error(f"沒有匯入：{e}")
            else:
                st.error(f"匯入失敗（{type(e).__name__}），資料沒有變動。可能是對帳單格式不同。")
            return
        if _load_trades(root):
            messages.append(("info", "按「結果」看數字。"))
        await _save_and_rerun(*messages)


def _outcome_messages(outcome: db.ImportOutcome | None) -> list[tuple[str, str]]:
    if outcome is None:
        return []
    out = []
    if outcome.unmatched:
        names = "、".join(sorted({u.symbol for u in outcome.unmatched})[:10])
        out.append(
            (
                "warning",
                f"{len(outcome.unmatched)} 筆賣出找不到當初的買進（{names}），沒有算進損益。"
                "把更早的對帳單一起匯入就會補上。",
            )
        )
    if outcome.possible_duplicates:
        out.append(
            ("warning", f"{len(outcome.possible_duplicates)} 筆可能和已有的交易重複，請核對。")
        )
    lost = outcome.dividends.unmatched if outcome.dividends else []
    if lost:
        names = "、".join(sorted({i.symbol or "（未知）" for i in lost})[:10])
        out.append(
            (
                "warning",
                f"{len(lost)} 筆股利或預扣稅找不到當時的持股（{names}），沒有算進股利。"
                "把更早的對帳單匯入就會補上。",
            )
        )
    out += [("warning", w) for w in outcome.warnings]
    return out


def _yuanta(root: Path, folder: Path, account: str, password: str) -> list[tuple[str, str]]:
    report = yuanta_run.run_import(
        folder,
        account=account,
        passwords=yuanta_run.PasswordSource(stdin=io.StringIO(password + "\n")),
        commit=True,
        db_path=web_store.db_file(root),
        use_cache=False,
    )
    ok = [f for f in report.files if not f.error]
    if not ok:
        raise _none_read([f.error for f in report.files])
    new, dup = sum(f.new for f in ok), sum(f.duplicate for f in ok)
    used = any(f.new or f.duplicate or f.unsupported or f.unmatched_retry for f in ok)
    if not used and not report.months and report.warnings:  # 打得開，但不是這種對帳單
        raise _none_read(report.warnings)
    out = [("info", f"讀了 {len(ok)} 個檔案：新增 {new} 筆成交、{dup} 筆之前匯過。")]
    out += [("error", f.error) for f in report.files if f.error]
    skipped = sum(len(f.unsupported) for f in ok)
    if skipped:
        out.append(("warning", f"{skipped} 筆是還不支援的交易種類，沒有匯入。"))
    out += _outcome_messages(report.outcome)
    out += [("warning", w) for w in report.warnings]
    diffs = sum(len(m.diffs) for m in report.months)
    if diffs:
        out.append(
            ("warning", f"有 {diffs} 處庫存股數和對帳單不同，通常是少了更早的月份，請核對。")
        )
    return out


def _ibkr(root: Path, folder: Path, account: str) -> list[tuple[str, str]]:
    # 解析程式會略過不認得的內容，所以拿錯檔案要在這裡先擋，不然會變成「匯入成功 0 筆」
    wrong = []
    for path in sorted(folder.iterdir()):
        if not _IBKR_RE.search(path.read_bytes().decode("utf-8", "replace")):
            wrong.append(
                f"{ibkr.mask(path.name)}：不像 IBKR 的 Activity Statement"
                "（下載時格式選 CSV、語言選英文）"
            )
            path.unlink()
    if not any(folder.iterdir()):
        raise _none_read(wrong)
    report = ibkr_run.run_import(
        folder, account=account, commit=True, db_path=web_store.db_file(root)
    )
    ok = [f for f in report.files if not f.read_error]
    if not ok:
        raise _none_read(wrong + [f"{f.label}：{f.read_error}" for f in report.files])
    new, dup = sum(f.new for f in ok), sum(f.duplicate for f in ok)
    cash = sum(f.cash_new for f in ok)
    out = [
        (
            "info",
            f"讀了 {len(ok)} 個檔案：新增 {new} 筆成交、{cash} 筆股利等現金紀錄，"
            f"{dup} 筆成交之前匯過。",
        )
    ]
    out += [("error", w) for w in wrong]
    for f in report.files:
        if f.read_error:
            out.append(("error", f"{f.label}：{f.read_error}"))
        if f.problems:
            p = f.problems[0]
            out.append(
                (
                    "warning",
                    f"{f.label}：{len(f.problems)} 列看不懂、沒有匯入"
                    f"（第一個在第 {p.line_no} 列：{p.reason}）。",
                )
            )
        out += [("warning", f"{f.label}：{w}") for w in f.option_warnings]
    skipped = sum(f.unsupported for f in ok)
    if skipped:
        out.append(("warning", f"{skipped} 筆是還不支援的交易種類，沒有匯入。"))
    out += _outcome_messages(report.outcome)
    if not report.fx_rows:
        out.append(("warning", "這個網站現在沒有匯率資料，美元交易暫時沒辦法換成台幣。"))
    return out


# ------------------------------------------------------------------ 備份與刪除
async def _manage_page(root: Path, has_trades: bool) -> None:
    n = st.session_state.get("round", 0)
    exists = web_store.db_file(root).is_file()
    st.subheader("備份")
    st.write(
        "資料只存在這個瀏覽器。清除瀏覽資料、換電腦或換瀏覽器都會看不到，請偶爾下載備份。"
        "備份檔沒有加密，裡面是你的交易紀錄，請自己收好。"
    )
    if exists:
        try:
            data = web_store.backup_bytes(root)
        except Exception:
            data = web_store.db_file(root).read_bytes()  # 壞掉也讓人拿得走原檔
        st.download_button(
            "下載備份",
            data,
            file_name=f"tj-backup-{today_taipei():%Y%m%d}.db",
            mime="application/octet-stream",
            key="backup",
        )
    st.subheader("還原")
    with st.form(f"restore{n}"):
        upload = st.file_uploader("選之前下載的備份檔（.db）", type="db", key=f"restore_file{n}")
        sure = not exists or st.checkbox("我知道現在的資料會被備份檔取代", key=f"restore_sure{n}")
        go = st.form_submit_button("還原")
    if go:
        if upload is None:
            st.error("還沒有選備份檔。")
        elif not sure:
            st.error("請先勾選確認。")
        else:
            try:
                count = web_store.restore_bytes(root, upload.getvalue())
                _refresh_db(root)
            except web_store.RestoreError as e:
                st.error(str(e))
            else:
                await _save_and_rerun(("info", f"已還原 {count} 筆交易。"))
    st.subheader("刪除全部資料")
    with st.form(f"wipe{n}"):
        st.write("刪除這個瀏覽器裡的交易、自動備份、費用報表和折扣設定。**刪了救不回來。**")
        sure = st.checkbox("我確定要全部刪除", key=f"wipe_sure{n}")
        go = st.form_submit_button("刪除全部資料")
    if go:
        if not sure:
            st.error("請先勾選確認。")
        else:
            web_store.wipe(root)
            ok = await persist()
            st.session_state.clear()
            st.session_state["round"] = n + 1
            st.session_state["flash"] = [
                ("success", "已經全部刪除。")
                if ok
                else ("error", "刪除沒有存進瀏覽器，重新載入後資料可能還在，請再刪一次。")
            ]
            st.rerun()
