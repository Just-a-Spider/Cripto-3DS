"""PIN verification with per-client lockout, and PIN redaction for access logs."""
import logging
import re
import secrets
import time

MAX_FAILURES = 5
WINDOW_SEC = 300.0
LOCKOUT_SEC = 300.0


def pin_matches(provided: object, expected: object) -> bool:
    return secrets.compare_digest(str(provided or "").strip().encode(), str(expected or "").strip().encode())


class PinLimiter:
    def __init__(self):
        self._failures: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}

    def is_locked(self, client: str) -> bool:
        return time.time() < self._locked_until.get(client, 0.0)

    def record_failure(self, client: str):
        now = time.time()
        # Drop stale entries so unknown clients cannot grow memory without bound
        self._failures = {c: f for c, f in self._failures.items() if now - f[-1] < WINDOW_SEC}
        self._locked_until = {c: t for c, t in self._locked_until.items() if t > now}

        recent = [t for t in self._failures.get(client, []) if now - t < WINDOW_SEC] + [now]
        self._failures[client] = recent
        if len(recent) >= MAX_FAILURES:
            self._locked_until[client] = now + LOCKOUT_SEC
            self._failures.pop(client, None)

    def record_success(self, client: str):
        self._failures.pop(client, None)

    def reset(self):
        self._failures.clear()
        self._locked_until.clear()


pin_limiter = PinLimiter()

_PIN_QUERY = re.compile(r"([?&]pin=)[^&\s\"']+", re.IGNORECASE)


class RedactPinFilter(logging.Filter):
    """Older clients may still send ?pin= in a URL; keep it out of the logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_PIN_QUERY.sub(r"\1***", a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = _PIN_QUERY.sub(r"\1***", record.msg)
        return True


def install_log_redaction():
    for name in ("uvicorn.access", "uvicorn.error"):
        target = logging.getLogger(name)
        if not any(isinstance(f, RedactPinFilter) for f in target.filters):
            target.addFilter(RedactPinFilter())
