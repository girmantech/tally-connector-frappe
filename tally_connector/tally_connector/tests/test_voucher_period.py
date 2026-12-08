# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Tally's voucher exports search only the dates they are given, and without any only its
current period (live, a large client company, 2026-11-27: a voucher of the previous year came back as an
empty collection until a date range was sent). FakeTally models the current period here, so a
voucher dated before it is invisible to a lookup that names no dates.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector import xml_builder as X
from tally_connector.tally_connector.sync import circuit, outbox, readback
from tally_connector.tally_connector.sync.outbox import process_sync_log, queue_cancel_push
from tally_connector.tally_connector.tally_client import TallyClient
from tally_connector.tally_connector.tests.fake_tally import FakeTally
from tally_connector.tally_connector.tests.helpers import isolate_from_workers

EXTRA_TEST_RECORD_DEPENDENCIES = []

COMPANY = "POC Test Company"
OLD_DATE = "2025-08-18"  # before the current period below
CURRENT_PERIOD = ("20260401", "20270331")


class TestPeriodInRequests(IntegrationTestCase):
	def test_a_masterid_lookup_names_the_dates_it_searches(self):
		xml = X.build_voucher_by_masterid_export_xml(COMPANY, "70", "2025-08-18", "2025-08-18")
		self.assertIn('<SVFROMDATE TYPE="Date">20250818</SVFROMDATE>', xml)
		self.assertIn('<SVTODATE TYPE="Date">20250818</SVTODATE>', xml)

	def test_without_dates_it_searches_every_year_never_the_current_period_alone(self):
		for xml in (
			X.build_voucher_by_masterid_export_xml(COMPANY, "70"),
			X.build_voucher_by_masterid_export_xml(COMPANY, "70", "not a date", ""),
			X.build_vouchers_carrying_remote_id_xml(COMPANY, "ERPNEXT-X"),
		):
			self.assertIn(f'<SVFROMDATE TYPE="Date">{X.WIDEST_FROM}</SVFROMDATE>', xml)
			self.assertIn(f'<SVTODATE TYPE="Date">{X.WIDEST_TO}</SVTODATE>', xml)

	def test_the_narration_lookup_searches_the_vouchers_financial_year(self):
		self.assertEqual(X.financial_year_of("2026-02-10"), ("20250401", "20260331"))
		self.assertEqual(X.financial_year_of("2026-04-01"), ("20260401", "20270331"))
		xml = X.build_vouchers_carrying_remote_id_xml(COMPANY, "ERPNEXT-X", "2025-08-18")
		self.assertIn('<SVFROMDATE TYPE="Date">20250401</SVFROMDATE>', xml)
		self.assertIn('<SVTODATE TYPE="Date">20260331</SVTODATE>', xml)


class _HeldLock:
	def release(self):
		pass


class TestVouchersOutsideTheCurrentPeriod(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		isolate_from_workers(self)
		circuit.close_circuit()
		self.tally = FakeTally(company=COMPANY)
		self.tally.current_period = CURRENT_PERIOD
		for p in (
			patch("tally_connector.tally_connector.tally_client.requests.post", self.tally),
			patch("frappe.db.commit"),
			patch.object(outbox, "set_source_fields"),
			patch.object(outbox, "_acquire_push_lock", return_value=_HeldLock()),
			patch("frappe.sendmail"),
			patch("frappe.msgprint"),
		):
			p.start()
			self.addCleanup(p.stop)
		self.addCleanup(circuit.close_circuit)
		self.addCleanup(frappe.db.rollback)
		settings = frappe.get_single("Tally Settings")
		settings.enabled, settings.tally_company, settings.tally_base_url = (
			1,
			COMPANY,
			"http://127.0.0.1:9000",
		)
		settings.request_timeout_sec = 15
		settings.save(ignore_permissions=True)

	def push(self, name, remote_id, date=OLD_DATE):
		xml = X.build_payment_voucher_xml(
			company=COMPANY,
			date=date,
			party_ledger="POC Test Party",
			cash_ledger="Cash",
			amount=100,
			narration=f"{name} [{remote_id}]",
			remote_id=remote_id,
		)
		doc = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": "Payment Entry",
				"reference_name": name,
				"direction": "ERPNext to Tally",
				"status": "Pending",
				"attempts": 0,
				"remote_id": remote_id,
				"payload": frappe.as_json({"payment_entry": name, "date": date}),
				"request_xml": xml,
			}
		)
		doc.insert(ignore_permissions=True, ignore_links=True)
		return doc, process_sync_log(doc.name)

	def test_a_voucher_of_an_earlier_year_is_read_back_and_synced(self):
		doc, result = self.push("ACC-PAY-OLD-1", "ERPNEXT-POC-OLD-1")
		self.assertTrue(result.ok, result.error)
		self.assertEqual(frappe.db.get_value("Tally Sync Log", doc.name, "status"), "Synced")
		exports = [r["body"] for r in self.tally.requests if "ERPNextReadBack" in r["body"]]
		self.assertEqual(len(exports), 1, "found on its own day, no second search")
		self.assertIn('<SVFROMDATE TYPE="Date">20250818</SVFROMDATE>', exports[0])

	def test_a_voucher_moved_to_another_date_in_tally_is_still_found(self):
		doc, _ = self.push("ACC-PAY-OLD-2", "ERPNEXT-POC-OLD-2")
		self.tally.vouchers["ERPNEXT-POC-OLD-2"]["date"] = "20250901"  # someone changed the date in Tally
		client = TallyClient.from_settings(frappe.get_single("Tally Settings"))
		masterid = frappe.db.get_value("Tally Sync Log", doc.name, "tally_masterid")
		self.assertEqual(readback.lookup(client, COMPANY, masterid, OLD_DATE).state, readback.FOUND)
		self.assertEqual(readback.lookup(client, COMPANY, "999999", OLD_DATE).state, readback.MISSING)

	def test_the_cancel_of_an_earlier_years_voucher_is_verified(self):
		doc, _ = self.push("ACC-PAY-OLD-3", "ERPNEXT-POC-OLD-3")
		masterid = frappe.db.get_value("Tally Sync Log", doc.name, "tally_masterid")
		queue_cancel_push(
			reference_doctype="Payment Entry",
			reference_name="ACC-PAY-OLD-3",
			cancel_xml=X.build_voucher_cancel_xml(
				company=COMPANY, master_id=masterid, remote_id="ERPNEXT-POC-OLD-3"
			),
			payload={
				"operation": "cancel",
				"payment_entry": "ACC-PAY-OLD-3",
			},  # a cancel payload carries no date
		)
		result = process_sync_log(doc.name, force=True)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(self.tally.voucher_count(include_cancelled=False), 0)

	def test_an_earlier_years_voucher_carrying_the_id_still_blocks_an_altered_answer(self):
		first, _ = self.push("ACC-PAY-SITE-A", "ERPNEXT-POC-SHARED")
		self.tally.answer_altered_on_create = True
		second, result = self.push("ACC-PAY-SITE-B", "ERPNEXT-POC-SHARED")
		self.assertFalse(result.ok)
		error = frappe.db.get_value("Tally Sync Log", second.name, "error_message")
		self.assertIn("instead of creating a new one", error)
		masterid = frappe.db.get_value("Tally Sync Log", first.name, "tally_masterid")
		self.assertIn(f"already had voucher(s) {masterid}", error)
