# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""A7: Test Connection retries a transient failure once and explains a lasting one."""

import unittest
from unittest.mock import patch

from tally_connector.tally_connector.tally_client import ERROR_AUTH, ERROR_TRANSIENT, TallyClient
from tally_connector.tally_connector.tests.fake_tally import FakeResponse, FakeTally

COMPANY = "Test Co"


class ProbeCase(unittest.TestCase):
	def setUp(self):
		self.tally = FakeTally(company=COMPANY)
		self.client = TallyClient(base_url="https://acme.ngrok-free.app", timeout=10)
		self.calls = 0
		# script[n] = how call n+1 behaves; after the script the gateway is healthy
		self.script = []

		def post(*args, **kwargs):
			self.calls += 1
			step = self.script[self.calls - 1] if self.calls <= len(self.script) else "ok"
			if step == "502tally":
				return FakeResponse(502, "<html><body>Tally gateway error</body></html>")
			self.tally.raise_timeout = step == "timeout"
			self.tally.offline = step == "offline"
			self.tally.force_status = {"502": 502, "401": 401}.get(step)
			return self.tally(*args, **kwargs)

		for p in (
			patch("tally_connector.tally_connector.tally_client.requests.post", post),
			patch("tally_connector.tally_connector.tally_client.time.sleep"),
		):
			p.start()
			self.addCleanup(p.stop)


class TestRetry(ProbeCase):
	def test_a_busy_moment_is_retried_and_succeeds(self):
		self.script = ["timeout"]
		result = self.client.test_connection(expected_company=COMPANY)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(self.calls, 2)

	def test_a_lasting_outage_is_tried_exactly_twice_and_explained(self):
		self.script = ["timeout", "timeout", "timeout"]
		result = self.client.test_connection(expected_company=COMPANY)
		self.assertFalse(result.ok)
		self.assertEqual(self.calls, 2, "one retry, not a loop")
		self.assertEqual(result.error_kind, ERROR_TRANSIENT)
		self.assertIn("busy or not reachable", result.error)
		self.assertIn("tried 2 times)", result.error)
		self.assertIn("Timeout reaching Tally", result.error, "the technical detail is kept")

	def test_a_tunnel_that_is_offline_is_retried_too(self):
		self.script = ["offline", "offline"]
		result = self.client.test_connection(expected_company=COMPANY)
		self.assertEqual(self.calls, 2)
		self.assertIn("busy or not reachable", result.error)

	def test_an_auth_failure_is_not_retried(self):
		self.script = ["401", "401"]
		result = self.client.test_connection(expected_company=COMPANY)
		self.assertEqual(self.calls, 1)
		self.assertEqual(result.error_kind, ERROR_AUTH)
		self.assertNotIn("busy or not reachable", result.error)

	def test_a_company_that_is_not_loaded_is_not_retried(self):
		result = self.client.test_connection(expected_company="Another Co")
		self.assertEqual(self.calls, 1)
		self.assertIn("is not loaded in Tally", result.error)

	def test_a_healthy_gateway_costs_one_request(self):
		result = self.client.test_connection(expected_company=COMPANY)
		self.assertTrue(result.ok)
		self.assertEqual(self.calls, 1)

	def test_retries_can_be_turned_off(self):
		self.script = ["timeout", "timeout"]
		result = self.client.test_connection(expected_company=COMPANY, retries=0)
		self.assertEqual(self.calls, 1)
		self.assertIn("tried 1 time)", result.error)


class TestUnscopedProbe(ProbeCase):
	"""No company configured yet: the probe must still not call a failed post 'connected'."""

	def test_a_502_page_that_mentions_tally_is_not_connected(self):
		# The old guard was `not ok and not raw`, so any body at all fell through to "connected".
		self.script = ["502tally", "502tally"]
		result = self.client.test_connection(expected_company="")
		self.assertFalse(result.ok)
		self.assertIn("busy or not reachable", result.error)

	def test_a_tunnel_offline_page_is_not_connected(self):
		self.script = ["offline", "offline"]
		result = self.client.test_connection(expected_company="")
		self.assertFalse(result.ok)

	def test_a_healthy_gateway_is_connected(self):
		result = self.client.test_connection(expected_company="")
		self.assertTrue(result.ok, result.error)


if __name__ == "__main__":
	unittest.main()
