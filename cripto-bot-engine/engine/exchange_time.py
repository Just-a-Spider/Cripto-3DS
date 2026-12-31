"""Clock-offset handling for signed Binance requests."""
import time
from typing import Any

from engine.logger import logger

TIMESTAMP_ERROR_CODE = -1021


def is_timestamp_error(err: Exception) -> bool:
    return getattr(err, "code", None) == TIMESTAMP_ERROR_CODE


async def sync_time_offset(client: Any) -> bool:
    """Re-measures the local/server clock offset that python-binance only computes once, at connect."""
    try:
        before = time.time()
        res = await client.get_server_time()
        midpoint_ms = int((before + time.time()) / 2 * 1000)
        client.timestamp_offset = int(res["serverTime"]) - midpoint_ms
        return True
    except Exception as e:
        logger.warning(f"Could not resync Binance clock offset: {e}")
        return False


async def signed_call(client: Any, method: str, **kwargs) -> Any:
    """
    Runs a signed client call, resyncing the clock and retrying once on -1021.
    Binance rejects -1021 requests before processing them, so retrying an order cannot duplicate it.
    """
    try:
        return await getattr(client, method)(**kwargs)
    except Exception as e:
        if not is_timestamp_error(e) or not await sync_time_offset(client):
            raise
        logger.warning(f"Binance rejected {method} timestamp; clock offset resynced, retrying once.")
        return await getattr(client, method)(**kwargs)


class ClockStepDetector:
    """Detects wall-clock jumps (e.g. NTP correcting the clock after boot)."""

    def __init__(self, threshold_sec: float = 0.5):
        self.threshold_sec = threshold_sec
        self._baseline = time.time() - time.monotonic()

    def stepped(self) -> bool:
        current = time.time() - time.monotonic()
        if abs(current - self._baseline) > self.threshold_sec:
            self._baseline = current
            return True
        return False
