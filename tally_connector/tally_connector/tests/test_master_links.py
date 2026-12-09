# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""A master Tally already holds is linked, not created; sync state is per Tally company."""

import json
from unittest.mock import patch

import frappe
from erpnext.buying.doctype.supplier.test_supplier import create_supplier
from erpnext.stock.doctype.item.test_item import make_item
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import master_links
from tally_connector.tally_connector.sync.masters import resolve_party_ledger_name, sync_party_ledger
from tally_connector.tally_connector.sync.outbox import already_synced, find_log, process_sync_log
from tally_connector.tally_connector.sync.stock_masters import resolve_stock_item, sync_item
from tally_connector.tally_connector.tests.fake_tally import FakeTally
from tally_connector.tally_connector.tests.helpers import (
	TEST_TALLY_COMPANY,
	configure_settings,
	disable_connector,
	isolate_from_workers,
)

EXTRA_TEST_RECORD_DEPENDENCIES = ["Company"]

GSTIN = "27AABCU9603R1ZM"


class TestMasterLinks(IntegrationTestCase):
	def setUp(self):
		isolate_from_workers(self)
		disable_connector()
		self.addCleanup(disable_connector)
		# An empty Companies table keeps tally_company as set here (one test switches companies).
		configure_settings(create_missing_masters="Always", create_masters_from=None, tally_companies=[])
		self.addCleanup(lambda: configure_settings(tally_companies=[]) and disable_connector())
		self.tally = FakeTally(company=TEST_TALLY_COMPANY)
		self.tally.seed_group("Sundry Creditors", "Current Liabilities")
		self.tally.seed_group("Current Liabilities")

	# ----------------------------------------------------------------- helpers

	def _supplier(self, name=None, gstin=""):
		supplier = create_supplier(
			supplier_name=name or frappe.generate_hash(length=10), without_supplier_group=True
		)
		if gstin and frappe.get_meta("Supplier").has_field("gstin"):
			frappe.db.set_value("Supplier", supplier.name, "gstin", gstin, update_modified=False)
		return supplier

	def _push(self, doctype, name):
		if doctype == "Item":
			queued = sync_item(name, trigger="manual")
		else:
			queued = sync_party_ledger(doctype, name, trigger="manual")
		log_name = queued.get("log_name") or find_log(doctype, name)
		self.assertTrue(log_name, queued)
		with patch("tally_connector.tally_connector.tally_client.requests.post", self.tally):
			result = process_sync_log(log_name, force=True)
		return frappe.get_doc("Tally Sync Log", log_name), result

	def _imports(self):
		return [
			r
			for r in self.tally.requests
			if "<TALLYREQUEST>Import" in (r.get("body") or r.get("data") or str(r))
		]

	def _payload(self, log):
		return json.loads(log.payload or "{}")

	# ----------------------------------------------------------------- parties

	def test_a_ledger_tally_holds_is_linked_not_created(self):
		supplier = self._supplier()
		# Different case: Tally matches it anyway (verified live), and so does the fake.
		self.tally.seed_ledger(supplier.supplier_name.upper(), parent="Sundry Creditors")
		log, result = self._push("Supplier", supplier.name)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(log.status, "Synced")
		self.assertIn("Linked", log.last_result)
		self.assertEqual(self._imports(), [], "nothing is written to Tally")
		link = self._payload(log)["link"]
		self.assertEqual(link["origin"], "Linked")
		self.assertEqual(link["tally_name"], supplier.supplier_name.upper())
		self.assertEqual(log.events[-1].operation, "Link")
		self.assertTrue(already_synced("Supplier", supplier.name))

	def test_a_ledger_in_a_sub_group_of_sundry_creditors_is_linked(self):
		supplier = self._supplier()
		self.tally.seed_group("Creditors Forex", "Sundry Creditors")
		self.tally.seed_ledger(supplier.supplier_name, parent="Creditors Forex")
		log, result = self._push("Supplier", supplier.name)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(log.status, "Synced")

	def test_a_same_named_ledger_that_is_not_a_party_is_refused(self):
		supplier = self._supplier()
		self.tally.seed_group("Directors Remuneration Payable", "Current Liabilities")
		self.tally.seed_ledger(supplier.supplier_name, parent="Directors Remuneration Payable")
		log, result = self._push("Supplier", supplier.name)
		self.assertFalse(result.ok)
		self.assertEqual(log.status, "Failed")
		self.assertIn("not under Sundry Creditors or Sundry Debtors", log.error_message)
		self.assertIn("Directors Remuneration Payable > Current Liabilities", log.error_message)
		self.assertEqual(self._imports(), [])

	def test_a_missing_ledger_is_created(self):
		supplier = self._supplier()
		log, result = self._push("Supplier", supplier.name)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(log.status, "Synced")
		self.assertEqual(len(self._imports()), 1)
		self.assertIn(supplier.supplier_name, self.tally.ledgers)
		self.assertNotIn("link", self._payload(log))

	def _map(self, supplier, ledger, company=TEST_TALLY_COMPANY, status="Mapped"):
		row = frappe.get_doc(
			{
				"doctype": "Tally Ledger Map",
				"erp_doctype": "Supplier",
				"erp_name": supplier,
				"tally_company": company,
				"status": status,
				"tally_ledger_name": ledger,
				"mapping_source": "CSV Import",
			}
		)
		row.name = frappe.generate_hash(length=12)
		row.db_insert()

	def test_a_party_mapped_in_tally_ledger_map_goes_to_that_ledger(self):
		# Payments and the balance report read Tally Ledger Map; a push must not look up another ledger.
		supplier = self._supplier()
		mapped = f"{supplier.supplier_name} As Tally Calls It"
		self.tally.seed_ledger(mapped, parent="Sundry Creditors")
		self._map(supplier.name, mapped)
		log, result = self._push("Supplier", supplier.name)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(self._payload(log)["link"]["tally_name"], mapped)
		self.assertEqual(self._imports(), [], "the mapped ledger is used, none is created")
		self.assertEqual(resolve_party_ledger_name("Supplier", supplier.name), mapped)

	def test_the_partys_own_tally_name_comes_before_the_map(self):
		supplier = self._supplier()
		own, mapped = f"{supplier.supplier_name} Own", f"{supplier.supplier_name} Mapped"
		for name in (own, mapped):
			self.tally.seed_ledger(name, parent="Sundry Creditors")
		self._map(supplier.name, mapped)
		frappe.db.set_value("Supplier", supplier.name, "tally_ledger_name", own, update_modified=False)
		log, _result = self._push("Supplier", supplier.name)
		self.assertEqual(self._payload(log)["link"]["tally_name"], own)

	def test_a_map_row_of_another_tally_company_or_not_mapped_is_not_used(self):
		supplier = self._supplier()
		self._map(supplier.name, "Elsewhere Ledger", company="Another Tally Co")
		self._map(supplier.name, "Unsure Ledger", status="Unmapped")
		_log, result = self._push("Supplier", supplier.name)
		self.assertTrue(result.ok, result.error)
		self.assertIn(supplier.supplier_name, self.tally.ledgers, "its own name, created as before")

	def test_a_gstin_tally_holds_under_another_name_is_not_created_again(self):
		if not frappe.get_meta("Supplier").has_field("gstin"):
			self.skipTest("Supplier has no gstin field on this site")
		supplier = self._supplier(gstin=GSTIN)
		self.tally.seed_ledger("Other Spelling Pvt Ltd", parent="Sundry Creditors", gstin=GSTIN)
		log, _result = self._push("Supplier", supplier.name)
		self.assertEqual(log.status, "Failed")
		self.assertIn("'Other Spelling Pvt Ltd'", log.error_message)
		self.assertEqual(self._imports(), [])

	def test_never_create_refuses_a_missing_master(self):
		configure_settings(create_missing_masters="Never")
		supplier = self._supplier()
		log, _result = self._push("Supplier", supplier.name)
		self.assertEqual(log.status, "Failed")
		self.assertIn("does not let the connector create masters", log.error_message)
		self.assertEqual(self._imports(), [])

	def test_a_date_cut_over_creates_only_newer_masters(self):
		configure_settings(
			create_missing_masters=master_links.CREATE_FROM_DATE, create_masters_from="2026-01-01"
		)
		old = self._supplier()
		frappe.db.set_value("Supplier", old.name, "creation", "2025-06-01 10:00:00", update_modified=False)
		log, _result = self._push("Supplier", old.name)
		self.assertEqual(log.status, "Failed")
		self.assertIn("before 2026-01-01", log.error_message)
		self.assertEqual(self._imports(), [])

		new = self._supplier()
		log, result = self._push("Supplier", new.name)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(len(self._imports()), 1)

	def test_the_date_is_required_with_that_option(self):
		with self.assertRaises(frappe.ValidationError):
			configure_settings(create_missing_masters=master_links.CREATE_FROM_DATE, create_masters_from=None)

	def test_an_unloaded_company_is_never_read_as_absent(self):
		supplier = self._supplier()
		self.tally.loaded_companies = ["Some Other Company"]
		log, result = self._push("Supplier", supplier.name)
		self.assertFalse(result.ok)
		self.assertEqual(log.status, "Pending")
		self.assertEqual(log.attempts, 0)
		self.assertIn("not loaded", log.error_message)
		self.assertEqual(self._imports(), [])

	def test_an_unreachable_gateway_holds_the_row(self):
		supplier = self._supplier()
		self.tally.raise_connection_error = True
		log, result = self._push("Supplier", supplier.name)
		self.assertFalse(result.ok)
		self.assertEqual(log.status, "Pending")
		self.assertEqual(log.attempts, 0)

	def test_a_linked_ledger_is_never_altered_and_vouchers_use_tallys_name(self):
		supplier = self._supplier()
		tally_name = supplier.supplier_name.upper()  # Tally holds it in other case: still the same ledger
		self.assertNotEqual(tally_name, supplier.supplier_name)
		self.tally.seed_ledger(tally_name, parent="Sundry Creditors")
		log, _result = self._push("Supplier", supplier.name)
		self.assertEqual(log.status, "Synced")
		self.assertEqual(
			resolve_party_ledger_name("Supplier", supplier.name), tally_name, "vouchers use Tally's own name"
		)

		again = sync_party_ledger("Supplier", supplier.name, trigger="update")
		self.assertTrue(again.get("skipped"), again)

		# A different Tally name on the Supplier means a different ledger: it is looked up again.
		other = f"{supplier.supplier_name} Two"
		self.tally.seed_ledger(other, parent="Sundry Creditors")
		frappe.db.set_value("Supplier", supplier.name, "tally_ledger_name", other, update_modified=False)
		log, result = self._push("Supplier", supplier.name)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(self._payload(log)["link"]["tally_name"], other)
		self.assertEqual(self._imports(), [])

	# --------------------------------------------------------- per-company state

	def test_sync_state_belongs_to_one_tally_company(self):
		supplier = self._supplier()
		self.tally.seed_ledger(supplier.supplier_name, parent="Sundry Creditors")
		self._push("Supplier", supplier.name)
		self.assertTrue(already_synced("Supplier", supplier.name))

		# The site moves from the test company to the live one: nothing Synced there yet.
		configure_settings(
			tally_companies=[{"tally_company": "Live Co", "erpnext_company": "_Test Company", "enabled": 1}]
		)
		self.assertEqual(frappe.db.get_single_value("Tally Settings", "tally_company"), "Live Co")
		self.assertFalse(already_synced("Supplier", supplier.name))
		self.assertFalse(find_log("Supplier", supplier.name))

		configure_settings(
			tally_companies=[
				{"tally_company": TEST_TALLY_COMPANY, "erpnext_company": "_Test Company", "enabled": 1}
			]
		)
		self.assertTrue(already_synced("Supplier", supplier.name))

	# ------------------------------------------------------------------- items

	def _item(self, **extra):
		for uom in ("Nos", "Kgs"):
			if not frappe.db.exists("UOM", uom):
				frappe.get_doc({"doctype": "UOM", "uom_name": uom}).insert(ignore_permissions=True)
		if not frappe.db.exists("Item Group", "All Item Groups"):
			frappe.get_doc(
				{"doctype": "Item Group", "item_group_name": "All Item Groups", "is_group": 1}
			).insert(ignore_permissions=True)
		if not frappe.db.exists("Item Group", "ML Group"):
			frappe.get_doc(
				{
					"doctype": "Item Group",
					"item_group_name": "ML Group",
					"parent_item_group": "All Item Groups",
				}
			).insert(ignore_permissions=True)
		code = f"ML-{frappe.generate_hash(length=8)}"
		return make_item(
			code,
			{
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"item_group": "ML Group",
				"gst_hsn_code": "999900",
				**extra,
			},
		)

	def test_an_item_tally_holds_is_linked_without_its_unit_or_group(self):
		item = self._item()
		self.tally.seed_stock_item(item.item_name.upper(), base_unit="nos")
		before = self._unit_and_group_logs()
		log, result = self._push("Item", item.name)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(log.status, "Synced")
		self.assertEqual(self._imports(), [])
		self.assertEqual(self._unit_and_group_logs(), before, "no UOM or Item Group was queued for it")
		self.assertEqual(
			resolve_stock_item(item.name)[0], item.item_name.upper(), "vouchers use Tally's name"
		)

	def _unit_and_group_logs(self):
		return {
			(row.name, row.modified)
			for row in frappe.get_all(
				"Tally Sync Log",
				filters={"reference_doctype": ["in", ["UOM", "Item Group"]]},
				fields=["name", "modified"],
			)
		}

	def test_an_item_counted_in_another_unit_is_refused(self):
		item = self._item()
		self.tally.seed_stock_item(item.item_name, base_unit="Kgs")
		log, _result = self._push("Item", item.name)
		self.assertEqual(log.status, "Failed")
		self.assertIn("'Kgs'", log.error_message)

	def test_a_batch_item_needs_batches_on_tallys_item(self):
		item = self._item()
		frappe.db.set_value("Item", item.name, "has_batch_no", 1, update_modified=False)
		frappe.clear_document_cache("Item", item.name)
		self.tally.seed_stock_item(item.item_name, base_unit="Nos", batchwise=False)
		log, _result = self._push("Item", item.name)
		self.assertEqual(log.status, "Failed")
		self.assertIn("Maintain in Batches", log.error_message)

	def test_a_missing_item_first_brings_its_unit_and_group(self):
		item = self._item()
		log, result = self._push("Item", item.name)
		self.assertFalse(result.ok)
		self.assertEqual(log.status, "Pending")
		self.assertTrue(log.waiting_on_sync_log)
		payload = self._payload(log)
		self.assertTrue(payload.get("depends_on_logs"))
		self.assertEqual(
			frappe.db.get_value("Tally Sync Log", log.waiting_on_sync_log, "reference_doctype"), "UOM"
		)
		self.assertEqual(self._imports(), [], "the item waits; nothing posted yet")

	def test_a_purchase_invoice_refuses_batches_on_a_linked_item_without_them(self):
		"""Called for batch rows only. A linked item is Tally's and is not altered, so it is checked."""
		from tally_connector.tally_connector.sync.outbox import MappingError
		from tally_connector.tally_connector.sync.purchase_invoice import _assert_linked_item_keeps_batches

		with_batches, without = self._item(), self._item()
		self.tally.seed_stock_item(with_batches.item_name, base_unit="Nos", batchwise=True)
		self.tally.seed_stock_item(without.item_name, base_unit="Nos", batchwise=False)
		for item in (with_batches, without):
			log, _result = self._push("Item", item.name)
			self.assertEqual(log.status, "Synced")

		_assert_linked_item_keeps_batches(with_batches.name)
		with self.assertRaises(MappingError) as caught:
			_assert_linked_item_keeps_batches(without.name)
		self.assertIn("Maintain in Batches", str(caught.exception))
