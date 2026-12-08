# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
A Sync Rule chooses the voucher number and Reference No.; Discover reads each voucher type's numbering
and Settings warn when a Manual type would get no number. Auto-Match maps warehouses to godowns by name.
The voucher type XML is the shape read live on POC and a large client company, 2026-11-30.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import documents, mapping
from tally_connector.tally_connector.sync import purchase_invoice as PI
from tally_connector.tally_connector.sync import sales_invoice as SI
from tally_connector.tally_connector.sync.discovery import _discover_voucher_types
from tally_connector.tally_connector.tally_client import TallyResponse
from tally_connector.tally_connector.tests.helpers import configure_settings
from tally_connector.tally_connector.tests.test_document_lifecycle import read
from tally_connector.tally_connector.tests.test_voucher_type_rule import TypeCase
from tally_connector.tally_connector.voucher_renderer import render_import
from tally_connector.tally_connector.xml_reader import parse_voucher_types

TALLY = "Test Tally Co"
RULE = documents
SALES_PAYLOAD = {
	"company": TALLY,
	"sales_invoice": "SINV-NUM-1",
	"date": "2026-08-18",
	"party_ledger": "Customer A",
	"party_amount": 100.0,
	"bill_ref": "SINV-NUM-1",
	"voucher_number": "SINV-NUM-1",
	"narration": "n",
	"remote_id": "ERPNEXT-X-SINV-NUM-1",
	"inventory_lines": [],
	"ledger_lines": [{"ledger": "Sales", "amount": 100.0}],
	"depends_on_logs": [],
}


class TestApplyNumbering(IntegrationTestCase):
	def apply(self, number="", reference="", **kw):
		rule = frappe._dict(voucher_number=number, reference=reference)
		args = {
			"name": "DOC-1",
			"posting_date": "2026-08-18",
			"bill_no": "BILL-9",
			"bill_date": "2026-08-10",
			**kw,
		}
		return documents.apply_numbering({"voucher_number": "DOC-1", "x": 1}, rule, **args)

	def test_blank_choices_leave_the_payload_exactly_as_built(self):
		self.assertEqual(self.apply(), {"voucher_number": "DOC-1", "x": 1})
		self.assertEqual(documents.apply_numbering({"a": 1}, None, name="D", posting_date=None), {"a": 1})

	def test_voucher_number_choices(self):
		self.assertNotIn("voucher_number", self.apply(RULE.NUMBER_BY_TALLY))
		self.assertEqual(self.apply(RULE.FROM_DOCUMENT_NAME)["voucher_number"], "DOC-1")
		self.assertEqual(self.apply(RULE.FROM_SUPPLIER_BILL)["voucher_number"], "BILL-9")
		self.assertEqual(
			self.apply(RULE.FROM_SUPPLIER_BILL, bill_no="  ")["voucher_number"], "DOC-1", "no bill: its name"
		)

	def test_reference_choices(self):
		got = self.apply(reference=RULE.FROM_DOCUMENT_NAME)
		self.assertEqual((got["reference"], got["reference_date"]), ("DOC-1", "2026-08-18"))
		got = self.apply(reference=RULE.FROM_SUPPLIER_BILL)
		self.assertEqual((got["reference"], got["reference_date"]), ("BILL-9", "2026-08-10"))
		got = self.apply(reference=RULE.FROM_SUPPLIER_BILL, bill_no="")
		self.assertEqual((got["reference"], got["reference_date"]), ("", ""))
		got = self.apply(reference=RULE.NO_REFERENCE)
		self.assertEqual((got["reference"], got["reference_date"]), ("", ""))


