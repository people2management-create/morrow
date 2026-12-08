from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pid-file")
    parser.add_argument("--stderr-text")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()

    if args.stderr_text:
        print(args.stderr_text, file=sys.stderr, flush=True)
    if args.pid_file:
        Path(args.pid_file).write_text(str(os.getpid()), encoding="utf-8")

    server = FastMCP(
        name="synthetic-mcp-stub",
        host="127.0.0.1",
        port=args.port or 8765,
        log_level="ERROR",
        stateless_http=True,
    )

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def echo(text: str) -> str:
        return text

    @server.tool()
    async def slow() -> str:
        await asyncio.sleep(3600)
        return "too late"

    @server.tool()
    def fail() -> str:
        raise RuntimeError("synthetic tool failure")

    server.run(transport=args.transport)


if __name__ == "__main__":
    main()
