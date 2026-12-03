"""Rate-limit-aware retry for googleapiclient.

Installed by main() at server start (and, on GOPM hosts, also by the
gopm_google_ratelimit.pth hook for ad-hoc scripts; install() is idempotent across
both because it checks the __gopm_ratelimit__ marker on HttpRequest.execute).
Wraps googleapiclient.http.HttpRequest.execute so a request Google REJECTED for a
per-minute / concurrency rate limit is re-sent after a backoff:

  * HTTP 429 (Sheets "Write requests per minute per user", RESOURCE_EXHAUSTED, ...)
  * HTTP 403 with reason rateLimitExceeded / userRateLimitExceeded, or
    "Quota exceeded ... per minute" (Gmail "Total Query Cost" units/min/user)

Never retried: daily limits (dailyLimitExceeded / "per day"), permission errors,
5xx, anything else. A rate-limited request was not executed by Google, so
re-sending it cannot duplicate a write.

Backoff: honors Retry-After when present, else exponential (2,4,8,16,32s capped)
with jitter (50-100% of the step). A process-wide cooldown makes concurrent
threads wait too, so parallel fetches stop hammering the quota. Total wait per
request is capped (GOPM_GAPI_RL_MAX_WAIT, default 75s, well under Hermes' 300s
MCP tool timeout). After a request exhausts its budget, rate-limit errors fail
fast for GOPM_GAPI_RL_FAILFAST seconds (default 30) so caller-side retry loops
(e.g. workspace-mcp's Gmail retries) don't compound waits.

Env: GOPM_GAPI_RL_DISABLE=1, GOPM_GAPI_RL_MAX_WAIT, GOPM_GAPI_RL_MAX_RETRIES (6),
     GOPM_GAPI_RL_BASE (2), GOPM_GAPI_RL_CAP (32), GOPM_GAPI_RL_FAILFAST (30).
"""
from __future__ import annotations

import email.utils
import json
import logging
import os
import random
import threading
import time

__version__ = "1.0"
log = logging.getLogger("gopm.google_ratelimit")

_RETRY_REASONS = {"ratelimitexceeded", "userratelimitexceeded", "rate_limit_exceeded",
                  "resource_exhausted"}
_DAILY_MARKERS = ("dailylimitexceeded", "per day", "units per day", "daily limit")

_lock = threading.Lock()
_cooldown_until = 0.0
_failfast_until = 0.0
_installed = False

# test hooks
_sleep = time.sleep
_now = time.monotonic
_rand = random.uniform


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _content_text(err) -> str:
    c = getattr(err, "content", b"") or b""
    if isinstance(c, bytes):
        c = c.decode("utf-8", "replace")
    return c


def _reasons(text: str) -> set[str]:
    out: set[str] = set()
    try:
        data = json.loads(text)
    except Exception:
        return out
    e = data.get("error") if isinstance(data, dict) else None
    if not isinstance(e, dict):
        return out
    if e.get("status"):
        out.add(str(e["status"]).lower())
    for item in e.get("errors") or []:
        if isinstance(item, dict) and item.get("reason"):
            out.add(str(item["reason"]).lower())
    for d in e.get("details") or []:
        if isinstance(d, dict) and d.get("reason"):
            out.add(str(d["reason"]).lower())
    return out


def is_rate_limited(err) -> bool:
    """True for per-minute/concurrency rate limits that are safe to re-send."""
    resp = getattr(err, "resp", None)
    try:
        status = int(getattr(resp, "status", 0) or 0)
    except (TypeError, ValueError):
        return False
    if status not in (403, 429):
        return False
    text = _content_text(err)
    low = text.lower()
    if any(m in low for m in _DAILY_MARKERS):
        return False
    if status == 429:
        return True
    reasons = _reasons(text)
    if reasons & _RETRY_REASONS:
        return True
    return "quota exceeded for quota metric" in low and "per minute" in low


def _retry_after(err) -> float | None:
    resp = getattr(err, "resp", None)
    if resp is None:
        return None
    try:
        val = resp.get("retry-after") or resp.get("Retry-After")
    except Exception:
        return None
    if not val:
        return None
    try:
        return max(0.0, float(val))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(val)
        return max(0.0, dt.timestamp() - time.time())
    except Exception:
        return None


def _wait_for_cooldown(deadline: float) -> None:
    while True:
        with _lock:
            wait = _cooldown_until - _now()
        if wait <= 0:
            return
        _sleep(min(wait, max(0.0, deadline - _now())) or 0.0)
        if _now() >= deadline:
            return


def _wrap(orig):
    def execute(self, *args, **kwargs):
        global _cooldown_until, _failfast_until
        max_wait = _env_float("GOPM_GAPI_RL_MAX_WAIT", 75)
        max_retries = int(_env_float("GOPM_GAPI_RL_MAX_RETRIES", 6))
        base = _env_float("GOPM_GAPI_RL_BASE", 2)
        cap = _env_float("GOPM_GAPI_RL_CAP", 32)
        start = _now()
        deadline = start + max_wait
        attempt = 0
        while True:
            _wait_for_cooldown(deadline)
            try:
                return orig(self, *args, **kwargs)
            except Exception as err:  # googleapiclient.errors.HttpError
                if not is_rate_limited(err):
                    raise
                now = _now()
                with _lock:
                    failfast = now < _failfast_until
                if failfast or attempt >= max_retries:
                    raise
                ra = _retry_after(err)
                step = min(cap, base * (2 ** attempt))
                delay = ra if ra is not None else _rand(step / 2, step)
                delay = min(delay, max(cap, 60.0))
                if now + delay > deadline:
                    with _lock:
                        _failfast_until = max(_failfast_until, now + _env_float("GOPM_GAPI_RL_FAILFAST", 30))
                    log.warning("[gopm-ratelimit] giving up on %s after %d retries (%.0fs budget)",
                                getattr(self, "methodId", "?"), attempt, max_wait)
                    raise
                attempt += 1
                with _lock:
                    _cooldown_until = max(_cooldown_until, now + delay)
                log.warning("[gopm-ratelimit] %s rate-limited (HTTP %s); retry %d/%d in %.1fs%s",
                            getattr(self, "methodId", "?"), getattr(err.resp, "status", "?"),
                            attempt, max_retries, delay, " (Retry-After)" if ra is not None else "")
                _sleep(delay)

    execute.__gopm_ratelimit__ = True
    execute.__wrapped__ = orig
    return execute


def install() -> bool:
    global _installed
    if _installed or os.environ.get("GOPM_GAPI_RL_DISABLE") == "1":
        return False
    try:
        from googleapiclient import http as gh
    except Exception:
        return False
    if getattr(gh.HttpRequest.execute, "__gopm_ratelimit__", False):
        _installed = True
        return False
    gh.HttpRequest.execute = _wrap(gh.HttpRequest.execute)
    _installed = True
    return True

