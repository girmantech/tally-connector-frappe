# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
What a Purchase Invoice and a Payment Entry do on insert, submit and cancel, pinned BEFORE the
document engine so the refactor can be proven behaviour-preserving. Until now the
Purchase Invoice lifecycle had no test at all.

The two documents deliberately differ, and these tests pin the differences too:
Purchase Invoice works in a background job and stays quiet; Payment Entry works inline and tells
the user. Payloads and XML come from tests/fixtures/golden, not from the code under test.
"""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import circuit
from tally_connector.tally_connector.sync import payment_entry as PE
from tally_connector.tally_connector.sync import purchase_invoice as PI
from tally_connector.tally_connector.sync.outbox import MappingError
from tally_connector.tally_connector.tests.helpers import configure_settings, isolate_from_workers

EXTRA_TEST_RECORD_DEPENDENCIES = []

GOLDEN = os.path.join(os.path.dirname(__file__), "fixtures", "golden")
PROCESS_JOB = "tally_connector.tally_connector.sync.outbox.process_sync_log"


def read(name):
	with open(os.path.join(GOLDEN, name), encoding="utf-8", newline="") as f:
		return f.read()


class FakeMeta:
	def has_field(self, fieldname):
		return True


class FakeDoc(frappe._dict):
	"""A source document without the ERPNext accounting setup: only what the lifecycle reads."""

	meta = FakeMeta()

	def is_new(self):
		return True

	def set(self, key, value):
		self[key] = value


class LifecycleCase(IntegrationTestCase):
	source_doctype = ""

	def setUp(self):
		super().setUp()
		self.jobs = isolate_from_workers(self)
		circuit.close_circuit()
		self.source_fields = []
		self.docs = {}
		real_set_value = frappe.db.set_value
		real_get_doc = frappe.get_doc

		def set_value(doctype, name, *args, **kwargs):
			if doctype == self.source_doctype:
				self.source_fields.append((name, args[0] if args else None))
				return None
			return real_set_value(doctype, name, *args, **kwargs)

		def get_doc(*args, **kwargs):
			if len(args) == 2 and args[0] == self.source_doctype and args[1] in self.docs:
				return self.docs[args[1]]
			return real_get_doc(*args, **kwargs)

		for p in (
			patch("frappe.db.commit"),
			patch("frappe.db.set_value", set_value),
			patch("frappe.get_doc", get_doc),
			patch("frappe.sendmail"),
		):
			p.start()
			self.addCleanup(p.stop)
		msgprint = patch("frappe.msgprint")
		self.msgprint = msgprint.start()
		self.addCleanup(msgprint.stop)
		log_error = patch("frappe.log_error")
		self.log_error = log_error.start()
		self.addCleanup(log_error.stop)
		self.addCleanup(frappe.db.rollback)
		self.name = f"{self.source_doctype[:2].upper()}-LC-{frappe.generate_hash(length=8)}"

	def settings(self, *rules):
		rows = [{"document": d, "direction": "ERPNext to Tally", "enabled": 1} for d in rules]
		return configure_settings(sync_rules=rows, tally_company="POC Test Company", erpnext_company="")

	def doc(self, **kw):
		doc = FakeDoc({"doctype": self.source_doctype, "name": self.name, "docstatus": 1, **kw})
		self.docs[self.name] = doc
		return doc

	def job_names(self):
		return [method for method, _kw in self.jobs]

	def log_row(self):
		name = frappe.db.get_value(
			"Tally Sync Log",
			{
				"reference_doctype": self.source_doctype,
				"reference_name": self.name,
				"direction": "ERPNext to Tally",
			},
			"name",
		)
		return frappe.get_doc("Tally Sync Log", name) if name else None

	def synced_row(self, masterid="65"):
		row = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": self.source_doctype,
				"reference_name": self.name,
				"direction": "ERPNext to Tally",
				"status": "Synced",
				"tally_masterid": masterid,
				"request_xml": "<x/>",
			}
		)
		row.flags.ignore_links = True
		row.insert(ignore_permissions=True)
		return row


class TestPurchaseInvoiceHooks(LifecycleCase):
	source_doctype = "Purchase Invoice"

	def test_submit_without_the_rule_does_nothing(self):
		self.settings("Supplier")
		PI.on_submit(self.doc())
		self.assertEqual((self.jobs, self.source_fields), ([], []))

	def test_submit_marks_pending_and_works_in_a_background_job(self):
		self.settings("Purchase Invoice")
		PI.on_submit(self.doc())
		self.assertEqual(
			self.source_fields,
			[(self.name, {"tally_sync_status": "Pending", "tally_guid": "", "tally_last_error": ""})],
		)
		self.assertEqual(len(self.jobs), 1)
		method, kwargs = self.jobs[0]
		self.assertTrue(method.endswith(".run_sync_job"), method)
		self.assertEqual(
			(kwargs["queue"], kwargs["enqueue_after_commit"], kwargs["name"]), ("short", True, self.name)
		)

	def test_during_migrate_nothing_happens(self):
		self.settings("Purchase Invoice")
		frappe.flags.in_migrate = True
		self.addCleanup(lambda: setattr(frappe.flags, "in_migrate", False))
		PI.on_submit(self.doc())
		PI.on_cancel(self.doc())
		self.assertEqual(self.jobs, [])

	def test_cancel_works_in_a_background_job_and_only_with_the_rule(self):
		self.settings("Supplier")
		PI.on_cancel(self.doc())
		self.assertEqual(self.jobs, [])
		self.settings("Purchase Invoice")
		PI.on_cancel(self.doc())
		method, kwargs = self.jobs[0]
		self.assertTrue(method.endswith(".run_cancel_job"), method)
		self.assertEqual(
			(kwargs["queue"], kwargs["enqueue_after_commit"], kwargs["name"]), ("short", True, self.name)
		)

	def test_the_queued_jobs_really_run_the_sync_and_the_cancel(self):
		self.settings("Purchase Invoice")
		self.doc(docstatus=2)
		PI.on_submit(self.docs[self.name])
		PI.on_cancel(self.docs[self.name])
		for method, kwargs in list(self.jobs):
			args = {k: v for k, v in kwargs.items() if k not in ("queue", "enqueue_after_commit")}
			frappe.get_attr(method)(**args)
		self.log_error.assert_not_called()

	def test_a_job_queued_by_the_previous_version_still_runs(self):
		# Those jobs carry only name=..., and live on until a worker picks them up after a deploy.
		self.settings("Purchase Invoice")
		self.doc()
		with patch.object(
			PI, "build_purchase_invoice_payload", return_value=json.loads(read("real_TSL-00047.payload.json"))
		):
			PI.run_sync_job(self.name)
		self.assertEqual(self.log_row().status, "Pending")
		frappe.db.set_value(
			"Tally Sync Log", self.log_row().name, {"status": "Synced", "tally_masterid": "65"}
		)
		PI.run_cancel_job(self.name)
		self.assertIn('ACTION="Cancel"', self.log_row().request_xml)
		self.log_error.assert_not_called()

	def test_a_crash_in_the_job_is_logged_with_the_document_name(self):
		self.settings("Purchase Invoice")
		self.doc()
		with patch.object(PI, "build_purchase_invoice_payload", side_effect=RuntimeError("boom")):
			PI.on_submit(self.docs[self.name])
			method, kwargs = self.jobs[0]
			args = {k: v for k, v in kwargs.items() if k not in ("queue", "enqueue_after_commit")}
			frappe.get_attr(method)(**args)
		self.assertEqual(
			self.log_error.call_args.kwargs["title"],
			f"Tally Connector: Purchase Invoice {self.name} sync failed",
		)

	def test_insert_of_an_amended_document_clears_the_copied_identity(self):
		doc = self.doc(
			amended_from="PINV-OLD", tally_sync_status="Synced", tally_guid="19", tally_last_error="x"
		)
		PI.on_insert(doc)
		self.assertEqual((doc.tally_sync_status, doc.tally_guid, doc.tally_last_error), ("", "", ""))

	def test_insert_of_a_new_document_keeps_its_fields(self):
		doc = self.doc(tally_sync_status="Synced", tally_guid="19")
		PI.on_insert(doc)
		self.assertEqual(doc.tally_guid, "19")


class TestPurchaseInvoiceSync(LifecycleCase):
	source_doctype = "Purchase Invoice"

	def setUp(self):
		super().setUp()
		self.settings("Purchase Invoice")
		self.payload = json.loads(read("real_TSL-00047.payload.json"))
		self.xml = read("real_TSL-00047.xml")

	def sync(self, trigger="submit", payload=None, error=None):
		side = {"side_effect": error} if error else {"return_value": payload or self.payload}
		with patch.object(PI, "build_purchase_invoice_payload", **side):
			return PI.sync_purchase_invoice(self.name, trigger=trigger)

	def test_a_submitted_document_queues_the_exact_voucher(self):
		self.doc()
		result = self.sync()
		row = self.log_row()
		self.assertEqual(row.status, "Pending")
		self.assertEqual(row.request_xml, self.xml, "the bytes really sent to Tally")
		self.assertEqual(json.loads(row.payload)["remote_id"], self.payload["remote_id"])
		self.assertEqual(
			result,
			{
				"ok": True,
				"status": "Pending",
				"log_name": row.name,
				"message": f"Queued for Tally sync. Sync Log {row.name} is Pending.",
				"queued": True,
			},
		)
		self.assertEqual(self.job_names(), [PROCESS_JOB])
		self.assertEqual(self.jobs[0][1]["force"], False)
		self.msgprint.assert_not_called()
		self.assertEqual(self.source_fields[-1][1]["tally_sync_status"], "Pending")

	def test_a_manual_sync_forces_and_tells_the_user(self):
		self.doc()
		self.sync(trigger="manual")
		self.assertEqual(self.jobs[0][1]["force"], True)
		self.msgprint.assert_called_once()

	def test_waiting_masters_change_the_message(self):
		self.doc()
		result = self.sync(payload={**self.payload, "depends_on_logs": ["TSL-1", "TSL-2"]})
		self.assertEqual(result["message"], "Queued. Waiting for 2 master(s) to sync to Tally first.")
		self.assertEqual(json.loads(self.log_row().payload)["depends_on_logs"], ["TSL-1", "TSL-2"])

	def test_connector_disabled(self):
		self.doc()
		frappe.db.set_single_value("Tally Settings", "enabled", 0)
		self.assertEqual(self.sync(), {"ok": False, "skipped": True, "error": "Connector disabled"})
		with self.assertRaises(frappe.ValidationError):
			self.sync(trigger="manual")

	def test_a_document_cancelled_before_the_job_ran_is_skipped(self):
		self.doc(docstatus=2)
		self.assertEqual(self.sync(), {"ok": True, "skipped": True, "message": "Not submitted"})
		self.assertIsNone(self.log_row())
		with self.assertRaises(frappe.ValidationError):
			self.sync(trigger="manual")

	def test_a_document_already_synced_is_not_pushed_again(self):
		self.doc()
		self.synced_row("65")
		self.assertEqual(
			self.sync(),
			{
				"ok": True,
				"skipped": True,
				"status": "Synced",
				"tally_guid": "65",
				"message": "Already synced to Tally. Duplicate voucher was not created.",
			},
		)
		self.assertEqual(self.jobs, [])

	def test_a_setup_gap_fails_the_row_and_is_not_queued(self):
		self.doc()
		result = self.sync(error=MappingError("Map the account"))
		row = self.log_row()
		self.assertEqual(
			result, {"ok": False, "status": "Failed", "error": "Map the account", "log_name": row.name}
		)
		self.assertEqual(row.status, "Failed")
		self.assertEqual(row.attempts, 0)
		self.assertEqual(json.loads(row.payload), {"purchase_invoice": self.name, "error": "Map the account"})
		self.assertEqual(self.jobs, [])
		self.msgprint.assert_not_called()

	def test_a_setup_gap_on_a_manual_sync_is_thrown(self):
		self.doc()
		with self.assertRaises(frappe.ValidationError):
			self.sync(trigger="manual", error=MappingError("Map the account"))
		self.assertEqual(self.log_row().status, "Failed")


class TestPurchaseInvoiceCancel(LifecycleCase):
	source_doctype = "Purchase Invoice"

	def setUp(self):
		super().setUp()
		self.settings("Purchase Invoice")

	def test_a_voucher_in_tally_gets_a_cancel_push_on_the_same_row(self):
		row = self.synced_row("65")
		result = PI.cancel_purchase_invoice(self.name)
		row.reload()
		self.assertEqual(result, {"ok": True, "status": "Pending", "log_name": row.name})
		self.assertEqual(row.status, "Pending")
		self.assertIn('ACTION="Cancel"', row.request_xml)
		self.assertIn('VCHTYPE="Purchase"', row.request_xml)
		self.assertIn("<MASTERID>65</MASTERID>", row.request_xml)
		remote_id = f"ERPNEXT-POC-Test-Company-{self.name}"
		self.assertIn(f'REMOTEID="{remote_id}"', row.request_xml)
		self.assertEqual(
			json.loads(row.payload),
			{
				"operation": "cancel",
				"purchase_invoice": self.name,
				"company": "POC Test Company",
				"remote_id": remote_id,
				"tally_guid": "65",
				"master_id": "65",
			},
		)
		self.assertEqual(self.jobs[0][0], PROCESS_JOB)
		self.assertEqual(self.jobs[0][1]["job_id"], f"tally_sync:{row.name}:cancel")
		self.assertEqual(self.jobs[0][1]["force"], False)
		self.assertEqual(self.source_fields[-1][1]["tally_guid"], "65")
		self.msgprint.assert_not_called()

	def test_a_push_that_never_reached_tally_is_abandoned(self):
		self.doc()
		with patch.object(
			PI, "build_purchase_invoice_payload", return_value=json.loads(read("real_TSL-00047.payload.json"))
		):
			PI.sync_purchase_invoice(self.name, trigger="submit")
		log = self.log_row().name
		self.jobs.clear()
		self.assertEqual(
			PI.cancel_purchase_invoice(self.name), {"ok": True, "abandoned": True, "log_name": log}
		)
		self.assertEqual(self.log_row().status, "Failed")
		self.assertEqual(self.jobs, [], "the queued create will not fire")

	def test_nothing_to_cancel(self):
		self.assertEqual(
			PI.cancel_purchase_invoice(self.name), {"ok": True, "abandoned": False, "log_name": ""}
		)

	def test_connector_disabled(self):
		frappe.db.set_single_value("Tally Settings", "enabled", 0)
		self.assertEqual(
			PI.cancel_purchase_invoice(self.name),
			{"ok": False, "skipped": True, "error": "Connector disabled"},
		)


PAYLOAD = {
	"company": "POC Test Company",
	"party_ledger": "POC Test Party",
	"cash_ledger": "Cash",
	"amount": 100,
	"date": "2026-08-18",
	"narration": "ERPNext Payment Entry ACC-PAY-1",
	"remote_id": "ERPNEXT-POC-Test-Company-ACC-PAY-1",
	"waiting_on_sync_log": "",
}


def payment_golden():
	cases = json.loads(read("synthetic_cases.json"))
	return next(c["expected"] for c in cases if c["name"] == "payment_basic")


class TestPaymentEntryHooks(LifecycleCase):
	source_doctype = "Payment Entry"

	def test_the_rule_is_chosen_by_payment_type(self):
		self.settings("Payment Entry (Pay)")
		with patch.object(PE, "build_payment_payload", return_value=PAYLOAD) as build:
			PE.on_submit(self.doc(payment_type="Receive"))
			build.assert_not_called()
		self.assertIsNone(self.log_row())

	def test_submit_works_inline_not_in_a_job(self):
		self.settings("Payment Entry (Pay)")
		doc = self.doc(payment_type="Pay", amended_from="")
		with patch.object(PE, "build_payment_payload", return_value=PAYLOAD):
			PE.on_submit(doc)
		self.assertEqual(self.job_names(), [PROCESS_JOB], "only the push job; the sync itself ran here")
		self.assertEqual(self.log_row().request_xml, payment_golden())
		self.msgprint.assert_called_once()

	def test_a_crash_on_submit_is_logged_and_does_not_block_the_submit(self):
		self.settings("Payment Entry (Pay)")
		doc = self.doc(payment_type="Pay", amended_from="")
		with patch.object(PE, "build_payment_payload", side_effect=RuntimeError("boom")):
			PE.on_submit(doc)
		self.assertEqual(
			self.log_error.call_args.kwargs["title"], "Tally Connector: Payment Entry submit failed"
		)

	def test_cancel_works_inline_and_a_crash_is_logged(self):
		self.settings("Payment Entry (Pay)")
		row = self.synced_row("41")
		PE.on_cancel(self.doc(payment_type="Pay"))
		row.reload()
		self.assertEqual(row.status, "Pending")
		self.assertIn('ACTION="Cancel"', row.request_xml)
		real_get_value = frappe.db.get_value

		def get_value(doctype, *args, **kwargs):
			if doctype == "Tally Sync Log":
				raise RuntimeError("boom")
			return real_get_value(doctype, *args, **kwargs)

		with patch("frappe.db.get_value", get_value):
			PE.on_cancel(self.docs[self.name])
		self.assertEqual(
			self.log_error.call_args.kwargs["title"], "Tally Connector: Payment Entry cancel failed"
		)

	def test_insert_of_an_amended_document_clears_the_copied_identity(self):
		doc = self.doc(
			amended_from="PE-OLD", tally_guid="19", tally_sync_status="Synced", tally_last_error=""
		)
		PE.on_insert(doc)
		self.assertEqual(doc.tally_guid, "")


class TestPaymentEntrySync(LifecycleCase):
	source_doctype = "Payment Entry"

	def setUp(self):
		super().setUp()
		self.settings("Payment Entry (Pay)")

	def sync(self, trigger="submit", payload=None, error=None):
		side = {"side_effect": error} if error else {"return_value": payload or PAYLOAD}
		with patch.object(PE, "build_payment_payload", **side):
			return PE.sync_payment_entry(self.name, trigger=trigger)

	def test_a_submit_queues_the_exact_voucher_and_tells_the_user(self):
		self.doc(amended_from="")
		result = self.sync()
		row = self.log_row()
		self.assertEqual(row.request_xml, payment_golden())
		self.assertEqual(
			result,
			{
				"ok": True,
				"status": "Pending",
				"log_name": row.name,
				"message": f"Queued for Tally sync. Sync Log {row.name} is Pending.",
				"queued": True,
			},
		)
		self.assertEqual(self.jobs[0][1]["force"], False)
		self.msgprint.assert_called_once()

	def test_a_manual_sync_forces(self):
		self.doc(amended_from="")
		self.sync(trigger="manual")
		self.assertEqual(self.jobs[0][1]["force"], True)

	def test_an_auto_sync_stays_quiet(self):
		self.doc(amended_from="")
		self.sync(trigger="auto")
		self.msgprint.assert_not_called()

	def test_an_amended_document_is_stripped_before_the_sync(self):
		doc = self.doc(
			amended_from="PE-OLD", tally_guid="19", tally_sync_status="Synced", tally_last_error=""
		)
		self.sync()
		self.assertEqual(doc.tally_guid, "")
		self.assertEqual(self.log_row().status, "Pending", "a new voucher, not the original's")

	def test_waiting_on_a_master_does_not_queue_the_push(self):
		self.doc(amended_from="", party_type="Supplier", party="Acme")
		master = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": "Supplier",
				"reference_name": f"S-{self.name}",
				"direction": "ERPNext to Tally",
				"status": "Pending",
				"request_xml": "<x/>",
			}
		)
		master.flags.ignore_links = True
		master.insert(ignore_permissions=True)
		result = self.sync(payload={**PAYLOAD, "waiting_on_sync_log": master.name})
		row = self.log_row()
		self.assertEqual(row.waiting_on_sync_log, master.name)
		self.assertEqual(result["waiting_on_sync_log"], master.name)
		self.assertEqual(result["status"], "Pending")
		self.assertIn("Waiting for Supplier Acme", result["message"])
		self.assertNotIn(PROCESS_JOB, self.job_names())
		self.msgprint.assert_called_once()

	def test_connector_disabled(self):
		self.doc(amended_from="")
		frappe.db.set_single_value("Tally Settings", "enabled", 0)
		self.assertEqual(self.sync(), {"ok": False, "skipped": True, "error": "Connector disabled"})
		with self.assertRaises(frappe.ValidationError):
			self.sync(trigger="manual")

	def test_a_document_already_synced_is_not_pushed_again(self):
		self.doc(amended_from="")
		self.synced_row("41")
		result = self.sync()
		self.assertEqual(result["tally_guid"], "41")
		self.assertTrue(result["skipped"])

	def test_a_setup_gap_fails_the_row_and_warns_the_user_on_submit(self):
		self.doc(amended_from="")
		result = self.sync(error=MappingError("Map the bank"))
		row = self.log_row()
		self.assertEqual(
			result, {"ok": False, "status": "Failed", "error": "Map the bank", "log_name": row.name}
		)
		self.assertEqual(json.loads(row.payload), {"payment_entry": self.name, "error": "Map the bank"})
		self.assertIn("Tally mapping failed: Map the bank", self.msgprint.call_args.args[0])
		self.assertEqual(self.msgprint.call_args.kwargs["indicator"], "orange")

	def test_a_setup_gap_on_a_manual_sync_is_thrown(self):
		self.doc(amended_from="")
		with self.assertRaises(frappe.ValidationError):
			self.sync(trigger="manual", error=MappingError("Map the bank"))


class TestPaymentEntryCancel(LifecycleCase):
	source_doctype = "Payment Entry"

	def setUp(self):
		super().setUp()
		self.settings("Payment Entry (Pay)")

	def test_a_voucher_in_tally_gets_a_cancel_push_and_the_user_is_told(self):
		row = self.synced_row("41")
		result = PE.cancel_payment_entry(self.name)
		row.reload()
		msg = f"Queued Tally cancellation. Open Sync Log {row.name} (same row as the original push)."
		self.assertEqual(result, {"ok": True, "status": "Pending", "log_name": row.name, "message": msg})
		self.assertIn('VCHTYPE="Payment"', row.request_xml)
		self.assertEqual(json.loads(row.payload)["payment_entry"], self.name)
		self.assertNotIn("purchase_invoice", json.loads(row.payload))
		self.assertEqual(self.jobs[0][1]["job_id"], f"tally_sync:{row.name}:cancel")
		self.msgprint.assert_called_once()

	def test_a_manual_cancel_forces_and_an_other_trigger_stays_quiet(self):
		row = self.synced_row("41")
		PE.cancel_payment_entry(self.name, trigger="manual")
		self.assertEqual(self.jobs[0][1]["force"], True)
		self.msgprint.reset_mock()
		row.reload()
		frappe.db.set_value("Tally Sync Log", row.name, "status", "Synced")
		PE.cancel_payment_entry(self.name, trigger="auto")
		self.msgprint.assert_not_called()

	def test_a_push_that_never_reached_tally_is_abandoned_quietly(self):
		self.assertEqual(PE.cancel_payment_entry(self.name), {"ok": True, "abandoned": False, "log_name": ""})
		self.msgprint.assert_not_called()


if __name__ == "__main__":
	import unittest

	unittest.main()
