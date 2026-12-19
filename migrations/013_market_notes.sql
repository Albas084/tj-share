-- 013_market_notes.sql — 市場想法筆記：大盤／板塊／個股的看法，沒有買賣也能記，事後回頭檢討。
-- 不修改 001～012。只新增表，不動既有資料。
--
-- scope：'大盤'｜'板塊'｜'個股'。
-- subject：大盤／個股填代號（'SPY'、'2330'），板塊填名稱或代表 ETF（'半導體'、'SOXX'）。
-- market：subject 是可查價的代號時填 'TW'／'TWO'／'US'，用來對照記錄當時價 vs 最新收盤；可空。
-- view：'看多'｜'看空'｜'中性'｜'觀察'。
-- price_at_note：記錄當時的價格（手動填，或用當天收盤自動帶入）；可空。
-- review_on：預計回頭檢查的日期；可空。review：事後檢討文字；reviewed_at 有值＝已檢討。
CREATE TABLE IF NOT EXISTS market_notes (
    id             INTEGER PRIMARY KEY,
    note_date      TEXT NOT NULL,               -- 'YYYY-MM-DD'（台北日期）
    scope          TEXT NOT NULL CHECK (scope IN ('大盤', '板塊', '個股')),
    subject        TEXT NOT NULL,
    market         TEXT CHECK (market IS NULL OR market IN ('TW', 'TWO', 'US')),
    view           TEXT NOT NULL CHECK (view IN ('看多', '看空', '中性', '觀察')),
    price_at_note  REAL CHECK (price_at_note IS NULL OR price_at_note > 0),
    body           TEXT NOT NULL,
    review_on      TEXT,
    review         TEXT,
    reviewed_at    TEXT,
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_market_notes_date ON market_notes (note_date);
