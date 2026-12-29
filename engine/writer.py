"""Cross-platform blocking positioned I/O dispatched from asyncio threads."""
from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path

from .events import DownloadError


class PositionedWriter:
    """Unbuffered R/W file; synchronized seek+write is portable to Windows."""

    def __init__(self, path: str, size: int | None, *, resume: bool = False) -> None:
        self.path = Path(path)
        self.size = size
        self.resume = resume
        self._file = None
        self._lock = threading.Lock()
        self._closed = False

    def _open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.resume and not self.path.is_file():
            raise DownloadError("missing_part", "Resume requires existing .part file")
        mode = "r+b" if self.resume else "w+b"
        self._file = open(self.path, mode, buffering=0)
        if self.size is not None:
            if self.resume and self.path.stat().st_size != self.size:
                self._file.close()
                self._file = None
                raise DownloadError("part_size_mismatch", "Unexpected part size")
            if not self.resume:
                self._file.truncate(self.size)

    async def open(self) -> None:
        await asyncio.to_thread(self._open)

    def _write(self, offset: int, data: bytes) -> None:
        with self._lock:
            if self._file is None or self._closed:
                raise ValueError("writer closed")
            if offset < 0 or (self.size is not None and offset + len(data) > self.size):
                raise ValueError("position outside file")
            self._file.seek(offset)
            if self._file.write(data) != len(data):
                raise OSError("short disk write")

    async def write(self, offset: int, data: bytes) -> None:
        await asyncio.to_thread(self._write, offset, data)

    def _sync(self) -> None:
        with self._lock:
            if self._file is None:
                raise ValueError("writer closed")
            self._file.flush()
            os.fsync(self._file.fileno())

    async def sync(self) -> None:
        await asyncio.to_thread(self._sync)

    def _close(self) -> None:
        with self._lock:
            if self._file is not None:
                self._file.close()
                self._file = None
            self._closed = True

    async def close(self) -> None:
        await asyncio.to_thread(self._close)


async def finalize(part_path: str, final_path: str, *, overwrite: bool = False,
                   attempts: int = 5, delay: float = 0.1) -> None:
    """Call only after writer.close() and full-length/hash checks."""
    source, target = Path(part_path), Path(final_path)
    if source.resolve() == target.resolve():
        raise ValueError("part and final path must differ")
    if not overwrite and target.exists():
        raise FileExistsError(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(attempts):
        try:
            await asyncio.to_thread(os.replace, source, target)
            return
        except PermissionError:
            if attempt + 1 == attempts:
                raise
            await asyncio.sleep(delay * (attempt + 1))
