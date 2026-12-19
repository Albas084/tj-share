-- 001_init.sql — M1 子集：schema_version、accounts、instruments、trades、fills
-- 。已套用的 migration 不得修改；要改 schema 請新增 002_*.sql。
-- 註：PRAGMA foreign_keys 由 tj.db.connect() 在每條連線開啟，不放在 migration 內
--     （migration 在交易中執行，交易內設定 PRAGMA foreign_keys 不會生效）。
-- 註：tags、attachments、fee_profiles 等表依 04-MVP計畫在 M2 以後的 migration 加入。

CREATE TABLE IF NOT EXISTS schema_version (
    version     INTEGER NOT NULL,
    applied_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- 帳戶別名（不存真實帳號）
CREATE TABLE IF NOT EXISTS accounts (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    broker      TEXT,
    base_ccy    TEXT NOT NULL DEFAULT 'TWD',
    note        TEXT
);

CREATE TABLE IF NOT EXISTS instruments (
    id          INTEGER PRIMARY KEY,
    symbol      TEXT NOT NULL,                  -- '2330'（不帶 .TW 後綴）
    market      TEXT NOT NULL,                  -- 'TW','TWO','US'
    name        TEXT,
    asset_type  TEXT NOT NULL DEFAULT 'STOCK',  -- STOCK, ETF, ...
    currency    TEXT NOT NULL,
    UNIQUE (symbol, market)
);

-- 一個完整來回（解讀層）
CREATE TABLE IF NOT EXISTS trades (
    id              INTEGER PRIMARY KEY,
    account_id      INTEGER NOT NULL REFERENCES accounts(id),
    instrument_id   INTEGER NOT NULL REFERENCES instruments(id),
    direction       TEXT NOT NULL CHECK (direction IN ('LONG','SHORT')),
    status          TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','CLOSED')),
    planned_stop    REAL,
    planned_target  REAL,
    initial_risk    REAL,
    setup_note      TEXT,
    exit_reason     TEXT,
    emotion_entry   TEXT,
    emotion_exit    TEXT,
    emotion_score   INTEGER CHECK (emotion_score BETWEEN 1 AND 5),
    followed_plan   TEXT CHECK (followed_plan IN ('YES','NO','PARTIAL')),
    rating          INTEGER CHECK (rating BETWEEN 1 AND 5),
    review          TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 單次成交（事實層）
CREATE TABLE IF NOT EXISTS fills (
    id              INTEGER PRIMARY KEY,
    trade_id        INTEGER REFERENCES trades(id) ON DELETE CASCADE,
    account_id      INTEGER NOT NULL REFERENCES accounts(id),
    instrument_id   INTEGER NOT NULL REFERENCES instruments(id),
    executed_at     TEXT NOT NULL,             -- ISO 8601 UTC，例 '2026-11-28T01:05:00Z'
    exchange_tz     TEXT NOT NULL,             -- 'Asia/Taipei'
    side            TEXT NOT NULL CHECK (side IN ('BUY','SELL')),
    quantity        REAL NOT NULL CHECK (quantity > 0),
    price           REAL NOT NULL CHECK (price >= 0),
    currency        TEXT NOT NULL,
    fee             REAL NOT NULL DEFAULT 0,
    tax             REAL NOT NULL DEFAULT 0,
    other_cost      REAL NOT NULL DEFAULT 0,
    fx_to_twd       REAL,                      -- TWD 交易為 1
    source          TEXT NOT NULL DEFAULT 'manual',
    external_id     TEXT,
    UNIQUE (source, external_id)
);
CREATE INDEX IF NOT EXISTS idx_fills_trade ON fills(trade_id);
CREATE INDEX IF NOT EXISTS idx_fills_time  ON fills(executed_at);
