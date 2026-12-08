# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""C5: a GST tax row must reach a Duties & Taxes ledger of the same duty."""

import os
import re
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import discovery, mapping
from tally_connector.tally_connector.sync import purchase_invoice as PI
from tally_connector.tally_connector.sync.mapping import assert_gst_ledgers
from tally_connector.tally_connector.sync.outbox import MappingError
from tally_connector.tally_connector.xml_builder import build_ledgers_collection_xml
from tally_connector.tally_connector.xml_reader import parse_ledgers

COMPANY = "C5 Test Co"
FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "gst_ledgers", "poc_ledgers.xml")


def poc_xml():
	with open(FIXTURE, encoding="utf-8") as f:
		return f.read()


def raw_head(ledger):
	"""What the raw reply says, without the code under test."""
	block = re.search(rf'<LEDGER NAME="{ledger}".*?</LEDGER>', poc_xml(), re.S).group(0)
	return re.search(r"<GSTDUTYHEAD[^>]*>([^<]*)<", block).group(1)


class TestParse(IntegrationTestCase):
	def test_values_are_what_tally_sent(self):
		records = {r.name: r for r in parse_ledgers(poc_xml())}
		for ledger in ("Input CGST", "Input SGST", "Input IGST"):
			self.assertEqual(records[ledger].gst_duty_head, raw_head(ledger))
			self.assertEqual(records[ledger].tax_type, "GST")
		self.assertEqual(records["Input SGST"].gst_duty_head, "SGST/UTGST")
		self.assertEqual(records["Freight Inward"].tax_type, "Others")
		self.assertEqual(records["Freight Inward"].gst_duty_head, "")

	def test_every_gst_head_we_expect_exists_on_poc(self):
		seen = {r.gst_duty_head for r in parse_ledgers(poc_xml())}
		self.assertTrue(set(mapping.GST_DUTY_HEADS.values()) <= seen)

	def test_the_export_asks_for_them(self):
		xml = build_ledgers_collection_xml(COMPANY)
		self.assertIn("<FETCH>TAXTYPE</FETCH>", xml.replace(" ", ""))
		self.assertIn("<FETCH>GSTDUTYHEAD</FETCH>", xml.replace(" ", ""))


class TestAmpersandSurvivesRepair(IntegrationTestCase):
	"""Found by C5: after the first "&#4;" libxml2's recovery lost every later "&amp;"."""

	def test_real_reply_keeps_every_ampersand(self):
		xml = poc_xml()
		self.assertLess(xml.index("&#4;"), xml.index("Duties &amp; Taxes"))
		records = {r.name: r for r in parse_ledgers(xml)}
		self.assertEqual(records["Input CGST"].parent, "Duties & Taxes")
		self.assertIn("Profit & Loss A/c", records)

	def test_only_illegal_references_are_removed(self):
		from tally_connector.tally_connector.xml_reader import strip_illegal_char_refs as strip

		self.assertEqual(strip("&#4; Primary"), " Primary")
		self.assertEqual(strip("&#x4;&#04;&#X1F;&#31;&#0;&#8;&#11;&#12;&#14;"), "")
		kept = "&#9; &#10; &#13; &#32; &#39; &#x9; &#xA; &#xD; &#x20; &amp;#4; &amp; &lt;"
		self.assertEqual(strip(kept), kept)

	def test_status_parser_too(self):
		from tally_connector.tally_connector.tally_client import _parse_xml

		root = _parse_xml("<E><A>&#4; x</A><B>R &amp; D</B></E>")
		self.assertEqual(root.find("B").text, "R & D")


class MirrorCase(IntegrationTestCase):
	def setUp(self):
		frappe.db.delete("Tally Ledger", {"tally_company": COMPANY})
		frappe.db.delete("Tally Group", {"tally_company": COMPANY})
		discovery._upsert_ledgers(COMPANY, parse_ledgers(poc_xml()), frappe.utils.now_datetime())
		frappe.get_doc(
			{
				"doctype": "Tally Group",
				"tally_company": COMPANY,
				"group_name": "Duties & Taxes",
				"parent_group": "Current Liabilities",
				"unique_key": mapping.make_unique_key(COMPANY, "Duties & Taxes"),
			}
		).insert(ignore_permissions=True)

	def tearDown(self):
		frappe.db.rollback()


class TestUpsert(MirrorCase):
	def test_mirror_stores_them(self):
		row = frappe.db.get_value(
			"Tally Ledger",
			{"tally_company": COMPANY, "ledger_name": "Input SGST"},
			["tax_type", "gst_duty_head"],
		)
		self.assertEqual(tuple(row), ("GST", "SGST/UTGST"))


