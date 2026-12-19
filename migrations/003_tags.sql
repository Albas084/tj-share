-- 003_tags.sql — 策略／錯誤標籤的 tags、trade_tags）
-- 檢討欄位（exit_reason、emotion_entry/exit、emotion_score、followed_plan、rating、review、
-- initial_risk）001 已建在 trades 上，這裡不用加。只新增表，不動既有資料。

CREATE TABLE IF NOT EXISTS tags (
    id      INTEGER PRIMARY KEY,
    name    TEXT NOT NULL,
    kind    TEXT NOT NULL CHECK (kind IN ('STRATEGY','MISTAKE','CUSTOM')),
    UNIQUE (name, kind)
);

CREATE TABLE IF NOT EXISTS trade_tags (
    trade_id    INTEGER NOT NULL REFERENCES trades(id) ON DELETE CASCADE,
    tag_id      INTEGER NOT NULL REFERENCES tags(id)   ON DELETE CASCADE,
    PRIMARY KEY (trade_id, tag_id)
);
CREATE INDEX IF NOT EXISTS idx_trade_tags_tag ON trade_tags(tag_id);
