import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from mxlot_core.models import Artifact, AttemptFailure
from mxlot_core.store import Store
from mxlot_core.workflow import Workflow
from mxlot_core.workspace import PortfolioInput, Workspace

PROJECT = Path(__file__).resolve().parents[1]
EXAMPLE_REQUEST = PROJECT / "apps/mxlot_cli/examples/request.json"
INVESTMENT_TITLE = (
    (PROJECT / "knowledge/investment/investment-philosophy.md")
    .read_text(encoding="utf-8")
    .splitlines()[0]
)


class FixtureAdapter:
    def __init__(
        self,
        *,
        forecast=None,
        synthesis=None,
        stop_after_dispatch=False,
        read_knowledge=False,
        feedback_note=None,
    ):
        self.forecast = forecast
        self.synthesis = synthesis
        self.stop_after_dispatch = stop_after_dispatch
        self.attempts = []
        self.read_knowledge = read_knowledge
        self.documents = []
        self.feedback_note = feedback_note
        self.feedback_reads = []

    async def run(self, attempt, tools, report):
        self.attempts.append(attempt)
        await report(
            "session_started", {"session_id": str(uuid4()), "runtime_version": "test"}
        )
        request = attempt.input["request"]
        assert ("read_knowledge" in tools) == (attempt.role in ("portfolio", "ml"))
        feedback_tools = {"read_feedback", "write_feedback"}
        assert feedback_tools.intersection(tools) == (
            feedback_tools if attempt.profile.get("feedback") else set()
        )
        assert INVESTMENT_TITLE not in attempt.guidance
        if self.read_knowledge and "read_knowledge" in tools:
            tool = tools["read_knowledge"]
            assert (
                "Investment philosophy shared by ML and Portfolio" in tool.description
            )
            assert INVESTMENT_TITLE not in tool.description
            self.documents.append(await tool.call({"bundle": "investment"}))
            assert await tool.call({"bundle": "unknown"}) == {
                "error": "invalid_payload"
            }
            assert await tool.call(
                {"bundle": "investment", "path": "../../config/agents/ml.md"}
            ) == {"error": "file_not_found"}
        if attempt.phase == "dispatch":
            assert set(tools) == {
                "read_knowledge",
                "request_forecast",
                "request_research",
            }
            forecast = {
                "instrument": attempt.input["snapshot"]["instrument"],
                "as_of": request["as_of"],
                "horizon": request["horizon"],
            }
            assert await tools["request_forecast"].call(
                dict(forecast, instrument="wrong")
            ) == {"error": "invalid_payload"}
            receipt = await tools["request_forecast"].call(forecast)
            assert UUID(receipt["request_id"])
            assert await tools["request_forecast"].call(forecast) == receipt
            assert UUID(
                (
                    await tools["request_research"].call(
                        {"question": request["question"]}
                    )
                )["request_id"]
            )
            return None
        assert set(tools) <= {"read_knowledge", *feedback_tools}
        if self.stop_after_dispatch:
            pytest.fail("No child should be run before worker restart.")
        if attempt.task_type == "forecast":
            if self.feedback_note is not None:
                read = tools["read_feedback"].call
                write = tools["write_feedback"].call
                self.feedback_reads.append(await read({}))
                assert await read({"role": "portfolio"}) == {"error": "invalid_payload"}
                assert await write({"note": "   "}) == {"error": "invalid_payload"}
                assert await write({"note": self.feedback_note}) == {"saved": True}
                assert (await read({}))["draft"] == self.feedback_note
            if isinstance(self.forecast, AttemptFailure):
                raise self.forecast
            return self.forecast or attempt.input["fixture"]
        if attempt.task_type == "research":
            return {
                "kind": "research",
                "findings": ["Inventories fell."],
                "sources": [
                    {key: value for key, value in source.items() if key != "text"}
                    for source in attempt.input["sources"]
                ],
                "conflicting_evidence": ["Buyers are deferring purchases."],
            }
        if self.synthesis:
            return self.synthesis
        return {
            "kind": "recommendation",
            "recommendation": "Hold the position.",
            "reason": "The forecast interval straddles zero and research signals conflict.",
            "evidence": {
                slot: record["result_ref"]
                for slot, record in attempt.input["consultations"].items()
            },
        }


@pytest.fixture
def demo(tmp_path):
    project = tmp_path / "project"
    shutil.copytree(PROJECT / "config", project / "config")
    shutil.copytree(PROJECT / "skills", project / "skills")
    shutil.copytree(PROJECT / "knowledge", project / "knowledge")
    workspace = Workspace(project, tmp_path / "workspace")
    request = PortfolioInput.parse(
        json.loads(EXAMPLE_REQUEST.read_text(encoding="utf-8"))
    )
    return workspace, request


