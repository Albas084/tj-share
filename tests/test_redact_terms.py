"""本機禁用詞清單：解析、替換規則、套用到檢討輸入檔的範圍與計數。

只用假資料與暫存的假 redact.toml（詞都是無意義的佔位詞），絕不讀使用者真實清單。
"""

import json

import pytest

from tj import db
from tj.core.redact_terms import (
    NO_TERMS,
    Term,
    apply_terms,
    load_terms,
    parse_terms,
)
from tj.core.review import REDACTED
from tj.export import review_input_for_week, write_review_input
from tj.models import FillInput

WEEK = "2026-W48"

FAKE_TOML = """\
[[names]]
text = "假名甲"
replace = "[朋友A]"

[[names]]
words = ["假名乙", "Fakebob"]
replace = "[朋友B]"

[[names]]
text = "假股"

[[euphemisms]]
text = "粗詞"
replace = "代稱X"
"""


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "j.db")
    db.init_db(c)
    yield c
    c.close()


@pytest.fixture
def fake_list(tmp_path, monkeypatch):
    p = tmp_path / "redact.toml"
    p.write_text(FAKE_TOML, encoding="utf-8")
    monkeypatch.setenv("TJ_REDACT_CONFIG", str(p))
    return p


def _add(conn, *, account="元大", symbol="TEST", **plan):
    common = {"currency": "TWD", "exchange_tz": "Asia/Taipei"}
    fills = [
        FillInput("2026-11-23T01:30:00Z", "BUY", 1000, 100.0, **common),
        FillInput("2026-11-27T05:00:00Z", "SELL", 1000, 110.0, **common),
    ]
    return db.add_trade_with_fills(
        conn, account=account, symbol=symbol, market="TW", planned_stop=95.0, fills=fills, **plan
    )


# ---------------------------------------------------------------- 解析
def test_parse_text_words_and_defaults():
    t = parse_terms(
        {
            "names": [{"text": "甲"}, {"words": ["乙", "丙"], "replace": "[B]"}],
            "euphemisms": [{"text": "丁"}],
        }
    )
    assert t.loaded
    assert t.names == (Term("甲", "[已移除]"), Term("乙", "[B]"), Term("丙", "[B]"))
    assert t.euphemisms == (Term("丁", "[代稱]"),)


@pytest.mark.parametrize(
    ("data", "msg"),
    [
        ({"names": [{"text": "甲"}, {"text": "甲", "replace": "X"}]}, "代稱不同"),
        ({"names": [{"text": "Ab"}], "euphemisms": [{"text": "aB", "replace": "X"}]}, "代稱不同"),
        ({"names": [{"text": "甲", "words": ["乙"]}]}, "其中一個"),
        ({"names": [{"words": []}]}, "非空"),
        ({"names": [{"text": "  "}]}, "空白"),
        ({"other": []}, "不認得"),
    ],
)
def test_parse_errors(data, msg):
    with pytest.raises(ValueError, match=msg):
        parse_terms(data)


def test_missing_file_means_no_list(tmp_path):
    t = load_terms(tmp_path / "nope.toml")
    assert t is NO_TERMS and not t.loaded and t.empty


def test_env_override(fake_list):
    t = load_terms()
    assert t.loaded and len(t.names) == 4 and len(t.euphemisms) == 1


# ---------------------------------------------------------------- 比對規則
def test_apply_terms_case_insensitive_longest_first_single_pass():
    terms = (
        Term("Bob", "[B]"),
        Term("Bobby Lee", "[BL]"),
        Term("[B]", "不該再被換"),  # 替換結果不會再被比對
    )
    counts: dict[str, int] = {}
    out = apply_terms("bobby lee 和 BOB 吃飯", terms, "names", counts)
    assert out == "[BL] 和 [B] 吃飯"
    assert counts == {"names": 2}


# ---------------------------------------------------------------- 套用到匯出
def test_export_applies_list_to_free_text_only(conn, tmp_path, fake_list):
    tid = _add(
        conn,
        symbol="假股",  # 禁用詞剛好和標的名稱相同：代號欄位不換
        setup_note="假名甲說假股會漲，fakebob 也說",
        invalidation="假名乙打 0912-345-678 就出場",
    )
    db.update_trade_review(
        conn,
        tid,
        planned_stop=95,
        invalidation="假名乙打 0912-345-678 就出場",
        review="太粗詞了，下次不聽假名甲",
        strategy_tags=["假名甲推薦"],
    )
    path = write_review_input(conn, WEEK, tmp_path / "out")
    text = path.read_text("utf-8")
    for secret in ("假名甲", "假名乙", "fakebob", "粗詞", "0912-345-678"):
        assert secret not in text, secret
    data = json.loads(text)
    t = data["trades"][0]
    assert t["symbol"] == "假股"
    assert t["account"] == "元大"
    # 自由文字裡提到和禁用詞同名的股票也會被換掉（README 有提醒）
    assert t["setup_note"] == "[朋友A]說[已移除]會漲，[朋友B] 也說"
    assert t["plan"]["invalidation"] == f"[朋友B]打 {REDACTED} 就出場"
    assert t["review"] == "太代稱X了，下次不聽[朋友A]"
    assert t["strategy_tags"] == ["[朋友A]推薦"]
    assert data["redactions"] == {
        "count": 8,
        "by_category": {"names": 6, "euphemisms": 1, "pii": 1},
    }
    assert data["privacy"]["redact_list"] == "已套用（4 個禁用詞、1 個代稱）"
    assert "symbol" not in data["privacy"]["term_fields"]
    # 資料庫原文不動
    row = next(r for r in db.list_trades(conn) if r["trade_id"] == tid)
    assert row["review"] == "太粗詞了，下次不聽假名甲"


def test_export_without_list_notes_it(conn):
    _add(conn, setup_note="假名甲說的")
    data = review_input_for_week(conn, WEEK)
    assert data["trades"][0]["setup_note"] == "假名甲說的"  # 沒有清單就不換
    assert data["privacy"]["redact_list"].startswith("沒有禁用詞清單")
    assert data["redactions"]["by_category"]["names"] == 0


def test_export_bad_list_raises(conn, tmp_path, monkeypatch):
    p = tmp_path / "bad.toml"
    p.write_text('[[names]]\ntext = "甲"\nwords = ["乙"]\n', encoding="utf-8")
    monkeypatch.setenv("TJ_REDACT_CONFIG", str(p))
    _add(conn)
    with pytest.raises(ValueError, match="其中一個"):
        write_review_input(conn, WEEK, tmp_path / "out")
    assert not (tmp_path / "out").exists()
