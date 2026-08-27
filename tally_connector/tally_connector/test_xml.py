# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

import unittest
from unittest.mock import MagicMock, patch

from tally_connector.tally_connector.sync.errors import (
	MAX_ATTEMPTS,
	RETRY_BACKOFF_MINUTES,
	classify_failure,
	next_retry_datetime,
	should_give_up,
)
from tally_connector.tally_connector.tally_client import (
	ERROR_AUTH,
	ERROR_PERMANENT,
	ERROR_TRANSIENT,
	TallyClient,
	TallyResponse,
	normalize_base_url,
	parse_tally_response,
)
from tally_connector.tally_connector.xml_builder import (
	build_payment_voucher_xml,
	make_remote_id,
	tally_date,
	xml_text,
)


class TestXmlBuilder(unittest.TestCase):
	def test_tally_date(self):
		self.assertEqual(tally_date("2026-08-18"), "20260818")
		self.assertEqual(tally_date("20260818"), "20260818")

	def test_xml_escape(self):
		self.assertIn("&amp;", xml_text("A & B"))
		self.assertIn("&lt;", xml_text("<x>"))

	def test_payment_xml_contains_proven_shape(self):
		xml = build_payment_voucher_xml(
			company="POC Test Company",
			date="2026-08-18",
			party_ledger="POC Test Party",
			cash_ledger="Cash",
			amount=1000,
			narration="ERPNext Payment Entry ACC-PAY-0001",
		)
		self.assertIn("<VOUCHERTYPENAME>Payment</VOUCHERTYPENAME>", xml)
		self.assertIn("<PARTYLEDGERNAME>POC Test Party</PARTYLEDGERNAME>", xml)
		self.assertIn("<AMOUNT>-1000.00</AMOUNT>", xml)
		self.assertIn("<AMOUNT>1000.00</AMOUNT>", xml)
		self.assertIn("<SVCURRENTCOMPANY>POC Test Company</SVCURRENTCOMPANY>", xml)
		self.assertIn("<DATE>20260818</DATE>", xml)
		self.assertNotIn("REMOTEID=", xml)

	def test_payment_xml_includes_remote_id(self):
		remote_id = make_remote_id("POC Test Company", "ACC-PAY-0001")
		self.assertEqual(remote_id, "ERPNEXT-POC-Test-Company-ACC-PAY-0001")
		xml = build_payment_voucher_xml(
			company="POC Test Company",
			date="2026-08-18",
			party_ledger="POC Test Party",
			cash_ledger="Cash",
			amount=1000,
			narration="ERPNext Payment Entry ACC-PAY-0001",
			remote_id=remote_id,
		)
		self.assertIn(f'REMOTEID="{remote_id}"', xml)

	def test_ledger_xml_supplier_shape(self):
		from tally_connector.tally_connector.xml_builder import build_ledger_create_xml, make_ledger_remote_id

		remote_id = make_ledger_remote_id("POC Test Company", "Supplier", "SUP-0001")
		xml = build_ledger_create_xml(
			company="POC Test Company",
			ledger_name="Acme Supplies",
			parent="Sundry Creditors",
			remote_id=remote_id,
		)
		self.assertIn("<REPORTNAME>All Masters</REPORTNAME>", xml)
		self.assertIn("<SVCURRENTCOMPANY>POC Test Company</SVCURRENTCOMPANY>", xml)
		self.assertIn("<NAME>Acme Supplies</NAME>", xml)
		self.assertIn("<PARENT>Sundry Creditors</PARENT>", xml)
		self.assertIn(f'REMOTEID="{remote_id}"', xml)
		self.assertIn('Action="Create"', xml)

	def test_ledger_xml_customer_parent(self):
		from tally_connector.tally_connector.xml_builder import build_ledger_create_xml

		xml = build_ledger_create_xml(
			company="POC Test Company",
			ledger_name="Buyer Co",
			parent="Sundry Debtors",
		)
		self.assertIn("<PARENT>Sundry Debtors</PARENT>", xml)
		self.assertNotIn("REMOTEID=", xml)


