import asyncio
from dataclasses import asdict
from datetime import UTC, datetime
from uuid import UUID, uuid4

from jsonschema import ValidationError

from .chart_history import DATA_RESULT, ChartRequest, fetch_parquet
from .feedback import AttemptFeedback
from .models import (
    Adapter,
    Artifact,
    Attempt,
    AttemptFailure,
    Claim,
    Payload,
    ToolBinding,
)
from .store import Store
from .workspace import PortfolioInput, Workspace, timestamp, validate

TOOL_DESCRIPTIONS = {
    "forecast": "Enqueue the pinned next-session forecast. Returns a committed request ID.",
    "research": "Enqueue a research question about the pinned Portfolio decision.",
}


class Workflow:
    def __init__(self, store: Store, workspace: Workspace, adapter: Adapter):
        self.store = store
        self.workspace = workspace
        self.adapter = adapter

    async def submit(self, request: PortfolioInput) -> UUID:
        run_id = uuid4()
        config, input_file, deadline = await self.workspace.pin(run_id, request)
        await self.store.submit(run_id, uuid4(), deadline, config, input_file)
        return run_id

    async def submit_data(self, request: ChartRequest) -> UUID:
        run_id = uuid4()
        config, input_file, deadline = await asyncio.to_thread(
            self.workspace.pin_data, run_id, asdict(request)
        )
        await self.store.submit(
            run_id,
            uuid4(),
            deadline,
            config,
            input_file,
            role="data",
            task_type="chart_history",
            phase="collect",
        )
        return run_id

    async def status(self, run_id: UUID) -> Payload | None:
        return await self.store.status(run_id)

    async def cancel(self, run_id: UUID) -> bool:
        return await self.store.cancel(run_id)

    async def worker(self, *, once: bool = False, poll_seconds: float = 1):
        while True:
            if await self.run_once():
                continue
            if once:
                return
            await asyncio.sleep(poll_seconds)

    async def run_once(self) -> bool:
        claim = await self.store.claim()
        if claim is None:
            return False
        await self._run_claim(claim)
        return True

    async def _maintain_lease(self, claim: Claim):
        while True:
            await asyncio.sleep(min(1, claim.pinned_config["lease_seconds"] / 3))
            if not await self.store.renew(claim):
                return

    async def _run_claim(self, claim: Claim):
        execution = asyncio.create_task(self._execute(claim))
        lease = asyncio.create_task(self._maintain_lease(claim))
        try:
            remaining = (claim.deadline_at - datetime.now(UTC)).total_seconds()
            done, _ = await asyncio.wait(
                (execution, lease),
                timeout=max(0, remaining),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if lease in done:
                lease.result()
            if execution in done:
                execution.result()
        finally:
            for task in (execution, lease):
                if not task.done():
                    task.cancel()
            await asyncio.gather(execution, lease, return_exceptions=True)

    async def _execute(self, claim: Claim):
        async def report(event_type: str, details: Payload):
            await self.store.record(claim, event_type, details)

        await report("attempt_started", {"phase": claim.phase})
        feedback = AttemptFeedback(claim, self.store, self.workspace)
        try:
            if claim.role == "data":
                await self._collect_chart_history(claim, report, feedback)
                return
            try:
                attempt, tools = await self._prepare(claim, report)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise AttemptFailure("pinned_input_unavailable") from exc
            tools.update(feedback.tools())
            result = await self.adapter.run(attempt, tools, report)
            if claim.phase == "dispatch":
                parked = await self.store.park(claim)
                await report("dispatch_finished", {"parked": parked})
                return
            try:
                validate(attempt.schema, result)
                self._validate_result(attempt, result)
                sealed = await self.workspace.seal_result(
                    claim.run_id, claim.attempt_id, result
                )
            except (ValidationError, ValueError) as exc:
                raise AttemptFailure("invalid_output") from exc
            except OSError as exc:
                raise AttemptFailure("workspace_unavailable", retryable=True) from exc
            if await self.store.publish(claim, sealed, feedback=feedback.draft):
                await report("result_accepted", {"result_ref": sealed.ref})
        except AttemptFailure as exc:
            await self.store.fail(claim, exc.code, retryable=exc.retryable)
            await report(
                "attempt_failure", {"code": exc.code, "retryable": exc.retryable}
            )

    async def _collect_chart_history(
        self, claim: Claim, report, feedback: AttemptFeedback
    ):
        try:
            request = ChartRequest.parse(await self.workspace.read(claim.input_file))
            guidance = await self.workspace.read(
                Artifact(**claim.pinned_config["guidance"])
            )
            tools = self._knowledge_tools(claim)
            script = (
                self.workspace.project
                / "skills/tradingview-chart-history/scripts/fetch_candles.py"
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise AttemptFailure("pinned_input_unavailable") from exc
        attempt = Attempt(
            claim.run_id,
            claim.request_id,
            claim.attempt_id,
            claim.role,
            claim.task_type,
            claim.phase,
            claim.deadline_at,
            claim.profile,
            {"request": asdict(request)},
            guidance["data"],
            DATA_RESULT,
            await self.workspace.staging(claim.run_id, claim.attempt_id),
        )
        target = attempt.staging / "candles.parquet"
        shared = self.workspace.root / "shared" / "data" / "chart-history"
        export = None

        async def collect(args):
            nonlocal export
            if args:
                raise AttemptFailure("invalid_tool_arguments")
            if export is None:
                export = await fetch_parquet(script, request, target, shared)
            return export.metadata

        tools["fetch_chart_history"] = ToolBinding(
            "Fetch the pinned chart history request and stage a raw Parquet file.",
            {"type": "object", "additionalProperties": False},
            collect,
        )
        tools.update(feedback.tools())
        response = await self.adapter.run(attempt, tools, report)
        try:
            validate(DATA_RESULT, response)
        except ValidationError as exc:
            raise AttemptFailure("invalid_output") from exc
        if export is None:
            raise AttemptFailure("chart_tool_not_called")
        try:
            parquet = await self.workspace.seal_parquet(target, export.folder)
            sealed = await self.workspace.seal_result(
                claim.run_id,
                claim.attempt_id,
                {**response, **export.metadata, "parquet": asdict(parquet)},
            )
        except OSError as exc:
            raise AttemptFailure("workspace_unavailable", retryable=True) from exc
        if await self.store.publish(claim, sealed, feedback=feedback.draft):
            await report("result_accepted", {"result_ref": sealed.ref})

    async def _prepare(self, claim: Claim, report):
        config = claim.pinned_config
        request = await self.workspace.read(claim.input_file)
        guidance = await self.workspace.read(Artifact(**config["guidance"]))
        schemas = await self.workspace.read(Artifact(**config["schemas"]))
        snapshot_file = Artifact(**config["snapshot"])
        snapshot = await self.workspace.read(snapshot_file)
        tools = self._knowledge_tools(claim)
        schema = None
        payload = {"request": request}
        if claim.phase == "dispatch":
            children = await self.store.children(claim)
            payload.update(
                snapshot=snapshot,
                receipts={r["slot"]: str(r["request_id"]) for r in children},
            )
            tools.update(
                {
                    f"request_{slot}": self._consultation_tool(
                        claim, slot, schemas, request, snapshot, report
                    )
                    for slot in TOOL_DESCRIPTIONS
                }
            )
        else:
            schema = schemas[f"{claim.task_type}_result"]
            if claim.phase == "synthesis":
                payload.update(
                    snapshot=snapshot, consultations=await self._consultations(claim)
                )
            else:
                fixtures = await self.workspace.read(Artifact(**config["fixtures"]))
                cutoff = timestamp(request["as_of"])
                if claim.task_type == "forecast":
                    fixture = fixtures["forecast"]
                    result = fixture["result"]
                    available = (
                        timestamp(fixture["as_of"]) == cutoff
                        and fixture["horizon"] == request["horizon"]
                        and result.get("instrument") == request["instrument"]
                        and result.get("snapshot_ref") == snapshot["snapshot_id"]
                    )
                    payload.update(
                        snapshot=snapshot,
                        fixture=(
                            dict(result, snapshot_ref=snapshot_file.ref)
                            if available
                            else None
                        ),
                    )
                else:
                    payload["sources"] = [
                        source
                        for source in fixtures["research"]
                        if timestamp(source["retrieved_at"]) <= cutoff
                    ]
        staging = await self.workspace.staging(claim.run_id, claim.attempt_id)
        return Attempt(
            claim.run_id,
            claim.request_id,
            claim.attempt_id,
            claim.role,
            claim.task_type,
            claim.phase,
            claim.deadline_at,
            claim.profile,
            payload,
            guidance[claim.role],
            schema,
            staging,
            working_directory=self.workspace.project if claim.role == "ml" else None,
        ), tools

    def _knowledge_tools(self, claim: Claim) -> dict[str, ToolBinding]:
        bundle_ids = claim.profile.get("knowledge", [])
        if not bundle_ids:
            return {}
        bundles = {name: claim.pinned_config["knowledge"][name] for name in bundle_ids}
        descriptions = "\n".join(
            f"- {name}: {bundle['description']}" for name, bundle in bundles.items()
        )
        schema = {
            "type": "object",
            "properties": {
                "bundle": {"type": "string", "enum": bundle_ids},
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Relative file path. Omit to read the entrypoint.",
                },
            },
            "required": ["bundle"],
            "additionalProperties": False,
        }

        async def read_knowledge(args: Payload) -> Payload:
            try:
                validate(schema, args)
            except ValidationError:
                return {"error": "invalid_payload"}
            name = args["bundle"]
            bundle = bundles[name]
            path = args.get("path", bundle["entrypoint"])
            try:
                documents = await self.workspace.read(Artifact(**bundle["snapshot"]))
            except (OSError, ValueError) as exc:
                raise AttemptFailure("pinned_input_unavailable") from exc
            if path not in documents:
                return {"error": "file_not_found"}
            return {"bundle": name, "path": path, "content": documents[path]}

        return {
            "read_knowledge": ToolBinding(
                "Read a document from a pinned knowledge bundle when relevant.\n"
                f"Available bundles:\n{descriptions}",
                schema,
                read_knowledge,
            )
        }

    def _consultation_tool(self, claim, slot, schemas, request, snapshot, report):
        async def call(args):
            try:
                validate(schemas[f"{slot}_tool"], args)
                if slot == "forecast" and (
                    args["instrument"] != snapshot["instrument"]
                    or timestamp(args["as_of"]) != timestamp(request["as_of"])
                    or args["horizon"] != request["horizon"]
                ):
                    raise ValueError(
                        "Forecast must use the pinned instrument, cutoff, and horizon."
                    )
                child_input = dict(args, as_of=request["as_of"])
                validate(schemas[f"{slot}_input"], child_input)
            except (ValidationError, ValueError):
                await report(
                    "tool_rejected",
                    {"tool": f"request_{slot}", "code": "invalid_payload"},
                )
                return {"error": "invalid_payload"}
            try:
                artifact = await self.workspace.write_input(claim.run_id, child_input)
                child_id = await self.store.dispatch(claim, slot, uuid4(), artifact)
            except AttemptFailure as exc:
                await report(
                    "tool_rejected", {"tool": f"request_{slot}", "code": exc.code}
                )
                return {"error": exc.code}
            await report(
                "consultation_requested",
                {"tool": f"request_{slot}", "request_id": str(child_id)},
            )
            return {"request_id": str(child_id)}

        return ToolBinding(TOOL_DESCRIPTIONS[slot], schemas[f"{slot}_tool"], call)

    async def _consultations(self, claim):
        consultations = {}
        for child in await self.store.children(claim):
            status = child["status"]
            record = {"request_id": str(child["request_id"]), "status": status}
            if status == "succeeded":
                artifact = Artifact.from_row(child, "result")
                record.update(
                    result_ref=artifact.ref, result=await self.workspace.read(artifact)
                )
            else:
                record["failure_code"] = child["failure_code"]
            consultations[child["slot"]] = record
        return consultations

    @staticmethod
    def _validate_result(attempt: Attempt, result: Payload):
        if result["kind"] == "abstention":
            return
        if attempt.task_type == "forecast":
            if result != attempt.input["fixture"]:
                raise ValueError("Forecast differs from the pinned fixture.")
        elif attempt.task_type == "research":
            sources = [
                {key: value for key, value in source.items() if key != "text"}
                for source in attempt.input["sources"]
            ]
            if any(source not in sources for source in result["sources"]):
                raise ValueError("Research citations must match pinned sources.")
        else:
            consultations = attempt.input["consultations"]
            expected = {
                slot: child["result_ref"]
                for slot, child in consultations.items()
                if child["status"] == "succeeded" and child["result"]["kind"] == slot
            }
            if (
                set(expected) != set(TOOL_DESCRIPTIONS)
                or result["evidence"] != expected
            ):
                raise ValueError(
                    "Recommendation must reference both successful consultations."
                )
