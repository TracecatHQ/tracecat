"""Module entrypoint for ``python -m tracecat.db.event_queue``."""

from tracecat.db.event_queue.migrate import main

if __name__ == "__main__":
    raise SystemExit(main())
