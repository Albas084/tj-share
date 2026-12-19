-- 016_trade_plan_backfill.sql — 交易計畫「已經買了，補填」
-- 不修改 001～015。只新增欄位，既有計畫一律是 0（＝買進前填的，規則不變）。
--
-- backfill=1：使用者勾了「已經買了，補填」。配填寫日往前 7 天內最近的買進，停損照樣寫進
--   trades.planned_stop（算得出 R），但 trade_plan_links.timing 一律是 'AFTER'，不當成事前停損。

ALTER TABLE trade_plans ADD COLUMN backfill INTEGER NOT NULL DEFAULT 0 CHECK (backfill IN (0, 1));
