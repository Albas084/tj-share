-- 012_prices.sql — 每日收盤價（資產成長儀表板）
-- 不修改 001～011。只新增表，不動既有資料。
--
-- daily_prices：每檔每個交易日一列，來源 yfinance。
--   close：**未還原**收盤價（當天實際成交單位；yfinance 的 Close 已做分割還原，抓取時乘回
--          該日之後的分割比例），之後再有分割也不用改舊資料。
--   dividend：當天除息的每股現金股利（同 close 的未還原單位），0 = 沒除息。
--   split_ratio：當天生效的分割比例（新股數／舊股數，例 4 = 1 拆 4、0.2 = 5 合 1），1 = 沒分割。
--   symbol／market 同 instruments（'2330'+'TW'、'AAPL'+'US'）；基準 0050／SPY／QQQ 也存這裡。
-- price_fetch_status：每檔最近一次抓取結果（快取用；抓不到的代號不要天天重抓）。
CREATE TABLE IF NOT EXISTS daily_prices (
    symbol       TEXT NOT NULL,
    market       TEXT NOT NULL,
    date         TEXT NOT NULL,                 -- 交易所當地日期 'YYYY-MM-DD'
    close        REAL NOT NULL CHECK (close > 0),
    dividend     REAL NOT NULL DEFAULT 0 CHECK (dividend >= 0),
    split_ratio  REAL NOT NULL DEFAULT 1 CHECK (split_ratio > 0),
    currency     TEXT NOT NULL,
    source       TEXT NOT NULL DEFAULT 'yfinance',
    fetched_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (symbol, market, date)
);

CREATE TABLE IF NOT EXISTS price_fetch_status (
    symbol        TEXT NOT NULL,
    market        TEXT NOT NULL,
    ticker        TEXT NOT NULL,                -- 實際查詢的 yfinance 代號（'2330.TW'）
    last_attempt  TEXT NOT NULL,                -- UTC ISO
    status        TEXT NOT NULL,                -- 'OK'｜'EMPTY'（查無資料）｜'ERROR'
    rows_added    INTEGER NOT NULL DEFAULT 0,
    message       TEXT,
    PRIMARY KEY (symbol, market)
);
