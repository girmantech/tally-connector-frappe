# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
A4.2 in the outbox: a voucher is Synced only when Tally, asked afterwards, holds what was sent.

FakeTally stands in for TallyPrime and models the behaviours proven live on 2026-11-01: a repeat post with the same REMOTEID alters, a cancel needs the REMOTEID, a
stored voucher exports with its GUID and ALTERID. NOT live-verified end to end through the
outbox; the read-back itself was run against real vouchers .
"""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import circuit
from tally_connector.tally_connector.sync.mapping import make_unique_key
from tally_connector.tally_connector.sync.outbox import already_synced, process_sync_log, queue_cancel_push
from tally_connector.tally_connector.tests.fake_tally import FakeTally, _import_result
from tally_connector.tally_connector.tests.helpers import isolate_from_workers
from tally_connector.tally_connector.xml_builder import (
	build_payment_voucher_xml,
	build_voucher_cancel_xml,
	make_remote_id,
)

EXTRA_TEST_RECORD_DEPENDENCIES = []

COMPANY = "POC Test Company"


class _HeldLock:
	def release(self):
		pass


class TestReadBackInOutbox(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		isolate_from_workers(self)
		circuit.close_circuit()
		self.tally = FakeTally(company=COMPANY)
		self.pe_name = f"ACC-PAY-RB-{frappe.generate_hash(length=8)}"
		self.remote_id = make_remote_id(COMPANY, self.pe_name)
		for p in (
			patch("tally_connector.tally_connector.tally_client.requests.post", self.tally),
			patch("frappe.db.commit"),
			patch("tally_connector.tally_connector.sync.outbox.set_source_fields"),
			patch("tally_connector.tally_connector.sync.outbox._acquire_push_lock", return_value=_HeldLock()),
			patch("frappe.sendmail"),
			patch("frappe.msgprint"),
		):
			p.start()
			self.addCleanup(p.stop)
		self.addCleanup(circuit.close_circuit)
		self.addCleanup(frappe.db.rollback)
		settings = frappe.get_single("Tally Settings")
		settings.enabled = 1
		settings.tally_company = COMPANY
		settings.tally_base_url = "http://127.0.0.1:9000"
		settings.request_timeout_sec = 15
		settings.save(ignore_permissions=True)
		self.log = self._insert_log()

	def _xml(self):
		return build_payment_voucher_xml(
			company=COMPANY,
			date="2026-08-18",
			party_ledger="POC Test Party",
			cash_ledger="Cash",
			amount=100,
			narration=f"ERPNext Payment Entry {self.pe_name}",
			remote_id=self.remote_id,
		)

	def _insert_log(self):
		doc = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": "Payment Entry",
				"reference_name": self.pe_name,
				"direction": "ERPNext to Tally",
				"status": "Pending",
				"remote_id": self.remote_id,
				"attempts": 0,
				"payload": frappe.as_json({"payment_entry": self.pe_name}, indent=2),
				"request_xml": self._xml(),
			}
		)
		doc.flags.ignore_links = True
		doc.insert(ignore_permissions=True)
		return doc

	def _retry(self):
		"""What a manual Retry does to the row: re-arm it with the (possibly rebuilt) XML."""
		self.log.reload()
		self.log.status = "Pending"
		self.log.error_message = ""
		self.log.request_xml = self._xml()
		self.log.save(ignore_permissions=True)

	def _posts(self):
		return [r for r in self.tally.requests if "Import Data" in r["body"]]

	def _exports(self):
		return [r for r in self.tally.requests if "ERPNextReadBack" in r["body"]]

	def test_a_good_push_is_verified_and_records_guid_and_alterid(self):
		result = process_sync_log(self.log.name)
		self.assertTrue(result.ok, result.error)
		self.log.reload()
		self.assertEqual(self.log.status, "Synced")
		self.assertEqual(self.log.tally_masterid, result.guid)
		self.assertEqual(self.log.tally_guid, f"FAKE-COMPANY-GUID-{int(result.guid):08x}")
		self.assertTrue(self.log.tally_alter_id)
		self.assertEqual((len(self._posts()), len(self._exports())), (1, 1))

	def test_a_line_tally_dropped_makes_the_row_failed_with_the_difference(self):
		self.tally.drop_ledgers = {"Cash"}
		result = process_sync_log(self.log.name)
		self.assertFalse(result.ok)
		self.log.reload()
		self.assertEqual(self.log.status, "Failed")
		self.assertIn("ledger 'Cash': sent 100.00, missing in Tally", self.log.error_message)
		self.assertEqual(self.log.attempts, 1)
		self.assertTrue(self.log.tally_masterid, "the voucher that exists in Tally is remembered")
		self.assertEqual(self.tally.voucher_count(include_cancelled=False), 1)
		self.assertEqual(already_synced("Payment Entry", self.pe_name), "", "a Failed row is not Synced")

	def test_retry_after_the_cause_is_fixed_alters_the_voucher_it_does_not_create_another(self):
		self.tally.drop_ledgers = {"Cash"}
		process_sync_log(self.log.name)
		first_id = frappe.db.get_value("Tally Sync Log", self.log.name, "tally_masterid")

		self.tally.drop_ledgers = set()  # the cause is fixed
		self._retry()
		result = process_sync_log(self.log.name, force=True)

		self.assertTrue(result.ok, result.error)
		self.assertEqual(self.tally.voucher_count(include_cancelled=True), 1, "no second voucher")
		self.log.reload()
		self.assertEqual(self.log.status, "Synced")
		self.assertEqual(self.log.tally_masterid, first_id)
		self.assertEqual(len(self._posts()), 2, "the second post altered (same REMOTEID)")

	def test_retry_of_a_voucher_that_is_already_right_does_not_post_again(self):
		# The post worked, the read-back could not be done. The next run only reads back.
		self.tally.voucher_export_override = "<ENVELOPE><BODY>cut"
		first = process_sync_log(self.log.name)
		self.assertFalse(first.ok)
		self.log.reload()
		self.assertEqual(self.log.status, "Pending", "held, not failed")
		self.assertEqual(self.log.attempts, 0, "no attempt spent: the voucher itself was accepted")
		self.assertTrue(self.log.tally_masterid)
		self.assertEqual(len(self._posts()), 1)

		self.tally.voucher_export_override = None
		second = process_sync_log(self.log.name, force=True)
		self.assertTrue(second.ok, second.error)
		self.log.reload()
		self.assertEqual(self.log.status, "Synced")
		self.assertEqual(len(self._posts()), 1, "still one post: the retry only looked")
		self.assertEqual(self.tally.voucher_count(include_cancelled=True), 1)

	def test_tally_unreachable_for_the_read_back_holds_the_row_and_opens_the_circuit(self):
		original = self.tally.__call__

		calls = {"n": 0}

		def flaky(*a, **kw):
			calls["n"] += 1
			if calls["n"] == 3:  # the read-back (after the company check and the post)
				self.tally.raise_timeout = True
			try:
				return original(*a, **kw)
			finally:
				self.tally.raise_timeout = False

		with patch("tally_connector.tally_connector.tally_client.requests.post", flaky):
			result = process_sync_log(self.log.name)
		self.assertFalse(result.ok)
		self.assertEqual(result.error_kind, "transient")
		self.log.reload()
		self.assertEqual(self.log.status, "Pending")
		self.assertEqual(self.log.attempts, 0)
		self.assertIn("could not be checked yet", self.log.error_message)
		self.assertTrue(circuit.is_open())

	def test_a_second_voucher_where_one_exists_is_reported_not_hidden(self):
		# Row already knows voucher X. If REMOTEID somehow no longer matches, Tally creates Y.
		process_sync_log(self.log.name)
		self.log.reload()
		known = self.log.tally_masterid
		self.tally.vouchers.clear()  # Tally lost the REMOTEID link; voucher X now looks foreign
		self.tally.vouchers["something-else"] = {
			"id": known,
			"party": "x",
			"date": "",
			"amount": "",
			"cancelled": False,
			"ledger_lines": [],
			"stock_items": [],
			"alter_id": "1",
		}
		self.log.status = "Pending"
		self.log.request_xml = self._xml()
		self.log.save(ignore_permissions=True)
		result = process_sync_log(self.log.name, force=True)
		self.assertFalse(result.ok)
		self.log.reload()
		self.assertEqual(self.log.status, "Failed")
		self.assertIn("created a new voucher", self.log.error_message)
		self.assertEqual(self.log.tally_masterid, known, "the original id is kept")

	def test_a_cancel_is_verified_and_a_cancel_that_did_nothing_fails(self):
		process_sync_log(self.log.name)
		self.log.reload()
		masterid = self.log.tally_masterid

		def cancel(expect_ok):
			queue_cancel_push(
				reference_doctype="Payment Entry",
				reference_name=self.pe_name,
				cancel_xml=build_voucher_cancel_xml(
					company=COMPANY, master_id=masterid, remote_id=self.remote_id
				),
				payload={"operation": "cancel", "payment_entry": self.pe_name},
			)
			result = process_sync_log(self.log.name, force=True)
			self.assertEqual(result.ok, expect_ok, result.error)
			self.log.reload()
			return result

		self.tally.ignore_cancel = True
		cancel(False)
		self.assertEqual(self.log.status, "Failed")
		self.assertIn("still shows the voucher as live", self.log.error_message)

		self.tally.ignore_cancel = False
		cancel(True)
		self.assertEqual(self.log.status, "Synced")
		self.assertEqual(self.tally.voucher_count(include_cancelled=False), 0)

	def test_masters_are_not_read_back_in_this_step(self):
		doc = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": "Supplier",
				"reference_name": f"SUP-{frappe.generate_hash(length=6)}",
				"direction": "ERPNext to Tally",
				"status": "Pending",
				"request_xml": self._xml(),  # content is irrelevant: only the document type decides
				"payload": "{}",
			}
		)
		doc.flags.ignore_links = True
		doc.insert(ignore_permissions=True)
		with patch("tally_connector.tally_connector.sync.outbox._guid_from_master_export", return_value=""):
			process_sync_log(doc.name)
		self.assertEqual(len(self._exports()), 0)

	def _numbering_type(self, method):
		frappe.db.delete("Tally Voucher Type", {"tally_company": COMPANY, "voucher_type_name": "Payment"})
		if method:
			frappe.get_doc(
				{
					"doctype": "Tally Voucher Type",
					"tally_company": COMPANY,
					"voucher_type_name": "Payment",
					"numbering_method": method,
					"is_present": 1,
					"unique_key": make_unique_key(COMPANY, "Payment"),
				}
			).insert(ignore_permissions=True)

	def _refused_with_only_exceptions(self):
		with patch.object(self.tally, "_import_voucher", return_value=_import_result(exceptions=1)):
			process_sync_log(self.log.name)
		return frappe.db.get_value("Tally Sync Log", self.log.name, "error_message") or ""

	def test_a_bare_exceptions_answer_names_a_manual_type_without_a_number(self):
		self.assertNotIn("<VOUCHERNUMBER>", self._xml(), "the payment voucher is sent without a number")
		self._numbering_type("Manual")
		error = self._refused_with_only_exceptions()
		self.assertIn("EXCEPTIONS=1", error)
		self.assertIn("numbers vouchers by hand (Manual)", error)
		self.assertIn("Voucher Number", error)

	def test_an_unknown_type_gets_the_likely_cause_and_an_automatic_one_none(self):
		self._numbering_type("")
		self.assertIn("A common cause", self._refused_with_only_exceptions())
		self._retry()
		self._numbering_type("Automatic")
		self.assertEqual(self._refused_with_only_exceptions().split(" (gave up")[0], "EXCEPTIONS=1")

	def test_a_line_error_is_not_given_the_numbering_hint(self):
		self._numbering_type("Manual")
		response = _import_result(exceptions=1, line_errors=["Ledger 'X' does not exist!"])
		with patch.object(self.tally, "_import_voucher", return_value=response):
			process_sync_log(self.log.name)
		error = frappe.db.get_value("Tally Sync Log", self.log.name, "error_message")
		self.assertNotIn("Manual", error)


if __name__ == "__main__":
	import unittest

	unittest.main()
