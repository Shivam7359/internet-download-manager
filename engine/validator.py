"""HTTP entity-identity checks for safe ranged resume."""
from __future__ import annotations

import re
from collections.abc import Mapping

from .events import RemoteChangedError, RemoteIdentity, RangeUnsupportedError

_RANGE = re.compile(r"^bytes (\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)


def strong_etag(value: str | None) -> str | None:
    if not value or value.lstrip().startswith("W/"):
        return None
    return value.strip()


def if_range(identity: RemoteIdentity) -> str | None:
    return strong_etag(identity.etag) or identity.last_modified


def verify_identity(previous: RemoteIdentity, current: RemoteIdentity) -> None:
    """Fail closed if known validators/size change or disappear on resume."""
    if previous.size is not None and current.size != previous.size:
        raise RemoteChangedError("Remote file size changed or became unknown")
    if strong_etag(previous.etag):
        if strong_etag(previous.etag) != strong_etag(current.etag):
            raise RemoteChangedError("Remote ETag changed or disappeared")
    elif previous.last_modified:
        if previous.last_modified != current.last_modified:
            raise RemoteChangedError("Remote Last-Modified changed or disappeared")
    elif previous.size is not None:
        raise RemoteChangedError("Resume requires an ETag or Last-Modified validator")


def verify_range(status: int, headers: Mapping[str, str], start: int,
                 end_exclusive: int, total: int) -> None:
    if status == 200:
        raise RemoteChangedError("Range request returned a full response")
    if status != 206:
        raise RangeUnsupportedError(f"Expected 206, received {status}")
    match = _RANGE.fullmatch(headers.get("Content-Range", "").strip())
    if not match:
        raise RangeUnsupportedError("Missing or malformed Content-Range")
    first, last = int(match[1]), int(match[2])
    size = int(match[3]) if match[3] != "*" else None
    if first != start or last + 1 != end_exclusive or size != total:
        raise RemoteChangedError("Content-Range does not match requested byte window")
    if headers.get("Content-Encoding", "identity").lower() != "identity":
        raise RangeUnsupportedError("Encoded byte ranges cannot be positioned safely")
