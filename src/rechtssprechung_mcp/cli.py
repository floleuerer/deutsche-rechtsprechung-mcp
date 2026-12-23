"""CLI entrypoint for serving the Rechtsprechung MCP server."""

from __future__ import annotations

import argparse
import logging
import sys

from rechtssprechung_mcp.config import Settings


def serve_main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="rechtssprechung-mcp",
        description="Run the German court decisions (Rechtsprechung) MCP server.",
    )
    parser.add_argument(
        "--transport",
        choices=["streamable-http", "stdio"],
        default=None,
        help="MCP transport mode (default: streamable-http).",
    )
    parser.add_argument("--host", default=None, help="Bind host for HTTP transport (default: 0.0.0.0).")
    parser.add_argument("--port", type=int, default=None, help="Bind port for HTTP transport (default: 8002).")
    parser.add_argument("--path", default=None, help="HTTP endpoint path (default: /mcp).")
    parser.add_argument(
        "--stateless",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Run Streamable HTTP in stateless mode (default: True; pass --no-stateless or --stateful for sessions).",
    )
    parser.add_argument(
        "--stateful",
        action="store_true",
        help="Alias for --no-stateless (enable in-memory MCP session tracking).",
    )
    parser.add_argument("--opensearch-host", default=None, help="OpenSearch host (default: localhost).")
    parser.add_argument("--opensearch-port", type=int, default=None, help="OpenSearch port (default: 9200).")

    args = parser.parse_args(argv)
    overrides: dict[str, object] = {}
    if args.transport is not None:
        overrides["transport"] = args.transport
    if args.host is not None:
        overrides["host"] = args.host
    if args.port is not None:
        overrides["port"] = args.port
    if args.path is not None:
        overrides["mcp_path"] = args.path
    if args.stateful:
        overrides["mcp_stateless"] = False
    elif args.stateless is not None:
        overrides["mcp_stateless"] = args.stateless
    if args.opensearch_host is not None:
        overrides["opensearch_host"] = args.opensearch_host
    if args.opensearch_port is not None:
        overrides["opensearch_port"] = args.opensearch_port

    cfg = Settings(**overrides)

    # For stdio transport, never log to stdout (MCP protocol uses stdout)
    logging.basicConfig(
        level=logging.DEBUG if cfg.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    from rechtssprechung_mcp.server import run_server

    run_server(cfg)
