# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_payment_entry
from erpnext.buying.doctype.supplier.test_supplier import create_supplier
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync.outbox import find_log, process_sync_log
from tally_connector.tally_connector.sync.payment_entry import sync_payment_entry
from tally_connector.tally_connector.tests.fake_tally import FakeTally
from tally_connector.tally_connector.tests.helpers import (
	TEST_TALLY_COMPANY,
	configure_settings,
	disable_connector,
	ensure_fiscal_year_for_today,
	ensure_test_bank_account,
	failed_response,
	isolate_from_workers,
	map_account,
	mock_tally_responses,
	ok_response,
)

PAYABLE_ACCOUNT = "Creditors - _TC"

EXTRA_TEST_RECORD_DEPENDENCIES = ["Company"]


class IntegrationTestMasterTransactionSequencing(IntegrationTestCase):
	"""
	Masters and transactions both originate in ERPNext. These tests prove a Payment
	Entry submitted against a not-yet-synced Supplier queues the master automatically
	and *waits* for it (never fails outright, never touches Tally while waiting), and
	that the wait always resolves -- to Synced or to a cascaded Failed -- and never
	hangs indefinitely.
	"""

	def setUp(self):
		isolate_from_workers(self)
		disable_connector()
		ensure_fiscal_year_for_today()
		self.supplier = create_supplier(
			supplier_name=frappe.generate_hash(length=10), without_supplier_group=True
		)
		self.cash_account = ensure_test_bank_account()
		map_account(self.cash_account, "Bank Ledger")
		configure_settings()

	def tearDown(self):
		disable_connector()

	def _submit_pe(self):
		return create_payment_entry(
			party=self.supplier.name,
			paid_from=self.cash_account,
			paid_to=PAYABLE_ACCOUNT,
			save=True,
			submit=True,
		)

	def test_pe_queues_master_and_waits_without_touching_tally(self):
		pe = self._submit_pe()

		master_log_name = find_log("Supplier", self.supplier.name)
		pe_log_name = find_log("Payment Entry", pe.name)
		self.assertTrue(
			master_log_name, "Submitting a PE for an unsynced Supplier must auto-queue the master"
		)
		self.assertTrue(pe_log_name)

		master_log = frappe.get_doc("Tally Sync Log", master_log_name)
		self.assertEqual(master_log.status, "Pending")

		pe_log = frappe.get_doc("Tally Sync Log", pe_log_name)
		self.assertEqual(pe_log.status, "Pending")
		self.assertEqual(pe_log.waiting_on_sync_log, master_log_name)
		self.assertEqual(pe_log.attempts, 0)

		# Processing the blocked PE row must not call Tally at all, and must not
		# spend an attempt -- it is not known yet whether the PE is postable.
		with mock_tally_responses(failed_response("must not be called")) as calls:
			result = process_sync_log(pe_log_name, force=True)
		self.assertEqual(len(calls), 0)
		self.assertFalse(result.ok)
		pe_log.reload()
		self.assertEqual(pe_log.status, "Pending")
		self.assertEqual(pe_log.attempts, 0)

	def test_master_sync_wakes_the_waiting_pe(self):
		pe = self._submit_pe()
		master_log_name = find_log("Supplier", self.supplier.name)
		pe_log_name = find_log("Payment Entry", pe.name)

		with mock_tally_responses(ok_response("MASTER-GUID-1")):
			process_sync_log(master_log_name, force=True)

		self.assertEqual(frappe.db.get_value("Tally Sync Log", master_log_name, "status"), "Synced")
		pe_log = frappe.get_doc("Tally Sync Log", pe_log_name)
		self.assertEqual(pe_log.waiting_on_sync_log, "")
		self.assertEqual(pe_log.status, "Pending")

		# A voucher push is a post and then a read-back export (A4.2), so a canned single answer
		# is not enough: FakeTally answers both.
		tally = FakeTally(company=TEST_TALLY_COMPANY)
		with patch("tally_connector.tally_connector.tally_client.requests.post", tally):
			result = process_sync_log(pe_log_name, force=True)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(frappe.db.get_value("Tally Sync Log", pe_log_name, "status"), "Synced")
		# The company check, the REMOTEID lookup, the post, the read-back.
		self.assertEqual(len(tally.requests), 4, "company check, REMOTEID lookup, post, read-back")

	def test_master_failure_cascades_to_the_waiting_pe_instead_of_hanging(self):
		"""Directly answers the open question: a master that resolves badly must never
		leave its dependent stuck Pending forever. There is no separate "Conflict"
		state for the wake logic to miss -- every master outcome is Synced or Failed,
		and Failed always cascades immediately."""
		pe = self._submit_pe()
		master_log_name = find_log("Supplier", self.supplier.name)
		pe_log_name = find_log("Payment Entry", pe.name)

		with mock_tally_responses(failed_response("Tally rejected the ledger permanently")):
			process_sync_log(master_log_name, force=True)

		self.assertEqual(frappe.db.get_value("Tally Sync Log", master_log_name, "status"), "Failed")

		pe_log = frappe.get_doc("Tally Sync Log", pe_log_name)
		self.assertEqual(pe_log.status, "Failed")
		self.assertIn(master_log_name, pe_log.error_message)
		self.assertEqual(
			frappe.db.get_value("Payment Entry", pe.name, "tally_sync_status"),
			"Failed",
		)

	def test_unmapped_account_still_hard_fails_immediately(self):
		"""Scope boundary preserved: Accounts are not auto-synced, and an unmapped one
		still fails the Payment Entry synchronously -- no waiting, no auto-creation."""
		map_account(self.cash_account, "", status="Unmapped")
		pe = create_payment_entry(
			party=self.supplier.name,
			paid_from=self.cash_account,
			paid_to=PAYABLE_ACCOUNT,
			save=True,
			submit=True,
		)
		with self.assertRaises(frappe.ValidationError):
			sync_payment_entry(pe.name, trigger="manual")

		# The party master must not have been queued off the back of a request that
		# never got far enough to need it.
		self.assertFalse(find_log("Supplier", self.supplier.name))