class TestParseTallyResponse(unittest.TestCase):
	def test_parse_created_response(self):
		raw = """<ENVELOPE><BODY><DATA><IMPORTRESULT>
			<CREATED>1</CREATED><ALTERED>0</ALTERED><ERRORS>0</ERRORS>
			<LASTVCHID>12345</LASTVCHID>
		</IMPORTRESULT></DATA></BODY></ENVELOPE>"""
		result = parse_tally_response(raw)
		self.assertTrue(result.ok)
		self.assertEqual(result.guid, "12345")
		self.assertEqual(result.created, 1)

	def test_parse_altered_response(self):
		raw = """<RESPONSE>
			<CREATED>0</CREATED><ALTERED>1</ALTERED><ERRORS>0</ERRORS>
			<LASTVCHID>7</LASTVCHID>
		</RESPONSE>"""
		result = parse_tally_response(raw)
		self.assertTrue(result.ok)
		self.assertEqual(result.guid, "7")
		self.assertEqual(result.altered, 1)

	def test_parse_ledger_created_with_lastmasterid(self):
		raw = """<ENVELOPE><BODY><DATA><IMPORTRESULT>
			<CREATED>1</CREATED><ALTERED>0</ALTERED><ERRORS>0</ERRORS>
			<LASTMASTERID>42</LASTMASTERID>
		</IMPORTRESULT></DATA></BODY></ENVELOPE>"""
		result = parse_tally_response(raw)
		self.assertTrue(result.ok)
		self.assertEqual(result.guid, "42")
		self.assertEqual(result.created, 1)

	def test_parse_lineerror(self):
		raw = """<ENVELOPE><BODY>
			<CREATED>0</CREATED><ERRORS>1</ERRORS>
			<LINEERROR>Could not find ledger</LINEERROR>
		</BODY></ENVELOPE>"""
		result = parse_tally_response(raw)
		self.assertFalse(result.ok)
		self.assertIn("Could not find ledger", result.error)
		self.assertEqual(result.error_kind, ERROR_PERMANENT)


class TestNormalizeBaseUrl(unittest.TestCase):
	def test_https_tunnel_no_port_append(self):
		client = TallyClient(base_url="https://acme.ngrok-free.app", timeout=45)
		self.assertEqual(client.endpoint, "https://acme.ngrok-free.app")

	def test_lan_with_port_preserved(self):
		client = TallyClient(base_url="http://192.168.1.10:9000")
		self.assertEqual(client.endpoint, "http://192.168.1.10:9000")

	def test_normalize_adds_http_scheme(self):
		self.assertEqual(normalize_base_url("192.168.1.10:9000"), "http://192.168.1.10:9000")

	def test_strips_trailing_slash(self):
		self.assertEqual(normalize_base_url("https://acme.example/"), "https://acme.example")


