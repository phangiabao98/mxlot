# /// script
# requires-python = ">=3.12"
# dependencies = ["websockets==15.0.1"]
# ///

import argparse
import asyncio
import json
import math
import os
import re
import sys
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import uuid4

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

TRADINGVIEW_ENDPOINT = "wss://data.tradingview.com/socket.io/websocket"
TRADINGVIEW_ORIGIN = "https://www.tradingview.com"
SERIES = "$prices"
FRAME_HEADER = re.compile(r"~m~([0-9]{1,8})~m~")


class ProtocolError(Exception):
    pass


@dataclass(frozen=True)
class Candle:
    open_time: int
    open: int | float
    high: int | float
    low: int | float
    close: int | float
    volume: int | float | None


def frame(payload: str) -> str:
    # The chart protocol counts UTF-16 code units, as JavaScript does.
    size = len(payload.encode("utf-16-le")) // 2
    return f"~m~{size}~m~{payload}"


def command(method: str, *params: object) -> str:
    return frame(json.dumps({"m": method, "p": params}, separators=(",", ":")))


def unpack(message: str | bytes) -> Iterator[str]:
    if isinstance(message, bytes):
        message = message.decode("utf-8")
    cursor = 0
    while cursor < len(message):
        header = FRAME_HEADER.match(message, cursor)
        if header is None:
            raise ProtocolError("invalid chart frame header")
        start = end = header.end()
        remaining = int(header[1])
        while remaining > 0 and end < len(message):
            remaining -= 1 + (ord(message[end]) > 0xFFFF)
            end += 1
        if remaining != 0:
            raise ProtocolError("invalid chart frame length")
        yield message[start:end]
        cursor = end


def is_number(value: object) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def candle_from_row(row: object) -> Candle:
    values = row.get("v") if isinstance(row, dict) else None
    if not isinstance(values, list) or len(values) < 5:
        raise ProtocolError("invalid candle row")
    opened, open_price, high, low, close = values[:5]
    volume = values[5] if len(values) > 5 else None
    # TradingView sends Unix seconds as floats, even when they are whole seconds.
    if not is_number(opened) or (type(opened) is float and not opened.is_integer()):
        raise ProtocolError("candle open time must be whole Unix seconds")
    if not all(is_number(price) for price in values[1:5]):
        raise ProtocolError("invalid candle price")
    if low > min(open_price, close) or high < max(open_price, close):
        raise ProtocolError("candle prices fall outside the low/high range")
    if volume is not None and (not is_number(volume) or volume < 0):
        raise ProtocolError("invalid candle volume")
    return Candle(int(opened), open_price, high, low, close, volume)


def read_updates(data: object, candles: dict[int, Candle]) -> None:
    if not isinstance(data, dict):
        raise ProtocolError("invalid chart update")
    if SERIES not in data:
        return
    prices = data[SERIES]
    if not isinstance(prices, dict):
        raise ProtocolError("invalid price series update")
    rows = prices.get("s", [])
    if not isinstance(rows, list):
        raise ProtocolError("invalid candle batch")
    for row in rows:
        candle = candle_from_row(row)
        candles[candle.open_time] = candle


