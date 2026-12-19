"""共用設定：測試絕不讀使用者真實的禁用詞清單（~/.config/tj/redact.toml）。"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_real_redact_list(monkeypatch, tmp_path_factory):
    missing = tmp_path_factory.mktemp("redact") / "不存在.toml"
    monkeypatch.setenv("TJ_REDACT_CONFIG", str(missing))


@pytest.fixture(autouse=True)
def _no_real_yuanta_cache(monkeypatch, tmp_path_factory):
    """測試不讀也不寫真實的元大解密快取（data/imports/yuanta/.cache）。"""
    monkeypatch.setenv("TJ_YUANTA_CACHE", str(tmp_path_factory.mktemp("yuanta_cache")))


@pytest.fixture(autouse=True)
def _no_real_fx_csv(monkeypatch, tmp_path_factory):
    """測試不讀 data/fx 的真實匯率檔；要用匯率的測試自己寫合成 CSV。"""
    missing = tmp_path_factory.mktemp("fx") / "不存在.csv"
    monkeypatch.setenv("TJ_FX_CSV", str(missing))
