import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from uuid import UUID

from mxlot_core.adapters.codex import CodexAdapter
from mxlot_core.chart_history import ChartRequest
from mxlot_core.store import Store
from mxlot_core.workflow import Workflow
from mxlot_core.workspace import PortfolioInput, Workspace, object_json
from sqlalchemy.exc import SQLAlchemyError


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="mxlot")
    root.add_argument(
        "--project-root",
        type=Path,
        default=Path(os.environ.get("MXLOT_PROJECT_ROOT", ".")),
    )
    root.add_argument(
        "--workspace", type=Path, default=os.environ.get("MXLOT_WORKSPACE")
    )
    root.add_argument("--database-url", default=os.environ.get("MXLOT_DATABASE_URL"))
    commands = root.add_subparsers(dest="command", required=True)
    submit = commands.add_parser("submit", help="Enqueue a Portfolio or Data run.")
    submit.add_argument("role", choices=["portfolio", "data"])
    submit.add_argument("--input", required=True, type=Path)
    worker = commands.add_parser("worker", help="Process ready requests.")
    worker.add_argument(
        "--once", action="store_true", help="Drain ready requests and exit."
    )
    for command, help_text in (
        ("status", "Inspect a run."),
        ("cancel", "Cancel an active run."),
    ):
        commands.add_parser(command, help=help_text).add_argument("run_id", type=UUID)
    return root


async def dispatch(args: argparse.Namespace) -> int:
    request = None
    if args.command == "submit":
        payload = await asyncio.to_thread(object_json, args.input)
        request = (
            ChartRequest.parse(payload)
            if args.role == "data"
            else PortfolioInput.parse(payload)
        )
    store = Store(args.database_url)
    workspace = Workspace(
        args.project_root, args.workspace or args.project_root / "workspace"
    )
    codex_home = os.environ.get("MXLOT_CODEX_HOME")
    workflow = Workflow(
        store, workspace, CodexAdapter(Path(codex_home) if codex_home else None)
    )
    try:
        await store.migrate()
        if args.command == "submit":
            run_id = (
                await workflow.submit_data(request)
                if isinstance(request, ChartRequest)
                else await workflow.submit(request)
            )
            result = {"run_id": run_id}
        elif args.command == "worker":
            await workflow.worker(once=args.once)
            return 0
        elif args.command == "status":
            result = await workflow.status(args.run_id)
            if result is None:
                raise ValueError("Run not found.")
        else:
            cancelled = await workflow.cancel(args.run_id)
            result = {"run_id": args.run_id, "cancelled": cancelled}
            if not cancelled:
                print(json.dumps(result, default=str))
                return 1
        print(json.dumps(result, default=str))
        return 0
    finally:
        await store.close()


def main(argv: list[str] | None = None) -> int:
    command = parser()
    args = command.parse_args(argv)
    if not args.database_url:
        command.error("set MXLOT_DATABASE_URL or pass --database-url")
    try:
        loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
        return asyncio.run(dispatch(args), loop_factory=loop_factory)
    except (OSError, ValueError) as exc:
        print(f"mxlot: {exc}", file=sys.stderr)
        return 1
    except SQLAlchemyError:
        print("mxlot: database operation failed", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
