-- Grading queue state of a submission. Existing rows stay NULL.
-- MySQL has no ADD COLUMN IF NOT EXISTS, so check information_schema to stay re-runnable.
SET @ddl = IF(
  (SELECT COUNT(*) FROM information_schema.columns
   WHERE table_schema = DATABASE() AND table_name = 'submitted' AND column_name = 'status') = 0,
  'ALTER TABLE `submitted` ADD COLUMN `status` varchar(16) COLLATE utf8mb4_general_ci DEFAULT NULL',
  'DO 0'
);
PREPARE stmt FROM @ddl;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;
