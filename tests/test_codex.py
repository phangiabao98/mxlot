import asyncio
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import uuid4

import pytest
from mxlot_core.adapters import CodexAdapter
from mxlot_core.models import Attempt, ToolBinding
from openai_codex import AsyncTurnHandle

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
    project = Path(__file__).resolve().parents[1]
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
            str(project / "apps/mxlot_cli/examples/request.json"),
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
    _, requests = responses_server
    assert len(requests) == 6
    assert {request["model"] for request in requests} == {"gpt-6.2-sol"}
    for request in requests[3:]:
        assert not request.get("tools")
        assert not any(item["type"] == "additional_tools" for item in request["input"])
