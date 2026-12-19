"""路徑與設定。

環境變數（皆可省略，見 .env.example）：
- TJ_DATA_DIR：資料夾（預設 <專案>/data）
- TJ_DB_PATH：資料庫檔（預設 <TJ_DATA_DIR>/journal.db）
- TJ_FEES_PATH：費率設定檔（預設 <專案>/config/fees.toml）
- TJ_REDACT_CONFIG：本機禁用詞清單（預設 ~/.config/tj/redact.toml；
  見 tj.core.redact_terms）
"""

from __future__ import annotations

import os
from pathlib import Path

from tj.core.fees import TwFeeProfile, load_profile
from tj.core.us_fees import UsFeeProfile, load_us_profile

# src/tj/config.py → parents[2] = 專案根目錄（uv 以可編輯模式安裝本專案）
PROJECT_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = PROJECT_ROOT / "migrations"
DEFAULT_TZ = "Asia/Taipei"


def data_dir() -> Path:
    return Path(os.environ.get("TJ_DATA_DIR", PROJECT_ROOT / "data"))


def db_path() -> Path:
    return Path(os.environ.get("TJ_DB_PATH", data_dir() / "journal.db"))


def fx_csv_path() -> Path:
    """央行新台幣對美元收盤匯率檔（scripts/fetch_fx_cbc.py 產生，不 commit）。"""
    return Path(os.environ.get("TJ_FX_CSV", data_dir() / "fx" / "usd_twd_cbc.csv"))


def fees_path() -> Path:
    return Path(os.environ.get("TJ_FEES_PATH", PROJECT_ROOT / "config" / "fees.toml"))


def fee_profile() -> TwFeeProfile:
    """台股費率（config/fees.toml 的 [tw]）。"""
    return load_profile(fees_path())


def us_fee_profile() -> UsFeeProfile:
    """美股 IBKR Pro Tiered 費率（config/fees.toml 的 [us_ibkr_tiered]）。"""
    return load_us_profile(fees_path())


def portfolio_config_path() -> Path:
    return Path(os.environ.get("TJ_PORTFOLIO_CONFIG", PROJECT_ROOT / "config" / "portfolio.toml"))


def risk_free_rate() -> float:
    """資產成長儀表板的無風險利率（年化小數，config/portfolio.toml；檔案不在就 0）。"""
    import tomllib

    p = portfolio_config_path()
    if not p.is_file():
        return 0.0
    with p.open("rb") as f:
        return float(tomllib.load(f).get("risk_free_rate", 0.0))


def risk_limits() -> dict[str, float]:
    """風險儀表上限＋帳戶熔斷（config/portfolio.toml 的 [risk]；沒寫的鍵用預設）。"""
    import tomllib

    out = {"single": 0.25, "market": 0.70, "drawdown": -0.20}
    out |= {"breaker_dd": -0.20, "breaker_ma": 50}
    p = portfolio_config_path()
    if p.is_file():
        with p.open("rb") as f:
            sec = tomllib.load(f).get("risk", {})
        out |= {k: (int(v) if k == "breaker_ma" else float(v)) for k, v in sec.items() if k in out}
    return out


MARKET_TZ = {"TW": "Asia/Taipei", "TWO": "Asia/Taipei", "US": "America/New_York"}