class TestTallyClientHeaders(unittest.TestCase):
	def test_merges_auth_headers(self):
		client = TallyClient(
			base_url="https://acme.ngrok-free.app",
			extra_headers={"Authorization": "Basic abc", "ngrok-skip-browser-warning": "true"},
		)
		headers = client._request_headers()
		self.assertEqual(headers["Content-Type"], "text/xml; charset=utf-8")
		self.assertEqual(headers["Authorization"], "Basic abc")
		self.assertEqual(headers["ngrok-skip-browser-warning"], "true")

	@patch("tally_connector.tally_connector.tally_client.requests.post")
	def test_401_is_auth_kind(self, mock_post):
		mock_resp = MagicMock()
		mock_resp.status_code = 401
		mock_resp.text = "Unauthorized"
		mock_post.return_value = mock_resp
		client = TallyClient(base_url="https://acme.ngrok-free.app", extra_headers={"Authorization": "x"})
		result = client.post_xml("<ENVELOPE/>")
		self.assertFalse(result.ok)
		self.assertEqual(result.error_kind, ERROR_AUTH)
		self.assertEqual(result.http_status, 401)

	@patch("tally_connector.tally_connector.tally_client.requests.post")
	def test_502_is_transient(self, mock_post):
		mock_resp = MagicMock()
		mock_resp.status_code = 502
		mock_resp.text = "Bad Gateway"
		mock_post.return_value = mock_resp
		client = TallyClient(base_url="https://acme.ngrok-free.app")
		result = client.post_xml("<ENVELOPE/>")
		self.assertFalse(result.ok)
		self.assertEqual(result.error_kind, ERROR_TRANSIENT)

	@patch("tally_connector.tally_connector.tally_client.requests.post")
	def test_ngrok_offline_404_is_transient(self, mock_post):
		"""When agent is stopped, ngrok edge returns 404 HTML (ERR_NGROK_3200)."""
		mock_resp = MagicMock()
		mock_resp.status_code = 404
		mock_resp.text = """<!DOCTYPE html>
<html lang="en-US">
  <head>
    <meta name="author" content="ngrok">
    <noscript>The endpoint acme.ngrok-free.dev is offline. (ERR_NGROK_3200)</noscript>
  </head>
  <body>The endpoint is offline.</body>
</html>"""
		mock_post.return_value = mock_resp
		client = TallyClient(base_url="https://acme.ngrok-free.dev")
		result = client.post_xml("<ENVELOPE/>")
		self.assertFalse(result.ok)
		self.assertEqual(result.error_kind, ERROR_TRANSIENT)
		self.assertEqual(result.http_status, 404)
		self.assertIn("offline", result.error.lower())

	@patch("tally_connector.tally_connector.tally_client.requests.post")
	def test_success_lastvchid(self, mock_post):
		mock_resp = MagicMock()
		mock_resp.status_code = 200
		mock_resp.text = """<ENVELOPE><BODY><DATA><IMPORTRESULT>
			<CREATED>1</CREATED><ALTERED>0</ALTERED><ERRORS>0</ERRORS>
			<LASTVCHID>99</LASTVCHID>
		</IMPORTRESULT></DATA></BODY></ENVELOPE>"""
		mock_post.return_value = mock_resp
		client = TallyClient(base_url="http://192.168.1.10:9000")
		result = client.post_xml("<ENVELOPE/>")
		self.assertTrue(result.ok)
		self.assertEqual(result.guid, "99")
		# Ensure no forced :port append on full URL
		args, kwargs = mock_post.call_args
		self.assertEqual(args[0], "http://192.168.1.10:9000")


class TestErrorClassification(unittest.TestCase):
	def test_auth(self):
		r = TallyResponse(ok=False, raw="", error="HTTP 401", http_status=401, error_kind=ERROR_AUTH)
		self.assertEqual(classify_failure(r), ERROR_AUTH)

	def test_transient_timeout(self):
		r = TallyResponse(ok=False, raw="", error="Timeout reaching Tally", error_kind=ERROR_TRANSIENT)
		self.assertEqual(classify_failure(r), ERROR_TRANSIENT)

	def test_permanent_lineerror(self):
		r = TallyResponse(ok=False, raw="", error="Could not find ledger", error_kind=ERROR_PERMANENT)
		self.assertEqual(classify_failure(r), ERROR_PERMANENT)

	def test_ngrok_offline_message_is_transient(self):
		r = TallyResponse(
			ok=False,
			raw="ERR_NGROK_3200 offline",
			error="Tunnel endpoint is offline (HTTP 404). Start ngrok",
			http_status=404,
			error_kind=ERROR_TRANSIENT,
		)
		self.assertEqual(classify_failure(r), ERROR_TRANSIENT)

	def test_backoff_schedule(self):
		self.assertEqual(RETRY_BACKOFF_MINUTES[0], 1)
		self.assertEqual(RETRY_BACKOFF_MINUTES[-1], 60)
		self.assertTrue(should_give_up(MAX_ATTEMPTS))
		self.assertFalse(should_give_up(1))

	@patch("tally_connector.tally_connector.sync.errors.now_datetime")
	def test_next_retry_datetime(self, mock_now):
		from datetime import datetime

		mock_now.return_value = datetime(2026, 8, 24, 12, 0, 0)
		nxt = next_retry_datetime(1)
		self.assertEqual(nxt, datetime(2026, 8, 24, 12, 1, 0))
		nxt5 = next_retry_datetime(3)
		self.assertEqual(nxt5, datetime(2026, 8, 24, 12, 5, 0))


if __name__ == "__main__":
	unittest.main()
