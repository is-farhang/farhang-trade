"""Crash-safe JSON helpers shared by every persistent agent component."""

from __future__ import annotations

import copy
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import fcntl


class JsonReadError(RuntimeError):
    """Raised instead of silently replacing unreadable persistent state."""


def load_json(path: str | Path, default: Any) -> Any:
    target = Path(path)
    try:
        with target.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return copy.deepcopy(default)
    except (json.JSONDecodeError, OSError) as exc:
        raise JsonReadError(f"Cannot safely read {target}: {exc}") from exc


def atomic_write_json(path: str | Path, data: Any) -> None:
    """Write valid JSON, fsync it, then atomically replace the destination."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        try:
            directory_fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        finally:
            raise


@contextmanager
def exclusive_file_lock(path: str | Path, *, blocking: bool = True) -> Iterator[Any]:
    """Hold a process-level exclusive lock for the lifetime of the context."""

    lock_path = Path(path)
    handle = lock_path.open("a+", encoding="utf-8")
    flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
    try:
        fcntl.flock(handle.fileno(), flags)
        yield handle
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
