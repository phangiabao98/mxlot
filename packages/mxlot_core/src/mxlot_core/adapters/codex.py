import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from concurrent.futures import CancelledError as CallbackCancelled
from concurrent.futures import Future
from contextlib import aclosing, asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

from openai_codex import (
    AsyncCodex,
    AsyncThread,
    AsyncTurnHandle,
    CodexConfig,
    CodexError,
    TransportClosedError,
    is_retryable_error,
)
from openai_codex.generated.v2_all import (
    AgentMessageThreadItem,
    AskForApprovalValue,
    CodexErrorInfoValue,
    DangerFullAccessSandboxPolicy,
    HttpConnectionFailedCodexErrorInfo,
    ItemCompletedNotification,
    MessagePhase,
    ReadOnlySandboxPolicy,
    ResponseStreamConnectionFailedCodexErrorInfo,
    ResponseStreamDisconnectedCodexErrorInfo,
    ThreadStartResponse,
    Turn,
    TurnCompletedNotification,
    TurnStatus,
)
from openai_codex.models import JsonObject
from pydantic import Field, ValidationError

from ..models import Attempt, AttemptFailure, Payload, Report, ToolBinding


class _IsolatedThreadStart(ThreadStartResponse):
    isolated_dynamic_tools: bool = Field(
        default=False, alias="isolatedDynamicTools", strict=True
    )


def _tool_reply(text: str, *, success: bool) -> JsonObject:
    return {"success": success, "contentItems": [{"type": "inputText", "text": text}]}


class _ToolCalls:
    def __init__(self, tools: Mapping[str, ToolBinding], report: Report):
        self.tools = dict(tools)
        self.report = report
        self.thread_id: str | None = None
        self.failure: AttemptFailure | None = None
        self._loop = asyncio.get_running_loop()
        self._lock = Lock()
        self._pending: Future[JsonObject] | None = None
        self._closed = False

    def stop(self) -> None:
        with self._lock:
            self._closed = True
            if self._pending is not None:
                self._pending.cancel()

    def __call__(self, method: str, params: JsonObject | None) -> JsonObject:
        # The SDK waits for this callback on its transport reader thread.
        with self._lock:
            if self._closed:
                return self._deny(method)
            pending = asyncio.run_coroutine_threadsafe(
                self._call(method, params), self._loop
            )
            self._pending = pending
        try:
            return pending.result()
        except CallbackCancelled:
            return self._deny(method)
        except Exception as exc:
            raise self.failure or AttemptFailure("tool_failed") from exc
        finally:
            with self._lock:
                self._pending = None

    async def _call(self, method: str, params: JsonObject | None) -> JsonObject:
        params = params or {}
        name = params.get("tool")
        arguments = params.get("arguments")
        binding = self.tools.get(name) if isinstance(name, str) else None
        if (
            method != "item/tool/call"
            or self.thread_id is None
            or params.get("threadId") != self.thread_id
            or params.get("namespace") is not None
            or binding is None
        ):
            self.failure = AttemptFailure("tool_denied")
            await self.report("tool_denied", {})
            return self._deny(method)
        if self.failure is not None:
            return self._deny(method)
        if not isinstance(arguments, dict):
            self.failure = AttemptFailure("invalid_tool_arguments")
            return _tool_reply("Tool arguments must be an object.", success=False)
        try:
            await self.report("tool_started", {"tool": name})
            result = await binding.call(arguments)
            reply = _tool_reply(
                json.dumps(result, ensure_ascii=False, allow_nan=False), success=True
            )
            await self.report("tool_completed", {"tool": name})
            return reply
        except AttemptFailure as exc:
            self.failure = exc
        return _tool_reply("Tool execution failed.", success=False)

    @staticmethod
    def _deny(method: str) -> JsonObject:
        if method == "item/tool/call":
            return _tool_reply("Tool unavailable.", success=False)
        if method in (
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
        ):
            return {"decision": "decline"}
        if method == "item/permissions/requestApproval":
            return {"permissions": {}, "scope": "turn"}
        return {}


