import asyncio
import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import uuid4

import pytest
from mxlot_core.adapters import CodexAdapter
from mxlot_core.chart_history import ChartRequest
from mxlot_core.models import Attempt, ToolBinding
from mxlot_core.workflow import Workflow
from mxlot_core.workspace import Workspace
from openai_codex import AsyncTurnHandle
from pyarrow import parquet
from websockets.asyncio.server import serve

SCHEMA = {
    "type": "object",
    "properties": {"token": {"type": "string"}},
    "required": ["token"],
    "additionalProperties": False,
}


def message(value):
    return {
        "type": "message",
        "role": "assistant",
        "id": "msg_mxlot",
        "phase": "final_answer",
        "content": [{"type": "output_text", "text": json.dumps(value)}],
    }


def native_shell_tool(request):
    tools = list(request.get("tools", []))
    for item in request["input"]:
        if item["type"] == "additional_tools":
            tools.extend(item["tools"])
    for tool in tools:
        namespace = tool["name"] if tool["type"] == "namespace" else None
        for function in tool.get("tools", [tool]):
            if namespace == "functions" and function.get("name") == "exec":
                return namespace, function["name"]
            if function.get("name") in {"exec_command", "shell_command"}:
                return namespace, function["name"]
    return None


def portfolio_item(request):
    items = request["input"]
    user = next(item for item in reversed(items) if item.get("role") == "user")
    payload = json.loads(user["content"][0]["text"])
    if "receipts" in payload:
        called = {item["name"] for item in items if item["type"] == "function_call"}
        forecast = "request_forecast"
        research = "request_research"
        for name, arguments in (
            (
                forecast,
                {
                    "instrument": payload["snapshot"]["instrument"],
                    "as_of": payload["request"]["as_of"],
                    "horizon": payload["request"]["horizon"],
                },
            ),
            (research, {"question": payload["request"]["question"]}),
        ):
            if name not in called:
                return {
                    "type": "function_call",
                    "call_id": f"call_{name}",
                    "name": name,
                    "arguments": json.dumps(arguments),
                }
        return message({})
    if "fixture" in payload:
        shell = native_shell_tool(request)
        if shell and not any(
            item["type"] in {"function_call_output", "custom_tool_call_output"}
            and item.get("call_id") == "call_inference_probe"
            for item in items
        ):
            namespace, name = shell
            if namespace == "functions" and name == "exec":
                return {
                    "type": "custom_tool_call",
                    "call_id": "call_inference_probe",
                    "namespace": namespace,
                    "name": name,
                    "input": """text(await tools.exec_command({cmd: "bash -c 'cat apps/ml_models/inference-probe.txt'"}));""",
                }
            return {
                "type": "function_call",
                "call_id": "call_inference_probe",
                "name": name,
                **({"namespace": namespace} if namespace else {}),
                "arguments": json.dumps(
                    {"command": "bash -c 'cat apps/ml_models/inference-probe.txt'"}
                ),
            }
        return message(payload["fixture"])
    if "sources" in payload:
        return message(
            {
                "kind": "research",
                "findings": [
                    "The pinned sources report lower inventories and weaker demand."
                ],
                "sources": [
                    {key: value for key, value in source.items() if key != "text"}
                    for source in payload["sources"]
                ],
                "conflicting_evidence": ["Lower supply coincides with softer demand."],
            }
        )
    if not any(item["type"] == "function_call_output" for item in items):
        return {
            "type": "function_call",
            "call_id": "call_read_knowledge",
            "name": "read_knowledge",
            "arguments": '{"bundle":"investment"}',
        }
    return message(
        {
            "kind": "recommendation",
            "recommendation": "Hold the current position.",
            "reason": "The forecast interval includes zero and the sources point in opposite directions.",
            "evidence": {
                slot: child["result_ref"]
                for slot, child in payload["consultations"].items()
            },
        }
    )


