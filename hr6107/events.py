from __future__ import annotations

import asyncio
import json
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config import local_now_iso

if TYPE_CHECKING:
    from .storage import Storage


class EventBus:
    def __init__(
        self,
        log_path: Path,
        capacity: int = 2000,
        storage: Storage | None = None,
        tz_name: str = "Asia/Shanghai",
    ):
        self.log_path = Path(log_path)
        self.storage = storage
        self.tz_name = tz_name
        self.events: deque[dict[str, Any]] = deque(maxlen=capacity)
        self.subscribers: set[asyncio.Queue] = set()
        self._next_id = 1
        self._lock = asyncio.Lock()

        if self.storage is not None:
            recent = self.storage.recent_events(limit=min(capacity, 200))
            for event in recent:
                self.events.append(event)
                self._next_id = max(self._next_id, int(event.get("id", 0)) + 1)

    async def publish(
        self,
        direction: str,
        level: str,
        message: str,
        call_id: int | None = None,
        **data: Any,
    ) -> dict[str, Any]:
        async with self._lock:
            now_iso = local_now_iso(self.tz_name, timespec="milliseconds")
            if self.storage is not None:
                event_id = self.storage.record_event(
                    created_at=now_iso,
                    direction=direction,
                    level=level,
                    message=message,
                    data=data,
                    call_id=call_id,
                )
                self._next_id = max(self._next_id, event_id + 1)
            else:
                event_id = self._next_id
                self._next_id += 1

            event: dict[str, Any] = {
                "id": event_id,
                "time": now_iso,
                "direction": direction,
                "level": level,
                "message": message,
                "data": data,
            }
            if call_id is not None:
                event["call_id"] = call_id

            self.events.append(event)
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.log_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
            except OSError:
                pass
            for queue in tuple(self.subscribers):
                if not queue.full():
                    queue.put_nowait(event)
            return event

    async def since(self, event_id: int) -> list[dict[str, Any]]:
        async with self._lock:
            return [event for event in self.events if event["id"] > event_id]

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self.subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self.subscribers.discard(queue)
