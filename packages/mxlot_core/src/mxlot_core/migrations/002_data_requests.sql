ALTER TABLE task_requests DROP CONSTRAINT task_requests_check;

ALTER TABLE task_requests ADD CONSTRAINT task_request_route CHECK (
    (parent_request_id IS NULL AND slot IS NULL AND (
        (role = 'portfolio' AND task_type = 'portfolio' AND phase IN ('dispatch', 'synthesis'))
        OR (role = 'data' AND task_type = 'chart_history' AND phase = 'collect')
    ))
    OR
    (parent_request_id IS NOT NULL AND slot IS NOT NULL AND phase = 'consultation'
        AND ((slot = 'forecast' AND role = 'ml' AND task_type = 'forecast')
            OR (slot = 'research' AND role = 'research' AND task_type = 'research')))
);

ALTER INDEX one_portfolio_per_run RENAME TO one_root_per_run;
