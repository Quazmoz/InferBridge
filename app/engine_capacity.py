"""Shared generation slots with an exclusive, draining lifecycle handoff."""

from __future__ import annotations

import asyncio

from runtime.openvino_engine import BaseEngine


class EngineGate(asyncio.Lock):
    def __init__(self, capacity: int) -> None:
        super().__init__()
        self.capacity = capacity
        self.active = 0
        self._slots = asyncio.BoundedSemaphore(capacity)
        self._idle = asyncio.Event()
        self._idle.set()

    def locked(self) -> bool:
        return super().locked() or self.active > 0

    def full(self) -> bool:
        return super().locked() or self._slots.locked()

    async def acquire(self) -> bool:
        await super().acquire()
        try:
            await self._idle.wait()
        except asyncio.CancelledError:
            super().release()
            raise
        return True

    async def acquire_slot(self) -> None:
        await self._slots.acquire()
        try:
            await super().acquire()
        except asyncio.CancelledError:
            self._slots.release()
            raise
        self.active += 1
        self._idle.clear()
        super().release()

    def release_slot(self) -> None:
        self.active -= 1
        self._slots.release()
        if self.active == 0:
            self._idle.set()


def engine_lock(engine: BaseEngine) -> asyncio.Lock:
    capacity = getattr(engine, "generation_capacity", 1)
    return EngineGate(capacity) if capacity > 1 else asyncio.Lock()


async def acquire_slot(lock: asyncio.Lock) -> None:
    if isinstance(lock, EngineGate):
        await lock.acquire_slot()
    else:
        await lock.acquire()


def release_slot(lock: asyncio.Lock) -> None:
    if isinstance(lock, EngineGate):
        lock.release_slot()
    else:
        lock.release()
