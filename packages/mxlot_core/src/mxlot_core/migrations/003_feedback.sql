ALTER TABLE task_results ADD COLUMN feedback_ref text, ADD COLUMN feedback_digest text;
ALTER TABLE task_results ADD CHECK ((feedback_ref IS NULL) = (feedback_digest IS NULL));
CREATE INDEX accepted_feedback ON task_results (accepted_at DESC) WHERE feedback_ref IS NOT NULL;
