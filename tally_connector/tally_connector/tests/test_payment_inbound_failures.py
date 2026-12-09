# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Inbound payment import: how a voucher that cannot be imported is recorded.

Uses real vouchers from the Tally fixture. Voucher 31 carries an Advance allocation, so
build_payment_entry rejects it before any invoice or supplier lookup -- which lets the
whole failure path be tested without setting up invoices.
"""

import dataclasses
import os
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import payment_inbound
from tally_connector.tally_connector.sync.payment_inbound import process_payment_voucher
from tally_connector.tally_connector.tests.helpers import configure_settings, disable_connector
from tally_connector.tally_connector.xml_reader import parse_vouchers

EXTRA_TEST_RECORD_DEPENDENCIES = ["Company"]

FIXTURE = os.path.join(
	os.path.dirname(__file__), "fixtures", "payment_vouchers_20260901_20261021_response.xml"
)


class IntegrationTestInboundFailures(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		with open(FIXTURE, encoding="utf-8") as f:
			cls.by_number = {r.voucher_number: r for r in parse_vouchers(f.read())}

	def setUp(self):
		super().setUp()
		self.settings = configure_settings()
		self.addCleanup(disable_connector)
		# Commits are real on purpose: process_payment_voucher rolls back on failure, so a
		# patched (no-op) commit would let that rollback erase the previous poll's log and
		# hide exactly the repeat-failure behaviour under test. Remove what we wrote instead.
		self.addCleanup(self._delete_logs)
		notify = patch("tally_connector.tally_connector.sync.notify.notify_sync_failure")
		self.notify = notify.start()
		self.addCleanup(notify.stop)
		crash_log = patch("frappe.log_error")
		self.log_error = crash_log.start()
		self.addCleanup(crash_log.stop)

		self.voucher = self.by_number["31"]  # Advance allocation -> MappingError

	def _delete_logs(self):
		frappe.db.rollback()
		frappe.db.delete("Tally Sync Log", {"direction": "Tally to ERPNext", "tally_guid": self.voucher.guid})
		frappe.db.commit()

	def _log(self, voucher=None):
		name = frappe.db.get_value(
			"Tally Sync Log",
			{"direction": "Tally to ERPNext", "tally_guid": (voucher or self.voucher).guid},
			"name",
		)
		return frappe.get_doc("Tally Sync Log", name) if name else None

	def test_first_failure_is_recorded_and_notified(self):
		self.assertEqual(process_payment_voucher(self.voucher, self.settings), "failed")
		log = self._log()
		self.assertEqual((log.status, log.attempts), ("Failed", 1))
		self.assertIn("Advance", log.error_message)
		self.assertEqual(self.notify.call_count, 1)
		self.assertTrue(self.voucher.masterid, "the fixture voucher has a MASTERID")
		self.assertEqual(log.tally_masterid, self.voucher.masterid, "shown on the log, as on a pushed one")

	def test_same_failure_again_writes_nothing(self):
		process_payment_voucher(self.voucher, self.settings)
		first = self._log()

		for _ in range(3):  # three more polls
			self.assertEqual(process_payment_voucher(self.voucher, self.settings), "failed")

		log = self._log()
		self.assertEqual(log.attempts, 1, "a repeat of the identical failure must not count as an attempt")
		self.assertEqual(log.modified, first.modified, "and must not rewrite the log")
		self.assertEqual(frappe.db.count("Tally Sync Log", {"tally_guid": self.voucher.guid}), 1)
		self.assertEqual(self.notify.call_count, 1)

	def test_a_voucher_edited_in_tally_is_a_new_failure(self):
		process_payment_voucher(self.voucher, self.settings)
		edited = dataclasses.replace(self.voucher, narration="edited in Tally", alter_id="999")

		process_payment_voucher(edited, self.settings)

		log = self._log()
		self.assertEqual(log.attempts, 2)
		self.assertIn("edited in Tally", log.payload)

	def test_a_different_reason_is_a_new_failure(self):
		process_payment_voucher(self.voucher, self.settings)
		frappe.db.set_value("Tally Sync Log", self._log().name, "error_message", "an older, different reason")
		frappe.db.commit()  # the import path rolls back on failure; keep this edit

		process_payment_voucher(self.voucher, self.settings)

		log = self._log()
		self.assertEqual(log.attempts, 2)
		self.assertIn("Advance", log.error_message)

	def test_a_crash_is_logged_once_not_on_every_poll(self):
		with patch.object(payment_inbound, "build_payment_entry", side_effect=RuntimeError("boom")):
			for _ in range(3):
				process_payment_voucher(self.voucher, self.settings)

		self.assertEqual(self._log().attempts, 1)
		self.assertEqual(self.log_error.call_count, 1)

	def test_fixing_the_cause_still_imports_it(self):
		# A repeat is only suppressed while it still fails. Once build_payment_entry succeeds,
		# the voucher must go through and the log must turn Synced.
		process_payment_voucher(self.voucher, self.settings)
		pe = frappe._dict(name="PE-FAKE-1")
		built = frappe._dict(insert=lambda **k: None, submit=lambda: None, name=pe.name)

		with patch.object(payment_inbound, "build_payment_entry", return_value=built):
			self.assertEqual(process_payment_voucher(self.voucher, self.settings), "created")

		log = self._log()
		self.assertEqual(log.status, "Synced")
		self.assertEqual(log.reference_name, "PE-FAKE-1")


class IntegrationTestChangedInTally(IntegrationTestCase):
	"""A voucher imported earlier is edited or cancelled in Tally: flagged and announced once."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		with open(FIXTURE, encoding="utf-8") as f:
			cls.by_number = {r.voucher_number: r for r in parse_vouchers(f.read())}

	def setUp(self):
		super().setUp()
		self.settings = configure_settings()
		self.addCleanup(disable_connector)
		self.voucher = self.by_number["41"]  # ALTERID 90 in the fixture
		self.addCleanup(self._delete_logs)
		notify = patch("tally_connector.tally_connector.sync.notify.notify_tally_change")
		self.notify = notify.start()
		self.addCleanup(notify.stop)
		# The Payment Entry created from it earlier: only its log matters here.
		payment_inbound._write_inbound_log(self.voucher, "Synced", pe_name="PE-TEST-0001")

	def _delete_logs(self):
		frappe.db.rollback()
		frappe.db.delete("Tally Sync Log", {"direction": "Tally to ERPNext", "tally_guid": self.voucher.guid})
		frappe.db.commit()

	def _log(self):
		name = frappe.db.get_value(
			"Tally Sync Log", {"direction": "Tally to ERPNext", "tally_guid": self.voucher.guid}, "name"
		)
		return frappe.get_doc("Tally Sync Log", name)

	def test_the_alter_id_is_kept_when_a_voucher_is_imported(self):
		self.assertEqual(self._log().tally_alter_id, "90")

	def test_an_unchanged_voucher_is_left_alone(self):
		self.assertEqual(process_payment_voucher(self.voucher, self.settings), "skipped")
		self.assertFalse(self._log().tally_change)
		self.notify.assert_not_called()

	def test_an_edit_is_flagged_and_announced_once(self):
		edited = dataclasses.replace(self.voucher, alter_id="91", narration="changed")

		process_payment_voucher(edited, self.settings)
		process_payment_voucher(edited, self.settings)  # next poll, same edit

		log = self._log()
		self.assertEqual(
			(log.tally_change, log.tally_alter_id, log.status), ("Edited in Tally", "91", "Synced")
		)
		self.assertEqual(self.notify.call_count, 1)

	def test_a_second_edit_is_announced_again(self):
		process_payment_voucher(dataclasses.replace(self.voucher, alter_id="91"), self.settings)
		process_payment_voucher(dataclasses.replace(self.voucher, alter_id="92"), self.settings)

		self.assertEqual(self._log().tally_alter_id, "92")
		self.assertEqual(self.notify.call_count, 2)

	def test_a_cancel_is_flagged_and_announced_once(self):
		cancelled = dataclasses.replace(self.voucher, alter_id="93", is_cancelled=True, entries=())

		self.assertEqual(process_payment_voucher(cancelled, self.settings), "skipped")
		process_payment_voucher(cancelled, self.settings)

		self.assertEqual(self._log().tally_change, "Cancelled in Tally")
		self.assertEqual(self.notify.call_count, 1)

	def test_a_cancel_after_an_edit_replaces_the_flag(self):
		process_payment_voucher(dataclasses.replace(self.voucher, alter_id="91"), self.settings)
		process_payment_voucher(
			dataclasses.replace(self.voucher, alter_id="92", is_cancelled=True), self.settings
		)

		self.assertEqual(self._log().tally_change, "Cancelled in Tally")

	def test_a_log_from_before_alter_ids_were_kept_still_detects_an_edit(self):
		# Older rows hold the AlterID only inside the stored payload.
		frappe.db.set_value("Tally Sync Log", self._log().name, "tally_alter_id", "")
		frappe.db.commit()

		process_payment_voucher(self.voucher, self.settings)  # same AlterID: backfilled, no alert
		self.assertEqual(self._log().tally_alter_id, "90")
		self.notify.assert_not_called()

		frappe.db.set_value("Tally Sync Log", self._log().name, "tally_alter_id", "")
		frappe.db.commit()
		process_payment_voucher(dataclasses.replace(self.voucher, alter_id="91"), self.settings)
		self.assertEqual(self._log().tally_change, "Edited in Tally")

	def test_a_cancelled_voucher_that_was_never_imported_creates_nothing(self):
		other = dataclasses.replace(self.voucher, guid="never-imported-guid", is_cancelled=True)
		self.assertEqual(process_payment_voucher(other, self.settings), "skipped")
		# Remembered as Skipped (no Payment Entry, no mail), so the re-check leaves it alone.
		self.assertEqual(
			frappe.db.get_value("Tally Sync Log", {"tally_guid": "never-imported-guid"}, "status"), "Skipped"
		)
		self.assertFalse(frappe.db.exists("Payment Entry", {"tally_guid": "never-imported-guid"}))
		self.notify.assert_not_called()
