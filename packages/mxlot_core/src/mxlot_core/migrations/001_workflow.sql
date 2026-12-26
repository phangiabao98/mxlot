CREATE TABLE runs (
    run_id uuid PRIMARY KEY,
    status text NOT NULL CHECK (status IN ('active', 'succeeded', 'failed', 'timed_out', 'cancelled')),
    deadline_at timestamptz NOT NULL,
    pinned_config jsonb NOT NULL
);

CREATE TABLE task_requests (
    request_id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs,
    parent_request_id uuid,
    slot text,
    role text NOT NULL,
    task_type text NOT NULL,
    phase text NOT NULL,
    status text NOT NULL CHECK (status IN ('ready', 'running', 'waiting', 'succeeded', 'failed', 'timed_out', 'cancelled')),
    input_ref text NOT NULL,
    input_digest text NOT NULL,
    deadline_at timestamptz NOT NULL,
    failure_code text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (run_id, request_id),
    UNIQUE (parent_request_id, slot),
    FOREIGN KEY (run_id, parent_request_id) REFERENCES task_requests (run_id, request_id),
    CHECK (
        (parent_request_id IS NULL AND slot IS NULL AND role = 'portfolio'
            AND task_type = 'portfolio' AND phase IN ('dispatch', 'synthesis'))
        OR
        (parent_request_id IS NOT NULL AND slot IS NOT NULL AND phase = 'consultation'
            AND ((slot = 'forecast' AND role = 'ml' AND task_type = 'forecast')
                OR (slot = 'research' AND role = 'research' AND task_type = 'research')))
    )
);

CREATE UNIQUE INDEX one_portfolio_per_run ON task_requests (run_id) WHERE parent_request_id IS NULL;
CREATE INDEX task_queue ON task_requests (run_id, created_at) WHERE status IN ('ready', 'running');
CREATE INDEX active_run_deadline ON runs (deadline_at) WHERE status = 'active';

CREATE TABLE task_attempts (
    attempt_id uuid PRIMARY KEY,
    request_id uuid NOT NULL REFERENCES task_requests,
    status text NOT NULL CHECK (status IN ('running', 'succeeded', 'failed', 'timed_out', 'cancelled', 'lease_lost')),
    phase text NOT NULL,
    lease_expires_at timestamptz NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    harness_id text NOT NULL,
    runtime_version text,
    resolved_profile jsonb NOT NULL,
    session_id text,
    native_trace_ref text,
    failure_code text,
    UNIQUE (request_id, attempt_id)
);

CREATE UNIQUE INDEX one_running_attempt ON task_attempts (request_id) WHERE status = 'running';
CREATE INDEX attempt_native_session ON task_attempts (harness_id, session_id) WHERE session_id IS NOT NULL;

CREATE TABLE task_results (
    request_id uuid PRIMARY KEY,
    attempt_id uuid NOT NULL UNIQUE,
    result_ref text NOT NULL,
    result_digest text NOT NULL,
    accepted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (request_id, attempt_id) REFERENCES task_attempts (request_id, attempt_id)
);

CREATE TABLE attempt_events (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    attempt_id uuid NOT NULL REFERENCES task_attempts,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    event_type text NOT NULL,
    details jsonb NOT NULL
);

CREATE INDEX events_by_attempt ON attempt_events (attempt_id, event_id);
