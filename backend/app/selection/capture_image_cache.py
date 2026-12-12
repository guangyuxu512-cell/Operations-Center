"""Bounded, process-local read cache for immutable capture images."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import stat

import anyio
from starlette.responses import FileResponse

from app.selection.capture_images import IMAGE_LIMIT, MIME_TYPES, ImageProcessingError


CACHE_LIMIT = 128 * 1024 * 1024
MAX_ENTRIES = 2048
MAX_ORIGIN_READS = 32
MAX_INFLIGHT = 256


@dataclass(frozen=True, slots=True)
class CachedImage:
    contents: bytes
    headers: dict[str, str]


class CaptureImageCache:
    def __init__(self, max_bytes: int = CACHE_LIMIT):
        self.max_bytes = max_bytes
        self._size = 0
        self._entries: OrderedDict[str, CachedImage] = OrderedDict()
        self._inflight: dict[str, asyncio.Task] = {}
        # Do not consume FastAPI's default thread capacity while the NAS is slow.
        self._read_limiter = anyio.CapacityLimiter(MAX_ORIGIN_READS)

    async def get(self, storage, name: str) -> CachedImage | None:
        if name in self._entries:
            self._entries.move_to_end(name)
            return self._entries[name]
        task = self._inflight.get(name)
        if task is None:
            if len(self._inflight) >= MAX_INFLIGHT:
                raise ImageProcessingError('COLLECTION_IMAGE_STORAGE_UNAVAILABLE', retryable=True)
            task = asyncio.create_task(self._load(storage, name))
            self._inflight[name] = task
            # A disconnected first client must not cancel other clients' shared read.
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return await asyncio.shield(task)

    async def _load(self, storage, name: str) -> CachedImage | None:
        try:
            image = await anyio.to_thread.run_sync(self._read, storage, name, limiter=self._read_limiter)
            if image is not None and len(image.contents) <= self.max_bytes:
                while self._entries and (self._size + len(image.contents) > self.max_bytes
                                         or len(self._entries) >= MAX_ENTRIES):
                    _, removed = self._entries.popitem(last=False)
                    self._size -= len(removed.contents)
                self._entries[name] = image
                self._size += len(image.contents)
            return image
        finally:
            self._inflight.pop(name, None)

    @staticmethod
    def _read(storage, name: str) -> CachedImage | None:
        try:
            target = storage.locate(name)
            if target is None:
                return None
            with target.open('rb') as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size < IMAGE_LIMIT:
                    raise ImageProcessingError('COLLECTION_IMAGE_STORAGE_UNAVAILABLE', retryable=True)
                contents = source.read(IMAGE_LIMIT)
            if len(contents) != info.st_size or sha256(contents).hexdigest() != name[:64]:
                raise ImageProcessingError('COLLECTION_IMAGE_STORAGE_UNAVAILABLE', retryable=True)
            headers = dict(FileResponse(Path(name), stat_result=info, media_type=MIME_TYPES[name.rsplit('.', 1)[1]], headers={
                'Cache-Control': 'public, max-age=31536000, immutable',
                'X-Content-Type-Options': 'nosniff',
            }).headers)
            return CachedImage(contents, headers)
        except FileNotFoundError:
            return None
        except OSError:
            raise ImageProcessingError('COLLECTION_IMAGE_STORAGE_UNAVAILABLE', retryable=True) from None
