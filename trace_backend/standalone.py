"""Entry point for the Trace backend and offline history commands."""

from __future__ import annotations

import argparse
import dataclasses
import json
import re

from trace_backend.config import TraceConfig, TraceConfigError
from trace_backend.history import HistoryJournal, default_history_dir


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="trace-backend")
    parser.add_argument("--port", type=int, help="port for the backend server")
    commands = parser.add_subparsers(dest="command")
    history_parser = commands.add_parser("history", help="read saved investigations as JSON")
    history_commands = history_parser.add_subparsers(dest="history_command", required=True)
    list_parser = history_commands.add_parser("list", help="list newest saved investigations")
    list_parser.add_argument("--query", default="",
                             help="search summaries, request previews, and project paths")
    list_parser.add_argument("--limit", type=int, default=50,
                             help="maximum matches (default: 50)")
    show_parser = history_commands.add_parser("show", help="retrieve a full saved investigation")
    show_parser.add_argument("investigation_id", help="ID from history list")
    args = parser.parse_args(argv)

    try:
        config = TraceConfig.from_env()
        if args.command == "history":
            _read_history(history_parser, config, args)
            return

        from trace_backend.server import run_server

        if args.port is not None:
            config = dataclasses.replace(config, bind_port=args.port)
        run_server(config)
    except TraceConfigError as exc:
        parser.error(str(exc))


def _read_history(parser: argparse.ArgumentParser, config: TraceConfig,
                  args: argparse.Namespace) -> None:
    if not config.history_enabled:
        parser.error("Investigation history is disabled (TRACE_HISTORY).")
    journal = HistoryJournal(config.history_dir or default_history_dir(),
                             create_directory=False)
    if args.history_command == "list":
        if args.limit < 1:
            parser.error("--limit must be a positive integer")
        entries = journal.list(limit=None, query=args.query)
        print(json.dumps(entries[:args.limit], indent=2))
        return

    inv_id = args.investigation_id
    if not re.fullmatch(r"inv-[A-Za-z0-9_-]+", inv_id):
        parser.error("Invalid investigation ID. Use an ID from history list.")
    entry = journal.get(inv_id)
    if entry is None:
        parser.exit(1, f"Investigation {inv_id} is missing or unreadable.\n")
    print(json.dumps(entry, indent=2))


if __name__ == "__main__":
    main()
