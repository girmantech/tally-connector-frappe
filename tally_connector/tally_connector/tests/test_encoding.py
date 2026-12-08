# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
The gateway talks UTF-16. In UTF-8 it stored "₹" as "â‚¹" and exported "?" for every
non-ASCII character, currency symbols included (verified live, TallyPrime 7.1, 2026-11-26).
"""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tally_connector.tally_connector.tally_client import (
	REQUEST_CONTENT_TYPE,
	TallyClient,
	encode_request,
	response_text,
)
from tally_connector.tally_connector.tests.fake_tally import FakeTally
from tally_connector.tally_connector.xml_builder import build_payment_voucher_xml

TEXT = "Freight ₹ 100 – €5 to Müller"


class TestWire(unittest.TestCase):
	def test_a_request_is_utf16_with_a_byte_order_mark(self):
		body = encode_request(f"<X>{TEXT}</X>")
		self.assertIn(body[:2], (b"\xff\xfe", b"\xfe\xff"))
		self.assertEqual(body.decode("utf-16"), f"<X>{TEXT}</X>")
		self.assertEqual(REQUEST_CONTENT_TYPE, "text/xml;charset=UTF-16")

	def test_a_reply_without_byte_order_mark_is_read_from_its_content_type(self):
		# Live: UTF-16 little-endian, no BOM, "text/xml; charset=utf-16".
		reply = SimpleNamespace(
			content=f"<N>{TEXT}</N>".encode("utf-16-le"),
			headers={"Content-Type": "text/xml; charset=utf-16"},
			text="garbage",
		)
		self.assertEqual(response_text(reply), f"<N>{TEXT}</N>")

	def test_a_reply_with_byte_order_mark_is_read_as_utf16(self):
		reply = SimpleNamespace(content=f"<N>{TEXT}</N>".encode("utf-16"), headers={}, text="garbage")
		self.assertEqual(response_text(reply), f"<N>{TEXT}</N>")

	def test_a_tunnel_error_page_keeps_its_own_charset(self):
		page = "<html><body>The endpoint is offline. (ERR_NGROK_3200)</body></html>"
		reply = SimpleNamespace(
			content=page.encode("utf-8"), headers={"Content-Type": "text/html; charset=utf-8"}, text=page
		)
		self.assertEqual(response_text(reply), page)

	def test_a_response_without_bytes_falls_back_to_text(self):
		reply = MagicMock()
		reply.text = "<ENVELOPE/>"
		self.assertEqual(response_text(reply), "<ENVELOPE/>")


class TestRoundTrip(unittest.TestCase):
	def test_non_ascii_text_reaches_tally_and_comes_back_intact(self):
		tally = FakeTally(company="Co")
		xml = build_payment_voucher_xml(
			company="Co",
			date="2026-11-19",
			party_ledger="Party ₹",
			cash_ledger="Cash",
			amount=1,
			narration=TEXT,
			remote_id="R-1",
		)
		with patch("tally_connector.tally_connector.tally_client.requests.post", tally):
			result = TallyClient(base_url="http://127.0.0.1:9000").post_xml(xml)
		self.assertTrue(result.ok, result.error)
		sent = tally.requests[-1]
		self.assertEqual(sent["headers"]["Content-Type"], "text/xml;charset=UTF-16")
		self.assertIn(sent["raw"][:2], (b"\xff\xfe", b"\xfe\xff"), "the bytes on the wire are UTF-16")
		self.assertIn(TEXT, sent["body"])
		self.assertEqual(tally.vouchers["R-1"]["narration"], TEXT)
		self.assertEqual(tally.vouchers["R-1"]["party"], "Party ₹")

	def test_the_client_reads_the_reply_from_its_bytes(self):
		# A platform whose default UTF-16 order differs would make requests' .text garbage; the bytes decide.
		reply_xml = "<ENVELOPE><BODY><DATA><IMPORTRESULT><CREATED>1</CREATED><ERRORS>0</ERRORS><LASTVCHID>7</LASTVCHID></IMPORTRESULT></DATA></BODY></ENVELOPE>"
		reply = SimpleNamespace(
			status_code=200,
			content=reply_xml.encode("utf-16-le"),
			headers={"Content-Type": "text/xml; charset=utf-16"},
			text="㰀garbage",
		)
		with patch("tally_connector.tally_connector.tally_client.requests.post", return_value=reply):
			result = TallyClient(base_url="http://127.0.0.1:9000").post_xml("<ENVELOPE/>")
		self.assertTrue(result.ok, result.error)
		self.assertEqual(result.guid, "7")
