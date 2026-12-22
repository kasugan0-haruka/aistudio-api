"""Short-lived anonymous observations, keyed only by a verified portal DID."""

import threading
import time
from collections import OrderedDict
from pathlib import Path

from ..store import distribution_store as db

_pending: OrderedDict[tuple[Path, str], tuple[float, dict]] = OrderedDict()
_lock = threading.Lock()
_limits: OrderedDict[tuple[str, str], list[float]] = OrderedDict()


def allow(ip: str, uid: str | None, did: str) -> bool:
    now = time.monotonic()
    checks = [(("ip", ip), 20), (("did", did), 6)]
    if uid:
        checks.append((("uid", uid), 6))
    with _lock:
        for key, limit in checks:
            times = _limits.get(key, [])
            if len(times) >= limit and times[0] > now - 60:
                return False
        for key, _ in checks:
            _limits[key] = [v for v in _limits.get(key, ()) if v > now - 60]
            _limits[key].append(now)
            _limits.move_to_end(key)
        while len(_limits) > 8192:
            _limits.popitem(last=False)
        return True


def clear_pending() -> None:
    with _lock:
        _pending.clear()
        _limits.clear()


def pending(
    did: str, fields: dict | None = None, *, defaults: dict | None = None
) -> dict:
    now = time.monotonic()
    key = (db.db_path(), did)
    with _lock:
        while _pending and next(iter(_pending.values()))[0] <= now:
            _pending.popitem(last=False)
        _, data = _pending.pop(key, (now, {}))
        if fields is not None:
            if defaults:
                for name, value in defaults.items():
                    data.setdefault(name, value)
            data.update(fields)
            _pending[key] = now + 1800, data
            if len(_pending) > 2048:
                _pending.popitem(last=False)
        return data
