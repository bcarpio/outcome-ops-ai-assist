# Copyright 2025-2026 OutcomeOps
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for shared/github_backoff ().

Covers:
- 403 with rate-limit body -> retry
- 403 with permissions body -> no retry
- 429 with Retry-After -> retry after honored delay
- X-RateLimit-Reset -> retry when delay is within budget
- Retry-After exceeds MAX_DELAY_S -> give up
- 5xx -> retry with exponential backoff
- 2xx -> no retry
- Non-retryable HTTPError bubbles from urllib wrapper
"""
import importlib
import os
import sys
import time
import urllib.error
from unittest.mock import MagicMock, patch


def _load(**envs):
    for k, v in envs.items():
        os.environ[k] = v
    if "outcomeops_github_backoff" in sys.modules:
        del sys.modules["outcomeops_github_backoff"]
    lambda_root = os.path.join(os.path.dirname(__file__), "../..")
    if lambda_root not in sys.path:
        sys.path.insert(0, lambda_root)
    return importlib.import_module("shared.github_backoff")


class TestClassifiers:
    def test_permissions_403_not_retryable(self):
        mod = _load()
        assert mod._looks_like_rate_limit(403, "Not authorized") is False

    def test_rate_limit_403_retryable(self):
        mod = _load()
        assert mod._looks_like_rate_limit(
            403, "API rate limit exceeded for user"
        ) is True

    def test_secondary_rate_limit_403_retryable(self):
        mod = _load()
        assert mod._looks_like_rate_limit(
            403, "You have exceeded a secondary rate limit"
        ) is True

    def test_should_retry_429_regardless_of_body(self):
        mod = _load()
        assert mod._should_retry_status(429, "") is True

    def test_should_retry_5xx(self):
        mod = _load()
        for code in (500, 502, 503, 504):
            assert mod._should_retry_status(code, "") is True

    def test_should_not_retry_400(self):
        mod = _load()
        assert mod._should_retry_status(400, "bad params") is False


class TestRetryDelay:
    def test_retry_after_honored(self):
        mod = _load(GITHUB_BACKOFF_MAX_DELAY_S="60")
        delay = mod._retry_delay({"Retry-After": "5"}, attempt=1)
        assert delay == 5.0

    def test_retry_after_over_max_returns_none(self):
        mod = _load(GITHUB_BACKOFF_MAX_DELAY_S="10")
        delay = mod._retry_delay({"Retry-After": "600"}, attempt=1)
        assert delay is None

    def test_ratelimit_reset_computes_from_now(self):
        mod = _load(GITHUB_BACKOFF_MAX_DELAY_S="120")
        reset = int(time.time()) + 3
        delay = mod._retry_delay(
            {"X-RateLimit-Reset": str(reset), "X-RateLimit-Remaining": "0"},
            attempt=1,
        )
        assert delay is not None
        assert 0 <= delay <= 4  # tolerance for test timing

    def test_ratelimit_reset_ignored_while_quota_remains(self):
        # Secondary-limit 403 with quota left: the reset is up to an hour
        # away and must not make the caller give up; use jittered backoff.
        mod = _load(GITHUB_BACKOFF_MAX_DELAY_S="120")
        delay = mod._retry_delay(
            {"X-RateLimit-Reset": str(int(time.time()) + 3600),
             "X-RateLimit-Remaining": "4999"},
            attempt=1,
        )
        assert delay is not None
        assert 0 <= delay <= 1

    def test_no_header_falls_back_to_backoff(self):
        mod = _load()
        delay = mod._retry_delay({}, attempt=1)
        assert delay is not None
        assert 0 <= delay <= 8


class TestGithubRequestWrapper:
    def test_2xx_returned_immediately(self):
        mod = _load()
        fake_resp = MagicMock(status_code=200, text="ok")
        fake_resp.headers = {}
        with patch("requests.request", return_value=fake_resp) as m:
            resp = mod.github_request("GET", "https://x")
        assert resp is fake_resp
        assert m.call_count == 1

    def test_rate_limit_403_retries_then_succeeds(self):
        mod = _load(GITHUB_BACKOFF_MAX_ATTEMPTS="3", GITHUB_BACKOFF_MAX_DELAY_S="60")
        bad = MagicMock(status_code=403, text="API rate limit exceeded")
        bad.headers = {"Retry-After": "0"}
        good = MagicMock(status_code=200, text="ok")
        good.headers = {}
        with patch("requests.request", side_effect=[bad, good]) as m, \
             patch("shared.github_backoff.time.sleep"):
            resp = mod.github_request("GET", "https://x")
        assert resp is good
        assert m.call_count == 2

    def test_permissions_403_not_retried(self):
        mod = _load(GITHUB_BACKOFF_MAX_ATTEMPTS="5")
        bad = MagicMock(status_code=403, text="Not authorized to access this")
        bad.headers = {}
        with patch("requests.request", return_value=bad) as m:
            resp = mod.github_request("GET", "https://x")
        assert resp is bad
        assert m.call_count == 1

    def test_gives_up_after_max_attempts(self):
        mod = _load(GITHUB_BACKOFF_MAX_ATTEMPTS="3", GITHUB_BACKOFF_MAX_DELAY_S="60")
        bad = MagicMock(status_code=429, text="")
        bad.headers = {"Retry-After": "0"}
        with patch("requests.request", return_value=bad) as m, \
             patch("shared.github_backoff.time.sleep"):
            resp = mod.github_request("GET", "https://x")
        assert resp.status_code == 429
        assert m.call_count == 3


class TestUrllibWrapper:
    def _http_error(self, code, body="", headers=None):
        # HTTPError extends urllib.error.URLError; kwargs must include hdrs+fp
        # for real HTTPError behavior. We fake .read() and .headers.
        fp = MagicMock()
        fp.read.return_value = body.encode() if isinstance(body, str) else body
        err = urllib.error.HTTPError(
            "https://x", code, "err", headers or {}, fp,
        )
        # Ensure read() works even after HTTPError constructor consumes it.
        err.read = lambda: body.encode() if isinstance(body, str) else body
        return err

    def test_2xx_returned_immediately(self):
        mod = _load()
        fake_resp = object()
        with patch(
            "shared.github_backoff.urllib.request.urlopen",
            return_value=fake_resp,
        ) as m:
            resp = mod.github_urllib_request(MagicMock(full_url="https://x"))
        assert resp is fake_resp
        assert m.call_count == 1

    def test_429_retries_then_succeeds(self):
        mod = _load(GITHUB_BACKOFF_MAX_ATTEMPTS="3", GITHUB_BACKOFF_MAX_DELAY_S="60")
        err = self._http_error(429, "", {"Retry-After": "0"})
        fake_resp = object()
        with patch(
            "shared.github_backoff.urllib.request.urlopen",
            side_effect=[err, fake_resp],
        ) as m, \
             patch("shared.github_backoff.time.sleep"):
            resp = mod.github_urllib_request(MagicMock(full_url="https://x"))
        assert resp is fake_resp
        assert m.call_count == 2

    def test_permissions_403_raises_immediately(self):
        mod = _load(GITHUB_BACKOFF_MAX_ATTEMPTS="5")
        err = self._http_error(403, "Not authorized", {})
        with patch(
            "shared.github_backoff.urllib.request.urlopen",
            side_effect=err,
        ) as m:
            try:
                mod.github_urllib_request(MagicMock(full_url="https://x"))
                assert False, "expected HTTPError"
            except urllib.error.HTTPError as raised:
                assert raised.code == 403
        assert m.call_count == 1

    def test_gives_up_and_raises_after_max_attempts(self):
        mod = _load(GITHUB_BACKOFF_MAX_ATTEMPTS="3", GITHUB_BACKOFF_MAX_DELAY_S="60")
        err = self._http_error(429, "", {"Retry-After": "0"})
        with patch(
            "shared.github_backoff.urllib.request.urlopen",
            side_effect=err,
        ) as m, \
             patch("shared.github_backoff.time.sleep"):
            try:
                mod.github_urllib_request(MagicMock(full_url="https://x"))
                assert False, "expected HTTPError"
            except urllib.error.HTTPError as raised:
                assert raised.code == 429
        assert m.call_count == 3


def _resp(status, text="", headers=None):
    r = MagicMock(status_code=status, text=text)
    r.headers = headers if headers is not None else {}
    return r


class TestIsRateLimited:
    def test_429_always(self):
        mod = _load()
        assert mod.is_rate_limited(429, "", {}) is True

    def test_non_403_never(self):
        mod = _load()
        assert mod.is_rate_limited(500, "rate limit", {"Retry-After": "1"}) is False

    def test_403_body_message(self):
        mod = _load()
        assert mod.is_rate_limited(
            403, "You have exceeded a secondary rate limit", {},
        ) is True

    def test_403_retry_after_header_case_insensitive(self):
        mod = _load()
        assert mod.is_rate_limited(403, "Forbidden", {"retry-after": "5"}) is True

    def test_403_remaining_zero(self):
        mod = _load()
        assert mod.is_rate_limited(
            403, "Forbidden", {"X-RateLimit-Remaining": "0"},
        ) is True

    def test_plain_permissions_403(self):
        mod = _load()
        assert mod.is_rate_limited(
            403, "Resource not accessible by integration",
            {"X-RateLimit-Remaining": "4999"},
        ) is False

    def test_non_mapping_headers_ignored(self):
        mod = _load()
        assert mod.is_rate_limited(403, "Forbidden", object()) is False


class TestRateLimitDelay:
    def test_retry_after(self):
        mod = _load()
        assert mod._rate_limit_delay({"Retry-After": "7"}, 1) == 7.0

    def test_bad_retry_after_falls_through_to_reset(self):
        mod = _load()
        with patch("shared.github_backoff.time.time", return_value=1000.0):
            delay = mod._rate_limit_delay(
                {"Retry-After": "soon", "X-RateLimit-Reset": "1012",
                 "X-RateLimit-Remaining": "0"}, 1,
            )
        assert delay == 12.0

    def test_reset_in_past_is_zero(self):
        mod = _load()
        with patch("shared.github_backoff.time.time", return_value=2000.0):
            assert mod._rate_limit_delay(
                {"X-RateLimit-Reset": "1000", "X-RateLimit-Remaining": "0"}, 1,
            ) == 0.0

    def test_bad_reset_falls_back(self):
        mod = _load()
        assert mod._rate_limit_delay(
            {"X-RateLimit-Reset": "x", "X-RateLimit-Remaining": "0"}, 1,
        ) == 20.0

    def test_reset_ignored_while_quota_remains(self):
        # Secondary-limit 403: GitHub still sends X-RateLimit-Reset (up to an
        # hour away) with quota left. Use the doubling fallback, not the reset.
        mod = _load()
        with patch("shared.github_backoff.time.time", return_value=1000.0):
            delay = mod._rate_limit_delay(
                {"X-RateLimit-Reset": "4600", "X-RateLimit-Remaining": "4999"}, 1,
            )
        assert delay == 20.0

    def test_reset_ignored_without_remaining_header(self):
        mod = _load()
        with patch("shared.github_backoff.time.time", return_value=1000.0):
            assert mod._rate_limit_delay({"X-RateLimit-Reset": "4600"}, 2) == 40.0

    def test_fallback_doubles(self):
        mod = _load()
        assert mod._rate_limit_delay({}, 1) == 20.0
        assert mod._rate_limit_delay({}, 2) == 40.0


class TestRetryBudget:
    def test_take_and_reset(self):
        mod = _load()
        b = mod.RetryBudget(10)
        assert b.take(6) is True
        assert b.take(6) is False
        assert b.remaining_s == 4.0
        b.reset()
        assert b.remaining_s == 10.0


class TestSendWithRateLimitRetry:
    def test_success_no_retry(self):
        mod = _load()
        ok = _resp(201)
        send = MagicMock(return_value=ok)
        sleep = MagicMock()
        assert mod.send_with_rate_limit_retry(send, label="x", sleep=sleep) is ok
        assert send.call_count == 1
        sleep.assert_not_called()

    def test_non_int_status_returned_as_is(self):
        mod = _load()
        weird = MagicMock()
        send = MagicMock(return_value=weird)
        assert mod.send_with_rate_limit_retry(send, label="x") is weird
        assert send.call_count == 1

    def test_secondary_403_retries_with_retry_after(self):
        mod = _load()
        bad = _resp(403, "Forbidden", {"Retry-After": "7"})
        ok = _resp(201)
        send = MagicMock(side_effect=[bad, ok])
        sleep = MagicMock()
        log = MagicMock()
        out = mod.send_with_rate_limit_retry(
            send, label="POST c", sleep=sleep, log=log, log_prefix="[p]",
        )
        assert out is ok
        sleep.assert_called_once_with(7.0)
        assert log.warning.call_args.args[1] == "[p]"

    def test_permissions_403_not_retried(self):
        mod = _load()
        bad = _resp(403, "Resource not accessible by integration")
        send = MagicMock(return_value=bad)
        sleep = MagicMock()
        assert mod.send_with_rate_limit_retry(send, label="x", sleep=sleep) is bad
        assert send.call_count == 1
        sleep.assert_not_called()

    def test_5xx_not_retried(self):
        mod = _load()
        bad = _resp(502)
        send = MagicMock(return_value=bad)
        assert mod.send_with_rate_limit_retry(send, label="x", sleep=MagicMock()) is bad
        assert send.call_count == 1

    def test_gives_up_after_max_attempts(self):
        mod = _load()
        bad = _resp(429, "", {"Retry-After": "1"})
        send = MagicMock(return_value=bad)
        sleep = MagicMock()
        out = mod.send_with_rate_limit_retry(
            send, label="x", max_attempts=3, sleep=sleep,
        )
        assert out is bad
        assert send.call_count == 3
        assert sleep.call_count == 2

    def test_delay_over_cap_gives_up_without_sleep(self):
        mod = _load()
        bad = _resp(403, "", {"Retry-After": "3600"})
        send = MagicMock(return_value=bad)
        sleep = MagicMock()
        out = mod.send_with_rate_limit_retry(
            send, label="x", max_delay_s=60, sleep=sleep,
        )
        assert out is bad
        assert send.call_count == 1
        sleep.assert_not_called()

    def test_budget_exhausted_gives_up(self):
        mod = _load()
        budget = mod.RetryBudget(10)
        bad = _resp(429, "", {"Retry-After": "8"})
        send = MagicMock(return_value=bad)
        sleep = MagicMock()
        out = mod.send_with_rate_limit_retry(
            send, label="x", max_attempts=3, budget=budget, sleep=sleep,
        )
        assert out is bad
        # First 8 s wait fits the 10 s budget, the second does not.
        assert send.call_count == 2
        sleep.assert_called_once_with(8.0)
        assert budget.remaining_s == 2.0

    def test_default_sleep_is_time_sleep(self):
        mod = _load()
        bad = _resp(429, "", {"Retry-After": "0"})
        ok = _resp(200)
        send = MagicMock(side_effect=[bad, ok])
        with patch("shared.github_backoff.time.sleep") as ts:
            assert mod.send_with_rate_limit_retry(send, label="x") is ok
        ts.assert_called_once_with(0.0)

    def test_send_exception_propagates(self):
        mod = _load()
        send = MagicMock(side_effect=RuntimeError("conn reset"))
        try:
            mod.send_with_rate_limit_retry(send, label="x")
            assert False, "expected RuntimeError"
        except RuntimeError:
            pass
        assert send.call_count == 1

    def test_zero_attempts_sends_nothing(self):
        mod = _load()
        send = MagicMock()
        assert mod.send_with_rate_limit_retry(send, label="x", max_attempts=0) is None
        send.assert_not_called()
