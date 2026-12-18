"""Test/demo fault injection (disabled unless PD_ENABLE_FAULT_INJECTION=true or set from tests)."""
import threading

from .pipeline.extract import TransientError

_lock = threading.Lock()
_faults: dict[tuple[str, str], int] = {}  # (filename_substring, stage) -> remaining failures
enabled_for_tests = False


def reset() -> None:
    with _lock:
        _faults.clear()


def inject(filename_contains: str, stage: str, times: int = 1) -> None:
    with _lock:
        _faults[(filename_contains, stage)] = times


def list_faults() -> list[dict]:
    with _lock:
        return [{"filename_contains": k[0], "stage": k[1], "remaining": v} for k, v in _faults.items()]


def maybe_fail(filename: str, stage: str, enabled: bool) -> None:
    if not (enabled or enabled_for_tests):
        return
    with _lock:
        for (sub, st), n in list(_faults.items()):
            if st == stage and sub in filename and n > 0:
                _faults[(sub, st)] = n - 1
                raise TransientError(f"Injected transient failure in stage {stage}")
