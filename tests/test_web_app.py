"""用 AppTest 執行網頁版畫面（不開瀏覽器、不連網；只用合成資料）。"""

from __future__ import annotations

import pytest
from streamlit.testing.v1 import AppTest
from test_import_ibkr import ACCT, BASIC, statement
from yuanta_synth import statement_pages, write_pdf

from tj import web_store

SCRIPT = "import asyncio\nfrom tj import web_app\nasyncio.run(web_app.main())\n"


@pytest.fixture
def root(tmp_path, monkeypatch):
    root = tmp_path / "web"
    root.mkdir()
    monkeypatch.setenv("TJ_WEB_DATA", str(root))
    # 畫面會自己改這幾個環境變數；先設一次，測試結束才會還原
    for name in ("TJ_DATA_DIR", "TJ_FX_CSV", "TJ_FEES_PATH", "TJ_DB_PATH"):
        monkeypatch.setenv(name, "")
    monkeypatch.setattr("tj.web_app.DEMO_ROOT", tmp_path / "demo")
    return root


def start() -> AppTest:
    at = AppTest.from_string(SCRIPT, default_timeout=60).run()
    assert not at.exception
    return at


def click(at: AppTest, label: str) -> AppTest:
    next(b for b in at.button if b.label == label).click()
    at.run()
    assert not at.exception
    return at


def put(at: AppTest, label: str, files) -> None:
    next(u for u in at.file_uploader if label in u.label).set_value(files)


def ibkr(at: AppTest, *texts: str) -> AppTest:
    put(
        at,
        "Activity Statement",
        [(f"{i}.csv", t.encode(), "text/csv") for i, t in enumerate(texts)],
    )
    return click(at, "匯入 IBKR")


def texts(at: AppTest) -> str:
    return "\n".join(e.value for kind in (at.error, at.warning, at.info, at.success) for e in kind)


def test_ibkr_import_saves_and_survives_reload(root):
    at = ibkr(start(), statement(*BASIC))
    assert "已存檔" in texts(at) and "按「結果」看數字" in texts(at)
    assert at.metric
    assert ACCT not in texts(at)
    assert start().metric  # 重新開啟還在


@pytest.mark.parametrize("wrong", ["hello\n", "日期,代號,股數\n2024-03-01,AAA,100\n", ""])
def test_wrong_csv_is_not_reported_as_saved(root, wrong):
    at = ibkr(start(), wrong)
    assert "沒有匯入" in texts(at) and "Activity Statement" in texts(at)
    assert "已存檔" not in texts(at)
    assert not web_store.db_file(root).exists()  # 不留空的資料庫


def test_wrong_csv_next_to_good_one_is_named(root):
    at = ibkr(start(), "hello\n", statement(*BASIC))
    assert "不像 IBKR" in texts(at) and "已存檔" in texts(at)
    assert at.metric


def test_wrong_csv_keeps_existing_data(root):
    ibkr(start(), statement(*BASIC))
    before = web_store.db_file(root).read_bytes()
    at = ibkr(start(), "hello\n")
    assert "沒有匯入" in texts(at)
    assert web_store.db_file(root).read_bytes() == before


def test_dividend_without_holding_is_warned(root):
    d = "2024-05-16,ZZZ(US0000000009) Cash Dividend USD 0.25 per Share (Ordinary Dividend),25"
    extra = [
        "Dividends,Header,Currency,Account,Date,Description,Amount",
        f"Dividends,Data,USD,{ACCT},{d}",
    ]
    at = ibkr(start(), statement(*BASIC, extra=extra))
    assert "找不到當時的持股" in texts(at) and "ZZZ" in texts(at)


def yuanta(at: AppTest, tmp_path, pages, *, password=None, typed="") -> AppTest:
    pdf = write_pdf(tmp_path / "a.pdf", pages, password)
    put(at, "月對帳單", [("a.pdf", pdf.read_bytes(), "application/pdf")])
    next(t for t in at.text_input if "PDF 密碼" in t.label).set_value(typed)
    return click(at, "匯入元大")


def test_yuanta_asks_discount_then_imports(root, tmp_path):
    at = click(start(), "記住折扣")
    assert web_store.read_discount(root) == 1.0
    at = yuanta(at, tmp_path, statement_pages())
    assert "新增 6 筆成交" in texts(at) and "已存檔" in texts(at)
    assert at.metric
    assert "56**78" not in texts(at)


def test_yuanta_wrong_password(root, tmp_path):
    at = click(start(), "記住折扣")
    at = yuanta(at, tmp_path, statement_pages(), password="Fake-Pw-0000", typed="Fake-Wrong")
    assert "沒有匯入" in texts(at) and "密碼" in texts(at)
    assert "Fake-Wrong" not in texts(at)
    assert not web_store.db_file(root).exists()


def test_yuanta_unrelated_pdf(root, tmp_path):
    from yuanta_synth import Place

    at = click(start(), "記住折扣")
    at = yuanta(at, tmp_path, [[Place("別的文件", 30, 40)]])
    assert "沒有匯入" in texts(at) and "已存檔" not in texts(at)
    assert not web_store.db_file(root).exists()


def test_backup_wipe_restore(root):
    at = ibkr(start(), statement(*BASIC))
    numbers = [m.value for m in at.metric]
    backup = web_store.backup_bytes(root)

    assert "請先勾選確認" in texts(click(at, "刪除全部資料"))
    assert web_store.db_file(root).exists()

    next(c for c in at.checkbox if "全部刪除" in c.label).check()
    at = click(at, "刪除全部資料")
    assert "已經全部刪除" in texts(at)
    assert list(root.iterdir()) == [] and not at.metric

    put(at, "備份檔", ("b.db", b"hello", "application/octet-stream"))
    assert "不是交易日誌的備份檔" in texts(click(at, "還原"))
    put(at, "備份檔", ("b.db", backup, "application/octet-stream"))
    at = click(at, "還原")
    assert "已還原" in texts(at)
    assert [m.value for m in at.metric] == numbers


def test_broken_database_can_still_be_deleted(root):
    web_store.db_file(root).write_bytes(b"SQLite format 3\x00" + b"x" * 5000)
    at = start()
    assert "讀不出來" in texts(at)
    next(c for c in at.checkbox if "全部刪除" in c.label).check()
    assert "已經全部刪除" in texts(click(at, "刪除全部資料"))


def test_demo_does_not_touch_user_data(root):
    at = click(start(), "先看示範（全部是假資料）")
    assert at.metric and "示範資料" in texts(at)
    assert list(root.iterdir()) == []
    at = click(at, "結束示範，用我的資料")
    assert not at.metric
