"""Share live job snapshots across API processes using Redis Streams."""

import asyncio
import json
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from random import uniform
from time import monotonic
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

logger = logging.getLogger(__name__)
_TERMINAL_STATES = {"completed", "succeeded", "done", "failed", "cancelled", "canceled", "partial"}
_STREAM_LIMIT = 2000
_SUBSCRIBER_BUFFER = 32
_RETRY_SECONDS = 3
_MAX_RETRY_SECONDS = 30


def _retry_at(failures: int) -> float:
    delay = min(_MAX_RETRY_SECONDS, _RETRY_SECONDS * 2 ** min(failures - 1, 4))
    return monotonic() + uniform(delay * 0.8, delay)


@dataclass(frozen=True)
class ProgressEvent:
    stream_id: str
    snapshot: dict[str, Any]


class ProgressBroker:
    def __init__(self, redis_url: str | None, *, stream_key: str = "shangyu:job-progress") -> None:
        self._client: Any = None
        self._stream_key = stream_key
        self._subscribers: dict[tuple[str, str], set[asyncio.Queue[ProgressEvent | None]]] = defaultdict(set)
        self._listener: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()
        self._listening = False
        self._read_retry_at = 0.0
        self._publish_retry_at = 0.0
        self._read_failures = 0
        self._publish_failures = 0
        self._probe_at = 0.0
        self._probe_status = "unavailable"
        self._probe_lock = asyncio.Lock()
        if redis_url:
            from redis.asyncio import Redis

            self._client = Redis.from_url(
                redis_url, decode_responses=True, socket_timeout=3, socket_connect_timeout=1,
            )

    async def publish(self, workspace_id: str, job_id: str, snapshot: Mapping[str, Any]) -> bool:
        """Publish after the durable job update commits."""
        if self._client is None or monotonic() < self._publish_retry_at:
            return False
        from redis.exceptions import RedisError

        try:
            await asyncio.wait_for(
                self._client.xadd(
                    self._stream_key,
                    {
                        "workspace_id": workspace_id,
                        "job_id": job_id,
                        "snapshot": json.dumps(snapshot, ensure_ascii=False),
                    },
                    maxlen=_STREAM_LIMIT,
                    approximate=True,
                ),
                timeout=2,
            )
        except (RedisError, TimeoutError):
            logger.warning("Redis job progress publisher unavailable")
            self._publish_failures += 1
            self._publish_retry_at = _retry_at(self._publish_failures)
            return False
        self._publish_failures = 0
        return True

    async def health(self) -> str:
        if self._client is None:
            return "disabled"
        now = monotonic()
        if now < max(self._read_retry_at, self._publish_retry_at):
            return "unavailable"
        if now < self._probe_at:
            return self._probe_status
        from redis.exceptions import RedisError

        async with self._probe_lock:
            if monotonic() >= self._probe_at:
                try:
                    await asyncio.wait_for(self._client.ping(), timeout=1)
                    self._probe_status = "ok"
                except (RedisError, TimeoutError):
                    self._probe_status = "unavailable"
                self._probe_at = monotonic() + _RETRY_SECONDS
        return self._probe_status

    async def subscribe(self, workspace_id: str, job_id: str) -> asyncio.Queue[ProgressEvent | None] | None:
        if self._client is None or monotonic() < self._read_retry_at:
            return None
        if self._listener is None or self._listener.done():
            self._ready.clear()
            self._listener = asyncio.create_task(self._listen())

        queue: asyncio.Queue[ProgressEvent | None] = asyncio.Queue(maxsize=_SUBSCRIBER_BUFFER)
        self._subscribers[workspace_id, job_id].add(queue)
        try:
            await self._ready.wait()
        except asyncio.CancelledError:
            self.unsubscribe(workspace_id, job_id, queue)
            raise
        if not self._listening:
            self.unsubscribe(workspace_id, job_id, queue)
            return None
        return queue

    def unsubscribe(self, workspace_id: str, job_id: str, queue: asyncio.Queue[ProgressEvent | None]) -> None:
        key = workspace_id, job_id
        queues = self._subscribers.get(key)
        if queues is not None:
            queues.discard(queue)
            if not queues:
                self._subscribers.pop(key, None)

    @staticmethod
    def _refresh(queue: asyncio.Queue[ProgressEvent | None]) -> None:
        while not queue.empty():
            queue.get_nowait()
        queue.put_nowait(None)

    async def _listen(self) -> None:
        from redis.exceptions import RedisError

        try:
            newest = await self._client.xrevrange(self._stream_key, count=1)
            cursor = newest[0][0] if newest else "0-0"
            self._listening = True
            self._ready.set()
            while True:
                batches = await self._client.xread({self._stream_key: cursor}, block=1000, count=100)
                self._read_failures = 0
                for _, entries in batches:
                    for stream_id, fields in entries:
                        cursor = stream_id
                        self._dispatch(stream_id, fields)
        except RedisError:
            logger.warning("Redis job progress reader unavailable")
            self._read_failures += 1
            self._read_retry_at = _retry_at(self._read_failures)
        finally:
            self._listening = False
            self._ready.set()
            for queues in self._subscribers.values():
                for queue in queues:
                    self._refresh(queue)

    def _dispatch(self, stream_id: str, fields: dict[str, str]) -> None:
        queues = self._subscribers.get((fields.get("workspace_id", ""), fields.get("job_id", "")))
        if not queues:
            return
        try:
            snapshot = json.loads(fields["snapshot"])
        except (KeyError, ValueError):
            return
        if not isinstance(snapshot, dict):
            return
        event = ProgressEvent(stream_id, snapshot)
        for queue in queues:
            if queue.full():
                self._refresh(queue)
            else:
                queue.put_nowait(event)

    async def close(self) -> None:
        if self._listener is not None:
            self._listener.cancel()
            await asyncio.gather(self._listener, return_exceptions=True)
        if self._client is not None:
            await self._client.aclose()


