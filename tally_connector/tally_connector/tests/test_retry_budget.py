# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Regression tests for the retry budget split (docs/PHASE_0A_IMPLEMENTATION.md item 4).

The defect: every retryable failure consumed the same per-document attempt budget, so a
gateway outage longer than the backoff window (1+2+5+15+30+60x4 minutes, just under five
hours) turned every queued document into a permanent failure needing a manual retry.

These cover the decision logic. The wiring in process_sync_log needs a site, so it lives
in the integration tests.
"""

import unittest
from datetime import datetime
from unittest.mock import patch

from tally_connector.tally_connector.sync.errors import (
	ENDPOINT_DOWN_RETRY_MINUTES,
	MAX_ATTEMPTS,
	RETRY_BACKOFF_MINUTES,
	classify_failure,
	consumes_attempt_budget,
	endpoint_retry_datetime,
	is_endpoint_failure,
	next_retry_datetime,
	should_give_up,
)
from tally_connector.tally_connector.tally_client import (
	ERROR_AUTH,
	ERROR_PERMANENT,
	ERROR_TRANSIENT,
	TallyResponse,
)


class TestAttemptBudget(unittest.TestCase):
	def test_endpoint_failure_does_not_consume_budget(self):
		self.assertTrue(is_endpoint_failure(ERROR_TRANSIENT))
		self.assertFalse(consumes_attempt_budget(ERROR_TRANSIENT))

	def test_document_rejection_consumes_budget(self):
		self.assertFalse(is_endpoint_failure(ERROR_PERMANENT))
		self.assertTrue(consumes_attempt_budget(ERROR_PERMANENT))

	def test_auth_failure_consumes_budget(self):
		"""Auth is a configuration problem, not an outage: fail fast and tell someone."""
		self.assertFalse(is_endpoint_failure(ERROR_AUTH))
		self.assertTrue(consumes_attempt_budget(ERROR_AUTH))


class TestOutageDoesNotExhaustBudget(unittest.TestCase):
	"""The Friday-evening scenario that motivated the change."""

	def _outage_response(self, error: str, status: int | None = None) -> TallyResponse:
		return TallyResponse(ok=False, raw="", error=error, http_status=status, error_kind=ERROR_TRANSIENT)

	def test_tunnel_offline_is_not_charged(self):
		result = self._outage_response("Tunnel endpoint is offline (HTTP 404). Start ngrok", 404)
		self.assertFalse(consumes_attempt_budget(classify_failure(result)))

	def test_timeout_is_not_charged(self):
		result = self._outage_response("Timeout reaching Tally")
		self.assertFalse(consumes_attempt_budget(classify_failure(result)))

	def test_connection_refused_is_not_charged(self):
		result = self._outage_response("Could not reach Tally: connection refused")
		self.assertFalse(consumes_attempt_budget(classify_failure(result)))

	def test_gateway_5xx_is_not_charged(self):
		result = TallyResponse(ok=False, raw="", error="HTTP 502", http_status=502)
		self.assertFalse(consumes_attempt_budget(classify_failure(result)))

	def test_a_long_outage_never_reaches_the_give_up_threshold(self):
		"""
		Simulates repeated retries through an outage.

		Attempts must stay at zero however long it lasts, because none of these failures
		tell us anything about the document.
		"""
		attempts = 0
		outage = self._outage_response("Timeout reaching Tally")
		for _cycle in range(MAX_ATTEMPTS * 5):
			if consumes_attempt_budget(classify_failure(outage)):
				attempts += 1
		self.assertEqual(attempts, 0)
		self.assertFalse(should_give_up(attempts))

	def test_ledger_not_found_still_fails_fast(self):
		"""The split must not make genuinely bad documents retry forever."""
		rejected = TallyResponse(
			ok=False,
			raw="",
			error="Could not find Ledger 'Acme Supplies'",
			error_kind=ERROR_PERMANENT,
		)
		attempts = 0
		if consumes_attempt_budget(classify_failure(rejected)):
			attempts += 1
		self.assertEqual(attempts, 1)


class TestEndpointRetryCadence(unittest.TestCase):
	@patch("tally_connector.tally_connector.sync.errors.now_datetime")
	def test_endpoint_retry_uses_fixed_cadence(self, mock_now):
		mock_now.return_value = datetime(2026, 8, 24, 12, 0, 0)
		self.assertEqual(
			endpoint_retry_datetime(),
			datetime(2026, 8, 24, 12, ENDPOINT_DOWN_RETRY_MINUTES, 0),
		)

	def test_endpoint_cadence_matches_the_retry_cron(self):
		"""The scheduler runs every 5 minutes; a shorter cadence would never be honoured."""
		self.assertEqual(ENDPOINT_DOWN_RETRY_MINUTES, 5)

	@patch("tally_connector.tally_connector.sync.errors.now_datetime")
	def test_document_backoff_is_unchanged(self, mock_now):
		"""Per-document backoff behaviour is deliberately untouched by the split."""
		mock_now.return_value = datetime(2026, 8, 24, 12, 0, 0)
		self.assertEqual(next_retry_datetime(1), datetime(2026, 8, 24, 12, 1, 0))
		self.assertEqual(next_retry_datetime(3), datetime(2026, 8, 24, 12, 5, 0))
		self.assertEqual(RETRY_BACKOFF_MINUTES[-1], 60)


if __name__ == "__main__":
	unittest.main()
