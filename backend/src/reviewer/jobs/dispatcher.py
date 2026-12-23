"""Long-running process: feeds the queue, recovers stuck runs and deletes old data.

Safe to run more than once; rows are locked with SKIP LOCKED.
"""

import signal
import threading
import time
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from reviewer.config import get_settings
from reviewer.jobs.celery_app import publish_to_queue
from reviewer.jobs.outbox import dispatch_once
from reviewer.jobs.retention import purge_once
from reviewer.jobs.runs import recover
from reviewer.observability import configure_logging, get_logger

HEARTBEAT = Path("/tmp/dispatcher-heartbeat")  # noqa: S108 - read by the container health check


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    log = get_logger(__name__)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    log.info("dispatcher_started")
    next_recovery = next_purge = 0.0
    while not stop.is_set():
        try:
            while dispatch_once(publish_to_queue) and not stop.is_set():
                pass
            if time.monotonic() >= next_recovery:
                recover(settings)
                next_recovery = time.monotonic() + settings.recovery_interval_seconds
            if time.monotonic() >= next_purge and not any(purge_once(settings).values()):
                # One batch per round, so a large backlog never holds up the queue.
                next_purge = time.monotonic() + settings.purge_interval_seconds
            HEARTBEAT.touch()
        except SQLAlchemyError as exc:
            log.error("dispatcher_database_error", error=type(exc).__name__)
        stop.wait(settings.dispatch_interval_seconds)
    log.info("dispatcher_stopped")


if __name__ == "__main__":
    main()