@pytest.fixture
def responses_server(request):
    tool_name = request.param
    requests = []

    class ModelHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_error(404)

        def do_POST(self):
            size = int(self.headers["Content-Length"])
            requests.append(json.loads(self.rfile.read(size)))
            count = len(requests)
            response_id = f"resp_mxlot_{count}"
            if tool_name == "portfolio":
                item = portfolio_item(requests[-1])
            elif tool_name == "chart_history":
                item = (
                    {
                        "type": "function_call",
                        "call_id": "call_chart_history",
                        "name": "fetch_chart_history",
                        "arguments": "{}",
                    }
                    if not any(
                        item["type"] == "function_call_output"
                        for item in requests[-1]["input"]
                    )
                    else message({"kind": "chart_history"})
                )
            elif count == 1:
                item = {
                    "type": "function_call",
                    "call_id": "call_mxlot_echo",
                    "name": tool_name,
                    "arguments": '{"token":"pinned-input"}',
                }
            else:
                item = message({"token": "tool-result"})
            events = [
                {"type": "response.created", "response": {"id": response_id}},
                {"type": "response.output_item.done", "item": item},
                {
                    "type": "response.completed",
                    "response": {
                        "id": response_id,
                        "usage": {
                            "input_tokens": 1,
                            "output_tokens": 1,
                            "total_tokens": 2,
                        },
                    },
                },
            ]
            body = "".join(
                f"data: {json.dumps(event)}\n\n" for event in events
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler) as server:
        worker = Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", requests
        finally:
            server.shutdown()
            worker.join()


@pytest.fixture
def codex_home(responses_server, tmp_path, monkeypatch):
    base_url, _ = responses_server
    monkeypatch.setenv("OPENAI_API_KEY", "mxlot-loopback-test")
    monkeypatch.setenv("OPENAI_BASE_URL", base_url)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    home = tmp_path / "codex"
    home.mkdir()
    (home / "config.toml").write_text(
        f'openai_base_url = "{base_url}"\n[features]\nenable_request_compression = false\n',
        encoding="utf-8",
    )
    return home


@pytest.mark.parametrize(
    ("responses_server", "behavior"),
    [
        ("verify_echo", "allowed"),
        ("unregistered_echo", "denied"),
        ("verify_echo", "cancelled"),
    ],
    indirect=["responses_server"],
)
async def test_codex_isolates_tools_and_interrupts_active_turn(
    responses_server, behavior, tmp_path, monkeypatch, codex_home
):
    _, requests = responses_server
    staging = tmp_path / "staging"
    staging.mkdir()
    local_instruction = "mxlot-test-local-instructions-must-not-reach-the-model"
    (staging / "AGENTS.md").write_text(local_instruction, encoding="utf-8")
    attempt = Attempt(
        run_id=uuid4(),
        request_id=uuid4(),
        attempt_id=uuid4(),
        role="portfolio",
        task_type="portfolio",
        phase="synthesis",
        deadline_at=datetime.now(UTC) + timedelta(seconds=30),
        profile={"model": "gpt-5.4", "scope": "tool_only"},
        input={"token": "pinned-input"},
        guidance="Call the registered tool with the pinned token, then return its result.",
        schema=SCHEMA,
        staging=staging,
    )
    events = []
    calls = []
    tool_entered = asyncio.Event()
    tool_cancelled = asyncio.Event()
    interrupted = asyncio.Event()

    async def report(event, payload):
        events.append((event, payload))

    async def echo(arguments):
        calls.append(arguments)
        tool_entered.set()
        if behavior == "cancelled":
            try:
                await asyncio.Future()
            finally:
                tool_cancelled.set()
        return {"token": "tool-result"}

    interrupt = AsyncTurnHandle.interrupt

    async def observe_interrupt(handle):
        result = await interrupt(handle)
        interrupted.set()
        return result

    monkeypatch.setattr(AsyncTurnHandle, "interrupt", observe_interrupt)
    tools = {"verify_echo": ToolBinding("Echo the pinned token.", SCHEMA, echo)}
    adapter = CodexAdapter(codex_home)
    task = asyncio.create_task(adapter.run(attempt, tools, report))
    if behavior == "cancelled":
        try:
            await asyncio.wait_for(tool_entered.wait(), timeout=15)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=8)
        assert tool_cancelled.is_set()
        assert interrupted.is_set()
    else:
        assert await asyncio.wait_for(task, timeout=20) == {"token": "tool-result"}
        tool_outputs = [
            item["output"]
            for item in requests[1]["input"]
            if item["type"] == "function_call_output"
        ]
        assert len(tool_outputs) == 1
        expected_output = (
            "tool-result" if behavior == "allowed" else "unregistered_echo"
        )
        assert expected_output in json.dumps(tool_outputs[0])

    assert [tool["name"] for tool in requests[0]["tools"]] == ["verify_echo"]
    assert local_instruction not in json.dumps(requests[0])
    assert calls == ([] if behavior == "denied" else [{"token": "pinned-input"}])
    assert events[0][0] == "session_started"
    assert events[0][1]["runtime_version"] == "0.180.0"
    assert set(events[0][1]) == {"session_id", "runtime_version"}


