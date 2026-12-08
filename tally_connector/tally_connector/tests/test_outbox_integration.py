# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Outbox wiring tests against a Frappe site (test_tally.local).

HTTP never leaves the process: FakeTally stands in for TallyPrime. Commits are no-ops so
each test can roll back. Source-doc field updates are stubbed so we do not need a full
Payment Entry chart of accounts.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import now_datetime

from tally_connector.tally_connector.sync import circuit
from tally_connector.tally_connector.sync.outbox import (
	MappingError,
	already_synced,
	process_sync_log,
	queue_cancel_push,
)
from tally_connector.tally_connector.sync.payment_entry import (
	assert_company_mapped,
	cancel_payment_entry,
)
from tally_connector.tally_connector.tasks import retry_due_sync_logs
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


def _payment_xml(pe_name: str) -> str:
	return build_payment_voucher_xml(
		company=COMPANY,
		date="2026-08-18",
		party_ledger="POC Test Party",
		cash_ledger="Cash",
		amount=100,
		narration=f"ERPNext Payment Entry {pe_name}",
		remote_id=make_remote_id(COMPANY, pe_name),
	)


class IntegrationTestTallyOutbox(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		isolate_from_workers(self)
		circuit.close_circuit()
		self.tally = FakeTally(company=COMPANY)
		self.pe_name = f"ACC-PAY-TEST-{frappe.generate_hash(length=8)}"
		self._patches = [
			patch("tally_connector.tally_connector.tally_client.requests.post", self.tally),
			patch("frappe.db.commit"),
			patch("tally_connector.tally_connector.sync.outbox.set_source_fields"),
			patch("tally_connector.tally_connector.sync.documents.set_source_fields"),
			patch(
				"tally_connector.tally_connector.sync.outbox._acquire_push_lock",
				return_value=_HeldLock(),
			),
			patch("frappe.sendmail"),
			patch("frappe.msgprint"),
		]
		for p in self._patches:
			p.start()
			self.addCleanup(p.stop)
		self.addCleanup(circuit.close_circuit)
		self.addCleanup(frappe.db.rollback)
		self._enable_connector()

	def _enable_connector(self):
		settings = frappe.get_single("Tally Settings")
		settings.enabled = 1
		settings.tally_company = COMPANY
		settings.tally_base_url = "http://127.0.0.1:9000"
		settings.request_timeout_sec = 15
		company = frappe.db.get_value("Company", {"is_group": 0}, "name")
		if not company:
			names = frappe.get_all("Company", pluck="name", limit=1)
			company = names[0] if names else None
		if company and settings.meta.has_field("erpnext_company"):
			settings.erpnext_company = company
		settings.save(ignore_permissions=True)

	def _insert_log(self, *, pe_name: str, xml: str, status: str = "Pending", payload: dict | None = None):
		doc = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": "Payment Entry",
				"reference_name": pe_name,
				"direction": "ERPNext to Tally",
				"status": status,
				"remote_id": make_remote_id(COMPANY, pe_name),
				"attempts": 0,
				"payload": frappe.as_json(payload or {"payment_entry": pe_name}, indent=2),
				"request_xml": xml,
			}
		)
		# Source Payment Entry is not created: these tests cover outbox wiring, not ERPNext
		# accounting setup. Tally Sync Log treats reference_name as identity, not a live FK.
		doc.insert(ignore_permissions=True, ignore_links=True)
		return doc

	def test_process_sync_log_marks_synced_with_lastvchid(self):
		log = self._insert_log(pe_name=self.pe_name, xml=_payment_xml(self.pe_name))
		result = process_sync_log(log.name)

		self.assertTrue(result.ok, result.error)
		self.assertTrue(result.guid)
		log.reload()
		self.assertEqual(log.status, "Synced")
		self.assertEqual(log.tally_masterid, result.guid)
		self.assertTrue(log.tally_guid.startswith("FAKE-COMPANY-GUID-"), "the read-back fills the GUID")
		self.assertTrue(log.tally_alter_id, "and Tally's change counter")
		self.assertFalse((log.error_message or "").strip())
		if log.meta.has_field("last_result"):
			self.assertIn("Posted", log.last_result or "")
		self.assertEqual(self.tally.voucher_count(include_cancelled=False), 1)

	def test_cancel_push_reuses_row_and_does_not_use_error_message(self):
		log = self._insert_log(pe_name=self.pe_name, xml=_payment_xml(self.pe_name))
		created = process_sync_log(log.name)
		self.assertTrue(created.ok, created.error)

		remote_id = make_remote_id(COMPANY, self.pe_name)
		cancel_xml = build_voucher_cancel_xml(
			company=COMPANY,
			master_id=created.guid,
			remote_id=remote_id,
		)
		queue_cancel_push(
			reference_doctype="Payment Entry",
			reference_name=self.pe_name,
			cancel_xml=cancel_xml,
			payload={"operation": "cancel", "payment_entry": self.pe_name, "tally_guid": created.guid},
		)
		cancelled = process_sync_log(log.name, force=True)

		self.assertTrue(cancelled.ok, cancelled.error)
		self.assertEqual(cancelled.guid, created.guid)
		log.reload()
		self.assertEqual(log.status, "Synced")
		self.assertFalse((log.error_message or "").strip(), "success must not land in Error Message")
		if log.meta.has_field("last_result"):
			self.assertIn("Cancelled", log.last_result or "")
		self.assertEqual(self.tally.voucher_count(include_cancelled=False), 0)
		self.assertEqual(self.tally.voucher_count(include_cancelled=True), 1)

	def test_already_synced_ignores_copied_source_fields(self):
		"""Amend copies tally_guid onto the new PE; only this document's Sync Log counts."""
		log = self._insert_log(pe_name=self.pe_name, xml=_payment_xml(self.pe_name))
		process_sync_log(log.name)

		self.assertTrue(already_synced("Payment Entry", self.pe_name))
		self.assertFalse(
			already_synced("Payment Entry", self.pe_name + "-1"),
			"amended name must not inherit the original's Synced log",
		)

	def test_endpoint_outage_does_not_increment_attempts(self):
		log = self._insert_log(pe_name=self.pe_name, xml=_payment_xml(self.pe_name))
		self.tally.offline = True
		result = process_sync_log(log.name)

		self.assertFalse(result.ok)
		log.reload()
		self.assertEqual(log.status, "Pending")
		self.assertEqual(int(log.attempts or 0), 0)
		self.assertTrue(circuit.is_open())

	def test_second_row_skips_while_circuit_is_open(self):
		first = self._insert_log(pe_name=self.pe_name, xml=_payment_xml(self.pe_name))
		self.tally.offline = True
		process_sync_log(first.name)
		self.assertTrue(circuit.is_open())

		other = f"{self.pe_name}-2"
		second = self._insert_log(pe_name=other, xml=_payment_xml(other))
		calls_before = len(self.tally.requests)
		process_sync_log(second.name)
		self.assertEqual(len(self.tally.requests), calls_before, "open circuit must not POST again")

	def test_recovery_drains_pending_backlog(self):
		first = self._insert_log(pe_name=self.pe_name, xml=_payment_xml(self.pe_name))
		other = f"{self.pe_name}-2"
		second = self._insert_log(pe_name=other, xml=_payment_xml(other))
		self.tally.offline = True
		process_sync_log(first.name)
		self.assertTrue(circuit.is_open())

		self.tally.offline = False
		with patch("tally_connector.tally_connector.sync.outbox.enqueue_process_sync_log") as drain:
			result = process_sync_log(first.name, force=True)

		self.assertTrue(result.ok, result.error)
		self.assertFalse(circuit.is_open())
		enqueued = [call.args[0] for call in drain.call_args_list]
		self.assertIn(second.name, enqueued)
		self.assertNotIn(first.name, enqueued)

	def test_orphan_pending_is_reenqueued(self):
		log = self._insert_log(pe_name=self.pe_name, xml=_payment_xml(self.pe_name))
		enqueued = []

		def capture(log_name, force=False, job_suffix=""):
			enqueued.append(log_name)

		# Freeze scheduler "now" past the 10-minute grace window instead of rewriting
		# creation, which some Frappe versions treat as a protected field.
		future = now_datetime() + timedelta(minutes=15)
		with (
			patch("tally_connector.tally_connector.tasks.now_datetime", return_value=future),
			patch(
				"tally_connector.tally_connector.tasks.enqueue_process_sync_log",
				side_effect=capture,
			),
		):
			retry_due_sync_logs()

		self.assertIn(log.name, enqueued)

	def test_fresh_pending_is_not_stampeded(self):
		log = self._insert_log(pe_name=self.pe_name, xml=_payment_xml(self.pe_name))
		enqueued = []

		def capture(log_name, force=False, job_suffix=""):
			enqueued.append(log_name)

		with patch(
			"tally_connector.tally_connector.tasks.enqueue_process_sync_log",
			side_effect=capture,
		):
			retry_due_sync_logs()

		self.assertNotIn(log.name, enqueued)

	def test_company_mismatch_is_rejected(self):
		settings = SimpleNamespace(tally_company=COMPANY, erpnext_company="Alpha Ltd")
		with self.assertRaises(MappingError) as ctx:
			assert_company_mapped("Beta Ltd", settings)
		self.assertIn("wrong company's books", str(ctx.exception))

	def test_cancel_payment_entry_queues_on_existing_log(self):
		log = self._insert_log(pe_name=self.pe_name, xml=_payment_xml(self.pe_name))
		process_sync_log(log.name)
		with patch(
			"tally_connector.tally_connector.sync.documents.enqueue_process_sync_log"
		) as enq:
			result = cancel_payment_entry(self.pe_name, trigger="manual")
		self.assertTrue(result.get("ok"), result)
		self.assertEqual(result.get("log_name"), log.name)
		enq.assert_called_once()
		self.assertEqual(enq.call_args.kwargs.get("job_suffix"), "cancel")
		log.reload()
		self.assertEqual(log.status, "Pending")
		self.assertIn('ACTION="Cancel"', log.request_xml)

	def test_cancel_before_sync_abandons_pending_push(self):
		log = self._insert_log(pe_name=self.pe_name, xml=_payment_xml(self.pe_name))
		result = cancel_payment_entry(self.pe_name, trigger="manual")
		self.assertTrue(result.get("ok"), result)
		self.assertTrue(result.get("abandoned"))
		log.reload()
		self.assertEqual(log.status, "Failed")
		self.assertIn("before it reached Tally", log.error_message or "")
