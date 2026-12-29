"""Standalone asyncio HTTP download engine with durable, positioned segments."""
from __future__ import annotations

import asyncio
import email.utils
import inspect
import os
import time
from contextlib import suppress
from datetime import datetime, timezone
from typing import Sequence

import aiohttp

from .events import (CheckpointCallback, DownloadError, DownloadRequest,
                     DownloadResult, EngineEvent, EventCallback, RemoteChangedError,
                     RemoteIdentity, SegmentSnapshot, UrlExpiredError)
from .limits import HostLimiter, HostPolicy, host_key, retry_delay
from .segments import SegmentPool, initial_segments
from .validator import if_range, verify_identity, verify_range
from .writer import PositionedWriter, finalize


class HttpEngine:
    """Engine-only executor. Core supplies durable checkpoint and host-policy sinks."""

    def __init__(self) -> None:
        self._cancelled: set[str] = set()
        self._paused: dict[str, asyncio.Event] = {}

    def pause(self, job_id: str) -> None:
        event = self._paused.get(job_id)
        if event:
            event.clear()

    def resume(self, job_id: str) -> None:
        event = self._paused.get(job_id)
        if event:
            event.set()

    def cancel(self, job_id: str) -> None:
        self._cancelled.add(job_id)
        self.resume(job_id)

    @staticmethod
    def _headers(request: DownloadRequest) -> dict[str, str]:
        headers = {str(k): str(v) for k, v in request.headers.items()}
        for key in list(headers):
            if key.lower() in {"range", "if-range", "accept-encoding", "host",
                               "content-length", "transfer-encoding"}:
                headers.pop(key)
        if request.referer and not any(k.lower() == "referer" for k in headers):
            headers["Referer"] = request.referer
        if request.cookies and not any(k.lower() == "cookie" for k in headers):
            headers["Cookie"] = request.cookies
        headers["Accept-Encoding"] = "identity"
        return headers

    async def probe(self, request: DownloadRequest,
                    session: aiohttp.ClientSession | None = None) -> RemoteIdentity:
        owned = session is None
        if session is None:
            session = aiohttp.ClientSession(auto_decompress=False)
        try:
            headers = self._headers(request)
            async with session.head(request.url, headers=headers, proxy=request.proxy,
                                    allow_redirects=True) as resp:
                if resp.status in (403, 410) and request.resume:
                    raise UrlExpiredError(resp.status)
                if resp.status < 400:
                    identity = self._identity(resp)
                    if identity.range_supported:
                        return identity
                elif resp.status not in (405, 501):
                    raise DownloadError("http_error", f"HEAD HTTP {resp.status}")
            probe_headers = dict(headers, Range="bytes=0-0")
            async with session.get(request.url, headers=probe_headers,
                                   proxy=request.proxy) as resp:
                if resp.status in (403, 410) and request.resume:
                    raise UrlExpiredError(resp.status)
                if resp.status not in (200, 206):
                    raise DownloadError("http_error", f"Probe HTTP {resp.status}")
                identity = self._identity(resp)
                if resp.status == 206 and identity.size is not None:
                    verify_range(resp.status, resp.headers, 0, 1, identity.size)
                    return RemoteIdentity(identity.url, identity.size, identity.etag,
                                          identity.last_modified, True)
                return RemoteIdentity(identity.url, identity.size, identity.etag,
                                      identity.last_modified, False)
        finally:
            if owned:
                await session.close()

    @staticmethod
    def _identity(resp: aiohttp.ClientResponse) -> RemoteIdentity:
        size: int | None = None
        raw_range = resp.headers.get("Content-Range", "")
        if resp.status == 206 and "/" in raw_range:
            raw_total = raw_range.rsplit("/", 1)[-1]
            if raw_total.isdigit():
                size = int(raw_total)
        elif resp.headers.get("Content-Length", "").isdigit():
            size = int(resp.headers["Content-Length"])
        return RemoteIdentity(str(resp.url), size, resp.headers.get("ETag"),
                              resp.headers.get("Last-Modified"),
                              resp.status == 206 or "bytes" in
                              resp.headers.get("Accept-Ranges", "").lower())

    async def download(self, request: DownloadRequest, *,
                       checkpoint: CheckpointCallback,
                       segments: Sequence[SegmentSnapshot] | None = None,
                       emit: EventCallback | None = None,
                       limiter: HostLimiter | None = None,
                       save_host_policy=None) -> DownloadResult:
        """Checkpoint callback MUST atomically replace all segment boundaries/offsets.

        On remote_changed, caller must reset persisted segments before re-invoking.
        Never resume using old offsets after a changed identity.
        """
        if request.max_connections < 1 or request.chunk_size < 1:
            raise ValueError("positive connections and chunk_size required")
        if request.resume and not segments:
            raise DownloadError("missing_checkpoint", "Resume needs durable segment snapshots")
        if not request.final_path or not request.part_path:
            raise ValueError("part and final paths required")
        self._cancelled.discard(request.job_id)
        pause_event = asyncio.Event()
        pause_event.set()
        self._paused[request.job_id] = pause_event
        limiter = limiter or HostLimiter(HostPolicy(host_key(request.url), request.max_connections))
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=request.timeout_seconds,
                                        sock_read=request.timeout_seconds)
        dirty_bytes = 0
        last_sync = time.monotonic()
        gate = asyncio.Lock()

        async def report(name: str, **payload: object) -> None:
            if emit:
                value = emit(EngineEvent(name, request.job_id, payload))
                if inspect.isawaitable(value):
                    await value

        async def save_policy(policy: HostPolicy | None) -> None:
            if policy is not None and save_host_policy:
                result = save_host_policy(policy)
                if inspect.isawaitable(result):
                    await result

        writer: PositionedWriter | None = None
        try:
            async with aiohttp.ClientSession(timeout=timeout, auto_decompress=False) as session:
                identity = await self.probe(request, session)
                if request.resume:
                    verify_identity(RemoteIdentity(request.url, request.expected_size,
                                                   request.etag, request.last_modified, True),
                                    identity)
                range_mode = identity.size is not None and identity.range_supported
                if request.resume and not range_mode:
                    raise RemoteChangedError("Server no longer supports verified byte ranges")
                if segments and not range_mode:
                    raise RemoteChangedError("Persisted segments cannot resume without ranges")
                if identity.size == 0 or not range_mode:
                    pool = None
                else:
                    planned = list(segments) if segments is not None else (
                        initial_segments(identity.size, request.max_connections))
                    pool = SegmentPool(planned)
                    if identity.size is not None and planned[-1].end_exclusive != identity.size:
                        raise RemoteChangedError("Segment map does not match file size")
                writer = PositionedWriter(request.part_path, identity.size,
                                          resume=request.resume)
                await writer.open()

                async def sync_checkpoint(*, force: bool = False) -> None:
                    nonlocal dirty_bytes, last_sync
                    if pool is None:
                        return
                    if not force and dirty_bytes < 768 * 1024 and time.monotonic() - last_sync < 1.5:
                        return
                    await writer.sync()
                    snapshots = await pool.snapshots(durable=True)
                    await checkpoint(snapshots)
                    await pool.mark_durable()
                    dirty_bytes = 0
                    last_sync = time.monotonic()
                    await report("progress", durable_bytes=sum(s.durable_end - s.start
                                                             for s in snapshots),
                                 total_bytes=identity.size, segments=len(snapshots))

                async def stream(segment_id: int, start_at: int) -> None:
                    nonlocal dirty_bytes
                    attempts = 0
                    while True:
                        await pause_event.wait()
                        if request.job_id in self._cancelled:
                            raise asyncio.CancelledError()
                        start = await pool.cursor(segment_id)
                        end = await pool.end(segment_id)
                        if start >= end:
                            return
                        headers = self._headers(request)
                        if range_mode:
                            headers["Range"] = f"bytes={start}-{end - 1}"
                            # Condition all resume/retry reads on the original identity.
                            validator = if_range(identity)
                            if validator:
                                headers["If-Range"] = validator
                        await limiter.acquire()
                        try:
                            async with session.get(request.url, headers=headers,
                                                   proxy=request.proxy) as response:
                                if response.status in (403, 410) and (request.resume or attempts > 0):
                                    raise UrlExpiredError(response.status)
                                if response.status in (429, 503):
                                    retry_after = self._retry_after(response.headers.get("Retry-After"))
                                    policy = await limiter.penalize(retry_after=retry_after)
                                    await save_policy(policy)
                                    await report("host_limited", host=policy.host,
                                                 max_connections=policy.max_connections)
                                    raise DownloadError("retryable", f"HTTP {response.status}")
                                if range_mode:
                                    verify_range(response.status, response.headers, start, end,
                                                 identity.size)
                                    if if_range(identity):
                                        verify_identity(identity, self._identity(response))
                                elif response.status != 200:
                                    raise DownloadError("http_error", f"HTTP {response.status}")
                                else:
                                    # A plain stream cannot be safely retried from a nonzero cursor.
                                    if start != 0:
                                        raise DownloadError("nonresumable", "Interrupted un-ranged stream")
                                while True:
                                    await pause_event.wait()
                                    if request.job_id in self._cancelled:
                                        raise asyncio.CancelledError()
                                    reservation = await pool.reserve(segment_id, request.chunk_size)
                                    if reservation is None:
                                        break
                                    offset, stop = reservation
                                    data = await response.content.read(stop - offset)
                                    if not data:
                                        await pool.abort_reservation(segment_id)
                                        raise DownloadError("short_response", "Socket closed mid-range")
                                    async with gate:
                                        await writer.write(offset, data)
                                        await pool.commit(segment_id, offset, len(data))
                                        await pool.abort_reservation(segment_id)
                                        dirty_bytes += len(data)
                                        await sync_checkpoint()
                                    # read() may return fewer bytes than requested.
                                    # Ownership beyond the short read remains unclaimed.
                                await save_policy(await limiter.reward())
                                return
                        except (UrlExpiredError, RemoteChangedError):
                            raise
                        except (aiohttp.ClientError, asyncio.TimeoutError, DownloadError, OSError) as exc:
                            await pool.abort_reservation(segment_id)
                            if isinstance(exc, DownloadError) and exc.code in {
                                "nonresumable", "http_error", "range_unsupported"}:
                                raise
                            if isinstance(exc, (aiohttp.ClientError, asyncio.TimeoutError, OSError)):
                                policy = await limiter.penalize()
                                await save_policy(policy)
                            if attempts >= 5:
                                raise
                            await asyncio.sleep(retry_delay(attempts))
                            attempts += 1
                        finally:
                            await limiter.release()

                async def worker() -> None:
                    while True:
                        claim = await pool.claim()
                        if claim is None:
                            return
                        segment_id, start = claim
                        try:
                            await stream(segment_id, start)
                        finally:
                            await pool.release(segment_id)

                if pool:
                    tasks = [asyncio.create_task(worker()) for _ in range(
                        request.max_connections if range_mode else 1)]
                    try:
                        await asyncio.gather(*tasks)
                    except BaseException:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        raise
                    async with gate:
                        await sync_checkpoint(force=True)
                    if not await pool.complete():
                        raise DownloadError("incomplete", "Not all byte ranges downloaded")
                else:
                    if identity.size != 0:
                        await self._stream_plain(session, request, writer, pause_event, identity.size)
                    await writer.sync()
                    if identity.size is not None:
                        await checkpoint([SegmentSnapshot(0, 0, identity.size, identity.size)])
                    else:
                        await checkpoint([])
                await writer.close()
                writer = None
                if identity.size is not None and os.path.getsize(request.part_path) != identity.size:
                    raise DownloadError("size_mismatch", "Part file has incorrect length")
                await finalize(request.part_path, request.final_path,
                               overwrite=request.overwrite)
                final_size = os.path.getsize(request.final_path)
                await report("completed", path=request.final_path, size=final_size)
                return DownloadResult(request.final_path, final_size, identity)
        finally:
            if writer is not None:
                await writer.close()
            self._paused.pop(request.job_id, None)
            self._cancelled.discard(request.job_id)

    async def _stream_plain(self, session: aiohttp.ClientSession,
                            request: DownloadRequest, writer: PositionedWriter,
                            pause_event: asyncio.Event, expected_size: int | None) -> None:
        """Non-resumable stream: no range claims and no partial checkpoints."""
        async with session.get(request.url, headers=self._headers(request),
                               proxy=request.proxy) as response:
            if response.status != 200:
                raise DownloadError("http_error", f"Stream HTTP {response.status}")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise DownloadError("encoded_stream", "Server sent compressed file bytes")
            offset = 0
            async for data in response.content.iter_chunked(request.chunk_size):
                await pause_event.wait()
                if request.job_id in self._cancelled:
                    raise asyncio.CancelledError()
                await writer.write(offset, data)
                offset += len(data)
            if expected_size is not None and offset != expected_size:
                raise DownloadError("size_mismatch", "Stream length changed")

    @staticmethod
    def _retry_after(value: str | None) -> float | None:
        if not value:
            return None
        try:
            return max(0.0, float(value))
        except ValueError:
            try:
                date = email.utils.parsedate_to_datetime(value)
                return max(0.0, (date - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                return None
