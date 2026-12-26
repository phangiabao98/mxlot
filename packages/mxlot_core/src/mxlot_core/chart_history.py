import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise
from pathlib import Path

import pyarrow as pa
from pyarrow import parquet

from .models import AttemptFailure, Payload

DATA_RESULT = {
    "type": "object",
    "properties": {"kind": {"const": "chart_history"}},
    "required": ["kind"],
    "additionalProperties": False,
}

BAR_SCHEMA = pa.schema(
    [
        pa.field("open_time", pa.timestamp("s", tz="UTC"), nullable=False),
        *(
            pa.field(name, pa.float64(), nullable=False)
            for name in ("open", "high", "low", "close")
        ),
        pa.field("volume", pa.float64()),
    ]
)
TIME_INTERVAL = re.compile(r"[1-9][0-9]{0,7}[SDWM]?")
BAR_METADATA = b"mxlot.chart_history"


@dataclass(frozen=True)
class ChartRequest:
    symbol: str
    interval: str
    count: int

    @classmethod
    def parse(cls, value: Payload) -> "ChartRequest":
        if not isinstance(value, dict) or set(value) != {"symbol", "interval", "count"}:
            raise ValueError("Expected symbol, interval and count.")
        symbol, interval, count = (
            value[key] for key in ("symbol", "interval", "count")
        )
        if (
            not isinstance(symbol, str)
            or ":" not in symbol
            or not all(symbol.split(":", 1))
        ):
            raise ValueError(
                "Expected a venue-qualified symbol, for example CAPITALCOM:XAGUSD."
            )
        if not isinstance(interval, str) or not interval.strip():
            raise ValueError("Expected a chart resolution, for example 60 or 1D.")
        if type(count) is not int or count <= 0:
            raise ValueError("Expected a positive integer count.")
        return cls(symbol, interval, count)


@dataclass(frozen=True)
class ChartExport:
    metadata: Payload
    folder: Path


async def fetch_parquet(
    script: Path, request: ChartRequest, target: Path, shared: Path
) -> ChartExport:
    origin = os.getenv("MXLOT_CHART_ORIGIN") or None
    interval = request.interval
    if interval in {"D", "W", "M"}:
        interval = f"1{interval}"
    time_based = TIME_INTERVAL.fullmatch(interval) is not None
    if not time_based and not re.fullmatch(r"[1-9][0-9]{0,7}[TR]", interval):
        interval = "other-" + hashlib.sha256(interval.encode()).hexdigest()
    series_key = hashlib.sha256(
        json.dumps([request.symbol, "tradingview-chart-protocol", origin]).encode()
    ).hexdigest()
    folder = shared / interval / series_key

    cached = None
    if time_based and request.count > 3:
        cached = await asyncio.to_thread(_read_cached, folder, request.count)

    size = 3 if cached is not None else request.count
    fetched_count = 0
    reused_count = 0
    while True:
        data, fresh = await _fetch(script, request, size)
        fetched_count += fresh.num_rows
        table = fresh
        if size == request.count:
            break
        if fresh.num_rows >= size:
            assert cached is not None
            merged = _reuse_prefix(cached, fresh, request.count)
            if merged is not None:
                table = merged
                reused_count = max(0, table.num_rows - fresh.num_rows)
                break
        size = request.count if fresh.num_rows < size else min(request.count, size * 2)

    table = table.slice(max(0, table.num_rows - request.count))
    data.update(
        requested_count=request.count,
        returned_count=table.num_rows,
        fetched_count=fetched_count,
        reused_count=reused_count,
    )
    table = table.replace_schema_metadata(
        {BAR_METADATA: json.dumps(data, allow_nan=False)}
    )
    try:
        await asyncio.to_thread(parquet.write_table, table, target)
    except (OSError, pa.ArrowException) as exc:
        raise AttemptFailure("workspace_unavailable", retryable=True) from exc
    return ChartExport(data, folder)


def _bar_times(table: pa.Table) -> list[datetime]:
    times = table["open_time"].to_pylist()
    if not times or None in times or any(a >= b for a, b in pairwise(times)):
        raise ValueError("Expected unique ascending bar times.")
    return times


def _read_cached(folder: Path, count: int) -> pa.Table | None:
    try:
        candidates = sorted(
            folder.glob("*.parquet"),
            key=lambda path: path.stat().st_mtime_ns,
            reverse=True,
        )
    except OSError:
        return None
    for path in candidates:
        try:
            with parquet.ParquetFile(path) as file:
                if file.metadata.num_rows < count:
                    continue
                table = file.read().cast(BAR_SCHEMA)
            _bar_times(table)
            return table.slice(table.num_rows - count)
        except (OSError, ValueError, pa.ArrowException):
            continue
    return None


def _reuse_prefix(cached: pa.Table, fresh: pa.Table, count: int) -> pa.Table | None:
    cached_times = _bar_times(cached)
    fresh_times = _bar_times(fresh)
    if fresh_times[-1] < cached_times[-1] or fresh_times[0] not in cached_times:
        return None
    prefix = cached_times.index(fresh_times[0])
    if prefix + fresh.num_rows < count:
        return None
    return pa.concat_tables([cached.slice(0, prefix), fresh]).slice(
        prefix + fresh.num_rows - count
    )


async def _fetch(
    script: Path, request: ChartRequest, size: int
) -> tuple[Payload, pa.Table]:
    args = [
        "--symbol",
        request.symbol,
        "--interval",
        request.interval,
        "--count",
        str(size),
    ]
    try:
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, str(script), *args],
            capture_output=True,
            timeout=20,
        )
    except subprocess.TimeoutExpired as exc:
        raise AttemptFailure("chart_fetch_timed_out") from exc
    except OSError as exc:
        raise AttemptFailure("chart_script_unavailable") from exc
    if result.returncode != 0:
        raise AttemptFailure("chart_fetch_failed")

    try:
        data = json.loads(result.stdout)
        rows = data.pop("candles")
        if (
            data["symbol"] != request.symbol
            or data["interval"] != request.interval
            or data["requested_count"] != size
            or data["returned_count"] != len(rows)
            or not rows
        ):
            raise ValueError(
                "Chart script returned data for a different or empty request."
            )
        table = pa.Table.from_pylist(rows, schema=BAR_SCHEMA)
        _bar_times(table)
    except (KeyError, TypeError, ValueError, pa.ArrowException) as exc:
        raise AttemptFailure("chart_payload_invalid") from exc
    return data, table
