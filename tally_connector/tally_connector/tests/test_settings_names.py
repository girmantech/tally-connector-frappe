# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""B3.2: Tally names that were fixed in code, now in Tally Settings. Empty means today's value."""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import purchase_invoice as PI
from tally_connector.tally_connector.sync import stock_masters as SM
from tally_connector.tally_connector.sync.outbox import MappingError
from tally_connector.tally_connector.tests.helpers import configure_settings, disable_connector
from tally_connector.tally_connector.xml_builder import (
	build_stock_item_alter_xml,
	build_stock_item_create_xml,
)

COMPANY = "POC Names Co"
ITEM = dict(company="C", item_name="I", parent="P", base_unit="Nos", gst_hsn_code="8471")


class TestApplicableFrom(IntegrationTestCase):
	def test_empty_keeps_the_old_date(self):
		for build in (build_stock_item_create_xml, build_stock_item_alter_xml):
			self.assertIn("<APPLICABLEFROM>20200401</APPLICABLEFROM>", build(**ITEM))

	def test_a_set_date_is_written_in_tally_format(self):
		for build in (build_stock_item_create_xml, build_stock_item_alter_xml):
			xml = build(**ITEM, gst_applicable_from="2017-07-01")
			self.assertIn("<APPLICABLEFROM>20170701</APPLICABLEFROM>", xml)
			self.assertNotIn("20200401", xml)

	def test_no_hsn_means_no_date_at_all(self):
		xml = build_stock_item_create_xml(
			company="C", item_name="I", parent="P", base_unit="Nos", gst_applicable_from="2017-07-01"
		)
		self.assertNotIn("APPLICABLEFROM", xml)


class IntegrationTestItemPayload(IntegrationTestCase):
	def _payload(self, settings, existing_log=None):
		doc = frappe._dict(
			name="ITEM-X", item_name="Item X", stock_uom="Nos", item_group="G", gst_hsn_code="8471"
		)
		with (
			patch.object(SM, "_item_base_unit", return_value="Nos"),
			patch.object(SM, "_stock_group_tally_name", return_value="G"),
			patch.object(SM, "_queue_item_dependencies", return_value=[]),
		):
			return SM.build_item_payload(doc, settings, existing_log=existing_log)

	def test_the_setting_reaches_the_payload(self):
		settings = frappe._dict(tally_company="C", gst_applicable_from="2017-07-01")
		self.assertEqual(self._payload(settings)["gst_applicable_from"], "2017-07-01")
		self.assertEqual(self._payload(frappe._dict(tally_company="C"))["gst_applicable_from"], "")

	def test_a_new_date_alone_does_not_resend_a_synced_item(self):
		settings = frappe._dict(tally_company="C", gst_applicable_from="2020-04-01")
		first = self._payload(settings)
		log = SimpleNamespace(tally_guid="G1", status="Synced", payload=frappe.as_json(first))
		changed = frappe._dict(tally_company="C", gst_applicable_from="2017-07-01")
		with patch.object(SM, "_stored_payload", return_value=first):
			self.assertIsNone(self._payload(changed, existing_log=log))


class IntegrationTestItemRequest(IntegrationTestCase):
	"""The stored date goes from the payload into the XML the outbox will send."""

	def _request_for(self, operation):
		sent = {}
		payload = dict(
			ITEM,
			doctype="Item",
			name="X",
			remote_id="R",
			operation=operation,
			old_name="I",
			gst_applicable_from="2017-07-01",
			depends_on_logs=[],
		)
		doc = frappe._dict(name="X", is_stock_item=1, has_variants=0)

		def capture(**kwargs):
			sent.update(kwargs)
			return "TSL-X"

		with (
			patch.object(SM, "get_settings", return_value=frappe._dict()),
			patch.object(SM, "is_connector_enabled", return_value=True),
			patch("frappe.get_doc", return_value=doc),
			patch.object(SM, "find_log", return_value=None),
			patch.object(SM, "build_item_payload", return_value=payload),
			patch.object(SM, "get_or_create_log", capture),
			patch.object(SM, "set_source_fields"),
			patch.object(SM, "enqueue_process_sync_log"),
		):
			SM.sync_item("X", trigger="auto")
		return sent["request_xml"]

	def test_create_and_alter_carry_the_date(self):
		for operation in ("create", "alter"):
			self.assertIn("<APPLICABLEFROM>20170701</APPLICABLEFROM>", self._request_for(operation))


