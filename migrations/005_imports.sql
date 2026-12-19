-- 005_imports.sql — 券商對帳單匯入（M5，先做 IBKR Activity Statement CSV）
-- 不修改 001～004。只新增表，不動既有資料。
--
-- import_executions：每筆「原始成交」一列，是重複匯入的判斷依據。
--   一筆原始成交在 FIFO 配對時可能被拆成好幾筆 fills（external_id = 雜湊、雜湊#2、雜湊#3…），
--   所以去重不能只靠 fills 的 UNIQUE (source, external_id)。
--   external_id = 可重現的雜湊（成交時間＋代號＋數量＋價格＋同秒序號），**不含帳號**。
-- import_cash_events：股利、預扣稅、公司行動（分割等）。只記錄，不自動改 trades.dividend、
--   不自動改股數。不存帳號，也不存來源檔名（檔名含帳號）。

CREATE TABLE IF NOT EXISTS import_executions (
    id              INTEGER PRIMARY KEY,
    source          TEXT    NOT NULL,                 -- 'ibkr'
    external_id     TEXT    NOT NULL,
    account_id      INTEGER NOT NULL REFERENCES accounts(id),
    instrument_id   INTEGER NOT NULL REFERENCES instruments(id),
    executed_at     TEXT    NOT NULL,                 -- UTC ISO 8601
    side            TEXT    NOT NULL CHECK (side IN ('BUY','SELL')),
    quantity        REAL    NOT NULL CHECK (quantity > 0),
    price           REAL    NOT NULL CHECK (price >= 0),
    currency        TEXT    NOT NULL,
    comm_fee        REAL    NOT NULL DEFAULT 0,       -- 對帳單 Comm/Fee 取正值（費用）
    proceeds        REAL,
    basis           REAL,
    realized_pnl    REAL,                             -- 對帳單 Realized P/L（只供核對）
    code            TEXT,
    imported_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (source, external_id)
);
CREATE INDEX IF NOT EXISTS idx_import_exec_inst ON import_executions(account_id, instrument_id, executed_at);

CREATE TABLE IF NOT EXISTS import_cash_events (
    id              INTEGER PRIMARY KEY,
    source          TEXT    NOT NULL,
    external_id     TEXT    NOT NULL,
    account_id      INTEGER NOT NULL REFERENCES accounts(id),
    kind            TEXT    NOT NULL CHECK (kind IN ('DIVIDEND','WITHHOLDING','CORP_ACTION')),
    symbol          TEXT,
    event_date      TEXT    NOT NULL,                 -- 'YYYY-MM-DD'（對帳單上的日期）
    currency        TEXT    NOT NULL,
    amount          REAL    NOT NULL DEFAULT 0,       -- 股利為正、預扣稅通常為負（退稅為正）
    quantity        REAL,                             -- 公司行動的股數變動
    description     TEXT,
    imported_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (source, external_id)
);
CREATE INDEX IF NOT EXISTS idx_import_cash_sym ON import_cash_events(account_id, symbol, event_date);
