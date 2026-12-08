# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
A master goes to Tally when a voucher needs it, or with Sync to Tally. Saving one only updates a
master the connector already handles (a log that is not Skipped). Old refusals of masters made before
go-live become Skipped on migrate; other refusals stay Failed.
"""

from __future__ import annotations

import frappe
from erpnext.buying.doctype.supplier.test_supplier import create_supplier
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import stock_masters as SM
from tally_connector.tally_connector.sync.masters import sync_party_ledger
from tally_connector.tally_connector.sync.outbox import find_log, process_sync_log, queue_dependency
from tally_connector.tally_connector.tests.helpers import (
	configure_settings,
	disable_connector,
	isolate_from_workers,
	mock_tally_responses,
	ok_response,
)

EXTRA_TEST_RECORD_DEPENDENCIES = ["Company"]


class TestMastersOnDemand(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		isolate_from_workers(self)
		disable_connector()
		self.addCleanup(disable_connector)
		self.addCleanup(frappe.db.rollback)
		configure_settings(
			sync_rules=[
				{"document": d, "direction": "ERPNext to Tally", "enabled": 1}
				for d in ("Supplier", "Customer", "Item", "Item Group", "UOM", "Purchase Invoice")
			]
		)

	def supplier(self):
		return create_supplier(supplier_name=frappe.generate_hash(length=10), without_supplier_group=True)

	def status(self, doctype, name):
		log = find_log(doctype, name)
		return frappe.db.get_value("Tally Sync Log", log, "status") if log else None

	def test_creating_or_editing_a_master_sends_nothing(self):
		s = self.supplier()  # after_insert ran
		s.supplier_details = "edited"
		s.save(ignore_permissions=True)  # on_update ran
		self.assertIsNone(self.status("Supplier", s.name), "no log, no request")

	def test_a_voucher_that_needs_it_sends_it(self):
		s = self.supplier()
		waiting = queue_dependency(
			"Supplier", s.name, lambda n, trigger: sync_party_ledger("Supplier", n, trigger=trigger)
		)
		self.assertTrue(waiting)
		self.assertEqual(self.status("Supplier", s.name), "Pending")

	def test_sync_to_tally_by_hand_sends_it(self):
		s = self.supplier()
		result = sync_party_ledger("Supplier", s.name, trigger="manual")
		self.assertEqual(result["status"], "Pending")

	def test_once_in_tally_a_relevant_change_is_sent_on_save(self):
		s = self.supplier()
		log = sync_party_ledger("Supplier", s.name, trigger="auto")["log_name"]
		with mock_tally_responses(ok_response("9101")):
			process_sync_log(log, force=True)
		s.reload()
		s.tally_ledger_name = "Renamed In ERPNext"
		s.save(ignore_permissions=True)
		self.assertEqual(self.status("Supplier", s.name), "Pending")
		self.assertIn('Action="Alter"', frappe.db.get_value("Tally Sync Log", log, "request_xml"))

	def test_a_failed_master_is_tried_again_on_save_after_a_fix(self):
		s = self.supplier()
		log = sync_party_ledger("Supplier", s.name, trigger="auto")["log_name"]
		frappe.db.set_value(
			"Tally Sync Log",
			log,
			{"status": "Failed", "error_message": "GSTIN is already on Tally ledger 'X'"},
		)
		s.reload()
		s.tally_ledger_name = "X"
		s.save(ignore_permissions=True)
		self.assertEqual(self.status("Supplier", s.name), "Pending")

	def test_a_skipped_master_waits_for_a_voucher(self):
		s = self.supplier()
		log = sync_party_ledger("Supplier", s.name, trigger="auto")["log_name"]
		frappe.db.set_value("Tally Sync Log", log, "status", "Skipped")
		s.reload()
		s.supplier_details = "edited"
		s.save(ignore_permissions=True)
		self.assertEqual(self.status("Supplier", s.name), "Skipped", "a save leaves it")
		queue_dependency(
			"Supplier", s.name, lambda n, trigger: sync_party_ledger("Supplier", n, trigger=trigger)
		)
		self.assertEqual(self.status("Supplier", s.name), "Pending", "a voucher needing it sends it")

	def test_stock_masters_follow_the_same_rule(self):
		uom = frappe.get_doc({"doctype": "UOM", "uom_name": f"U-{frappe.generate_hash(length=6)}"}).insert(
			ignore_permissions=True
		)
		self.assertIsNone(self.status("UOM", uom.name))
		for trigger in ("insert", "update"):
			self.assertTrue(SM.sync_uom(uom.name, trigger=trigger).get("skipped"))
		self.assertIsNone(self.status("UOM", uom.name))
		self.assertEqual(SM.sync_uom(uom.name, trigger="manual").get("status"), "Pending", "by hand it goes")


class TestOldRefusalsBecomeSkipped(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.addCleanup(frappe.db.rollback)

	def log(self, doctype, status, error, direction="ERPNext to Tally"):
		doc = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": doctype,
				"reference_name": f"R-{frappe.generate_hash(length=6)}",
				"direction": direction,
				"status": status,
				"error_message": error,
				"payload": "{}",
			}
		)
		doc.flags.ignore_links = True
		return doc.insert(ignore_permissions=True).name

	def test_only_the_go_live_refusals_change(self):
		from tally_connector.patches.v1_0 import skip_old_master_refusals

		date_rule = self.log(
			"Supplier",
			"Failed",
			"Ledger 'X' is not in Tally company 'C'. It was in ERPNext before 2026-11-07, so it most likely came from Tally under another name and is not created again.",
		)
		never = self.log(
			"Item",
			"Failed",
			"Stock Item 'I' is not in Tally company 'C', and Tally Settings does not let the connector create masters.",
		)
		gstin = self.log(
			"Supplier", "Failed", "Not created in Tally: GSTIN 27AAA is already on Tally ledger 'Y'."
		)
		inbound = self.log(
			"Payment Entry",
			"Failed",
			"most likely came from Tally under another name",
			direction="Tally to ERPNext",
		)
		skip_old_master_refusals.execute()

		def get(n):
			return frappe.db.get_value("Tally Sync Log", n, ["status", "last_result"])

		self.assertEqual(get(date_rule)[0], "Skipped")
		self.assertIn("was Failed", get(date_rule)[1])
		self.assertEqual(get(never)[0], "Skipped")
		self.assertEqual(get(gstin)[0], "Failed", "someone has to link it")
		self.assertEqual(get(inbound)[0], "Failed", "not a master")
