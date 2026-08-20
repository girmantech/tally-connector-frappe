# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

import unittest

from tally_connector.tally_connector.tally_client import parse_tally_response
from tally_connector.tally_connector.xml_builder import build_payment_voucher_xml, tally_date, xml_text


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
		from tally_connector.tally_connector.xml_builder import make_remote_id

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
		raw = """<ENVELOPE><BODY>
			<CREATED>0</CREATED><ERRORS>1</ERRORS>
			<LINEERROR>Could not find ledger</LINEERROR>
		</BODY></ENVELOPE>"""
		result = parse_tally_response(raw)
		self.assertFalse(result.ok)
		self.assertIn("Could not find ledger", result.error)
