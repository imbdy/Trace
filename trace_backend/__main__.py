"""Expose the server and offline history commands via ``python -m trace_backend``."""

from .standalone import main

if __name__ == "__main__":
    main()