class TestSalesReference(IntegrationTestCase):
	def build(self, **rule):
		settings = frappe._dict(
			sync_rules=[
				frappe._dict(document="Sales Invoice", direction="ERPNext to Tally", enabled=1, **rule)
			]
		)
		doc = frappe._dict(name="SINV-NUM-1", posting_date="2026-08-18", is_return=0)
		with patch.object(SI, "build_sales_invoice_payload", return_value=dict(SALES_PAYLOAD)):
			built = SI.SalesInvoiceAdapter().build(doc, settings)
		return built.payload, render_import(built.voucher, TALLY)

	def test_by_default_a_sale_has_its_name_as_number_and_no_reference(self):
		payload, xml = self.build()
		self.assertEqual(payload["voucher_number"], "SINV-NUM-1")
		self.assertNotIn("reference", payload)
		self.assertNotIn("<REFERENCE>", xml)

	def test_reference_can_be_the_invoice_name(self):
		_payload, xml = self.build(reference=RULE.FROM_DOCUMENT_NAME)
		self.assertIn("<REFERENCE>SINV-NUM-1</REFERENCE>", xml)
		self.assertIn("<REFERENCEDATE>20260818</REFERENCEDATE>", xml)
		self.assertIn("<VOUCHERNUMBER>SINV-NUM-1</VOUCHERNUMBER>", xml)

	def test_tally_can_number_a_sale_itself(self):
		_payload, xml = self.build(voucher_number=RULE.NUMBER_BY_TALLY)
		self.assertNotIn("<VOUCHERNUMBER>", xml)

	def test_a_stored_payload_renders_its_reference(self):
		voucher = SI.sales_voucher_from_payload(
			{**SALES_PAYLOAD, "reference": "R-1", "reference_date": "2026-08-01"}
		)
		self.assertEqual((voucher.reference, voucher.reference_date), ("R-1", "2026-08-01"))


class TestPurchaseNumbering(TypeCase):
	source_doctype = "Purchase Invoice"
	rule = "Purchase Invoice"

	def configure(self, **rule):
		configure_settings(
			tally_company="POC Test Company",
			erpnext_company="",
			sync_rules=[
				{"document": "Purchase Invoice", "direction": "ERPNext to Tally", "enabled": 1, **rule}
			],
		)

	def sync(self, bill_no="SUP-77", bill_date="2026-09-01"):
		self.doc(bill_no=bill_no, bill_date=bill_date)
		payload = json.loads(read("real_TSL-00047.payload.json"))
		with patch.object(PI, "build_purchase_invoice_payload", return_value=payload):
			PI.sync_purchase_invoice(self.name, trigger="auto")
		row = self.log_row()
		return json.loads(row.payload), row.request_xml

	def test_blank_choices_send_the_same_bytes_as_before(self):
		self.configure()
		_payload, xml = self.sync()
		self.assertEqual(xml, read("real_TSL-00047.xml"))

	def test_the_supplier_bill_number_can_be_the_voucher_number(self):
		self.configure(voucher_number=RULE.FROM_SUPPLIER_BILL)
		payload, xml = self.sync()
		self.assertEqual(payload["voucher_number"], "SUP-77")
		self.assertIn("<VOUCHERNUMBER>SUP-77</VOUCHERNUMBER>", xml)

	def test_the_reference_can_be_dropped_or_be_the_invoice_name(self):
		self.configure(reference=RULE.NO_REFERENCE)
		_payload, xml = self.sync()
		self.assertNotIn("<REFERENCE>", xml)
		self.configure(reference=RULE.FROM_DOCUMENT_NAME)
		_payload, xml = self.sync()
		self.assertIn(f"<REFERENCE>{self.name}</REFERENCE>", xml)

	def test_a_payload_stored_before_this_step_keeps_the_supplier_bill_as_reference(self):
		payload = json.loads(read("real_TSL-00047.payload.json"))
		voucher = PI.purchase_voucher_from_payload(payload)
		self.assertEqual(voucher.reference, payload["supplier_invoice_no"])


