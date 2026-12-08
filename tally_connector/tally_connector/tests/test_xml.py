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
	build_companies_collection_xml,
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

	def test_unit_create_xml_shape(self):
		from tally_connector.tally_connector.xml_builder import build_unit_create_xml

		xml = build_unit_create_xml(
			company="POC Test Company",
			unit_name="SPIKE Nos",
			remote_id="ERPNEXT-UNIT-POC-Test-Company-Nos",
			decimal_places=0,
		)
		self.assertIn('REMOTEID="ERPNEXT-UNIT-POC-Test-Company-Nos"', xml)
		self.assertIn("<UNIT", xml)
		self.assertIn('Action="Create"', xml)
		self.assertIn("<NAME>SPIKE Nos</NAME>", xml)
		self.assertIn("<ISSIMPLEUNIT>Yes</ISSIMPLEUNIT>", xml)
		self.assertIn("<DECIMALPLACES>0</DECIMALPLACES>", xml)
		self.assertIn("<SVCURRENTCOMPANY>POC Test Company</SVCURRENTCOMPANY>", xml)

	def test_tally_unit_symbol_strips_spaces(self):
		from tally_connector.tally_connector.xml_builder import tally_unit_symbol

		self.assertEqual(tally_unit_symbol("SPIKE Nos"), "SPIKENos")
		self.assertEqual(tally_unit_symbol("Nos", "SPIKE Kg"), "SPIKEKg")

	def test_make_unit_remote_id(self):
		from tally_connector.tally_connector.xml_builder import make_unit_remote_id

		self.assertEqual(
			make_unit_remote_id("POC Test Company", "Nos"),
			"ERPNEXT-UNIT-POC-Test-Company-Nos",
		)

	def test_unit_alter_xml_uses_old_name_for_lookup(self):
		from tally_connector.tally_connector.xml_builder import build_unit_alter_xml

		xml = build_unit_alter_xml(
			company="POC Test Company",
			unit_name="SPIKE Numbers",
			old_name="SPIKE Nos",
			remote_id="ERPNEXT-UNIT-POC-Test-Company-Nos",
		)
		self.assertIn('NAME="SPIKE Nos"', xml)
		self.assertIn("<NAME>SPIKE Numbers</NAME>", xml)
		self.assertIn('Action="Alter"', xml)

	def test_stock_group_create_xml_shape(self):
		from tally_connector.tally_connector.xml_builder import build_stock_group_create_xml

		xml = build_stock_group_create_xml(
			company="POC Test Company",
			group_name="SPIKEStockGrp",
			parent="",
			remote_id="ERPNEXT-SG-SPIKEStockGrp",
		)
		self.assertIn("<STOCKGROUP", xml)
		self.assertIn('Action="Create"', xml)
		self.assertIn("<NAME>SPIKEStockGrp</NAME>", xml)
		self.assertIn("<PARENT></PARENT>", xml)
		self.assertIn('REMOTEID="ERPNEXT-SG-SPIKEStockGrp"', xml)

	def test_stock_group_alter_xml_uses_old_name_for_lookup(self):
		from tally_connector.tally_connector.xml_builder import build_stock_group_alter_xml

		xml = build_stock_group_alter_xml(
			company="POC Test Company",
			group_name="SPIKE Stock Grp",
			parent="",
			old_name="SPIKEStockGrp",
			remote_id="ERPNEXT-SG-POC-Test-Company-SPIKEStockGrp",
		)
		self.assertIn('NAME="SPIKEStockGrp"', xml)
		self.assertIn("<NAME>SPIKE Stock Grp</NAME>", xml)
		self.assertIn("<PARENT></PARENT>", xml)
		self.assertIn('Action="Alter"', xml)

	def test_tally_stock_group_parent_empty_when_root(self):
		from tally_connector.tally_connector.xml_builder import tally_stock_group_parent

		self.assertEqual(tally_stock_group_parent("All Item Groups", parent_is_root=True), "")
		self.assertEqual(tally_stock_group_parent("Products", parent_is_root=False), "Products")
		self.assertEqual(tally_stock_group_parent("", parent_is_root=False), "")

	def test_stock_item_create_xml_shape(self):
		from tally_connector.tally_connector.xml_builder import build_stock_item_create_xml

		xml = build_stock_item_create_xml(
			company="POC Test Company",
			item_name="SPIKEItem",
			parent="SPIKEStockGrp",
			base_unit="SPIKENos",
			remote_id="ERPNEXT-SI-SPIKEItem",
		)
		self.assertIn("<STOCKITEM", xml)
		self.assertIn('Action="Create"', xml)
		self.assertIn("<NAME>SPIKEItem</NAME>", xml)
		self.assertIn("<PARENT>SPIKEStockGrp</PARENT>", xml)
		self.assertIn("<BASEUNITS>SPIKENos</BASEUNITS>", xml)
		self.assertIn('REMOTEID="ERPNEXT-SI-SPIKEItem"', xml)

	def test_stock_item_alter_xml_uses_old_name_for_lookup(self):
		from tally_connector.tally_connector.xml_builder import build_stock_item_alter_xml

		xml = build_stock_item_alter_xml(
			company="POC Test Company",
			item_name="SPIKEItem",
			old_name="SPIKEItem",
			parent="",
			base_unit="SPIKENos",
			remote_id="ERPNEXT-SI-SPIKEItem",
		)
		self.assertIn('NAME="SPIKEItem"', xml)
		self.assertIn('Action="Alter"', xml)
		self.assertIn("<PARENT></PARENT>", xml)
		self.assertIn("<BASEUNITS>SPIKENos</BASEUNITS>", xml)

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

	def test_parse_unit_import_ignores_lastmasterid_zero(self):
		raw = """<ENVELOPE><BODY><DATA><IMPORTRESULT>
			<CREATED>0</CREATED><ALTERED>1</ALTERED><ERRORS>0</ERRORS>
			<LASTVCHID>0</LASTVCHID>
			<LASTMASTERID>0</LASTMASTERID>
		</IMPORTRESULT></DATA></BODY></ENVELOPE>"""
		result = parse_tally_response(raw)
		self.assertTrue(result.ok)
		self.assertEqual(result.guid, "")
		self.assertEqual(result.altered, 1)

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
		self.assertEqual(headers["Content-Type"], "text/xml;charset=UTF-16")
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
		args, _kwargs = mock_post.call_args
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


