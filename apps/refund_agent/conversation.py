"""Bounded, process-local storage for sanitized refund conversations."""
import asyncio
import json
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone


MAX_SESSIONS = 256
MAX_BYTES = 8192
MAX_EXCHANGES = 4
IDLE_SECONDS = 900
WAIT_SECONDS = 2


class ConversationUnavailable(Exception):
    """The conversation is busy, invalidated, or at capacity."""


class ConversationTooLarge(Exception):
    """One exchange cannot fit in the conversation."""


def _size(exchange):
    return len(json.dumps(exchange, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))


def check_size(user, assistant):
    if _size([{'role': 'user', 'content': user}, {'role': 'assistant', 'content': assistant}]) > MAX_BYTES:
        raise ConversationTooLarge()


@dataclass
class Entry:
    expires_at: datetime
    last_activity: float = field(default_factory=time.monotonic)
    generation: int = 0
    exchanges: list = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    waiters: int = 0


class Conversations:
    def __init__(self):
        self.entries = {}

    def _expired(self, entry):
        return (entry.expires_at <= datetime.now(timezone.utc)
                or time.monotonic() - entry.last_activity >= IDLE_SECONDS)

    def invalidate(self, key):
        entry = self.entries.get(key)
        if entry is not None:
            entry.exchanges.clear()
            entry.generation += 1
            if not entry.lock.locked() and not entry.waiters:
                del self.entries[key]

    def prune(self):
        for key, entry in list(self.entries.items()):
            if self._expired(entry):
                self.invalidate(key)

    def clear(self):
        for key in list(self.entries):
            self.invalidate(key)

    def check(self, key, entry, generation):
        if self.entries.get(key) is not entry or self._expired(entry):
            self.invalidate(key)
            raise ConversationUnavailable()
        if entry.generation != generation:
            raise ConversationUnavailable()

    @asynccontextmanager
    async def turn(self, key, expires_at):
        self.prune()
        entry = self.entries.get(key)
        if entry is None:
            if len(self.entries) >= MAX_SESSIONS:
                raise ConversationUnavailable()
            entry = Entry(expires_at)
            self.entries[key] = entry
        generation = entry.generation
        if entry.waiters >= 2 or (entry.lock.locked() and entry.waiters >= 1):
            raise ConversationUnavailable()
        entry.waiters += 1
        try:
            try:
                await asyncio.wait_for(entry.lock.acquire(), timeout=WAIT_SECONDS)
            except TimeoutError:
                raise ConversationUnavailable() from None
        finally:
            entry.waiters -= 1
        try:
            self.check(key, entry, generation)
            entry.last_activity = time.monotonic()
            yield entry, generation
        finally:
            entry.lock.release()
            if not entry.exchanges and not entry.waiters and self.entries.get(key) is entry:
                del self.entries[key]

    def history(self, key, entry, generation):
        self.check(key, entry, generation)
        return [message.copy() for exchange in entry.exchanges for message in exchange]

    def add(self, key, entry, generation, user, assistant):
        self.check(key, entry, generation)
        exchange = [{'role': 'user', 'content': user}, {'role': 'assistant', 'content': assistant}]
        check_size(user, assistant)
        exchanges = entry.exchanges + [exchange]
        while len(exchanges) > MAX_EXCHANGES or sum(map(_size, exchanges)) > MAX_BYTES:
            exchanges.pop(0)
        entry.exchanges = exchanges
        entry.last_activity = time.monotonic()
