"""Unit tests for core.google_ratelimit (moved from the GOPM kit's .pth module).
Uses googleapiclient's real HttpRequest/HttpMockSequence; only sleep is faked."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))
import core.google_ratelimit as rl  # noqa: E402
from googleapiclient import http as gh  # noqa: E402
from googleapiclient.errors import HttpError  # noqa: E402
from googleapiclient.model import JsonModel  # noqa: E402

SHEETS_429 = json.dumps({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message":
    "Quota exceeded for quota metric 'Write requests' and limit 'Write requests per minute per user' "
    "of service 'sheets.googleapis.com' for consumer 'project_number:911001060585'."}})
GMAIL_403_RL = json.dumps({"error": {"code": 403, "message": "Quota exceeded for quota metric 'Total Query Cost' "
    "and limit 'Units per minute per user' of service 'gmail.googleapis.com'",
    "errors": [{"reason": "rateLimitExceeded", "domain": "usageLimits"}]}})
GMAIL_403_DAILY = json.dumps({"error": {"code": 403, "message": "Daily Limit Exceeded",
    "errors": [{"reason": "dailyLimitExceeded"}]}})
PERM_403 = json.dumps({"error": {"code": 403, "status": "PERMISSION_DENIED",
    "message": "The caller does not have permission"}})
OK = json.dumps({"updatedCells": 1})


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(round(s, 3))
        self.t += s


def make_request(seq):
    http = gh.HttpMockSequence(seq)
    req = gh.HttpRequest(http, JsonModel().response, "https://sheets.googleapis.com/v4/x",
                         method="PUT", body="{}", headers={}, methodId="sheets.spreadsheets.values.update")
    return req, http


class T(unittest.TestCase):
    def setUp(self):
        rl.install()
        self.clock = Clock()
        rl._now, rl._sleep = self.clock.now, self.clock.sleep
        rl._rand = lambda a, b: b  # deterministic upper bound
        rl._cooldown_until = rl._failfast_until = 0.0
        for k in list(os.environ):
            if k.startswith("GOPM_GAPI_RL_"):
                del os.environ[k]

    def test_installed(self):
        self.assertTrue(getattr(gh.HttpRequest.execute, "__gopm_ratelimit__", False))

    def test_sheets_429_retries_then_succeeds(self):
        req, http = make_request([({"status": "429"}, SHEETS_429), ({"status": "429"}, SHEETS_429),
                                  ({"status": "200"}, OK)])
        self.assertEqual(req.execute(), {"updatedCells": 1})
        self.assertEqual(self.clock.sleeps, [2, 4])
        self.assertEqual(http.follow_redirects, True)  # sanity: mock consumed
        self.assertEqual(len(http._iterable), 0)

    def test_retry_after_header_honored(self):
        req, _ = make_request([({"status": "429", "retry-after": "7"}, SHEETS_429), ({"status": "200"}, OK)])
        req.execute()
        self.assertEqual(self.clock.sleeps, [7.0])

    def test_gmail_403_rate_limit_retried(self):
        req, _ = make_request([({"status": "403"}, GMAIL_403_RL), ({"status": "200"}, OK)])
        req.execute()
        self.assertEqual(self.clock.sleeps, [2])

    def test_daily_and_permission_not_retried(self):
        for body in (GMAIL_403_DAILY, PERM_403):
            req, _ = make_request([({"status": "403"}, body), ({"status": "200"}, OK)])
            with self.assertRaises(HttpError):
                req.execute()
        self.assertEqual(self.clock.sleeps, [])

    def test_5xx_not_retried_by_patch(self):
        req, _ = make_request([({"status": "500"}, "{}"), ({"status": "200"}, OK)])
        with self.assertRaises(HttpError):
            req.execute()
        self.assertEqual(self.clock.sleeps, [])

    def test_budget_exhausted_raises_then_failfast(self):
        os.environ["GOPM_GAPI_RL_MAX_WAIT"] = "20"
        req, _ = make_request([({"status": "429"}, SHEETS_429)] * 10)
        with self.assertRaises(HttpError):
            req.execute()
        self.assertEqual(self.clock.sleeps, [2, 4, 8])  # next (16) would exceed 20s budget
        n = len(self.clock.sleeps)
        req2, _ = make_request([({"status": "429"}, SHEETS_429), ({"status": "200"}, OK)])
        with self.assertRaises(HttpError):  # fail-fast window: no compounding waits
            req2.execute()
        self.assertEqual(len(self.clock.sleeps), n)

    def test_cooldown_shared_across_requests(self):
        rl._cooldown_until = self.clock.t + 5
        req, _ = make_request([({"status": "200"}, OK)])
        req.execute()
        self.assertEqual(self.clock.sleeps, [5])

    def test_disable_env(self):
        self.assertFalse(rl.install())  # idempotent: already installed


if __name__ == "__main__":
    unittest.main(verbosity=2)