async def fetch(args: argparse.Namespace) -> list[Candle]:
    session = f"cs_{uuid4().hex[:12]}"
    symbol = "=" + json.dumps({"symbol": args.symbol, "adjustment": "splits"})
    bar_range = args.count if args.to is None else ["bar_count", args.to, args.count]
    candles: dict[int, Candle] = {}

    async with (
        asyncio.timeout(args.timeout),
        connect(args.endpoint, origin=args.origin) as socket,
    ):
        await socket.send(command("set_auth_token", "unauthorized_user_token"))
        await socket.send(command("chart_create_session", session))
        await socket.send(command("resolve_symbol", session, "ser_1", symbol))
        await socket.send(
            command(
                "create_series",
                session,
                SERIES,
                "s1",
                "ser_1",
                args.interval,
                bar_range,
            )
        )
        async for message in socket:
            completed = False
            for payload in unpack(message):
                if payload.startswith("~h~"):
                    await socket.send(frame(payload))
                    continue
                packet = json.loads(payload)
                if not isinstance(packet, dict):
                    raise ProtocolError("invalid chart packet")
                method = packet.get("m")
                if method is None:  # Server greeting.
                    continue
                params = packet.get("p")
                if not isinstance(params, list):
                    raise ProtocolError("invalid chart packet parameters")
                if method in ("protocol_error", "critical_error"):
                    raise ProtocolError(f"server returned {method}")
                if not params or params[0] != session:
                    continue
                if method in ("symbol_error", "series_error"):
                    raise ProtocolError(f"server returned {method} for {args.symbol}")
                if method in ("timescale_update", "du"):
                    if len(params) < 2:
                        raise ProtocolError("chart update has no series data")
                    read_updates(params[1], candles)
                if method == "series_completed" and params[1:2] == [SERIES]:
                    completed = True
            if completed:
                if not candles:
                    raise ProtocolError(
                        "server completed the series without returning any candles"
                    )
                return sorted(candles.values(), key=lambda candle: candle.open_time)
    raise ProtocolError("connection closed before the series completed")


def utc_timestamp(value: str) -> int:
    try:
        timestamp = datetime.fromisoformat(value)
        if timestamp.utcoffset() is not None and timestamp.microsecond == 0:
            return int(timestamp.timestamp())
    except (ValueError, OverflowError, OSError):
        pass
    raise argparse.ArgumentTypeError(
        "use an ISO 8601 timestamp with an offset and whole seconds"
    )


def endpoint_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme in ("ws", "wss")
            and parsed.hostname
            and parsed.username is None
        ):
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("use a ws:// or wss:// URL without user info")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read one OHLCV series from a chart WebSocket."
    )
    parser.add_argument(
        "--endpoint",
        default=TRADINGVIEW_ENDPOINT,
        type=endpoint_url,
        help="Override the built-in TradingView WebSocket URL",
    )
    parser.add_argument(
        "--origin",
        default=os.getenv("MXLOT_CHART_ORIGIN") or None,
        help="Origin header (defaults to MXLOT_CHART_ORIGIN or the TradingView origin for its endpoint)",
    )
    parser.add_argument(
        "--symbol", required=True, help="Provider symbol including venue prefix"
    )
    parser.add_argument(
        "--interval", required=True, help="Chart resolution, for example 60 or 1D"
    )
    parser.add_argument(
        "--count", required=True, type=int, help="Number of bars to request"
    )
    parser.add_argument(
        "--to", type=utc_timestamp, help="Optional server-side history anchor"
    )
    parser.add_argument(
        "--timeout", type=float, default=15, help="Total timeout in seconds"
    )
    args = parser.parse_args()
    if args.origin is None and args.endpoint == TRADINGVIEW_ENDPOINT:
        args.origin = TRADINGVIEW_ORIGIN
    if (
        not all(part.strip() for part in args.symbol.split(":", 1))
        or ":" not in args.symbol
    ):
        parser.error("--symbol must include a venue prefix, for example TEST:CLZ26")
    if not args.interval.strip() or args.count < 1:
        parser.error("--interval must not be empty and --count must be positive")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be positive and finite")

    try:
        candles = asyncio.run(fetch(args))
    except TimeoutError:
        print("Chart history request timed out", file=sys.stderr)
        return 1
    except ProtocolError as exc:
        print(f"Chart history request failed: {exc}", file=sys.stderr)
        return 1
    except (WebSocketException, OSError, ValueError) as exc:
        print(f"Chart history request failed: {type(exc).__name__}", file=sys.stderr)
        return 1

    print(
        json.dumps(
            {
                "source": "tradingview-chart-protocol",
                "symbol": args.symbol,
                "interval": args.interval,
                "history_anchor": args.to,
                "retrieved_at": datetime.now(UTC).isoformat(),
                "requested_count": args.count,
                "returned_count": len(candles),
                "candles": [asdict(candle) for candle in candles],
            },
            allow_nan=False,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
