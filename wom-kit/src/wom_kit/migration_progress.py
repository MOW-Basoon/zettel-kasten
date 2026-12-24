"""Migration progress measured by both checked items and their logical bytes."""
from __future__ import annotations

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