@pytest.mark.parametrize("responses_server", ["portfolio"], indirect=True)
def test_cli_runs_portfolio_through_codex_and_postgres(
    database_url, responses_server, codex_home, tmp_path, monkeypatch
):
    source_project = Path(__file__).resolve().parents[1]
    project = tmp_path / "project"
    for directory in ("config", "skills", "knowledge"):
        shutil.copytree(source_project / directory, project / directory)
    models = project / "apps/ml_models"
    models.mkdir(parents=True)
    marker = "mxlot-model-directory-visible"
    (models / "inference-probe.txt").write_text(marker, encoding="utf-8")
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("MXLOT_DATABASE_URL", database_url)
    monkeypatch.setenv("MXLOT_PROJECT_ROOT", str(project))
    monkeypatch.setenv("MXLOT_WORKSPACE", str(workspace))
    monkeypatch.setenv("MXLOT_CODEX_HOME", str(codex_home))

    def cli(*args):
        completed = subprocess.run(
            [sys.executable, "-m", "mxlot_cli.main", *args],
            timeout=90,
            check=False,
            capture_output=True,
            text=True,
        )
        assert completed.returncode == 0, completed.stderr
        return completed.stdout

    run_id = json.loads(
        cli(
            "submit",
            "portfolio",
            "--input",
            str(source_project / "apps/mxlot_cli/examples/request.json"),
        )
    )["run_id"]
    cli("worker", "--once")
    status = json.loads(cli("status", run_id))
    assert status["status"] == "succeeded", status
    result = json.loads((workspace / status["result_ref"]).read_bytes())
    assert result["kind"] == "recommendation"
    assert result["evidence"] == {
        row["slot"]: row["result_ref"] for row in status["requests"] if row["slot"]
    }
    attempts = [attempt for row in status["requests"] for attempt in row["attempts"]]
    assert {attempt["harness_id"] for attempt in attempts} == {"codex"}
    assert all(attempt["session_id"] for attempt in attempts)
    assert len({attempt["session_id"] for attempt in attempts}) == 4
    for row in status["requests"]:
        expected_scope = "full_access" if row["role"] == "ml" else "tool_only"
        assert all(
            attempt["resolved_profile"]["scope"] == expected_scope
            for attempt in row["attempts"]
        )
    _, requests = responses_server
    assert len(requests) == 8
    assert {request["model"] for request in requests} == {"gpt-6.2-sol"}
    investment_title = (
        (project / "knowledge/investment/investment-philosophy.md")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    for request in requests:
        inputs = request["input"]
        user = next(item for item in reversed(inputs) if item.get("role") == "user")
        payload = json.loads(user["content"][0]["text"])
        body = json.dumps(request, ensure_ascii=False)
        if not any(
            item["type"] in {"function_call_output", "custom_tool_call_output"}
            for item in inputs
        ):
            assert bool(native_shell_tool(request)) == ("fixture" in payload)
        assert ("read_knowledge" in body) == ("sources" not in payload)
        received_knowledge = any(
            item["type"] == "function_call_output"
            and item.get("call_id") == "call_read_knowledge"
            for item in inputs
        )
        assert (investment_title in body) == received_knowledge
    probe_outputs = [
        json.dumps(item)
        for request in requests
        for item in request["input"]
        if item["type"] in {"function_call_output", "custom_tool_call_output"}
        and item.get("call_id") == "call_inference_probe"
    ]
    assert any(marker in output for output in probe_outputs), probe_outputs


@pytest.mark.parametrize("responses_server", ["chart_history"], indirect=True)
async def test_data_request_mounts_skill_and_publishes_parquet(
    store, tmp_path, responses_server, codex_home
):
    request = ChartRequest("CAPITALCOM:XAGUSD", "60", 6)
    source_project = Path(__file__).resolve().parents[1]
    project = tmp_path / "project"
    for directory in ("config", "skills"):
        shutil.copytree(source_project / directory, project / directory)
    workspace = Workspace(project, tmp_path / "workspace")
    start = 1767225600
    rows = [
        {"v": [float(start + hour * 3600), 30, 33, 29, 31, 11]} for hour in range(6)
    ]
    fetched_sizes = []

    async def endpoint(socket):
        commands = [
            json.loads((await socket.recv()).split("~m~", 2)[2]) for _ in range(4)
        ]
        session = commands[1]["p"][0]
        assert json.loads(commands[2]["p"][2][1:])["symbol"] == request.symbol
        interval, size = commands[3]["p"][-2:]
        assert interval == request.interval
        fetched_sizes.append(size)
        prices = {"s": rows[-size:]}
        for method, params in (
            ("timescale_update", [session, {"$prices": prices}]),
            ("series_completed", [session, "$prices"]),
        ):
            packet = json.dumps({"m": method, "p": params})
            await socket.send(f"~m~{len(packet)}~m~{packet}")

    workflow = Workflow(store, workspace, CodexAdapter(codex_home))
    async with serve(endpoint, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        script = project / "skills/tradingview-chart-history/scripts/fetch_candles.py"
        code = script.read_text(encoding="utf-8")
        script.write_text(
            code.replace(
                "wss://data.tradingview.com/socket.io/websocket",
                f"ws://127.0.0.1:{port}",
            ),
            encoding="utf-8",
        )
        run_id = await workflow.submit_data(request)
        await workflow.worker(once=True)
        rows[-1]["v"][4] = 32
        rows.append({"v": [start + 6 * 3600, 31, 34, 30, 33]})
        resumed_id = await workflow.submit_data(request)
        await workflow.worker(once=True)
        rows[:] = [
            {"v": [start + hour * 3600, 30, 33, 29, 31, 11]} for hour in range(30, 36)
        ]
        disjoint_id = await workflow.submit_data(request)
        await workflow.worker(once=True)

    assert fetched_sizes == [6, 3, 3, 6]
    status = await workflow.status(run_id)
    assert status["status"] == "succeeded", status
    _, requests = responses_server
    assert "name: tradingview-chart-history" in json.dumps(requests[0])
    attempt = status["requests"][0]["attempts"][0]
    assert attempt["session_id"]
    assert [
        event["details"]
        for event in attempt["events"]
        if event["event_type"] == "tool_completed"
    ] == [{"tool": "fetch_chart_history"}]
    result_path = workspace.root / status["requests"][0]["result_ref"]
    result = json.loads(result_path.read_text(encoding="utf-8"))
    parquet_ref = result["parquet"]["ref"]
    digest = result["parquet"]["digest"]
    assert Path(parquet_ref).parent.parent.as_posix() == "shared/data/chart-history/60"
    assert Path(parquet_ref).name == f"{digest}.parquet"
    table = parquet.read_table(workspace.root / parquet_ref)
    assert result["symbol"] == request.symbol
    assert str(table.schema.field("open_time").type) == "timestamp[ms, tz=UTC]"
    assert table.column("open_time").to_pylist()[0] == datetime(2026, 1, 1, tzinfo=UTC)
    assert table.column("close").to_pylist() == [31] * 6

    resumed = await workflow.status(resumed_id)
    assert resumed["status"] == "succeeded", resumed
    result = json.loads((workspace.root / resumed["result_ref"]).read_text())
    assert result["requested_count"] == result["returned_count"] == 6
    assert result["fetched_count"] == result["reused_count"] == 3
    table = parquet.read_table(workspace.root / result["parquet"]["ref"])
    assert table.column("open_time").to_pylist() == [
        datetime(2026, 1, 1, hour, tzinfo=UTC) for hour in range(1, 7)
    ]
    assert table.column("close").to_pylist() == [31, 31, 31, 31, 32, 33]
    assert table.column("volume").to_pylist() == [11, 11, 11, 11, 11, None]

    disjoint = await workflow.status(disjoint_id)
    assert disjoint["status"] == "succeeded", disjoint
    result = json.loads((workspace.root / disjoint["result_ref"]).read_text())
    assert result["fetched_count"] == 9
    assert result["reused_count"] == 0
    table = parquet.read_table(workspace.root / result["parquet"]["ref"])
    assert table.column("open_time").to_pylist() == [
        datetime(2026, 1, 2, hour, tzinfo=UTC) for hour in range(6, 12)
    ]
