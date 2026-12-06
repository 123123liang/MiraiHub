"""Bounded latest-value wakeups for the process-local inflight observer."""
from __future__ import annotations

import asyncio
import threading


class Subscription:
    def __init__(self, hub):
        self.hub = hub
        self.loop = asyncio.get_running_loop()
        self.event = asyncio.Event()
        self.pending = False
        self._wakeup_queued = False

    def arm(self):
        # Arm before sampling the authoritative counter. An already queued
        # callback stays reserved until delivery, even across another arm.
        with self.hub.lock:
            self.event.clear()
            self.pending = False

    def _wake(self):
        with self.hub.lock:
            self._wakeup_queued = False
            if self in self.hub.subscribers and self.pending:
                self.event.set()

    def close(self):
        with self.hub.lock:
            self.hub.subscribers.discard(self)
            self.pending = False


class InflightEvents:
    def __init__(self, limit=16):
        self.limit = limit
        self.lock = threading.Lock()
        self.subscribers: set[Subscription] = set()

    def subscribe(self):
        with self.lock:
            if len(self.subscribers) >= self.limit:
                return None
            subscription = Subscription(self)
            self.subscribers.add(subscription)
            return subscription

    def notify(self):
        # No payload queue. Called outside the counter lock, this schedules at
        # most one callback per subscriber and never performs network work.
        with self.lock:
            for subscription in tuple(self.subscribers):
                if subscription.pending:
                    continue
                subscription.pending = True
                if subscription._wakeup_queued:
                    continue
                subscription._wakeup_queued = True
                try:
                    subscription.loop.call_soon_threadsafe(subscription._wake)
                except RuntimeError:  # loop already closed
                    self.subscribers.discard(subscription)
                    subscription.pending = False
                    subscription._wakeup_queued = False


INFLIGHT_EVENTS = InflightEvents()
