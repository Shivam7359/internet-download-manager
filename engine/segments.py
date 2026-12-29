"""Half-open segment ownership and work stealing, independent of storage."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from .events import SegmentSnapshot


@dataclass(slots=True)
class _Segment:
    id: int
    start: int
    end_exclusive: int
    cursor: int
    durable_end: int
    reserved_end: int
    running: bool = False


class SegmentPool:
    """One owner per segment; steal only beyond a worker's outstanding read."""

    def __init__(self, segments: list[SegmentSnapshot]) -> None:
        ordered = sorted(segments, key=lambda s: s.start)
        for index, s in enumerate(ordered):
            if not (s.start <= s.durable_end <= s.end_exclusive):
                raise ValueError("invalid segment checkpoint")
            if index and ordered[index - 1].end_exclusive != s.start:
                raise ValueError("segments must cover a contiguous, nonoverlapping file")
        if not ordered or ordered[0].start != 0:
            raise ValueError("segments must start at zero")
        if len({s.id for s in ordered}) != len(ordered):
            raise ValueError("duplicate segment ID")
        self._items = {
            s.id: _Segment(s.id, s.start, s.end_exclusive, s.durable_end,
                           s.durable_end, s.durable_end) for s in ordered
        }
        self._next_id = max(self._items) + 1
        self._lock = asyncio.Lock()

    async def claim(self) -> tuple[int, int] | None:
        """Claim an idle segment, or split the largest running suffix."""
        async with self._lock:
            for item in self._items.values():
                if not item.running and item.cursor < item.end_exclusive:
                    item.running = True
                    return item.id, item.cursor
            eligible = [s for s in self._items.values()
                        if s.running and s.end_exclusive - s.reserved_end >= 2]
            if not eligible:
                return None
            donor = max(eligible, key=lambda s: s.end_exclusive - s.reserved_end)
            split = donor.reserved_end + (donor.end_exclusive - donor.reserved_end) // 2
            if split <= donor.reserved_end or split >= donor.end_exclusive:
                return None
            end = donor.end_exclusive
            donor.end_exclusive = split
            fresh = _Segment(self._next_id, split, end, split, split, split, True)
            self._items[fresh.id] = fresh
            self._next_id += 1
            return fresh.id, split

    async def reserve(self, segment_id: int, max_bytes: int) -> tuple[int, int] | None:
        async with self._lock:
            seg = self._items[segment_id]
            if seg.reserved_end >= seg.end_exclusive:
                return None
            start = seg.reserved_end
            end = min(seg.end_exclusive, start + max_bytes)
            seg.reserved_end = end
            return start, end

    async def commit(self, segment_id: int, start: int, length: int) -> None:
        async with self._lock:
            seg = self._items[segment_id]
            if start != seg.cursor or start + length > seg.reserved_end:
                raise ValueError("out-of-order write or overlapping claim")
            seg.cursor += length

    async def abort_reservation(self, segment_id: int) -> None:
        async with self._lock:
            seg = self._items[segment_id]
            seg.reserved_end = seg.cursor

    async def release(self, segment_id: int) -> None:
        async with self._lock:
            seg = self._items[segment_id]
            seg.reserved_end = seg.cursor
            seg.running = False

    async def end(self, segment_id: int) -> int:
        async with self._lock:
            return self._items[segment_id].end_exclusive

    async def cursor(self, segment_id: int) -> int:
        async with self._lock:
            return self._items[segment_id].cursor

    async def snapshots(self, durable: bool = False) -> list[SegmentSnapshot]:
        async with self._lock:
            return [SegmentSnapshot(s.id, s.start, s.end_exclusive,
                                    s.cursor if durable else s.durable_end)
                    for s in sorted(self._items.values(), key=lambda s: s.start)]

    async def mark_durable(self) -> list[SegmentSnapshot]:
        async with self._lock:
            for seg in self._items.values():
                seg.durable_end = seg.cursor
            return [SegmentSnapshot(s.id, s.start, s.end_exclusive, s.durable_end)
                    for s in sorted(self._items.values(), key=lambda s: s.start)]

    async def complete(self) -> bool:
        async with self._lock:
            return all(s.cursor == s.end_exclusive for s in self._items.values())

    async def downloaded(self) -> int:
        async with self._lock:
            return sum(s.cursor - s.start for s in self._items.values())


def initial_segments(size: int, connections: int) -> list[SegmentSnapshot]:
    if size <= 0 or connections <= 0:
        raise ValueError("positive size and connection count required")
    count = min(size, connections)
    return [SegmentSnapshot(i, (size * i) // count,
                            (size * (i + 1)) // count, (size * i) // count)
            for i in range(count)]