class TestRuleValidation(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.addCleanup(frappe.db.rollback)
		patch("frappe.db.commit").start()
		self.addCleanup(patch.stopall)
		self.msgprint = patch("frappe.msgprint").start()

	def configure(self, document, **rule):
		return configure_settings(
			tally_company=TALLY,
			sync_rules=[{"document": document, "direction": "ERPNext to Tally", "enabled": 1, **rule}],
		)

	def test_the_supplier_bill_is_only_for_purchases(self):
		with self.assertRaises(frappe.ValidationError):
			self.configure("Sales Invoice", reference=RULE.FROM_SUPPLIER_BILL)
		self.configure("Debit Note", reference=RULE.FROM_SUPPLIER_BILL)

	def test_masters_have_no_voucher_number(self):
		with self.assertRaises(frappe.ValidationError):
			self.configure("Supplier", voucher_number=RULE.FROM_DOCUMENT_NAME)

	def mirror(self, name, method):
		frappe.get_doc(
			{
				"doctype": "Tally Voucher Type",
				"tally_company": TALLY,
				"voucher_type_name": name,
				"numbering_method": method,
				"is_present": 1,
				"unique_key": mapping.make_unique_key(TALLY, name),
			}
		).insert(ignore_permissions=True)

	def warnings(self):
		return [c for c in self.msgprint.call_args_list if "Manual" in str(c)]

	def test_a_manual_type_without_a_number_is_warned(self):
		frappe.db.delete("Tally Voucher Type", {"tally_company": TALLY})
		self.mirror("Purchase", "Manual")
		self.configure("Purchase Invoice")
		self.assertEqual(len(self.warnings()), 1, "Purchase sends no number by default")
		self.msgprint.reset_mock()
		self.configure("Purchase Invoice", voucher_number=RULE.FROM_SUPPLIER_BILL)
		self.assertEqual(self.warnings(), [])

	def test_an_automatic_type_or_a_sent_number_is_not_warned(self):
		frappe.db.delete("Tally Voucher Type", {"tally_company": TALLY})
		self.mirror("Purchase", "Default")
		self.mirror("Sales", "Manual")
		self.configure("Purchase Invoice")
		self.configure("Sales Invoice")
		self.assertEqual(self.warnings(), [])
		self.configure("Sales Invoice", voucher_number=RULE.NUMBER_BY_TALLY)
		self.assertEqual(len(self.warnings()), 1)


VOUCHER_TYPES_XML = """<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER><BODY><DESC><CMPINFO>
<VOUCHERTYPE>0</VOUCHERTYPE></CMPINFO></DESC><DATA><COLLECTION>
<VOUCHERTYPE NAME="Purchase" RESERVEDNAME="Purchase"><PARENT TYPE="String">Purchase</PARENT>
<NUMBERINGMETHOD TYPE="String">Manual</NUMBERINGMETHOD><PREVENTDUPLICATES TYPE="Logical">Yes</PREVENTDUPLICATES></VOUCHERTYPE>
<VOUCHERTYPE NAME="Purchase - High Seas &amp; Imports" RESERVEDNAME=""><PARENT TYPE="String">Purchase</PARENT>
<NUMBERINGMETHOD TYPE="String">Manual</NUMBERINGMETHOD><PREVENTDUPLICATES TYPE="Logical">Yes</PREVENTDUPLICATES></VOUCHERTYPE>
<VOUCHERTYPE NAME="Sales" RESERVEDNAME="Sales"><PARENT TYPE="String">Sales</PARENT>
<NUMBERINGMETHOD TYPE="String">Default</NUMBERINGMETHOD><PREVENTDUPLICATES TYPE="Logical">No</PREVENTDUPLICATES></VOUCHERTYPE>
</COLLECTION></DATA></BODY></ENVELOPE>"""


class _Client:
	def __init__(self, *answers):
		self.answers = list(answers)

	def post_xml(self, xml, timeout=None):
		return self.answers.pop(0)


class TestVoucherTypeDiscovery(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.addCleanup(frappe.db.rollback)
		frappe.db.delete("Tally Voucher Type", {"tally_company": TALLY})

	def test_the_parser_reads_numbering_and_skips_the_count_node(self):
		records = parse_voucher_types(VOUCHER_TYPES_XML)
		self.assertEqual([r.name for r in records], ["Purchase", "Purchase - High Seas & Imports", "Sales"])
		self.assertEqual((records[0].numbering_method, records[0].prevent_duplicates), ("Manual", True))
		self.assertEqual((records[2].numbering_method, records[2].prevent_duplicates), ("Default", False))

	def test_discovery_fills_the_mirror_and_marks_a_vanished_type(self):
		stats = _discover_voucher_types(
			_Client(TallyResponse(ok=True, raw=VOUCHER_TYPES_XML)), TALLY, frappe.utils.now_datetime()
		)
		self.assertEqual(stats["count"], 3)
		self.assertEqual(
			frappe.db.get_value(
				"Tally Voucher Type",
				{"tally_company": TALLY, "voucher_type_name": "Purchase"},
				"numbering_method",
			),
			"Manual",
		)
		less = VOUCHER_TYPES_XML.replace('<VOUCHERTYPE NAME="Sales"', '<IGNORED NAME="Sales"').replace(
			"</VOUCHERTYPE>\n</COLLECTION>", "</IGNORED>\n</COLLECTION>"
		)
		_discover_voucher_types(_Client(TallyResponse(ok=True, raw=less)), TALLY, frappe.utils.now_datetime())
		self.assertEqual(
			frappe.db.get_value(
				"Tally Voucher Type", {"tally_company": TALLY, "voucher_type_name": "Sales"}, "is_present"
			),
			0,
		)

	def test_no_usable_answer_leaves_the_mirror_alone(self):
		_discover_voucher_types(
			_Client(TallyResponse(ok=True, raw=VOUCHER_TYPES_XML)), TALLY, frappe.utils.now_datetime()
		)
		stats = _discover_voucher_types(
			_Client(TallyResponse(ok=False, raw="", error="Timeout")), TALLY, frappe.utils.now_datetime()
		)
		self.assertIn("error", stats)
		stats = _discover_voucher_types(
			_Client(
				TallyResponse(
					ok=True, raw="<ENVELOPE><BODY><DATA><COLLECTION></COLLECTION></DATA></BODY></ENVELOPE>"
				)
			),
			TALLY,
			frappe.utils.now_datetime(),
		)
		self.assertIn("error", stats)
		self.assertEqual(frappe.db.count("Tally Voucher Type", {"tally_company": TALLY, "is_present": 1}), 3)


class TestGodownAutoMatch(IntegrationTestCase):
	COMPANY = "_Test Company"

	def setUp(self):
		super().setUp()
		self.addCleanup(frappe.db.rollback)
		frappe.db.delete("Tally Godown Map")
		frappe.db.delete("Tally Godown", {"tally_company": TALLY})
		self.abbr = frappe.db.get_value("Company", self.COMPANY, "abbr")
		self.tag = frappe.generate_hash(length=5)

	def godown(self, name):
		frappe.get_doc(
			{
				"doctype": "Tally Godown",
				"tally_company": TALLY,
				"godown_name": name,
				"is_present": 1,
				"unique_key": mapping.make_unique_key(TALLY, name),
			}
		).insert(ignore_permissions=True)

	def warehouse(self, name):
		return (
			frappe.get_doc({"doctype": "Warehouse", "warehouse_name": name, "company": self.COMPANY})
			.insert(ignore_permissions=True)
			.name
		)

	def mapped(self, warehouse):
		return frappe.db.get_value(
			"Tally Godown Map", {"tally_company": TALLY, "warehouse": warehouse}, "tally_godown_name"
		)

	def test_a_warehouse_maps_to_the_godown_of_its_name_without_the_company_suffix(self):
		self.godown(f"Bhiwandi {self.tag}")
		self.godown(f"Acme Pharma Pvt. Ltd. - Bhiwandi {self.tag}")
		a = self.warehouse(f"bhiwandi  {self.tag}")  # case and spacing differ
		b = self.warehouse(f"Acme Pharma Pvt. Ltd. - Bhiwandi {self.tag}")  # a hyphen inside the name
		c = self.warehouse(f"Work In Progress {self.tag}")
		stats = mapping.suggest_godown_maps(TALLY, self.COMPANY)
		self.assertEqual(self.mapped(a), f"Bhiwandi {self.tag}")
		self.assertEqual(self.mapped(b), f"Acme Pharma Pvt. Ltd. - Bhiwandi {self.tag}")
		self.assertIsNone(self.mapped(c))
		self.assertIn(c, stats["unmatched"])
		self.assertEqual(stats["created"], 2)

	def test_a_row_typed_by_hand_is_kept(self):
		self.godown(f"Bhiwandi {self.tag}")
		self.godown(f"Main {self.tag}")
		a = self.warehouse(f"Bhiwandi {self.tag}")
		frappe.get_doc(
			{
				"doctype": "Tally Godown Map",
				"warehouse": a,
				"tally_company": TALLY,
				"tally_godown_name": f"Main {self.tag}",
			}
		).insert(ignore_permissions=True)
		stats = mapping.suggest_godown_maps(TALLY, self.COMPANY)
		self.assertEqual(self.mapped(a), f"Main {self.tag}")
		self.assertGreaterEqual(stats["kept"], 1)

	def test_two_godowns_that_differ_only_in_spacing_are_left_for_a_person(self):
		# Names differing only in case cannot both be in the mirror (its unique key ignores case).
		self.godown(f"Store {self.tag}")
		self.godown(f"Store  {self.tag}")
		a = self.warehouse(f"Store {self.tag}")
		stats = mapping.suggest_godown_maps(TALLY, self.COMPANY)
		self.assertIsNone(self.mapped(a))
		self.assertEqual(stats["ambiguous"], 1)

	def test_no_godowns_in_the_mirror_creates_nothing(self):
		self.warehouse(f"Bhiwandi {self.tag}")
		self.assertEqual(
			mapping.suggest_godown_maps(TALLY, self.COMPANY),
			{"created": 0, "kept": 0, "ambiguous": 0, "unmatched": []},
		)
