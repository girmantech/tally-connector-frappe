# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Regression tests for the Phase 0A transport hardening (see docs/PHASE_0A_IMPLEMENTATION.md)."""

import unittest
from unittest.mock import patch

from tally_connector.tally_connector.tally_client import (
	ERROR_PERMANENT,
	TallyClient,
	extract_tag,
	is_link_local_hostname,
	parse_tally_response,
	validate_gateway_url,
)
from tally_connector.tally_connector.tests.fake_tally import FakeTally


class TestValidateGatewayUrl(unittest.TestCase):
	"""The gateway URL is where the tunnel auth secrets get sent, so it is validated first."""

	def test_allows_private_http(self):
		self.assertEqual(
			validate_gateway_url("http://192.168.1.10:9000"),
			"http://192.168.1.10:9000",
		)

	def test_allows_localhost_http(self):
		self.assertEqual(validate_gateway_url("http://127.0.0.1:9000"), "http://127.0.0.1:9000")

	def test_allows_public_https(self):
		self.assertEqual(
			validate_gateway_url("https://acme.ngrok-free.app"),
			"https://acme.ngrok-free.app",
		)

	def test_rejects_public_http(self):
		with self.assertRaises(ValueError) as ctx:
			validate_gateway_url("http://acme.example.com")
		self.assertIn("https", str(ctx.exception).lower())

	def test_rejects_link_local_metadata_address(self):
		"""169.254.169.254 is the cloud instance-metadata endpoint, a standard SSRF target."""
		with self.assertRaises(ValueError):
			validate_gateway_url("http://169.254.169.254")

	def test_rejects_non_http_scheme(self):
		with self.assertRaises(ValueError):
			validate_gateway_url("file:///etc/passwd")

	def test_rejects_empty(self):
		with self.assertRaises(ValueError):
			validate_gateway_url("")

	def test_link_local_helper(self):
		self.assertTrue(is_link_local_hostname("169.254.169.254"))
		self.assertFalse(is_link_local_hostname("169.253.1.1"))
		self.assertFalse(is_link_local_hostname("192.168.1.10"))


class TestRedirectsRefused(unittest.TestCase):
	"""requests strips Authorization across hosts but not custom headers, so 3xx is refused."""

	def setUp(self):
		self.tally = FakeTally()
		patcher = patch("tally_connector.tally_connector.tally_client.requests.post", self.tally)
		patcher.start()
		self.addCleanup(patcher.stop)

	def test_client_sends_allow_redirects_false(self):
		client = TallyClient(base_url="https://acme.ngrok-free.app")
		client.post_xml("<ENVELOPE/>")
		self.assertIs(self.tally.requests[0]["allow_redirects"], False)

	def test_redirect_is_reported_as_configuration_error(self):
		self.tally.redirect_to = "https://elsewhere.example"
		client = TallyClient(base_url="https://acme.ngrok-free.app")
		result = client.post_xml("<ENVELOPE/>")

		self.assertFalse(result.ok)
		self.assertEqual(result.error_kind, ERROR_PERMANENT)
		self.assertEqual(result.http_status, 302)
		self.assertIn("redirect", result.error.lower())

	def test_bad_url_is_rejected_before_any_request_is_made(self):
		client = TallyClient(base_url="http://169.254.169.254")
		result = client.post_xml("<ENVELOPE/>")

		self.assertFalse(result.ok)
		self.assertEqual(result.error_kind, ERROR_PERMANENT)
		self.assertEqual(self.tally.requests, [], "no request should reach the network")


