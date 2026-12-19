-- 006_yuanta_holdings.sql — 元大月對帳單匯入（M5 的元大部分）
-- 不修改 001～005。只新增欄位與資料表，不動既有資料。
--
-- import_executions.tax：對帳單上的代繳交易稅（IBKR 一律 0）。
-- holding_snapshots：月底持股快照（對帳單「庫存明細」），可和日誌持股核對、也可當帳戶權益快照的來源。
--   同帳戶同月份同代號只留一筆；重新匯入同月份會整個月份覆寫（以最新解析結果為準）。
--   不存帳號、不存來源檔名。

ALTER TABLE import_executions ADD COLUMN tax REAL NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS holding_snapshots (
    id              INTEGER PRIMARY KEY,
    source          TEXT    NOT NULL,                 -- 'yuanta'
    account_id      INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    month           TEXT    NOT NULL,                 -- 'YYYY-MM'
    as_of           TEXT    NOT NULL,                 -- 'YYYY-MM-DD'（月底／截至日期）
    symbol          TEXT    NOT NULL,
    name            TEXT,
    quantity        REAL    NOT NULL CHECK (quantity >= 0),
    ref_price       REAL,                             -- 參考價（月底收盤價）
    market_value    REAL,                             -- 市值（對帳單數字）
    currency        TEXT    NOT NULL DEFAULT 'TWD',
    imported_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (account_id, month, symbol)
);
CREATE INDEX IF NOT EXISTS idx_holding_snap_month ON holding_snapshots(account_id, month);