class CodexAdapter:
    def __init__(self, codex_home: Path | None = None):
        self.codex_home = codex_home.resolve() if codex_home is not None else None

    async def run(
        self, attempt: Attempt, tools: Mapping[str, ToolBinding], report: Report
    ) -> Payload | None:
        model = attempt.profile.get("model")
        scope = attempt.profile.get("scope")
        if (
            (
                scope != "tool_only"
                and not (
                    scope == "full_access"
                    and attempt.role == "ml"
                    and attempt.working_directory is not None
                )
            )
            or not isinstance(model, str)
            or not model
        ):
            raise AttemptFailure("codex_profile_unsupported")
        try:
            if self.codex_home is not None:
                return await self._run(attempt, tools, report, model, self.codex_home)
            with TemporaryDirectory(prefix="mxlot-codex-") as home:
                return await self._run(attempt, tools, report, model, Path(home))
        except FileNotFoundError:
            raise AttemptFailure("codex_runtime_unavailable") from None
        except (CodexError, OSError, ValidationError) as exc:
            raise AttemptFailure(
                "codex_sdk_error",
                retryable=isinstance(exc, TransportClosedError)
                or is_retryable_error(exc),
            ) from None

    async def _run(
        self,
        attempt: Attempt,
        tools: Mapping[str, ToolBinding],
        report: Report,
        model: str,
        home: Path,
    ) -> Payload | None:
        callbacks = _ToolCalls(tools, report)
        full_access = attempt.profile["scope"] == "full_access"
        working_directory = attempt.working_directory if full_access else None
        cwd = str((working_directory or attempt.staging).resolve())
        config = CodexConfig(
            cwd=cwd,
            env={"CODEX_HOME": str(home)},
            client_name="mxlot",
            config_overrides=(
                ("features.plugins=false",)
                if full_access and self.codex_home is None
                else ()
            ),
        )
        scope_options = (
            {"sandbox": "danger-full-access"}
            if full_access
            else {
                "sandbox": "read-only",
                "isolatedDynamicTools": True,
                "environments": [],
                "baseInstructions": "Use only the pinned inputs and registered tools.",
            }
        )
        turn_start: asyncio.Task[AsyncTurnHandle] | None = None
        turn: AsyncTurnHandle | None = None
        async with _session(config, callbacks) as codex:
            try:
                started = await codex._client.request(
                    "thread/start",
                    {
                        "cwd": cwd,
                        **scope_options,
                        "ephemeral": True,
                        "approvalPolicy": "never",
                        "model": model,
                        "modelProvider": "openai",
                        "allowProviderModelFallback": False,
                        "developerInstructions": _instructions(attempt),
                        "dynamicTools": [
                            {
                                "type": "function",
                                "name": name,
                                "description": tool.description,
                                "inputSchema": tool.schema,
                            }
                            for name, tool in callbacks.tools.items()
                        ],
                    },
                    response_model=_IsolatedThreadStart,
                )
                server = codex.metadata.serverInfo
                version = server.version if server is not None else None
                if not version:
                    raise AttemptFailure("codex_runtime_unavailable")
                await report(
                    "session_started",
                    {
                        "session_id": started.thread.id,
                        "runtime_version": version.split()[0],
                    },
                )
                sandbox = started.sandbox.root
                accepted_scope = (
                    isinstance(sandbox, DangerFullAccessSandboxPolicy)
                    and not started.isolated_dynamic_tools
                    if full_access
                    else started.isolated_dynamic_tools
                    and isinstance(sandbox, ReadOnlySandboxPolicy)
                    and not sandbox.network_access
                )
                if (
                    not accepted_scope
                    or started.approval_policy.root != AskForApprovalValue.never
                ):
                    raise AttemptFailure("codex_scope_unavailable")
                if started.model != model or started.model_provider != "openai":
                    raise AttemptFailure("codex_model_unavailable")
                callbacks.thread_id = started.thread.id
                thread = AsyncThread(codex, started.thread.id)
                turn_start = asyncio.create_task(
                    thread.turn(
                        json.dumps(attempt.input, ensure_ascii=False, allow_nan=False)
                    )
                )
                turn = await asyncio.shield(turn_start)
                completed, text = await _completed_turn(turn)
                if callbacks.failure is not None:
                    raise callbacks.failure
                if completed.status != TurnStatus.completed:
                    raise _turn_failure(completed)
                if attempt.schema is None:
                    return None
                try:
                    result = json.loads(text)
                except (TypeError, ValueError):
                    raise AttemptFailure("invalid_output") from None
                if not isinstance(result, dict):
                    raise AttemptFailure("invalid_output")
                return result
            except asyncio.CancelledError:
                callbacks.stop()
                if turn_start is not None:
                    with suppress(CodexError, OSError, TimeoutError):
                        async with asyncio.timeout(2):
                            turn = turn if turn is not None else await turn_start
                            await turn.interrupt()
                raise
            finally:
                callbacks.stop()


