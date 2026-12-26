import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from mxlot_core.models import AttemptFailure
from mxlot_core.store import Store
from mxlot_core.workflow import Workflow
from mxlot_core.workspace import PortfolioInput, Workspace

PROJECT = Path(__file__).resolve().parents[1]
EXAMPLE_REQUEST = PROJECT / "apps/mxlot_cli/examples/request.json"


class FixtureAdapter:
    def __init__(self, *, forecast=None, synthesis=None, stop_after_dispatch=False):
        self.forecast = forecast
        self.synthesis = synthesis
        self.stop_after_dispatch = stop_after_dispatch
        self.attempts = []

    async def run(self, attempt, tools, report):
        self.attempts.append(attempt)
        await report(
            "session_started", {"session_id": str(uuid4()), "runtime_version": "test"}
        )
        request = attempt.input["request"]
        if attempt.phase == "dispatch":
            assert set(tools) == {"request_forecast", "request_research"}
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
        assert not tools
        if self.stop_after_dispatch:
            pytest.fail("No child should be run before worker restart.")
        if attempt.task_type == "forecast":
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
    workspace = Workspace(project, tmp_path / "workspace")
    request = PortfolioInput.parse(
        json.loads(EXAMPLE_REQUEST.read_text(encoding="utf-8"))
    )
    return workspace, request


async def test_portfolio_resumes_from_pinned_inputs(store, database_url, demo):
    workspace, request = demo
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

    restarted_store = Store(database_url)
    try:
        adapter = FixtureAdapter()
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