class TestAssert(MirrorCase):
	def check(self, tax, ledger):
		assert_gst_ledgers([(tax, "Account X", ledger)], COMPANY)

	def test_each_duty_on_its_own_ledger(self):
		self.check("cgst", "Input CGST")
		self.check("sgst", "Input SGST")
		self.check("igst", "Input IGST")

	def test_reverse_charge_and_refund_types_count_as_the_duty(self):
		self.check("cgst_rcm", "Input CGST")
		self.check("igst_refund", "Input IGST")

	def test_wrong_duty_refused(self):
		for tax, ledger in (
			("cgst", "Input IGST"),
			("igst", "Input SGST"),
			("sgst", "Input CGST"),
			("cgst_rcm", "Input SGST"),
		):
			with self.subTest(tax=tax), self.assertRaisesRegex(MappingError, "duty head"):
				self.check(tax, ledger)

	def test_outside_duties_and_taxes_refused(self):
		with self.assertRaisesRegex(MappingError, "Duties & Taxes"):
			self.check("cgst", "Freight Inward")

	def test_duties_and_taxes_with_no_head_refused(self):
		frappe.db.set_value(
			"Tally Ledger", {"tally_company": COMPANY, "ledger_name": "Input CGST"}, "gst_duty_head", ""
		)
		with self.assertRaisesRegex(MappingError, "none"):
			self.check("cgst", "Input CGST")

	def test_subgroup_of_duties_and_taxes_is_fine(self):
		frappe.get_doc(
			{
				"doctype": "Tally Group",
				"tally_company": COMPANY,
				"group_name": "GST Input",
				"parent_group": "Duties & Taxes",
				"unique_key": mapping.make_unique_key(COMPANY, "GST Input"),
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value(
			"Tally Ledger",
			{"tally_company": COMPANY, "ledger_name": "Input CGST"},
			"parent_group",
			"GST Input",
		)
		self.check("cgst", "Input CGST")

	def test_row_erpnext_does_not_call_gst_is_not_checked(self):
		self.check(None, "Freight Inward")
		self.check("", "Cash")

	def test_ledger_not_in_mirror_asks_for_discovery(self):
		with self.assertRaisesRegex(MappingError, "Discover Ledgers"):
			self.check("cgst", "No Such Ledger")

	def test_mirror_older_than_this_field_asks_for_discovery(self):
		frappe.db.set_value(
			"Tally Ledger",
			{"tally_company": COMPANY, "ledger_name": "Input CGST"},
			{"tax_type": "", "gst_duty_head": ""},
		)
		with self.assertRaisesRegex(MappingError, "Discover Ledgers"):
			self.check("cgst", "Input CGST")

	def test_cess_any_head_naming_cess(self):
		frappe.db.set_value(
			"Tally Ledger", {"tally_company": COMPANY, "ledger_name": "Input CGST"}, "gst_duty_head", "Cess"
		)
		self.check("cess", "Input CGST")
		self.check("cess_non_advol", "Input CGST")
		with self.assertRaisesRegex(MappingError, "duty head"):
			self.check("cess", "Input IGST")


class TestWiring(IntegrationTestCase):
	def test_payload_checks_tax_rows_with_their_type(self):
		tax = SimpleNamespace(
			category="Total",
			account_head="Input CGST - X",
			base_tax_amount_after_discount_amount=9,
			add_deduct_tax="Add",
			get=lambda f, d=None: {"gst_tax_type": "cgst"}.get(f, d),
		)
		pi = SimpleNamespace(
			name="PI-1",
			docstatus=1,
			is_return=0,
			is_paid=0,
			currency="INR",
			company="X",
			items=[],
			taxes=[tax],
			update_stock=0,
			get=lambda f, d=None: {"taxes": [tax]}.get(f, d),
		)
		real = frappe.get_cached_value

		def cached(d, *a, **k):
			return "INR" if d == "Company" else real(d, *a, **k)

		with (
			patch("frappe.get_cached_value", side_effect=cached),
			patch("tally_connector.tally_connector.sync.payment_entry.assert_company_mapped"),
			patch.object(
				mapping, "resolve_mapped_ledgers", return_value={("Account", "Input CGST - X"): "Input IGST"}
			),
			patch.object(mapping, "assert_gst_ledgers", side_effect=MappingError("stop")) as check,
			self.assertRaisesRegex(MappingError, "stop"),
		):
			PI.build_purchase_invoice_payload(pi, frappe._dict(tally_company=COMPANY))
		check.assert_called_once_with([("cgst", "Input CGST - X", "Input IGST")], COMPANY)