def _sse(event: str, data: dict[str, Any], stream_id: str | None = None) -> str:
    prefix = f"id: {stream_id}\n" if stream_id else ""
    return f"{prefix}event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _finished(snapshot: dict[str, Any]) -> bool:
    return str(snapshot.get("status", "")).lower() in _TERMINAL_STATES


def create_progress_router(
    broker: ProgressBroker,
    *,
    read_job: Callable[[str, str], dict[str, Any] | None],
    actor_dependency: Callable,
) -> APIRouter:
    router = APIRouter(tags=["job progress"])
    actor_parameter = Depends(actor_dependency)

    @router.get("/api/progress/jobs/{job_id}")
    async def stream_progress(job_id: str, actor: Any = actor_parameter) -> StreamingResponse:
        if isinstance(actor, str):
            workspace_id = actor
        elif isinstance(actor, dict):
            workspace_id = actor["workspace_id"]
        else:
            workspace_id = actor.workspace_id

        snapshot = await run_in_threadpool(read_job, job_id, workspace_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        queue = None if _finished(snapshot) else await broker.subscribe(workspace_id, job_id)
        if queue is not None:
            try:
                snapshot = await run_in_threadpool(read_job, job_id, workspace_id)
                if snapshot is None:
                    raise HTTPException(status_code=404, detail="任务不存在")
            except BaseException:
                broker.unsubscribe(workspace_id, job_id, queue)
                raise

        async def events() -> AsyncIterator[str]:
            try:
                yield _sse("snapshot", snapshot)
                if _finished(snapshot):
                    return
                if queue is None:
                    yield _sse("fallback", {"reason": "progress_unavailable"})
                    return

                # Each connection starts from a durable snapshot. Stream events carry
                # later snapshots and are discarded when they are older than this one.
                previous = snapshot
                while True:
                    try:
                        update = await asyncio.wait_for(queue.get(), timeout=15)
                    except TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    if update is None:
                        yield _sse("fallback", {"reason": "progress_interrupted"})
                        return
                    current = update.snapshot
                    before = previous.get("updated_at")
                    after = current.get("updated_at")
                    if current == previous or (before and after and after < before):
                        continue
                    previous = current
                    yield _sse("progress", current, update.stream_id)
                    if _finished(current):
                        return
            finally:
                if queue is not None:
                    broker.unsubscribe(workspace_id, job_id, queue)

        return StreamingResponse(
            events(), media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    return router
