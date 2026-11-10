# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

import frappe
from erpnext.buying.doctype.supplier.test_supplier import create_supplier
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync.masters import sync_party_ledger
from tally_connector.tally_connector.sync.outbox import find_log, process_sync_log
from tally_connector.tally_connector.tests.helpers import (
	configure_settings,
	disable_connector,
	failed_response,
	isolate_from_workers,
	mock_tally_responses,
	ok_response,
)


EXTRA_TEST_RECORD_DEPENDENCIES = ["Company"]


class IntegrationTestMastersLifecycle(IntegrationTestCase):
	"""
	ERPNext is the source of truth for masters: these tests assert that a
	Customer/Supplier is pushed to Tally on insert/update without ever checking
	what already exists in Tally, and that repeat pushes are idempotent (diff-based
	skip on update, no duplicate Create on retry).
	"""

	def setUp(self):
		isolate_from_workers(self)
		disable_connector()

	def tearDown(self):
		disable_connector()

	def _new_supplier(self):
		return create_supplier(
			supplier_name=frappe.generate_hash(length=10), without_supplier_group=True
		)

	def test_insert_queues_create_and_reaches_synced(self):
		supplier = self._new_supplier()
		configure_settings()

		result = sync_party_ledger("Supplier", supplier.name, trigger="insert")
		self.assertEqual(result["status"], "Pending")
		log_name = result["log_name"]

		log = frappe.get_doc("Tally Sync Log", log_name)
		self.assertIn('Action="Create"', log.request_xml)
		self.assertIn(supplier.supplier_name, log.request_xml)

		with mock_tally_responses(ok_response("9001")) as calls:
			process_sync_log(log_name, force=True)
		self.assertEqual(len(calls), 1)

		log.reload()
		self.assertEqual(log.status, "Synced")
		self.assertEqual(log.tally_guid, "9001")
		self.assertEqual(frappe.db.get_value("Supplier", supplier.name, "tally_sync_status"), "Synced")

	def test_update_with_no_relevant_change_is_a_noop(self):
		supplier = self._new_supplier()
		configure_settings()

		result = sync_party_ledger("Supplier", supplier.name, trigger="insert")
		with mock_tally_responses(ok_response("9002")):
			process_sync_log(result["log_name"], force=True)

		supplier.reload()
		supplier.supplier_details = "unrelated note that Tally does not care about"
		supplier.save(ignore_permissions=True)

		result = sync_party_ledger("Supplier", supplier.name, trigger="update")
		self.assertTrue(result.get("skipped"))
		self.assertEqual(result["status"], "Synced")

	def test_update_pushes_alter_when_ledger_name_override_changes(self):
		supplier = self._new_supplier()
		configure_settings()

		result = sync_party_ledger("Supplier", supplier.name, trigger="insert")
		original_ledger_name = supplier.supplier_name
		with mock_tally_responses(ok_response("9003")):
			process_sync_log(result["log_name"], force=True)

		supplier.reload()
		supplier.tally_ledger_name = "Renamed Supplier Ledger"
		# on_update fires the sync automatically -- no need to call sync_party_ledger
		# again, and doing so here would just no-op against the row it just updated.
		supplier.save(ignore_permissions=True)

		log_name = find_log("Supplier", supplier.name)
		log = frappe.get_doc("Tally Sync Log", log_name)
		self.assertEqual(log.status, "Pending")
		self.assertIn('Action="Alter"', log.request_xml)
		self.assertIn("Renamed Supplier Ledger", log.request_xml)
		self.assertIn(f'NAME="{original_ledger_name}"', log.request_xml)
		self.assertIn("<NAME>Renamed Supplier Ledger</NAME>", log.request_xml)
		self.assertNotIn("<OLDNAME>", log.request_xml)
		# Tally rejects Alter without PARENT ("Group Name not given"). Sending the
		# same group used at Create is required; sending a *different* group is the
		# reparenting hazard.
		self.assertIn("<PARENT>Sundry Creditors</PARENT>", log.request_xml)

	def test_alter_keeps_create_parent_if_settings_parent_changed(self):
		supplier = self._new_supplier()
		configure_settings()

		result = sync_party_ledger("Supplier", supplier.name, trigger="insert")
		with mock_tally_responses(ok_response("9004")):
			process_sync_log(result["log_name"], force=True)

		configure_settings(tally_supplier_parent="Local Creditors")
		supplier.reload()
		supplier.tally_ledger_name = "Renamed After Settings Change"
		supplier.save(ignore_permissions=True)

		log = frappe.get_doc("Tally Sync Log", find_log("Supplier", supplier.name))
		self.assertIn("<PARENT>Sundry Creditors</PARENT>", log.request_xml)
		self.assertNotIn("Local Creditors", log.request_xml)

	def test_retry_after_failed_attempt_is_still_a_create(self):
		"""A failed attempt against ERPNext-originated data is a Tally/tunnel problem to
		retry, not evidence something already exists there -- so the retry is still a
		Create, not something requiring investigation of Tally's existing state."""
		supplier = self._new_supplier()
		configure_settings()

		result = sync_party_ledger("Supplier", supplier.name, trigger="insert")
		with mock_tally_responses(failed_response("Tally rejected the ledger")):
			process_sync_log(result["log_name"], force=True)

		log = frappe.get_doc("Tally Sync Log", result["log_name"])
		self.assertEqual(log.status, "Failed")

		retry = sync_party_ledger("Supplier", supplier.name, trigger="manual")
		self.assertEqual(retry["status"], "Pending")
		retry_log = frappe.get_doc("Tally Sync Log", retry["log_name"])
		self.assertIn('Action="Create"', retry_log.request_xml)

	def test_retry_after_failed_alter_is_still_an_alter(self):
		supplier = self._new_supplier()
		configure_settings()
		original_name = supplier.supplier_name

		result = sync_party_ledger("Supplier", supplier.name, trigger="insert")
		with mock_tally_responses(ok_response("9005")):
			process_sync_log(result["log_name"], force=True)

		supplier.reload()
		supplier.tally_ledger_name = "Renamed Then Rejected"
		supplier.save(ignore_permissions=True)
		log_name = find_log("Supplier", supplier.name)
		with mock_tally_responses(failed_response("Group Name not given!")):
			process_sync_log(log_name, force=True)
		self.assertEqual(frappe.db.get_value("Tally Sync Log", log_name, "status"), "Failed")

		retry = sync_party_ledger("Supplier", supplier.name, trigger="manual")
		self.assertEqual(retry["status"], "Pending")
		retry_log = frappe.get_doc("Tally Sync Log", retry["log_name"])
		self.assertIn('Action="Alter"', retry_log.request_xml)
		self.assertIn("<PARENT>Sundry Creditors</PARENT>", retry_log.request_xml)
		self.assertIn(f'NAME="{original_name}"', retry_log.request_xml)
		self.assertIn("<NAME>Renamed Then Rejected</NAME>", retry_log.request_xml)
		self.assertNotIn("<OLDNAME>", retry_log.request_xml)
