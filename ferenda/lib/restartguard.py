#!/usr/bin/python3 -I
"""Exclude restarts and writers through one persistent, host-local lock file.

The operator provisions admission.lock once, on a local filesystem, and bind
mounts its directory into the application container. Never unlink or replace
the file: the open inode is the shared boundary. An incomplete restart leaves
the file nonempty, so losing the coordinator does not admit a new writer.

This module uses only the standard library. The operator installs a reviewed,
root-owned copy as a standalone host helper; root never imports the checkout.
"""

import fcntl
import multiprocessing.util
import os
import stat
import subprocess
import sys
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import BinaryIO

PENDING = b"restart pending\n"
_WORKER = None


class Held(RuntimeError):
    """An active writer, restart, or unresolved restart blocks admission."""


def _open(directory: Path, *, exclusive: bool) -> BinaryIO:
    fd = os.open(directory / "admission.lock", os.O_RDWR | os.O_NOFOLLOW)
    handle = os.fdopen(fd, "r+b")
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_mode & 0o002):
            raise ValueError("Unsafe restart admission file")
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
                        | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Held("A writer or restart holds the admission lock") from exc
        if handle.read(1):
            raise Held("An unresolved restart blocks writers; ask the operator")
        return handle
    except BaseException:
        # Release resources on every failed acquisition, then propagate unchanged.
        handle.close()
        raise


class Writer:
    """A durable registration outlives a writer killed with live descendants."""

    def __init__(self, handle, registry, token):
        self.handle = handle
        self.registry = registry
        self.token = token

    @property
    def closed(self):
        return self.handle.closed

    def fileno(self):
        return self.handle.fileno()

    def close(self):
        if self.closed:
            return
        try:
            os.rmdir(self.token, dir_fd=self.registry)
        finally:
            self.abandon()

    def abandon(self):
        if not self.closed:
            os.close(self.registry)
            self.handle.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *_exc):
        if exc_type is None:
            self.close()
        else:
            self.abandon()


def writer(directory: Path) -> Writer:
    """Admit a writer; an interrupted writer leaves a persistent registration."""
    handle = _open(directory, exclusive=False)
    registry = None
    try:
        registry = os.open(directory / "writers", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        token = uuid.uuid4().hex
        os.mkdir(token, mode=0o700, dir_fd=registry)
        return Writer(handle, registry, token)
    except BaseException:
        if registry is not None:
            os.close(registry)
        handle.close()
        raise


def configured_writer():
    """Development can omit the host control mount; configured mounts are mandatory."""
    control = os.environ.get("FERENDA_CONTROL_DIR")
    return writer(Path(control)) if control is not None else None


@contextmanager
def writing():
    """Keep a durable marker if an external writer's completion is uncertain."""
    with configured_writer() or nullcontext() as admission:
        yield admission


def run(*args, **kwargs):
    """Like subprocess.run, retaining admission after an interrupted disk writer.

    A writer that exits by itself has stopped writing, also with a nonzero
    status: a failed OCR or a facsimile of a broken PDF is routine and must not
    block restarts. A timeout kills only the direct child, so it stays registered.
    """
    with configured_writer() or nullcontext() as admission:
        try:
            return subprocess.run(*args, **kwargs)
        except subprocess.CalledProcessError:
            if admission is not None:
                admission.close()
            raise


def protect_worker():
    """Register a writing pool worker, including forkserver and spawn children."""
    global _WORKER
    if _WORKER is not None and _WORKER[0] == os.getpid():
        return
    admission = configured_writer()
    if admission is not None:
        _WORKER = (os.getpid(), admission)
        # multiprocessing exits with os._exit, which does not run atexit.
        # A negative priority runs after multiprocessing's child joins.
        multiprocessing.util.Finalize(None, admission.close, exitpriority=-100)


def maintenance(directory: Path) -> BinaryIO:
    """Exclude writers and persist a barrier before any restart is requested."""
    handle = _open(directory, exclusive=True)
    try:
        registry = os.open(directory / "writers", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if os.listdir(registry):
                raise Held("An interrupted writer blocks restart; ask the operator")
        finally:
            os.close(registry)
        handle.seek(0)
        handle.write(PENDING)
        handle.flush()
        os.fsync(handle.fileno())
        return handle
    except BaseException:
        handle.close()
        raise


def finish(handle: BinaryIO) -> None:
    """Clear the barrier only after the caller confirms the restart completed."""
    handle.seek(0)
    handle.truncate()
    handle.flush()
    os.fsync(handle.fileno())


def main() -> int:
    """Hold maintenance for a fixed caller through a private stdin/stdout pipe."""
    if len(sys.argv) != 3 or sys.argv[1] != "maintenance":
        return 2
    with maintenance(Path(sys.argv[2])) as handle:
        print("locked", flush=True)
        if sys.stdin.readline() != "release\n":
            raise Held("Restart completion is unknown; admission remains blocked")
        finish(handle)
        print("released", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
