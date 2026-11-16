BEGIN;

ALTER TABLE deletion_targets
DROP CONSTRAINT IF EXISTS deletion_targets_status_check;

ALTER TABLE deletion_targets
ADD CONSTRAINT deletion_targets_status_check
CHECK (status IN ('pending', 'completed', 'partial'));

COMMIT;
