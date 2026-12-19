-- 004_plan_fields.sql — 計畫欄位、帳戶風險上限、帳戶權益快照
-- 不修改 001～003。只用 ADD COLUMN 與 CREATE TABLE，不動既有資料。
-- trades.planned_target 在 001 已存在（M2 起才在表單使用）。

-- 計畫欄位（原幣）
ALTER TABLE trades ADD COLUMN planned_entry REAL CHECK (planned_entry IS NULL OR planned_entry > 0);
ALTER TABLE trades ADD COLUMN invalidation TEXT;  -- 失效條件（文字）
ALTER TABLE trades ADD COLUMN planned_holding_days INTEGER
    CHECK (planned_holding_days IS NULL OR planned_holding_days > 0);  -- 預計持有天數

-- 帳戶設定（單位都是「%」，例如 1.5 = 1.5%；NULL = 未設）
-- 帳戶名稱只寫券商名稱或自取的分類名（元大、IBKR-短期…），不存帳號。
ALTER TABLE accounts ADD COLUMN max_risk_pct REAL
    CHECK (max_risk_pct IS NULL OR max_risk_pct > 0);      -- 單筆風險上限（占帳戶權益 %）
ALTER TABLE accounts ADD COLUMN max_position_pct REAL
    CHECK (max_position_pct IS NULL OR max_position_pct > 0);  -- 單一倉位上限（占帳戶權益 %）
ALTER TABLE accounts ADD COLUMN stop_tolerance_pct REAL NOT NULL DEFAULT 0
    CHECK (stop_tolerance_pct >= 0);  -- 「沒守停損」容許值：出場價低於停損價 × (1 − 容許%) 才標記

-- 帳戶權益快照：進場時用「進場日（交易所當地日期）當天或之前最近一筆」計算倉位 %、風險 %
CREATE TABLE IF NOT EXISTS account_equity (
    id          INTEGER PRIMARY KEY,
    account_id  INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    as_of       TEXT    NOT NULL,                 -- 'YYYY-MM-DD'
    equity      REAL    NOT NULL CHECK (equity > 0),
    currency    TEXT    NOT NULL,                 -- 'TWD'、'USD'
    UNIQUE (account_id, as_of)
);
CREATE INDEX IF NOT EXISTS idx_account_equity_acct ON account_equity(account_id, as_of);
