"""Migration progress measured by both checked items and their logical bytes."""
from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime, timezone
import threading
import time


class ByteProgress(str):
    """Preserve the four-argument callback and carry typed data to the CLI."""

    def __new__(cls, message, checked_bytes, total_bytes):
        value = super().__new__(cls, f"{message}, checked bytes {checked_bytes}/{total_bytes}")
        value.checked_bytes = checked_bytes
        value.total_bytes = total_bytes
        return value

    def eta(self, current, total, elapsed):
        if current >= total:
            return "0.0s"
        if current < 10 or elapsed < 30 or not self.checked_bytes:
            return "warming_up"
        # HTTP request overhead scales by count, payload work by bytes. Do
        # not pretend to know which of the remaining HEADs will need a GET.
        per_item = elapsed * (total - current) / current
        per_byte = elapsed * (self.total_bytes - self.checked_bytes) / self.checked_bytes
        low, high = sorted((per_item, per_byte))
        if high > max(1, low) * 4:
            return "variable_item_sizes"
        return f"{low:.0f}-{high:.0f}s" if high - low >= 1 else f"{high:.1f}s"


class CopyProgress:
    def __init__(self, progress, stage, items, message):
        self.progress = progress
        self.stage = stage
        self.total = len(items)
        self.total_bytes = sum(item["size"] for item in items) if progress else 0
        self.checked_bytes = 0
        self.current = 0
        self.message = message
        if progress:
            self._emit("start ")

    def advance(self, item):
        if self.progress:
            self.current += 1
            self.checked_bytes += item["size"]
            if self.current == self.total:
                self._emit("done ")
            elif self.current % 100 == 0 or time.monotonic() - self.last >= 5:
                self._emit("")

    def _emit(self, prefix):
        self.progress(self.stage, ByteProgress(prefix + self.message, self.checked_bytes, self.total_bytes),
                      self.current, self.total)
        self.last = time.monotonic()

# Set only inside one provider worker. The caller thread owns reporting,
# cancellation checks and output. No archive path or object key is recorded.
_active_read = ContextVar("migration_active_read", default=None)


def read_observer():
    return _active_read.get()


class RemoteMessage(str):
    def __new__(cls, message, fields):
        value = super().__new__(cls, message)
        value.fields = fields
        return value


class RemoteProgress:
    """Report actual response bytes separately from checked logical content."""

    def __init__(self, progress, candidates):
        self.progress = progress
        self.count = len(candidates)
        self.completed = self.read_bytes = self.verified_bytes = 0
        self.lock = threading.Lock()
        self.phase = "local_checks"
        self.retry = 0
        self.last = time.monotonic()
        self.changed = None
        self._emit("start")

    def observe(self, call):
        token = _active_read.set(self)
        try:
            return call()
        finally:
            _active_read.reset(token)

    def chunk(self, length):
        with self.lock:
            self.read_bytes += length
            self.changed = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def attempt(self, operation, retry):
        self.phase = operation
        self.retry = retry
        self.heartbeat()
        return self.read_bytes

    def received(self, start, result):
        # The worker is joined. Legacy senders may report only a final count.
        if self.phase != "full_read" or not isinstance(result, dict):
            return
        size = result.get("whole_get_body_bytes")
        if type(size) is int and size > 0 and self.read_bytes == start:
            self.chunk(size)

    def backoff(self, retry):
        self.phase, self.retry = "retry_wait", retry
        self._emit("heartbeat")

    def advance(self, verified):
        self.completed += 1
        self.verified_bytes += verified
        self.changed = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.phase, self.retry = "local_checks", 0
        if self.completed < self.count and self.completed % 100 == 0:
            self._emit("checked")
        else:
            self.heartbeat()

    def heartbeat(self):
        if time.monotonic() - self.last >= 10:
            self._emit("heartbeat")

    def finish(self):
        self.phase = "complete"
        self._emit("done")

    def _emit(self, event):
        with self.lock:
            read, changed = self.read_bytes, self.changed
        waiting = self.phase in ("conditional_head", "head", "full_read", "retry_wait")
        fields = {"read_phase": self.phase, "read_bytes": read, "verified_bytes": self.verified_bytes,
                  "reported_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  "last_progress_utc": changed, "pending_read": waiting, "read_retry": self.retry}
        text = (f"{event} checking remote files, phase={self.phase} read_bytes={read} "
                f"verified_bytes={self.verified_bytes} last_progress_utc={changed or 'pending'} "
                f"pending_read={str(waiting).lower()} retry={self.retry}")
        self.progress("migration-verification", RemoteMessage(text, fields), self.completed, self.count)
        self.last = time.monotonic()
