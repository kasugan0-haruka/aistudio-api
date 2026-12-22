"""Bounded, path-scoped WAL writer. Preparation runs before BEGIN IMMEDIATE."""

from __future__ import annotations

import atexit
import queue
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from aistudio_api.config import get_effective_data_dir
from aistudio_api.infrastructure.utils.logger import get_logger

from ..store import distribution_store as db

Write = Callable[[sqlite3.Connection], int]
Prepare = Callable[[sqlite3.Connection], Write]
logger = get_logger("evidence.archive")
_lock = threading.Lock()
MAX_PENDING = 64 * 1024 * 1024
write_gen = 0


class _Writer:
    def __init__(self, path: Path, folder: Path):
        self.target = path, folder
        self.jobs: queue.Queue[tuple[Prepare, int] | None] = queue.Queue(256)
        self.progress = threading.Condition()
        self.sent = self.done = self.pending_bytes = 0
        self.thread = threading.Thread(
            target=self.run, daemon=True, name="evidence-wal"
        )
        self.thread.start()

    def run(self) -> None:
        global write_gen
        with closing(sqlite3.connect(self.target[0])) as c:
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA busy_timeout=5000")
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            while (item := self.jobs.get()) is not None:
                job, size = item
                try:
                    write = job(c)
                    with c:
                        c.execute("BEGIN IMMEDIATE")
                        sid = write(c)
                    del write
                    write_gen += 1
                    if sid:
                        from .retention import maintain

                        maintain(c, sid)
                        write_gen += 1
                except Exception:
                    logger.exception("证据归档失败")
                finally:
                    del item, job
                    with self.progress:
                        self.pending_bytes -= size
                        self.done += 1
                        self.progress.notify_all()

    def stop(self) -> None:
        if self.thread.is_alive():
            self.jobs.put(None)
            self.thread.join()


_writer: _Writer | None = None


def reset() -> None:
    global _writer, write_gen
    with _lock:
        old, _writer = _writer, None
    if old:
        old.stop()
    write_gen += 1
    from .portal import clear_pending

    clear_pending()


def submit(job: Prepare, size: int = 0) -> bool:
    global _writer
    target = db.db_path(), get_effective_data_dir()
    if not db.initialized(target[0]):
        with db.connect():
            pass
    with _lock:
        old = _writer if _writer and _writer.target != target else None
        if old or not _writer or not _writer.thread.is_alive():
            _writer = _Writer(*target)
        worker = _writer
        with worker.progress:
            try:
                if worker.pending_bytes + size > MAX_PENDING:
                    raise queue.Full
                worker.jobs.put_nowait((job, size))
                worker.sent += 1
                worker.pending_bytes += size
                accepted = True
            except queue.Full:
                logger.warning("证据归档队列已满，丢弃本次观测")
                accepted = False
    if old:
        old.stop()
    return accepted


def flush(timeout: float = 3.0) -> bool:
    """Wait for work submitted at entry, including jobs already taken off the queue."""
    end = time.monotonic() + timeout
    with _lock:
        worker = _writer
    if not worker:
        return True
    with worker.progress:
        ticket = worker.sent
        return worker.progress.wait_for(
            lambda: worker.done >= ticket, max(0, end - time.monotonic())
        )


atexit.register(reset)
