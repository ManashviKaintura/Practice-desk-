"""Tiny in-process metrics (prototype). Production: export to Prometheus/OTel instead."""
import threading
from collections import defaultdict, deque

_lock = threading.Lock()
_search: dict[str, deque] = defaultdict(lambda: deque(maxlen=200))


def record_search(firm_id: str, ms: int) -> None:
    with _lock:
        _search[firm_id].append(ms)


def avg_search_ms(firm_id: str) -> float | None:
    with _lock:
        d = _search.get(firm_id)
        return round(sum(d) / len(d), 1) if d else None
