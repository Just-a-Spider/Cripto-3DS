"""
Request budget for the Gemini free tier.

Google applies limits per project and per model, and resets daily ones at midnight Pacific. It does
not publish free-tier numbers for Flash models, so the defaults below are community-reported. They
can be overridden with AI_QUOTA_LIMITS, and a daily 429 from Google corrects them automatically.
"""
import contextlib
import contextvars
import datetime
import json
import logging
import math
import os
import re
import time
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger("CriptoBotEngine")

PACIFIC = ZoneInfo("America/Los_Angeles")
FLASH_LITE = {"rpd": 500, "rpm": 15}
FLASH = {"rpd": 20, "rpm": 5}  # Also used for unknown Gemini models: the cautious choice
SCOUT_SHARE = 0.7  # Most of a daily limit that scheduled scans may plan to use
CONFIG_KEY = "ai_usage"

_is_scout: contextvars.ContextVar[bool] = contextvars.ContextVar("ai_quota_scout", default=False)


class QuotaExceeded(Exception):
    pass


def _clean(model: str) -> str:
    return str(model or "").replace("models/", "").strip()


class AiQuota:
    def __init__(self):
        self.enabled = os.getenv("AI_QUOTA_ENABLED", "true").lower() in ("true", "1", "yes")
        self.overrides: dict[str, dict[str, int]] = {}
        try:
            self.overrides = json.loads(os.getenv("AI_QUOTA_LIMITS") or "{}")
        except ValueError:
            logger.error("AI_QUOTA_LIMITS is not valid JSON; using default free-tier limits.")
        self.reset()

    def reset(self):
        self.day = self._today()
        self.used: dict[str, int] = {}
        self.exhausted: set[str] = set()
        self.learned_rpd: dict[str, int] = {}
        self.recent: dict[str, list[float]] = {}
        self.paused_until: dict[str, float] = {}
        self.scan_interval_hours = 1.0

    @staticmethod
    def _today() -> str:
        return datetime.datetime.now(PACIFIC).date().isoformat()

    @staticmethod
    def hours_until_reset() -> float:
        now = datetime.datetime.now(PACIFIC)
        midnight = datetime.datetime.combine(now.date() + datetime.timedelta(days=1), datetime.time(), PACIFIC)
        return max(0.0, (midnight.timestamp() - now.timestamp()) / 3600)

    def _roll_day(self):
        today = self._today()
        if today != self.day:
            self.day = today
            self.used.clear()
            self.exhausted.clear()

    def limits(self, model: str) -> dict[str, int]:
        model = _clean(model)
        base = dict(FLASH_LITE if "flash-lite" in model else FLASH)
        if model in self.learned_rpd:
            base["rpd"] = self.learned_rpd[model]
        return {**base, **self.overrides.get(model, {})}

    def _reserved_for_scout(self, rpd: int) -> int:
        """Requests that chat, news and reviews must leave for the scans still due today."""
        due = math.ceil(self.hours_until_reset() / max(0.25, self.scan_interval_hours))
        return min(due, int(rpd * SCOUT_SHARE))

    def acquire(self, model: str):
        """Books one request, or raises QuotaExceeded without contacting Google."""
        if not self.enabled:
            return
        self._roll_day()
        model, now = _clean(model), time.time()
        limit, used = self.limits(model), self.used.get(model, 0)

        if model in self.exhausted or used >= limit["rpd"]:
            raise QuotaExceeded(f"{model}: daily free limit reached ({used}/{limit['rpd']}).")
        if not _is_scout.get() and limit["rpd"] - used <= self._reserved_for_scout(limit["rpd"]):
            raise QuotaExceeded(f"{model}: remaining requests today are reserved for market scans.")
        recent = [t for t in self.recent.get(model, []) if now - t < 60]
        if now < self.paused_until.get(model, 0.0) or len(recent) >= limit["rpm"]:
            raise QuotaExceeded(f"{model}: per-minute limit reached.")

        self.recent[model] = recent + [now]
        self.used[model] = used + 1

    def refund(self, model: str):
        """Returns a booked request that never reached Google."""
        model = _clean(model)
        if self.used.get(model):
            self.used[model] -= 1

    def record_error(self, model: str, err: BaseException):
        if not self.enabled:
            return
        model, text = _clean(model), str(err)
        if _never_sent(err):
            self.refund(model)
        elif "429" in text or "RESOURCE_EXHAUSTED" in text.upper():
            if re.search(r"per_?day", text, re.IGNORECASE):
                self.exhausted.add(model)
                found = re.search(r"quota_?value\W+(\d+)", text, re.IGNORECASE)
                if found:
                    self.learned_rpd[model] = int(found.group(1))
                logger.warning(f"Google reports the daily limit of {model} is used up. Pausing it until midnight Pacific.")
            else:
                self.paused_until[model] = time.time() + 60

    def min_scan_interval_hours(self, model: str) -> float:
        """Shortest scan interval that keeps scheduled scans inside their share of the daily limit."""
        if not self.enabled:
            return 0.0
        return 24.0 / max(1.0, self.limits(model)["rpd"] * SCOUT_SHARE)

    def snapshot(self) -> dict[str, Any]:
        self._roll_day()
        return {
            "enabled": self.enabled,
            "hours_until_reset": round(self.hours_until_reset(), 1),
            "models": {
                m: {"used": n, "limit": self.limits(m)["rpd"], "exhausted": m in self.exhausted}
                for m, n in self.used.items()
            },
        }

    async def save(self):
        from engine.db import save_config_item

        try:
            await save_config_item(CONFIG_KEY, {
                "day": self.day, "used": self.used, "exhausted": sorted(self.exhausted), "learned_rpd": self.learned_rpd,
            })
        except Exception as e:
            logger.warning(f"Could not persist AI usage: {e}")

    async def load(self):
        """Restores today's count, so restarts cannot overspend the budget."""
        from engine.db import load_config_item

        data = await load_config_item(CONFIG_KEY) or {}
        self.learned_rpd = data.get("learned_rpd", {})
        if data.get("day") == self._today():
            self.used = data.get("used", {})
            self.exhausted = set(data.get("exhausted", []))


def _never_sent(err: BaseException | None) -> bool:
    """True for DNS and connection failures. Timeouts may have been processed, so they still count."""
    import httpx

    while err is not None:
        if isinstance(err, (ConnectionError, httpx.ConnectError)):
            return True
        if isinstance(err, OSError) and not isinstance(err, TimeoutError) and type(err).__name__.startswith("ClientConnector"):
            return True
        err = err.__cause__ or err.__context__
    return False


@contextlib.contextmanager
def scout_priority():
    """Marks AI calls inside the block as scheduled scans, which may use the reserved requests."""
    token = _is_scout.set(True)
    try:
        yield
    finally:
        _is_scout.reset(token)


ai_quota = AiQuota()
