"""UI/database-free engine contracts and signals."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable, Mapping


@dataclass(frozen=True, slots=True)
class DownloadRequest:
    job_id: str
    url: str
    part_path: str
    final_path: str
    headers: Mapping[str, str] = field(default_factory=dict)
    cookies: str | None = None
    referer: str | None = None
    proxy: str | None = None
    max_connections: int = 5
    chunk_size: int = 64 * 1024
    timeout_seconds: float = 30.0
    expected_size: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    resume: bool = False
    overwrite: bool = False


@dataclass(frozen=True, slots=True)
class RemoteIdentity:
    url: str
    size: int | None
    etag: str | None
    last_modified: str | None
    range_supported: bool


@dataclass(frozen=True, slots=True)
class SegmentSnapshot:
    id: int
    start: int
    end_exclusive: int
    durable_end: int


@dataclass(frozen=True, slots=True)
class EngineEvent:
    type: str
    job_id: str
    payload: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class DownloadResult:
    path: str
    size: int
    identity: RemoteIdentity


EventCallback = Callable[[EngineEvent], Awaitable[None] | None]
CheckpointCallback = Callable[[list[SegmentSnapshot]], Awaitable[None]]


class DownloadError(Exception):
    """Error with stable machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class UrlExpiredError(DownloadError):
    def __init__(self, status: int) -> None:
        super().__init__("url_expired", f"Signed URL expired on resume (HTTP {status})")


class RemoteChangedError(DownloadError):
    def __init__(self, message: str) -> None:
        super().__init__("remote_changed", message)


class RangeUnsupportedError(DownloadError):
    def __init__(self, message: str) -> None:
        super().__init__("range_unsupported", message)
