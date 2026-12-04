"""Tests for the Pi-ported provider error tables in error_classifier.

Pattern data ported verbatim from Pi (MIT): packages/ai/src/utils/retry.ts:7-170.
Pi ships no retry.test.ts, so the cases below are built from table entries;
each asserts the category and retryable flag.
"""

from __future__ import annotations

from packages.llm_gateway.error_classifier import ErrorCategory, classify_error


class TestNonRetryableProviderLimits:
    def test_zhipu_1308_plan_limit_beats_rate_limit(self):
        # 1308 arrives as HTTP 429 but is a plan quota resetting after hours;
        # the Pi table must intercept before the local 429 rate-limit rule.
        result = classify_error('HTTP 429: {"code":1308,"message":"计划用量已达上限"}')
        assert result.category == ErrorCategory.PERMANENT
        assert result.should_retry is False

    def test_1308_with_retry_after_is_rate_limited(self):
        # W2 pins current behavior: an explicit retry_after (server-directed
        # Retry-After) outranks the Pi quota table, so the same 1308 payload
        # classifies RATE_LIMITED when a caller passes retry_after. The
        # production call site passes no retry_after, so 1308 stays PERMANENT.
        result = classify_error(
            'HTTP 429: {"code":1308,"message":"计划用量已达上限"}', retry_after=30
        )
        assert result.category == ErrorCategory.RATE_LIMITED
        assert result.should_retry is True
        assert result.retry_after == 30

    def test_1308_guard_rejects_longer_numbers(self):
        # (?![0-9]) in the ported fragment: 13080 must not match 1308.
        result = classify_error('{"code":13080}')
        assert result.category == ErrorCategory.UNKNOWN
        assert result.should_retry is False

    def test_openai_insufficient_quota(self):
        result = classify_error("Error code: insufficient_quota - out of credits")
        assert result.category == ErrorCategory.PERMANENT
        assert result.should_retry is False

    def test_opencode_monthly_usage_limit(self):
        result = classify_error("Monthly usage limit reached. Enable available balance usage.")
        assert result.category == ErrorCategory.PERMANENT
        assert result.should_retry is False

    def test_opencode_go_usage_limit_error_type(self):
        result = classify_error("HTTP 429 GoUsageLimitError for model gpt-5")
        assert result.category == ErrorCategory.PERMANENT
        assert result.should_retry is False

    def test_gateway_quota_exceeded_with_billing(self):
        result = classify_error("Upstream gateway: quota exceeded for this billing period")
        assert result.category == ErrorCategory.PERMANENT
        assert result.should_retry is False

    def test_subscription_sharing_usage_limit(self):
        result = classify_error("subscription_sharing_usage_limit_exceeded for gpt-5")
        assert result.category == ErrorCategory.PERMANENT
        assert result.should_retry is False

    def test_plain_billing_wording(self):
        result = classify_error("Your billing plan does not cover this model")
        assert result.category == ErrorCategory.PERMANENT
        assert result.should_retry is False


class TestRetryableProviderErrors:
    def test_openai_overloaded(self):
        result = classify_error("The engine is currently overloaded, please try again later")
        assert result.category == ErrorCategory.TRANSIENT
        assert result.should_retry is True

    def test_server_busy(self):
        result = classify_error("provider returned server_busy; try again shortly")
        assert result.category == ErrorCategory.TRANSIENT
        assert result.should_retry is True

    def test_grpc_resource_exhausted(self):
        result = classify_error("NVIDIA NIM grpc error: ResourceExhausted")
        assert result.category == ErrorCategory.TRANSIENT
        assert result.should_retry is True

    def test_retry_delay_cap_failure(self):
        result = classify_error("retry delay 120000ms exceeds maxAgentDelayMs (60000ms)")
        assert result.category == ErrorCategory.TRANSIENT
        assert result.should_retry is True

    def test_anthropic_api_error_event(self):
        result = classify_error(
            '{"type":"error","error":{"type":"api_error",'
            '"message":"Unable to complete this request right now."}}'
        )
        assert result.category == ErrorCategory.TRANSIENT
        assert result.should_retry is True

    def test_upstream_connect_failure(self):
        result = classify_error("upstream connect error while reading response headers")
        assert result.category == ErrorCategory.TRANSIENT
        assert result.should_retry is True

    def test_websocket_connection_limit(self):
        result = classify_error("websocket_connection_limit_reached after 60 minutes")
        assert result.category == ErrorCategory.TRANSIENT
        assert result.should_retry is True


class TestLocalClassificationsPreserved:
    def test_transient_rate_limit_429_still_retryable(self):
        result = classify_error("HTTP 429 Too Many Requests, slow down")
        assert result.category == ErrorCategory.RATE_LIMITED
        assert result.should_retry is True

    def test_network_connect_timeout_still_retryable(self):
        result = classify_error("Socket connect timeout after 30s")
        assert result.category == ErrorCategory.TIMEOUT
        assert result.should_retry is True

    def test_connection_refused_still_network(self):
        result = classify_error("Connection refused by upstream host")
        assert result.category == ErrorCategory.NETWORK
        assert result.should_retry is True

    def test_unrelated_error_still_unknown(self):
        result = classify_error("completely novel failure mode")
        assert result.category == ErrorCategory.UNKNOWN
        assert result.should_retry is False
