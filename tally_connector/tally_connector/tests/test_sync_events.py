# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""A6: a Tally Sync Log keeps its history; a cancel no longer destroys the create."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, now_datetime

from tally_connector.tally_connector import tasks
from tally_connector.tally_connector.sync import circuit
from tally_connector.tally_connector.sync.outbox import (
	abandon_pending_push,
	get_or_create_log,
	process_sync_log,
	queue_cancel_push,
)
from tally_connector.tally_connector.tests.fake_tally import FakeTally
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


class TestSyncEvents(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		isolate_from_workers(self)
		circuit.close_circuit()
		self.tally = FakeTally(company=COMPANY)
		self.name = f"ACC-PAY-EV-{frappe.generate_hash(length=8)}"
		self.remote_id = make_remote_id(COMPANY, self.name)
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
		settings.save(ignore_permissions=True)
		self.create_xml = build_payment_voucher_xml(
			company=COMPANY,
			date="2026-08-18",
			party_ledger="POC Test Party",
			cash_ledger="Cash",
			amount=100,
			narration=f"ERPNext Payment Entry {self.name}",
			remote_id=self.remote_id,
		)
		self.log_name = get_or_create_log(
			reference_doctype="Payment Entry",
			reference_name=self.name,
			payload={"payment_entry": self.name, "remote_id": self.remote_id},
			request_xml=self.create_xml,
		)

	def events(self):
		log = frappe.get_doc("Tally Sync Log", self.log_name)
		return [(e.operation, e.result) for e in log.events], log

	def test_queueing_and_syncing_leave_two_events_with_their_xml(self):
		self.assertEqual(self.events()[0], [("Create", "Queued")])
		process_sync_log(self.log_name)
		rows, log = self.events()
		self.assertEqual(rows, [("Create", "Queued"), ("Create", "Synced")])
		self.assertEqual(log.events[0].request_xml, self.create_xml)
		self.assertIn("<CREATED>1</CREATED>", log.events[1].response_xml)
		self.assertTrue(log.events[0].logged_on)

	def test_a_cancel_no_longer_destroys_the_create(self):
		process_sync_log(self.log_name)
		masterid = frappe.db.get_value("Tally Sync Log", self.log_name, "tally_masterid")
		cancel_xml = build_voucher_cancel_xml(company=COMPANY, master_id=masterid, remote_id=self.remote_id)
		queue_cancel_push(
			reference_doctype="Payment Entry",
			reference_name=self.name,
			cancel_xml=cancel_xml,
			payload={"operation": "cancel", "payment_entry": self.name},
		)
		process_sync_log(self.log_name, force=True)
		rows, log = self.events()
		self.assertEqual(
			rows,
			[("Create", "Queued"), ("Create", "Synced"), ("Cancel", "Queued"), ("Cancel", "Synced")],
		)
		# The parent shows only the cancel (current state), the history still holds the create.
		self.assertIn('ACTION="Cancel"', log.request_xml)
		self.assertIn('ACTION="Create"', log.events[0].request_xml)
		self.assertIn(self.remote_id, log.events[0].request_xml)

	def test_a_failure_is_recorded_with_its_reason_and_a_retry_is_a_new_event(self):
		self.tally.drop_ledgers = {"Cash"}
		process_sync_log(self.log_name)
		rows, log = self.events()
		self.assertEqual(rows, [("Create", "Queued"), ("Create", "Failed")])
		self.assertIn("ledger 'Cash'", log.events[1].message)

		self.tally.drop_ledgers = set()
		get_or_create_log(
			reference_doctype="Payment Entry",
			reference_name=self.name,
			payload={"payment_entry": self.name, "remote_id": self.remote_id},
			request_xml=self.create_xml,
		)
		process_sync_log(self.log_name, force=True)
		rows, _ = self.events()
		self.assertEqual(
			rows,
			[("Create", "Queued"), ("Create", "Failed"), ("Alter", "Queued"), ("Alter", "Synced")],
			"the voucher already existed, so the retry is an Alter",
		)

	def test_abandoning_a_push_is_recorded(self):
		abandon_pending_push("Payment Entry", self.name)
		rows, log = self.events()
		self.assertEqual(rows, [("Create", "Queued"), ("Create", "Failed")])
		self.assertIn("cancelled in ERPNext before it reached Tally", log.events[1].message)

	def test_waiting_for_a_master_adds_no_events(self):
		# Holds and waits are not history: only queue, success and failure are.
		self.tally.raise_connection_error = True
		process_sync_log(self.log_name)
		self.assertEqual(self.events()[0], [("Create", "Queued")])

	def test_the_purge_clears_old_xml_but_keeps_the_history_rows(self):
		process_sync_log(self.log_name)
		frappe.db.set_value("Tally Sync Log", self.log_name, "synced_on", add_days(now_datetime(), -400))
		tasks.purge_synced_xml()
		rows, log = self.events()
		self.assertEqual(rows, [("Create", "Queued"), ("Create", "Synced")], "who/when/result stay")
		self.assertEqual(log.request_xml or "", "")
		self.assertTrue(all(not (e.request_xml or e.response_xml) for e in log.events))

	def test_a_recent_row_keeps_its_xml_in_the_history(self):
		process_sync_log(self.log_name)
		tasks.purge_synced_xml()
		_, log = self.events()
		self.assertEqual(log.events[0].request_xml, self.create_xml)


if __name__ == "__main__":
	import unittest

	unittest.main()
