-- 011_entry_import.sql — 手機「記一筆」交易匯入去重（setup 排程 phone-entry-forms-part2）
-- 不修改 001～010。只新增表。
--
-- 每筆成功寫入的手機交易記一列；同一個檔名＋同一筆內容（JSON 正規化後的 sha256，
-- 見 entry_import）再匯入就略過。只存檔名、雜湊、交易 id 與時間。

CREATE TABLE IF NOT EXISTS entry_import (
    id            INTEGER PRIMARY KEY,
    file_name     TEXT NOT NULL,
    entry_sha256  TEXT NOT NULL,
    trade_id      INTEGER REFERENCES trades(id) ON DELETE SET NULL,
    imported_at   TEXT NOT NULL,
    UNIQUE (file_name, entry_sha256)
);