async def test_knowledge_bundle_is_pinned_for_selected_roles(demo):
    workspace, request = demo
    bundle = workspace.project / "knowledge/investment"
    entrypoint = bundle / "investment-philosophy.md"
    revision = "Updated investment rules for a new run."
    original = entrypoint.read_text(encoding="utf-8")
    reference = bundle / "examples/notes.md"
    reference.parent.mkdir()
    reference.write_text("Supplementary notes.", encoding="utf-8")
    pinned, _, _ = await workspace.pin(uuid4(), request)

    entrypoint.write_text(revision, encoding="utf-8")
    reference.unlink()
    newer, _, _ = await workspace.pin(uuid4(), request)
    guidance = await workspace.read(Artifact(**pinned["guidance"]))
    newer_guidance = await workspace.read(Artifact(**newer["guidance"]))
    for role in ("portfolio", "ml", "research"):
        assert original.strip() not in guidance[role]
        assert revision not in guidance[role]
        assert revision not in newer_guidance[role]
        assert "Supplementary notes." not in guidance[role]
    old_bundle = pinned["knowledge"]["investment"]
    new_bundle = newer["knowledge"]["investment"]
    assert (
        "Investment philosophy shared by ML and Portfolio" in old_bundle["description"]
    )
    old_files = await workspace.read(Artifact(**old_bundle["snapshot"]))
    new_files = await workspace.read(Artifact(**new_bundle["snapshot"]))
    assert old_files["examples/notes.md"] == "Supplementary notes."
    assert old_files[old_bundle["entrypoint"]] == original
    assert new_files[new_bundle["entrypoint"]] == revision
    assert old_bundle["snapshot"]["digest"] != new_bundle["snapshot"]["digest"]


async def test_knowledge_entrypoint_cannot_reference_a_file_outside_the_bundle(demo):
    workspace, request = demo
    catalog = workspace.project / "config/knowledge.yaml"
    catalog.write_text(
        "investment:\n  description: Shared investment rules.\n"
        "  path: knowledge/investment\n  entrypoint: ../../config/agents/ml.md\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing entrypoint"):
        await workspace.pin(uuid4(), request)


async def test_feedback_is_shared_only_from_accepted_attempts(store, demo):
    workspace, request = demo

    async def run(adapter):
        workflow = Workflow(store, workspace, adapter)
        run_id = await workflow.submit(request)
        await workflow.worker(once=True)
        return await workflow.status(run_id)

    rejected = await run(
        FixtureAdapter(
            forecast={"kind": "forecast"},
            synthesis={"kind": "abstention", "reason": "Forecast failed."},
            feedback_note="Rejected draft",
        )
    )
    (forecast_request,) = (row for row in rejected["requests"] if row["role"] == "ml")
    assert forecast_request["status"] == "failed"
    assert forecast_request["feedback_ref"] is None
    first = FixtureAdapter(feedback_note="Accepted note")
    first_run = await run(first)
    assert first.feedback_reads == [{"draft": None, "notes": []}]
    (forecast_request,) = (row for row in first_run["requests"] if row["role"] == "ml")
    assert forecast_request["feedback_ref"]
    next_run = FixtureAdapter(feedback_note="Next note")
    await run(next_run)
    assert next_run.feedback_reads == [
        {
            "draft": None,
            "notes": [
                {
                    "run_id": str(first_run["run_id"]),
                    "task_type": "forecast",
                    "note": "Accepted note",
                }
            ],
        }
    ]

    config = workspace.project / "config/agents/ml.yaml"
    original = config.read_text(encoding="utf-8")
    config.write_text(
        original.replace("feedback: true", "feedback: false"), encoding="utf-8"
    )
    disabled = FixtureAdapter()
    await run(disabled)
    (forecast,) = (attempt for attempt in disabled.attempts if attempt.role == "ml")
    assert forecast.profile["feedback"] is False


