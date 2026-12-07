"""Packaged Trace backend entrypoint used by the Electron installer."""

from __future__ import annotations

import argparse
import dataclasses

from trace_backend.config import TraceConfig, TraceConfigError
from trace_backend.server import run_server


def main() -> None:
    parser = argparse.ArgumentParser(prog="trace-backend")
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()
    try:
        config = TraceConfig.from_env()
        if args.port is not None:
            config = dataclasses.replace(config, bind_port=args.port)
        run_server(config)
    except TraceConfigError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