class TestResponseParsing(unittest.TestCase):
	def test_collects_every_lineerror(self):
		"""Tally emits one LINEERROR per rejected line; the later ones are often the useful ones."""
		raw = """<ENVELOPE><BODY><DATA><IMPORTRESULT>
			<CREATED>0</CREATED><ALTERED>0</ALTERED><ERRORS>2</ERRORS>
			<LINEERROR>Could not find Ledger 'Acme Supplies'</LINEERROR>
			<LINEERROR>Could not find Ledger 'HDFC Bank'</LINEERROR>
		</IMPORTRESULT></DATA></BODY></ENVELOPE>"""
		result = parse_tally_response(raw)

		self.assertFalse(result.ok)
		self.assertIn("Acme Supplies", result.error)
		self.assertIn("HDFC Bank", result.error)

	def test_deduplicates_repeated_lineerror(self):
		raw = """<ENVELOPE><BODY><DATA><IMPORTRESULT>
			<CREATED>0</CREATED><ERRORS>2</ERRORS>
			<LINEERROR>Ledger not found</LINEERROR>
			<LINEERROR>Ledger not found</LINEERROR>
		</IMPORTRESULT></DATA></BODY></ENVELOPE>"""
		result = parse_tally_response(raw)
		self.assertEqual(result.error.count("Ledger not found"), 1)

	def test_guid_is_scoped_to_importresult(self):
		"""A MASTERID elsewhere in the envelope must not be recorded as this voucher's id."""
		raw = """<ENVELOPE><BODY>
			<SOMEOTHERBLOCK><MASTERID>999</MASTERID></SOMEOTHERBLOCK>
			<DATA><IMPORTRESULT>
				<CREATED>1</CREATED><ALTERED>0</ALTERED><ERRORS>0</ERRORS>
				<LASTVCHID>42</LASTVCHID>
			</IMPORTRESULT></DATA>
		</BODY></ENVELOPE>"""
		result = parse_tally_response(raw)

		self.assertTrue(result.ok, result.error)
		self.assertEqual(result.guid, "42")

	def test_lastvchid_preferred_over_generic_guid(self):
		raw = """<ENVELOPE><BODY><DATA><IMPORTRESULT>
			<CREATED>1</CREATED><ERRORS>0</ERRORS>
			<GUID>some-guid-shaped-thing</GUID>
			<LASTVCHID>7</LASTVCHID>
		</IMPORTRESULT></DATA></BODY></ENVELOPE>"""
		self.assertEqual(parse_tally_response(raw).guid, "7")

	def test_namespaced_tags_are_found(self):
		"""TALLYMESSAGE carries xmlns:UDF; a namespace must not hide a tag."""
		raw = """<ENVELOPE xmlns:UDF="TallyUDF"><BODY><DATA><IMPORTRESULT>
			<CREATED>1</CREATED><ALTERED>0</ALTERED><ERRORS>0</ERRORS>
			<LASTVCHID>11</LASTVCHID>
		</IMPORTRESULT></DATA></BODY></ENVELOPE>"""
		result = parse_tally_response(raw)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(result.guid, "11")

	def test_recovers_from_unescaped_ampersand(self):
		"""Tally narrations routinely contain a bare & which is not valid XML."""
		raw = """<ENVELOPE><BODY><DATA><IMPORTRESULT>
			<CREATED>1</CREATED><ALTERED>0</ALTERED><ERRORS>0</ERRORS>
			<LASTVCHID>13</LASTVCHID>
			<NARRATION>Smith & Sons payment</NARRATION>
		</IMPORTRESULT></DATA></BODY></ENVELOPE>"""
		result = parse_tally_response(raw)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(result.guid, "13")

	def test_case_insensitive_tag_lookup(self):
		self.assertEqual(
			extract_tag("<a><CurrentCompany>Acme</CurrentCompany></a>", "CURRENTCOMPANY"), "Acme"
		)

	def test_empty_response_is_permanent_failure(self):
		result = parse_tally_response("")
		self.assertFalse(result.ok)
		self.assertEqual(result.error_kind, ERROR_PERMANENT)

	def test_garbage_response_is_permanent_failure(self):
		result = parse_tally_response("not xml at all")
		self.assertFalse(result.ok)
		self.assertEqual(result.error_kind, ERROR_PERMANENT)


if __name__ == "__main__":
	unittest.main()
