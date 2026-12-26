import json
from importlib.resources import files
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from .models import Artifact, AttemptFailure, Claim, Payload

SLOTS = {"forecast": "ml", "research": "research"}
TERMINAL = {"succeeded", "failed", "timed_out", "cancelled"}


async def query(conn: AsyncConnection, sql: str, **values):
    return await conn.execute(text(sql), values)


class Store:
    def __init__(self, database_url: str):
        if database_url.startswith("postgresql://"):
            database_url = database_url.replace(
                "postgresql://", "postgresql+psycopg://", 1
            )
        self.engine = create_async_engine(database_url, pool_pre_ping=True)

    async def close(self):
        await self.engine.dispose()

    async def migrate(self):
        directory = files("mxlot_core").joinpath("migrations")
        async with self.engine.begin() as conn:
            await query(conn, "SELECT pg_advisory_xact_lock(589548018730749)")
            await query(
                conn,
                """
                CREATE TABLE IF NOT EXISTS mxlot_migrations (version text PRIMARY KEY)
            """,
            )
            applied = set(
                (await query(conn, "SELECT version FROM mxlot_migrations")).scalars()
            )
            for migration in sorted(directory.iterdir(), key=lambda file: file.name):
                if migration.name.endswith(".sql") and migration.name not in applied:
                    await conn.exec_driver_sql(migration.read_text(encoding="utf-8"))
                    await query(
                        conn,
                        "INSERT INTO mxlot_migrations VALUES (:version)",
                        version=migration.name,
                    )

    async def submit(
        self,
        run_id: UUID,
        request_id: UUID,
        deadline_seconds: float,
        pinned_config: Payload,
        input_file: Artifact,
        *,
        role: str = "portfolio",
        task_type: str = "portfolio",
        phase: str = "dispatch",
    ):
        async with self.engine.begin() as conn:
            deadline = (
                await query(
                    conn,
                    """
                INSERT INTO runs (run_id, status, deadline_at, pinned_config)
                VALUES (:run, 'active', clock_timestamp() + make_interval(secs => :seconds),
                        CAST(:config AS jsonb))
                RETURNING deadline_at
            """,
                    run=run_id,
                    seconds=deadline_seconds,
                    config=json.dumps(pinned_config),
                )
            ).scalar_one()
            await query(
                conn,
                """
                INSERT INTO task_requests
                    (request_id, run_id, role, task_type, phase, status,
                     input_ref, input_digest, deadline_at)
                VALUES (:req, :run, :role, :task_type, :phase, 'ready',
                        :ref, :digest, :deadline)
            """,
                req=request_id,
                run=run_id,
                role=role,
                task_type=task_type,
                phase=phase,
                ref=input_file.ref,
                digest=input_file.digest,
                deadline=deadline,
            )

    async def _lock_run(self, conn, run_id):
        return (
            (
                await query(
                    conn,
                    """
            SELECT * FROM runs WHERE run_id = :run FOR UPDATE
        """,
                    run=run_id,
                )
            )
            .mappings()
            .one_or_none()
        )

    async def _end_run(self, conn, run_id, status, reason, *, unfinished_status=None):
        unfinished_status = unfinished_status or status
        await query(
            conn,
            """
            UPDATE task_attempts a
            SET status = :status, failure_code = :reason, finished_at = clock_timestamp()
            FROM task_requests r
            WHERE r.request_id = a.request_id AND r.run_id = :run AND a.status = 'running'
        """,
            run=run_id,
            status=unfinished_status,
            reason=reason,
        )
        await query(
            conn,
            """
            UPDATE task_requests SET status = :status, failure_code = :reason
            WHERE run_id = :run AND status IN ('ready', 'running', 'waiting')
        """,
            run=run_id,
            status=unfinished_status,
            reason=reason,
        )
        await query(
            conn,
            "UPDATE runs SET status = :status WHERE run_id = :run",
            run=run_id,
            status=status,
        )

    async def _expire_run(self, conn, run):
        if run["status"] != "active":
            return False
        now = (await query(conn, "SELECT clock_timestamp()")).scalar_one()
        if run["deadline_at"] > now:
            return False
        await self._end_run(conn, run["run_id"], "timed_out", "deadline_exceeded")
        return True

    async def claim(self) -> Claim | None:
        while True:
            async with self.engine.begin() as conn:
                run = (
                    (
                        await query(
                            conn,
                            """
                    SELECT * FROM runs run
                    WHERE status = 'active' AND (
                        deadline_at <= clock_timestamp() OR EXISTS (
                            SELECT 1 FROM task_requests r
                            LEFT JOIN task_attempts a
                              ON a.request_id = r.request_id AND a.status = 'running'
                            WHERE r.run_id = run.run_id AND (
                                r.status = 'ready' OR (r.status = 'running' AND
                                a.lease_expires_at <= clock_timestamp())
                            )
                        )
                    )
                    ORDER BY deadline_at, run_id
                    LIMIT 1 FOR UPDATE SKIP LOCKED
                """,
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if run is None:
                    return None
                if await self._expire_run(conn, run):
                    continue
                run_id = run["run_id"]
                config = run["pinned_config"]
                request = (
                    (
                        await query(
                            conn,
                            """
                    SELECT r.*, a.attempt_id AS expired_attempt,
                        r.deadline_at <= clock_timestamp() AS expired_request
                    FROM task_requests r
                    LEFT JOIN task_attempts a
                      ON a.request_id = r.request_id AND a.status = 'running'
                    WHERE r.run_id = :run AND (
                        r.status = 'ready' OR (r.status = 'running' AND
                        a.lease_expires_at <= clock_timestamp())
                    )
                    ORDER BY r.created_at, r.request_id LIMIT 1
                """,
                            run=run_id,
                        )
                    )
                    .mappings()
                    .one()
                )
                request_id = request["request_id"]
                phase = request["phase"]
                if request["expired_request"]:
                    if request["expired_attempt"] is not None:
                        await self._finish_attempt(
                            conn,
                            request["expired_attempt"],
                            "timed_out",
                            "deadline_exceeded",
                        )
                    await self._settle(conn, request, "timed_out", "deadline_exceeded")
                    continue
                attempt_count = (
                    await query(
                        conn,
                        """
                    SELECT count(*) FROM task_attempts WHERE request_id = :req AND phase = :phase
                """,
                        req=request_id,
                        phase=phase,
                    )
                ).scalar_one()
                if request["expired_attempt"] is not None:
                    await self._finish_attempt(
                        conn, request["expired_attempt"], "lease_lost", "lease_expired"
                    )
                    if attempt_count >= config["max_attempts"]:
                        await self._settle(conn, request, "failed", "lease_expired")
                        continue
                profile = config["roles"][request["role"]]
                attempt_id = uuid4()
                await query(
                    conn,
                    """
                    INSERT INTO task_attempts (attempt_id, request_id, phase, status,
                        lease_expires_at, harness_id, resolved_profile)
                    VALUES (:attempt, :req, :phase, 'running',
                        LEAST(:deadline, clock_timestamp() + make_interval(secs => :seconds)),
                        :harness, CAST(:profile AS jsonb))
                """,
                    attempt=attempt_id,
                    req=request_id,
                    phase=phase,
                    deadline=request["deadline_at"],
                    seconds=config["lease_seconds"],
                    harness=profile["harness"],
                    profile=json.dumps(profile),
                )
                await query(
                    conn,
                    "UPDATE task_requests SET status = 'running' WHERE request_id = :req",
                    req=request_id,
                )
                return Claim(
                    run_id,
                    request_id,
                    attempt_id,
                    request["role"],
                    request["task_type"],
                    phase,
                    request["deadline_at"],
                    profile,
                    Artifact.from_row(request, "input"),
                    config,
                    attempt_count + 1,
                )

    async def _active_request(self, conn, claim):
        run = await self._lock_run(conn, claim.run_id)
        if (
            run is None
            or run["status"] != "active"
            or await self._expire_run(conn, run)
        ):
            return None
        return (
            (
                await query(
                    conn,
                    """
            SELECT r.* FROM task_requests r JOIN task_attempts a USING (request_id)
            WHERE r.run_id = :run AND r.request_id = :req AND a.attempt_id = :attempt
              AND r.status = 'running' AND a.status = 'running'
              AND r.deadline_at > clock_timestamp() AND a.lease_expires_at > clock_timestamp()
        """,
                    run=claim.run_id,
                    req=claim.request_id,
                    attempt=claim.attempt_id,
                )
            )
            .mappings()
            .one_or_none()
        )

    async def renew(self, claim: Claim) -> bool:
        async with self.engine.begin() as conn:
            request = await self._active_request(conn, claim)
            if request is None:
                return False
            updated = await query(
                conn,
                """
                UPDATE task_attempts SET lease_expires_at =
                    LEAST(:deadline, clock_timestamp() + make_interval(secs => :seconds))
                WHERE attempt_id = :attempt AND lease_expires_at > clock_timestamp()
            """,
                deadline=request["deadline_at"],
                seconds=claim.pinned_config["lease_seconds"],
                attempt=claim.attempt_id,
            )
            return updated.rowcount == 1

    async def dispatch(
        self, claim: Claim, slot: str, child_id: UUID, input_file: Artifact
    ) -> UUID:
        failure = "attempt_inactive"
        async with self.engine.begin() as conn:
            parent = await self._active_request(conn, claim)
            if parent is not None:
                if parent["phase"] != "dispatch" or slot not in SLOTS:
                    raise AttemptFailure("tool_denied")
                existing = (
                    (
                        await query(
                            conn,
                            """
                    SELECT request_id, input_digest FROM task_requests
                    WHERE parent_request_id = :req AND slot = :slot
                """,
                            req=claim.request_id,
                            slot=slot,
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if existing is None:
                    await query(
                        conn,
                        """
                        INSERT INTO task_requests
                            (request_id, run_id, parent_request_id, slot, role, task_type, phase,
                             status, input_ref, input_digest, deadline_at)
                        VALUES (:child, :run, :parent, :slot, :role, :slot, 'consultation',
                                'ready', :ref, :digest,
                                LEAST(:deadline, clock_timestamp() + make_interval(secs => :seconds)))
                    """,
                        child=child_id,
                        run=claim.run_id,
                        parent=claim.request_id,
                        slot=slot,
                        role=SLOTS[slot],
                        ref=input_file.ref,
                        digest=input_file.digest,
                        deadline=parent["deadline_at"],
                        seconds=claim.pinned_config.get(
                            "consultation_deadline_seconds"
                        ),
                    )
                    return child_id
                if existing["input_digest"] == input_file.digest:
                    return existing["request_id"]
                failure = "consultation_conflict"
        raise AttemptFailure(failure)

    async def _finish_attempt(self, conn, attempt_id, status, reason=None):
        await query(
            conn,
            """
            UPDATE task_attempts SET status = :status, failure_code = :reason,
                   finished_at = clock_timestamp() WHERE attempt_id = :attempt
        """,
            attempt=attempt_id,
            status=status,
            reason=reason,
        )

    async def _children(self, conn, parent_id):
        return (
            (
                await query(
                    conn,
                    """
            SELECT r.*, a.result_ref, a.result_digest
            FROM task_requests r LEFT JOIN task_results a USING (request_id)
            WHERE parent_request_id = :parent ORDER BY slot
        """,
                    parent=parent_id,
                )
            )
            .mappings()
            .all()
        )

    async def children(self, claim: Claim):
        async with self.engine.connect() as conn:
            return await self._children(conn, claim.request_id)

    async def _advance_parent(self, conn, parent_id):
        parent = (
            (
                await query(
                    conn,
                    """
            SELECT status, phase FROM task_requests WHERE request_id = :parent FOR UPDATE
        """,
                    parent=parent_id,
                )
            )
            .mappings()
            .one()
        )
        if parent["status"] == "waiting" and parent["phase"] == "dispatch":
            children = await self._children(conn, parent_id)
            if len(children) == len(SLOTS) and all(
                r["status"] in TERMINAL for r in children
            ):
                await query(
                    conn,
                    """
                    UPDATE task_requests SET status = 'ready', phase = 'synthesis'
                    WHERE request_id = :parent
                """,
                    parent=parent_id,
                )

    async def _settle(self, conn, request, status, reason=None):
        await query(
            conn,
            """
            UPDATE task_requests SET status = :status, failure_code = :reason WHERE request_id = :req
        """,
            status=status,
            reason=reason,
            req=request["request_id"],
        )
        if request["parent_request_id"] is not None:
            await self._advance_parent(conn, request["parent_request_id"])
        elif status == "failed":
            await self._end_run(
                conn,
                request["run_id"],
                status,
                "parent_failed",
                unfinished_status="cancelled",
            )
        elif status == "timed_out":
            await self._end_run(conn, request["run_id"], status, reason)
        else:
            await query(
                conn,
                "UPDATE runs SET status = :status WHERE run_id = :run",
                run=request["run_id"],
                status=status,
            )

    async def park(self, claim: Claim) -> bool:
        async with self.engine.begin() as conn:
            request = await self._active_request(conn, claim)
            if request is None or request["phase"] != "dispatch":
                return False
            if len(await self._children(conn, claim.request_id)) != len(SLOTS):
                await self._finish_attempt(
                    conn, claim.attempt_id, "failed", "missing_consultation"
                )
                await self._settle(conn, request, "failed", "missing_consultation")
                return False
            await self._finish_attempt(conn, claim.attempt_id, "succeeded")
            await query(
                conn,
                """
                UPDATE task_requests SET status = 'waiting' WHERE request_id = :req
            """,
                req=claim.request_id,
            )
            await self._advance_parent(conn, claim.request_id)
            return True

    async def fail(self, claim: Claim, reason: str, *, retryable: bool = False) -> bool:
        async with self.engine.begin() as conn:
            request = await self._active_request(conn, claim)
            if request is None:
                return False
            await self._finish_attempt(conn, claim.attempt_id, "failed", reason)
            if retryable and claim.attempt_number < claim.pinned_config["max_attempts"]:
                await query(
                    conn,
                    "UPDATE task_requests SET status = 'ready' WHERE request_id = :req",
                    req=claim.request_id,
                )
            else:
                await self._settle(conn, request, "failed", reason)
            return True

    async def publish(
        self, claim: Claim, result_file: Artifact, *, feedback: Artifact | None = None
    ) -> bool:
        async with self.engine.begin() as conn:
            request = await self._active_request(conn, claim)
            if request is None or request["phase"] == "dispatch":
                return False
            accepted = await query(
                conn,
                """
                INSERT INTO task_results
                    (request_id, attempt_id, result_ref, result_digest, feedback_ref, feedback_digest)
                SELECT r.request_id, a.attempt_id, :ref, :digest, :feedback_ref, :feedback_digest
                FROM task_requests r JOIN task_attempts a USING (request_id)
                WHERE a.attempt_id = :attempt AND a.lease_expires_at > clock_timestamp()
                    AND r.deadline_at > clock_timestamp()
                ON CONFLICT (request_id) DO NOTHING
            """,
                attempt=claim.attempt_id,
                ref=result_file.ref,
                digest=result_file.digest,
                feedback_ref=feedback.ref if feedback else None,
                feedback_digest=feedback.digest if feedback else None,
            )
            if accepted.rowcount != 1:
                return False
            await self._finish_attempt(conn, claim.attempt_id, "succeeded")
            await self._settle(conn, request, "succeeded")
            return True

    async def recent_feedback(self, role: str):
        async with self.engine.connect() as conn:
            result = await query(
                conn,
                """
                SELECT r.run_id, r.task_type, s.feedback_ref, s.feedback_digest
                FROM task_results s JOIN task_requests r USING (request_id)
                WHERE r.role = :role AND s.feedback_ref IS NOT NULL
                ORDER BY s.accepted_at DESC, s.request_id
                LIMIT 5
                """,
                role=role,
            )
            return result.mappings().all()

    async def cancel(self, run_id: UUID) -> bool:
        async with self.engine.begin() as conn:
            run = await self._lock_run(conn, run_id)
            if (
                run is None
                or run["status"] != "active"
                or await self._expire_run(conn, run)
            ):
                return False
            await self._end_run(conn, run_id, "cancelled", "operator_cancelled")
            return True

    async def record(self, claim: Claim, event_type: str, details: Payload):
        async with self.engine.begin() as conn:
            if event_type == "session_started":
                await query(
                    conn,
                    """
                    UPDATE task_attempts SET session_id = :session, runtime_version = :version,
                        native_trace_ref = :trace WHERE attempt_id = :attempt
                """,
                    attempt=claim.attempt_id,
                    session=details["session_id"],
                    version=details.get("runtime_version"),
                    trace=details.get("native_trace_ref"),
                )
            if event_type == "native_trace_found":
                await query(
                    conn,
                    """
                    UPDATE task_attempts SET native_trace_ref = :trace WHERE attempt_id = :attempt
                """,
                    attempt=claim.attempt_id,
                    trace=details["native_trace_ref"],
                )
            await query(
                conn,
                """
                INSERT INTO attempt_events (attempt_id, event_type, details)
                VALUES (:attempt, :event, CAST(:details AS jsonb))
            """,
                attempt=claim.attempt_id,
                event=event_type,
                details=json.dumps(details),
            )

    async def status(self, run_id: UUID) -> Payload | None:
        async with self.engine.begin() as conn:
            run = await self._lock_run(conn, run_id)
            if run is None:
                return None
            expired = await self._expire_run(conn, run)
            requests = (
                (
                    await query(
                        conn,
                        """
                SELECT r.request_id, r.parent_request_id, r.slot, r.role, r.task_type, r.phase,
                    r.status, r.failure_code, s.result_ref, s.feedback_ref
                FROM task_requests r LEFT JOIN task_results s USING (request_id)
                WHERE r.run_id = :run ORDER BY r.created_at, r.request_id
            """,
                        run=run_id,
                    )
                )
                .mappings()
                .all()
            )
            attempts = (
                (
                    await query(
                        conn,
                        """
                SELECT a.* FROM task_attempts a JOIN task_requests r USING (request_id)
                WHERE r.run_id = :run ORDER BY a.started_at, a.attempt_id
            """,
                        run=run_id,
                    )
                )
                .mappings()
                .all()
            )
            events = (
                (
                    await query(
                        conn,
                        """
                SELECT e.* FROM attempt_events e JOIN task_attempts a USING (attempt_id)
                JOIN task_requests r USING (request_id)
                WHERE r.run_id = :run ORDER BY e.event_id
            """,
                        run=run_id,
                    )
                )
                .mappings()
                .all()
            )
        events_by_attempt = {}
        for event in events:
            events_by_attempt.setdefault(event["attempt_id"], []).append(dict(event))
        attempts_by_request = {}
        for attempt in attempts:
            item = dict(
                attempt, events=events_by_attempt.get(attempt["attempt_id"], [])
            )
            attempts_by_request.setdefault(attempt["request_id"], []).append(item)
        root = next(r for r in requests if r["parent_request_id"] is None)
        return {
            "run_id": run_id,
            "status": "timed_out" if expired else run["status"],
            "deadline_at": run["deadline_at"],
            "failure_code": root["failure_code"],
            "result_ref": root["result_ref"],
            "requests": [
                dict(r, attempts=attempts_by_request.get(r["request_id"], []))
                for r in requests
            ],
        }
