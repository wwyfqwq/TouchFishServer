"""Thread-safe bounded LRU+TTL cache with per-key versioning for read-while-write safety."""
from __future__ import annotations

from collections import OrderedDict
import threading
import time


def default_ttl_for_dialect(dialect, *, external_enabled: bool = True) -> float:
    from db.dialect import SQLiteDialect

    if isinstance(dialect, SQLiteDialect):
        return 30.0
    return 2.0 if external_enabled else 0.0


class HotCache:
    """Bounded LRU+TTL cache using monotonic per-key versions and clear_epoch.

    Why per-key versions survive LRU eviction (up to ``max_version_entries``):
    if a cached entry is evicted while a reader is mid-query, or invalidated
    repeatedly, its version number continues monotonically upward so stale
    backfills are still rejected. If the version table itself reaches
    ``max_version_entries``, pruning the oldest tombstone bumps ``_clear_epoch``
    so any reader holding a pre-prune token is cleanly rejected on backfill.
    """

    def __init__(
        self,
        max_entries: int = 10000,
        ttl_seconds: float = 30.0,
        *,
        max_version_entries: int | None = None,
        max_weight: int | None = None,
    ):
        self.max_entries = max(0, int(max_entries))
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.max_version_entries = (
            max(1, int(max_version_entries))
            if max_version_entries is not None
            else max(self.max_entries * 4, 4096)
        )
        self.max_weight = int(max_weight) if max_weight is not None else None
        self._lock = threading.Lock()
        self._data: OrderedDict = OrderedDict()
        self._key_versions: OrderedDict = OrderedDict()
        self._clear_epoch = 0
        self._version_floor = 1
        self._total_weight = 0
        self._hits = 0
        self._misses = 0
        self._epoch_rejects = 0
        self._invalidations = 0
        self._evictions = 0

    @property
    def enabled(self) -> bool:
        return self.max_entries > 0 and self.ttl_seconds > 0.0

    def configure(self, *, ttl_seconds: float | None = None, max_entries: int | None = None) -> None:
        with self._lock:
            if ttl_seconds is not None:
                self.ttl_seconds = max(0.0, float(ttl_seconds))
            if max_entries is not None:
                self.max_entries = max(0, int(max_entries))
            if self.max_entries == 0 or self.ttl_seconds == 0.0:
                self._data.clear()
                self._total_weight = 0
                self._clear_epoch += 1
            else:
                self._evict_excess_locked()

    def _evict_excess_locked(self) -> None:
        while self._data and (
            len(self._data) > self.max_entries
            or (self.max_weight is not None and self._total_weight > self.max_weight)
        ):
            _, (_, _, w) = self._data.popitem(last=False)
            self._total_weight -= w
            self._evictions += 1

    def _prune_versions_locked(self) -> None:
        if len(self._key_versions) <= self.max_version_entries:
            return
        while len(self._key_versions) > self.max_version_entries:
            _, evicted_ver = self._key_versions.popitem(last=False)
            if evicted_ver + 1 > self._version_floor:
                self._version_floor = evicted_ver + 1
        # Bumping _clear_epoch ensures any in-flight reader holding a pre-prune token
        # cannot backfill after its version tombstone was dropped.
        self._clear_epoch += 1

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._total_weight = 0
            self._clear_epoch += 1
            self._invalidations += 1

    def get_with_epoch(self, key):
        """Return ``(found, value, token)``. Token is ``(clear_epoch, key_version)``."""
        now = time.monotonic()
        with self._lock:
            if self.max_entries <= 0 or self.ttl_seconds <= 0.0:
                return False, None, (self._clear_epoch, 0)
            entry = self._data.get(key)
            if entry is not None:
                value, stored_at, weight = entry
                if now - stored_at < self.ttl_seconds:
                    self._hits += 1
                    self._data.move_to_end(key)
                    if key in self._key_versions:
                        self._key_versions.move_to_end(key)
                        ver = self._key_versions[key]
                    else:
                        ver = self._version_floor
                        self._key_versions[key] = ver
                    return True, value, (self._clear_epoch, ver)
                del self._data[key]
                self._total_weight -= weight

            self._misses += 1
            if key not in self._key_versions:
                self._key_versions[key] = self._version_floor
                self._key_versions.move_to_end(key)
                self._prune_versions_locked()
            else:
                self._key_versions.move_to_end(key)
            ver = self._key_versions[key]
            return False, None, (self._clear_epoch, ver)

    def put_if_fresh(self, key, value, token, *, weight: int = 1) -> bool:
        """Backfill only if no clear/prune and no key invalidation occurred since token was issued."""
        now = time.monotonic()
        w = max(1, int(weight))
        seen_clear_epoch, seen_key_ver = token
        with self._lock:
            if self.max_entries <= 0 or self.ttl_seconds <= 0.0:
                return False
            if self.max_weight is not None and w > self.max_weight:
                return False
            current_ver = self._key_versions.get(key)
            if (
                self._clear_epoch != seen_clear_epoch
                or current_ver is None
                or current_ver != seen_key_ver
            ):
                self._epoch_rejects += 1
                return False
            old = self._data.get(key)
            if old is not None:
                self._total_weight -= old[2]
            self._data[key] = (value, now, w)
            self._total_weight += w
            self._data.move_to_end(key)
            self._key_versions.move_to_end(key)
            self._evict_excess_locked()
            return True

    def invalidate(self, *keys) -> None:
        with self._lock:
            self._invalidations += 1
            for key in keys:
                old = self._data.pop(key, None)
                if old is not None:
                    self._total_weight -= old[2]
                next_ver = self._key_versions.get(key, self._version_floor) + 1
                self._key_versions[key] = next_ver
                self._key_versions.move_to_end(key)
            self._prune_versions_locked()

    def invalidate_predicate(self, predicate) -> None:
        with self._lock:
            self._invalidations += 1
            doomed = [key for key in self._data if predicate(key)]
            for key in doomed:
                old = self._data.pop(key)
                self._total_weight -= old[2]
            for key in [k for k in self._key_versions if predicate(k)]:
                self._key_versions[key] += 1
                self._key_versions.move_to_end(key)
            # Also bump _clear_epoch so in-flight misses whose key wasn't in _data yet are rejected.
            self._clear_epoch += 1

    def stats(self) -> dict:
        with self._lock:
            total = self._hits + self._misses
            return {
                "size": len(self._data),
                "version_entries": len(self._key_versions),
                "total_weight": self._total_weight,
                "ttl_seconds": self.ttl_seconds,
                "hits": self._hits,
                "misses": self._misses,
                "hit_rate": round(self._hits / total, 4) if total else 0.0,
                "epoch_rejects": self._epoch_rejects,
                "invalidations": self._invalidations,
                "evictions": self._evictions,
            }