class IntegrationTestPurchaseParentWiring(IntegrationTestCase):
	"""The setting really reaches the stock line check of a Purchase Invoice."""

	def _group_used(self, settings):
		pi = SimpleNamespace(
			docstatus=1,
			company="E",
			update_stock=0,
			items=[frappe._dict(idx=1, item_code="I", expense_account="A")],
			get=lambda *_: [],
		)

		class Stop(Exception):
			pass

		with (
			patch.object(PI, "_validate_supported"),
			patch("tally_connector.tally_connector.sync.payment_entry.assert_company_mapped"),
			patch("frappe.get_cached_value", return_value=1),
			patch(
				"tally_connector.tally_connector.sync.mapping.resolve_mapped_ledgers",
				return_value={("Account", "A"): "L"},
			),
			patch.object(PI, "_assert_purchase_ledgers", side_effect=Stop) as check,
		):
			with self.assertRaises(Stop):
				PI.build_purchase_invoice_payload(pi, settings)
		return check.call_args.args[2]

	def test_set_empty_and_spaces(self):
		self.assertEqual(
			self._group_used(frappe._dict(tally_company="C", tally_purchase_parent=" Imports ")), "Imports"
		)
		self.assertEqual(self._group_used(frappe._dict(tally_company="C")), "Purchase Accounts")
		self.assertEqual(
			self._group_used(frappe._dict(tally_company="C", tally_purchase_parent="  ")), "Purchase Accounts"
		)


class IntegrationTestParentGroups(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.addCleanup(self._clean)
		frappe.db.delete("Tally Group", {"tally_company": COMPANY})
		frappe.db.delete("Tally Ledger", {"tally_company": COMPANY})
		for name, parent in (("Purchase Accounts", ""), ("Imports", ""), ("Other", "")):
			frappe.get_doc(
				{
					"doctype": "Tally Group",
					"tally_company": COMPANY,
					"group_name": name,
					"parent_group": parent,
				}
			).insert(ignore_permissions=True)
		for ledger, parent in (("Buy", "Purchase Accounts"), ("Import Buy", "Imports")):
			frappe.get_doc(
				{
					"doctype": "Tally Ledger",
					"tally_company": COMPANY,
					"ledger_name": ledger,
					"parent_group": parent,
				}
			).insert(ignore_permissions=True)

	def _clean(self):
		# configure_settings commits, so a rollback alone would leave these for the next module.
		frappe.db.rollback()
		frappe.db.delete("Tally Group", {"tally_company": COMPANY})
		frappe.db.delete("Tally Ledger", {"tally_company": COMPANY})
		configure_settings(tally_purchase_parent="", tally_sales_parent="")
		disable_connector()

	def test_the_default_group_still_decides(self):
		PI._assert_purchase_ledgers({"A": "Buy"}, COMPANY)
		with self.assertRaisesRegex(MappingError, "under Purchase Accounts"):
			PI._assert_purchase_ledgers({"A": "Import Buy"}, COMPANY)

	def test_a_set_group_replaces_the_default(self):
		PI._assert_purchase_ledgers({"A": "Import Buy"}, COMPANY, "Imports")
		with self.assertRaisesRegex(MappingError, "under Imports"):
			PI._assert_purchase_ledgers({"A": "Buy"}, COMPANY, "Imports")

	def test_a_group_not_in_the_mirror_is_refused_on_save(self):
		with self.assertRaisesRegex(frappe.ValidationError, "not in the mirror"):
			configure_settings(tally_company=COMPANY, tally_purchase_parent="Purchse Acounts")

	def test_a_group_in_the_mirror_is_accepted_and_trimmed(self):
		settings = configure_settings(
			tally_company=COMPANY, tally_purchase_parent=" Imports ", tally_sales_parent="Other"
		)
		self.assertEqual(settings.tally_purchase_parent, "Imports")

	def test_an_empty_mirror_does_not_block_saving(self):
		frappe.db.delete("Tally Group", {"tally_company": COMPANY})
		settings = configure_settings(tally_company=COMPANY, tally_purchase_parent="Anything")
		self.assertEqual(settings.tally_purchase_parent, "Anything")
