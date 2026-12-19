-- 015_trade_plans.sql — 交易計畫短表單（手機買前填代號／招式／停損，賣後填理由／有沒有照計畫）
-- 不修改 001～014。只新增表，不動既有資料。
--
-- trade_plans：使用者當下填的原始內容，配對後也保留。
--   kind='ENTRY'：買前計畫（setup、direction、stop）；kind='EXIT'：賣後紀錄（exit_reason、followed_plan）。
--   created_at 是填寫時間（UTC），用來判斷停損是不是「事前」填的，不可事後改。
--   market 只分 'TW'（含上櫃 TWO）與 'US'。
-- trade_plan_links：計畫套用到哪幾筆交易（拆批後可能多筆）。每個 link 只套用一次，
--   所以使用者之後自己改掉或清空的值，重複匯入不會再填回。
--   timing：BEFORE＝填寫早於成交、AFTER＝晚於成交、UNSURE＝成交時間不夠細，無法確認。
--   applied_stop：實際寫進 trades.planned_stop 的值（沒寫就 NULL）；之後遇到分割時用來判斷
--   使用者有沒有改過。

CREATE TABLE IF NOT EXISTS trade_plans (
    id              INTEGER PRIMARY KEY,
    kind            TEXT    NOT NULL CHECK (kind IN ('ENTRY','EXIT')),
    created_at      TEXT    NOT NULL,                 -- UTC ISO 8601，結尾 Z
    symbol          TEXT    NOT NULL,
    market          TEXT    NOT NULL CHECK (market IN ('TW','US')),
    setup           TEXT,
    direction       TEXT    NOT NULL DEFAULT 'LONG' CHECK (direction IN ('LONG','SHORT')),
    stop            REAL    CHECK (stop IS NULL OR stop > 0),
    exit_reason     TEXT,
    followed_plan   TEXT    CHECK (followed_plan IS NULL OR followed_plan IN ('YES','NO','PARTIAL')),
    status          TEXT    NOT NULL DEFAULT 'PENDING'
                            CHECK (status IN ('PENDING','MATCHED','CANCELLED')),
    matched_date    TEXT,                             -- 配到的買進／賣出日（交易所當地 YYYY-MM-DD）
    note            TEXT
);
CREATE INDEX IF NOT EXISTS idx_trade_plans_status ON trade_plans(status, kind, symbol);

CREATE TABLE IF NOT EXISTS trade_plan_links (
    id              INTEGER PRIMARY KEY,
    plan_id         INTEGER NOT NULL REFERENCES trade_plans(id) ON DELETE CASCADE,
    trade_id        INTEGER NOT NULL REFERENCES trades(id) ON DELETE CASCADE,
    timing          TEXT    NOT NULL CHECK (timing IN ('BEFORE','AFTER','UNSURE')),
    applied_stop    REAL,
    note            TEXT,
    UNIQUE (plan_id, trade_id)
);
CREATE INDEX IF NOT EXISTS idx_trade_plan_links_trade ON trade_plan_links(trade_id);