async def test_portfolio_resumes_from_pinned_inputs(store, database_url, demo):
    workspace, request = demo
    original = (
        workspace.project / "knowledge/investment/investment-philosophy.md"
    ).read_text(encoding="utf-8")
    adapter = FixtureAdapter(stop_after_dispatch=True)
    first_worker = Workflow(store, workspace, adapter)
    run_id = await first_worker.submit(request)
    assert await first_worker.run_once()
    waiting = await first_worker.status(run_id)
    assert [row["status"] for row in waiting["requests"]] == [
        "waiting",
        "ready",
        "ready",
    ]
    shutil.rmtree(workspace.project / "config")
    shutil.rmtree(workspace.project / "knowledge")

    restarted_store = Store(database_url)
    try:
        adapter = FixtureAdapter(read_knowledge=True)
        restarted_worker = Workflow(restarted_store, workspace, adapter)
        await restarted_worker.worker(once=True)
        await restarted_worker.worker(once=True)
        done = await restarted_worker.status(run_id)
        assert not await restarted_worker.cancel(run_id)
    finally:
        await restarted_store.close()
    assert done["status"] == "succeeded"
    assert len(adapter.attempts) == 3
    (forecast,) = [attempt for attempt in adapter.attempts if attempt.role == "ml"]
    assert "name: tradingview-symbol\n" in forecast.guidance
    assert (
        adapter.documents
        == [
            {
                "bundle": "investment",
                "path": "investment-philosophy.md",
                "content": original,
            }
        ]
        * 2
    )
    assert (
        len(
            {
                attempt["session_id"]
                for row in done["requests"]
                for attempt in row["attempts"]
            }
        )
        == 4
    )
    result = json.loads((workspace.root / done["result_ref"]).read_bytes())
    assert result["kind"] == "recommendation"
    assert result["evidence"] == {
        row["slot"]: row["result_ref"] for row in done["requests"] if row["slot"]
    }
    forecast = json.loads(
        (workspace.root / result["evidence"]["forecast"]).read_bytes()
    )
    assert forecast["model_version"] == "demo-forecast-v1"
    assert forecast["expected_move"] == {"value": 0.3, "unit": "percent"}
    assert (
        json.loads((workspace.root / forecast["snapshot_ref"]).read_bytes())[
            "instrument"
        ]
        == "DEMO-COPPER"
    )


@pytest.mark.parametrize(
    "forecast, synthesis, status, forecast_failure",
    [
        (
            {"kind": "forecast"},
            {"kind": "abstention", "reason": "Invalid forecast."},
            "succeeded",
            "invalid_output",
        ),
        (
            AttemptFailure("sdk_error"),
            {"kind": "abstention", "reason": "Forecast failed."},
            "succeeded",
            "sdk_error",
        ),
        (
            {"kind": "abstention", "reason": "No forecast."},
            {
                "kind": "recommendation",
                "recommendation": "Hold.",
                "reason": "Research.",
                "evidence": {"forecast": "not-accepted", "research": "not-accepted"},
            },
            "failed",
            None,
        ),
    ],
)
async def test_unusable_consultation_never_supports_a_recommendation(
    store, demo, forecast, synthesis, status, forecast_failure
):
    workspace, request = demo
    adapter = FixtureAdapter(forecast=forecast, synthesis=synthesis)
    workflow = Workflow(store, workspace, adapter)
    run_id = await workflow.submit(request)
    await workflow.worker(once=True)
    done = await workflow.status(run_id)
    assert done["status"] == status
    if status == "failed":
        assert done["failure_code"] == "invalid_output"
        assert done["result_ref"] is None
    else:
        result = json.loads((workspace.root / done["result_ref"]).read_bytes())
        assert result == synthesis
    forecast_row = next(row for row in done["requests"] if row["slot"] == "forecast")
    assert forecast_row["failure_code"] == forecast_failure


async def test_cancel_interrupts_a_running_worker_turn(store, demo):
    class BlockingAdapter:
        async def run(self, attempt, tools, report):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

    started = asyncio.Event()
    stopped = asyncio.Event()
    workspace, request = demo
    workflow = Workflow(store, workspace, BlockingAdapter())
    run_id = await workflow.submit(request)
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(workflow.worker(once=True))
        await asyncio.wait_for(started.wait(), timeout=10)
        assert await workflow.cancel(run_id)
        await asyncio.wait_for(stopped.wait(), timeout=10)
    cancelled = await workflow.status(run_id)
    assert cancelled["status"] == "cancelled"
    assert cancelled["result_ref"] is None


def test_cli_submission_status_and_cancellation(database_url, demo, monkeypatch):
    workspace, _ = demo
    monkeypatch.setenv("MXLOT_DATABASE_URL", database_url)
    monkeypatch.setenv("MXLOT_PROJECT_ROOT", str(workspace.project))
    monkeypatch.setenv("MXLOT_WORKSPACE", str(workspace.root))

    def cli(*args):
        return subprocess.run(
            [sys.executable, "-m", "mxlot_cli.main", *args],
            check=False,
            capture_output=True,
            text=True,
        )

    bad = workspace.project / "bad.json"
    request = EXAMPLE_REQUEST
    bad.write_text(
        request.read_text(encoding="utf-8").replace("demo-portfolio-v1", "missing"),
        encoding="utf-8",
    )
    assert cli("submit", "portfolio", "--input", str(bad)).returncode == 1
    submitted = cli("submit", "portfolio", "--input", str(request))
    assert submitted.returncode == 0, submitted.stderr
    run_id = json.loads(submitted.stdout)["run_id"]
    assert json.loads(cli("status", run_id).stdout)["requests"][0]["status"] == "ready"
    assert json.loads(cli("cancel", run_id).stdout)["cancelled"] is True
    assert json.loads(cli("status", run_id).stdout)["status"] == "cancelled"
    assert cli("cancel", run_id).returncode == 1
