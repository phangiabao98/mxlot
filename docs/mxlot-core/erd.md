# mxlot_core PostgreSQL ERD

Core uses PostgreSQL to record workflow state and accepted result references for the [first runner milestone](design.md#first-milestone). The workspace holds the referenced inputs and evidence. The CLI and future MCP server use this state through core, not through direct table access.

```mermaid
erDiagram
	runs ||--|{ task_requests : contains
	task_requests o|--o{ task_requests : parents
	task_requests ||--o{ task_attempts : executes_as
	task_requests ||--o| task_results : has_accepted
	task_attempts ||--o| task_results : publishes
	task_attempts ||--o{ attempt_events : records

	runs {
		uuid run_id PK
		text status
		timestamptz deadline_at
		jsonb pinned_config
	}
	task_requests {
		uuid request_id PK
		uuid run_id FK
		uuid parent_request_id FK "null for the root"
		text slot "null for the root"
		text role
		text task_type
		text phase "dispatch or synthesis for Portfolio"
		text status
		text input_ref
		text input_digest
		timestamptz deadline_at
		text failure_code
	}
	task_attempts {
		uuid attempt_id PK
		uuid request_id FK
		text status
		text phase
		timestamptz lease_expires_at
		timestamptz started_at
		timestamptz finished_at
		text harness_id "codex or claude"
		text runtime_version "when reported"
		jsonb resolved_profile
		text session_id "native ID when known"
		text native_trace_ref "path relative to the configured trace root"
		text failure_code
	}
	task_results {
		uuid request_id PK, FK
		uuid attempt_id FK, UK
		text result_ref
		text result_digest
		timestamptz accepted_at
	}
	attempt_events {
		bigint event_id PK
		uuid attempt_id FK
		timestamptz recorded_at
		text event_type
		jsonb details
	}
```

## Keys and constraints

| Rule | Enforcement |
| --- | --- |
| One Portfolio root per run | A partial unique index on `run_id` covers requests without a parent. `submit` creates the run and root in one transaction. |
| A parent and child belong to the same run | `(run_id, parent_request_id)` references the unique pair `(run_id, request_id)`. In v1 only the Portfolio root creates children. A child has a parent and a slot. A root has neither. |
| One consultation per slot | `UNIQUE (parent_request_id, slot)` allows one `forecast` and one `research` request per root. Replaying the slot with the same canonical input digest returns the existing request ID. A different digest is rejected. |
| One active attempt per request | A partial unique index on `request_id` covers running attempts. To reclaim a lease, the worker closes the expired attempt before creating the next one in the same transaction. |
| One accepted result per request | `task_results.request_id` is the primary key. The composite foreign key `(request_id, attempt_id)` references the unique pair in `task_attempts`, so an attempt cannot publish for another request. |

`pinned_config` records immutable references to the guidance, role configuration, and schemas selected when the run is submitted. `resolved_profile` records the selected profile, model, and effective tool and file permissions for an attempt. `attempt_events` records operational timing, tool calls, and artifact references without storing credentials.

## Trace a run to its harness sessions

Follow `runs.run_id` to `task_requests.run_id`, then join `task_attempts` by `request_id`. A run can contain several requests, and a request can have separate attempts for dispatch, synthesis, or retry. Store harness and session metadata on each attempt, not on the run or request. An attempt has a harness even if starting the native session fails.

1. Read `harness_id` and `session_id` from the attempt. The adapter reports the native session ID as soon as the session starts. Core persists it without waiting for a result, so failed and cancelled attempts can still be traced. An attempt that never reached session creation has no `session_id`.
2. If `native_trace_ref` exists, select the configured trace folder for that harness on the local worker. Resolve the relative reference within that folder. The adapter reports a reference only when it can locate the actual native file or directory. Do not infer a path from the session ID or expose host paths through MCP.
3. If the adapter cannot locate a native trace, or the trace has expired, read `attempt_events` by `attempt_id`. These records show operational events, not necessarily a full conversation transcript.

The v1 Codex adapter uses ephemeral threads. It records the session ID and runtime version, but those threads do not produce a native trace file.

For reverse lookup, use a non-unique index on `(harness_id, session_id)` for rows with a session ID. Native IDs are opaque. A resumed session can appear in multiple attempts. V1 retries and Portfolio synthesis start fresh sessions.

## Lifecycle transactions

1. **Dispatch.** The tool checks the run and parent attempt before inserting a child. The child row records both the request and its dependency through `parent_request_id`. The tool returns the request ID only after commit.
2. **Continue.** Parking the parent and settling a child both lock the parent row before checking its children. Once both children are terminal, the runner changes the parent to `synthesis` and makes it ready in the same transaction. This change happens once. A completed dispatch attempt does not have an accepted result row.
3. **Publish or cancel.** Both operations lock the run row before modifying request state. To publish, the runner first seals files outside agent staging. It registers the file reference and completes the request only if the run still allows publication and the attempt still holds a valid lease within the deadline. Cancellation leaves previously accepted rows intact and prevents unfinished requests from publishing.

Transactions that need both the run and parent rows lock the run first. A valid abstention is an accepted result. A terminal failure has a `failure_code` and no accepted result.