@asynccontextmanager
async def _session(
    config: CodexConfig, callbacks: _ToolCalls
) -> AsyncIterator[AsyncCodex]:
    codex = AsyncCodex(config)
    # The pinned SDK exposes the server request handler only on its sync transport.
    codex._client._sync._approval_handler = callbacks
    launch = asyncio.create_task(codex._client.start())
    try:
        await asyncio.shield(launch)
        await codex.__aenter__()
        yield codex
    except asyncio.CancelledError:
        # Process creation runs off-thread and can outlive cancellation of its waiter.
        with suppress(CodexError, OSError):
            await launch
        raise
    finally:
        await codex.close()


def _instructions(attempt: Attempt) -> str:
    instructions = f"Current phase: {attempt.phase}.\n\n{attempt.guidance}"
    if attempt.schema is None:
        return instructions
    # The handoff schemas can use root unions that strict provider schemas do not accept.
    return f"{instructions}\n\nReturn an object matching this JSON Schema:\n{json.dumps(attempt.schema)}"


async def _completed_turn(turn: AsyncTurnHandle) -> tuple[Turn, str | None]:
    final = fallback = None
    async with aclosing(turn.stream()) as events:
        async for event in events:
            payload = event.payload
            if isinstance(payload, ItemCompletedNotification):
                item = payload.item.root
                if isinstance(item, AgentMessageThreadItem):
                    if item.phase == MessagePhase.final_answer:
                        final = item.text
                    elif item.phase is None:
                        fallback = item.text
            if isinstance(payload, TurnCompletedNotification):
                return payload.turn, final if final is not None else fallback
    raise AttemptFailure("codex_turn_missing", retryable=True)


def _turn_failure(turn: Turn) -> AttemptFailure:
    if turn.status == TurnStatus.interrupted:
        return AttemptFailure("codex_interrupted", retryable=True)
    error = (
        turn.error.codex_error_info.root
        if turn.error and turn.error.codex_error_info
        else None
    )
    if error == CodexErrorInfoValue.unauthorized:
        return AttemptFailure("codex_unauthorized")
    if isinstance(error, HttpConnectionFailedCodexErrorInfo):
        status = error.http_connection_failed.http_status_code
        if status in (401, 403):
            return AttemptFailure("codex_unauthorized")
        return AttemptFailure(
            "codex_connection_failed",
            retryable=status is None or status == 429 or status >= 500,
        )
    if error == CodexErrorInfoValue.model_not_found:
        return AttemptFailure("codex_model_unavailable")
    if error in (
        CodexErrorInfoValue.sandbox_error,
        CodexErrorInfoValue.too_many_denials,
    ):
        return AttemptFailure("tool_denied")
    retryable = isinstance(
        error,
        (
            ResponseStreamConnectionFailedCodexErrorInfo,
            ResponseStreamDisconnectedCodexErrorInfo,
        ),
    ) or error in (
        CodexErrorInfoValue.rate_limit_exceeded,
        CodexErrorInfoValue.internal_server_error,
        CodexErrorInfoValue.server_overloaded,
    )
    return AttemptFailure("codex_turn_failed", retryable=retryable)