class TestCompanyList(unittest.TestCase):
	def test_list_xml_has_no_current_company(self):
		xml = build_companies_collection_xml()
		self.assertIn("<TYPE>Company</TYPE>", xml)
		self.assertIn("<ID>ListOfCompanies</ID>", xml)
		self.assertNotIn("SVCURRENTCOMPANY", xml)

	def test_parse_skips_cmpinfo_count_and_reads_names(self):
		from tally_connector.tally_connector.xml_reader import parse_companies

		raw = """<ENVELOPE>
 <HEADER><STATUS>1</STATUS></HEADER>
 <BODY>
  <DESC><CMPINFO><COMPANY>0</COMPANY></CMPINFO></DESC>
  <DATA>
   <COLLECTION>
    <COMPANY NAME="ABC Pvt. Ltd." RESERVEDNAME="">
     <NAME TYPE="String">ABC Pvt. Ltd.</NAME>
     <GUID TYPE="String">c70c51c7-435e-4ede-b224-d1da698eb97d</GUID>
    </COMPANY>
    <COMPANY NAME="POC Test Company" RESERVEDNAME="">
     <NAME TYPE="String">POC Test Company</NAME>
     <GUID TYPE="String">8c0cbe9b-dc2d-4701-b81e-37e4b98a899d</GUID>
    </COMPANY>
   </COLLECTION>
  </DATA>
 </BODY>
</ENVELOPE>"""
		records = parse_companies(raw)
		self.assertEqual([r.name for r in records], ["ABC Pvt. Ltd.", "POC Test Company"])
		self.assertEqual(records[1].guid, "8c0cbe9b-dc2d-4701-b81e-37e4b98a899d")

	def test_parse_units_skips_cmpinfo_count(self):
		from tally_connector.tally_connector.xml_reader import parse_units

		raw = """<ENVELOPE>
 <BODY>
  <DESC><CMPINFO><UNIT>0</UNIT></CMPINFO></DESC>
  <DATA>
   <COLLECTION>
    <UNIT NAME="SPIKENos">
     <NAME TYPE="String">SPIKENos</NAME>
     <GUID TYPE="String">abc-e3</GUID>
    </UNIT>
   </COLLECTION>
  </DATA>
 </BODY>
</ENVELOPE>"""
		records = parse_units(raw)
		self.assertEqual([r.name for r in records], ["SPIKENos"])
		self.assertEqual(records[0].guid, "abc-e3")

	def test_lookup_unit_guid_matches_exported_name(self):
		from tally_connector.tally_connector.sync.master_guid import lookup_unit_guid
		from tally_connector.tally_connector.tally_client import TallyResponse

		raw = """<ENVELOPE><BODY><DATA><COLLECTION>
			<UNIT NAME="SPIKENos"><NAME>SPIKENos</NAME><GUID>abc-e3</GUID></UNIT>
			<UNIT NAME="Nos"><NAME>Nos</NAME><GUID>abc-e0</GUID></UNIT>
		</COLLECTION></DATA></BODY></ENVELOPE>"""
		client = MagicMock()
		client.post_xml.return_value = TallyResponse(ok=True, raw=raw)
		self.assertEqual(lookup_unit_guid(client, "POC Test Company", "SPIKENos"), "abc-e3")
		self.assertEqual(lookup_unit_guid(client, "POC Test Company", "Missing"), "")

	def test_parse_stock_groups_skips_cmpinfo_count(self):
		from tally_connector.tally_connector.xml_reader import parse_stock_groups

		raw = """<ENVELOPE>
 <BODY>
  <DESC><CMPINFO><STOCKGROUP>0</STOCKGROUP></CMPINFO></DESC>
  <DATA>
   <COLLECTION>
    <STOCKGROUP NAME="SPIKEStockGrp">
     <NAME TYPE="String">SPIKEStockGrp</NAME>
     <PARENT TYPE="String">Primary</PARENT>
     <GUID TYPE="String">abc-e4</GUID>
    </STOCKGROUP>
   </COLLECTION>
  </DATA>
 </BODY>
</ENVELOPE>"""
		records = parse_stock_groups(raw)
		self.assertEqual([r.name for r in records], ["SPIKEStockGrp"])
		self.assertEqual(records[0].guid, "abc-e4")

	def test_lookup_stock_group_guid_matches_exported_name(self):
		from tally_connector.tally_connector.sync.master_guid import lookup_stock_group_guid
		from tally_connector.tally_connector.tally_client import TallyResponse

		raw = """<ENVELOPE><BODY><DATA><COLLECTION>
			<STOCKGROUP NAME="SPIKEStockGrp"><NAME>SPIKEStockGrp</NAME><GUID>abc-e4</GUID></STOCKGROUP>
		</COLLECTION></DATA></BODY></ENVELOPE>"""
		client = MagicMock()
		client.post_xml.return_value = TallyResponse(ok=True, raw=raw)
		self.assertEqual(lookup_stock_group_guid(client, "POC Test Company", "SPIKEStockGrp"), "abc-e4")
		self.assertEqual(lookup_stock_group_guid(client, "POC Test Company", "Missing"), "")

	def test_parse_stock_items_skips_cmpinfo_count(self):
		from tally_connector.tally_connector.xml_reader import parse_stock_items

		raw = """<ENVELOPE>
 <BODY>
  <DESC><CMPINFO><STOCKITEM>0</STOCKITEM></CMPINFO></DESC>
  <DATA>
   <COLLECTION>
    <STOCKITEM NAME="SPIKEItem">
     <NAME TYPE="String">SPIKEItem</NAME>
     <PARENT TYPE="String">SPIKEStockGrp</PARENT>
     <BASEUNITS TYPE="String">SPIKENos</BASEUNITS>
     <GUID TYPE="String">abc-e5</GUID>
    </STOCKITEM>
   </COLLECTION>
  </DATA>
 </BODY>
</ENVELOPE>"""
		records = parse_stock_items(raw)
		self.assertEqual([r.name for r in records], ["SPIKEItem"])
		self.assertEqual(records[0].guid, "abc-e5")
		self.assertEqual(records[0].parent, "SPIKEStockGrp")
		self.assertEqual(records[0].base_unit, "SPIKENos")

	def test_lookup_stock_item_guid_matches_exported_name(self):
		from tally_connector.tally_connector.sync.master_guid import lookup_stock_item_guid
		from tally_connector.tally_connector.tally_client import TallyResponse

		raw = """<ENVELOPE><BODY><DATA><COLLECTION>
			<STOCKITEM NAME="SPIKEItem"><NAME>SPIKEItem</NAME><GUID>abc-e5</GUID></STOCKITEM>
		</COLLECTION></DATA></BODY></ENVELOPE>"""
		client = MagicMock()
		client.post_xml.return_value = TallyResponse(ok=True, raw=raw)
		self.assertEqual(lookup_stock_item_guid(client, "POC Test Company", "SPIKEItem"), "abc-e5")
		self.assertEqual(lookup_stock_item_guid(client, "POC Test Company", "Missing"), "")

	def test_merge_keeps_maps_and_missing_rows(self):
		from tally_connector.tally_connector.sync.companies import merge_company_maps

		existing = [
			{"tally_company": "POC Test Company", "erpnext_company": "FTAM", "enabled": 1},
			{"tally_company": "Old Closed Co", "erpnext_company": "Old", "enabled": 0},
		]
		merged, added = merge_company_maps(existing, ["POC Test Company", "REP 1"])
		self.assertEqual(
			[row["tally_company"] for row in merged],
			["POC Test Company", "Old Closed Co", "REP 1"],
		)
		self.assertEqual(merged[0]["erpnext_company"], "FTAM")
		self.assertEqual(merged[1]["enabled"], 0)
		self.assertEqual(added, ["REP 1"])
		self.assertEqual(merged[2]["enabled"], 0)


if __name__ == "__main__":
	unittest.main()
