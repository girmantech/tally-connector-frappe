# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
One ERPNext site can no longer overwrite another site's voucher.

A REMOTEID was ERPNEXT-<Tally company>-<document name>, so two sites (or a restored copy) posting
the same document name to one Tally company produced one REMOTEID, and Tally altered the first
voucher instead of creating a second. New REMOTEIDs carry a key derived from the site name;
vouchers already in Tally keep theirs; a first push that Tally answers with ALTERED is refused.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import circuit, outbox
from tally_connector.tally_connector.sync.outbox import (
	narration_with_remote_id,
	process_sync_log,
	site_key,
	voucher_remote_id,
)
from tally_connector.tally_connector.tests.fake_tally import FakeTally
from tally_connector.tally_connector.tests.helpers import isolate_from_workers
from tally_connector.tally_connector.xml_builder import build_payment_voucher_xml, make_remote_id

COMPANY = "POC Test Company"


class _HeldLock:
	def release(self):
		pass


class TestFormat(IntegrationTestCase):
	def test_site_key_goes_between_company_and_document(self):
		self.assertEqual(make_remote_id(COMPANY, "PINV-26-00001"), "ERPNEXT-POC-Test-Company-PINV-26-00001")
		self.assertEqual(
			make_remote_id(COMPANY, "PINV-26-00001", "a1b2c3"),
			"ERPNEXT-POC-Test-Company-a1b2c3-PINV-26-00001",
		)

	def test_each_site_has_its_own_stable_key(self):
		key = site_key()
		self.assertRegex(key, r"^[0-9a-f]{6}$")
		self.assertEqual(site_key(), key)
		real = frappe.local.site
		try:
			frappe.local.site = "copy-of-" + real
			self.assertNotEqual(site_key(), key, "a copy restored under another name gets another key")
		finally:
			frappe.local.site = real

	def test_a_long_narration_keeps_its_remote_id(self):
		# The check before a first post finds a voucher by "[REMOTEID]" at the end of its narration.
		text = narration_with_remote_id("PINV-1: " + "x" * 400, "ERPNEXT-C-abc123-PINV-1")
		self.assertTrue(text.endswith("[ERPNEXT-C-abc123-PINV-1]"))
		self.assertLessEqual(len(text), 250)

	def test_a_narration_already_tagged_is_not_tagged_twice(self):
		self.assertEqual(narration_with_remote_id("PE-1: rent [RID-1]", "RID-1"), "PE-1: rent [RID-1]")


class TestWhichRemoteId(IntegrationTestCase):
	def setUp(self):
		frappe.db.set_single_value("Tally Settings", "tally_company", COMPANY)
		self.name = f"PINV-RID-{frappe.generate_hash(length=6)}"

	def log(self, **fields):
		doc = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": "Purchase Invoice",
				"reference_name": self.name,
				"direction": "ERPNext to Tally",
				"status": "Synced",
				**fields,
			}
		)
		doc.insert(ignore_permissions=True, ignore_links=True)
		frappe.db.set_value("Tally Sync Log", doc.name, "tally_company", fields.get("tally_company", COMPANY))
		return doc

	def test_a_new_document_gets_this_sites_key(self):
		self.assertEqual(
			voucher_remote_id("Purchase Invoice", self.name, COMPANY),
			make_remote_id(COMPANY, self.name, site_key()),
		)

	def test_a_voucher_in_tally_keeps_the_remote_id_it_was_posted_with(self):
		self.log(tally_masterid="77", remote_id="ERPNEXT-POC-Test-Company-OLD-FORM")
		self.assertEqual(
			voucher_remote_id("Purchase Invoice", self.name, COMPANY), "ERPNEXT-POC-Test-Company-OLD-FORM"
		)

	def test_one_posted_before_remote_ids_were_stored_has_the_old_form(self):
		self.log(tally_masterid="77", remote_id="")
		self.assertEqual(
			voucher_remote_id("Purchase Invoice", self.name, COMPANY), make_remote_id(COMPANY, self.name)
		)

	def test_a_document_that_never_reached_tally_gets_the_new_form(self):
		self.log(status="Failed", remote_id="ERPNEXT-POC-Test-Company-OLD-FORM")
		self.assertEqual(
			voucher_remote_id("Purchase Invoice", self.name, COMPANY),
			make_remote_id(COMPANY, self.name, site_key()),
		)

	def test_another_tally_companys_voucher_does_not_count(self):
		self.log(tally_masterid="77", remote_id="ERPNEXT-Other-OLD", tally_company="Other Co")
		self.assertEqual(
			voucher_remote_id("Purchase Invoice", self.name, COMPANY),
			make_remote_id(COMPANY, self.name, site_key()),
		)


class TestCollision(IntegrationTestCase):
	"""Two Sync Logs post the same REMOTEID: the second must not be marked Synced."""

	def setUp(self):
		isolate_from_workers(self)
		circuit.close_circuit()
		self.tally = FakeTally(company=COMPANY)
		for p in (
			patch("tally_connector.tally_connector.tally_client.requests.post", self.tally),
			patch("frappe.db.commit"),
			patch.object(outbox, "set_source_fields"),
			patch.object(outbox, "_acquire_push_lock", return_value=_HeldLock()),
			patch("frappe.sendmail"),
		):
			p.start()
			self.addCleanup(p.stop)
		self.addCleanup(frappe.db.rollback)
		settings = frappe.get_single("Tally Settings")
		settings.enabled, settings.tally_company, settings.tally_base_url = (
			1,
			COMPANY,
			"http://127.0.0.1:9000",
		)
		settings.save(ignore_permissions=True)
		self.xml = build_payment_voucher_xml(
			company=COMPANY,
			date="2026-08-18",
			party_ledger="POC Test Party",
			cash_ledger="Cash",
			amount=100,
			narration="shared identity",
			remote_id="ERPNEXT-POC-Test-Company-ACC-PAY-SHARED",
		)

	def log(self, name):
		doc = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": "Payment Entry",
				"reference_name": name,
				"direction": "ERPNext to Tally",
				"status": "Pending",
				"attempts": 0,
				"payload": "{}",
				"request_xml": self.xml,
			}
		)
		doc.insert(ignore_permissions=True, ignore_links=True)
		return doc

	def test_a_first_push_that_tally_answers_with_altered_is_refused(self):
		first = self.log("ACC-PAY-SITE-A")
		self.assertTrue(process_sync_log(first.name).ok)
		first.reload()

		second = self.log("ACC-PAY-SITE-B")
		result = process_sync_log(second.name)
		second.reload()
		self.assertFalse(result.ok)
		self.assertEqual(second.status, "Failed")
		self.assertIn("instead of creating a new one", second.error_message)
		self.assertIn("ERPNEXT-POC-Test-Company-ACC-PAY-SHARED", second.error_message)
		self.assertEqual(
			second.tally_masterid, first.tally_masterid, "the voucher it hit is kept, for a Retry to check"
		)
		self.assertEqual(self.tally.voucher_count(), 1, "Tally made no second voucher")

	def test_a_retry_checks_the_voucher_it_hit(self):
		first = self.log("ACC-PAY-SITE-A")
		process_sync_log(first.name)
		second = self.log("ACC-PAY-SITE-B")
		process_sync_log(second.name)
		# A person opened the voucher in Tally and decided it is this document's: Retry.
		frappe.db.set_value("Tally Sync Log", second.name, "status", "Pending")
		result = process_sync_log(second.name, force=True)
		self.assertTrue(result.ok, result.error)
		self.assertEqual(frappe.db.get_value("Tally Sync Log", second.name, "status"), "Synced")

	def test_a_cancel_reaches_the_voucher_by_the_remote_id_it_was_posted_with(self):
		from tally_connector.tally_connector.sync.documents import cancel_document

		name = f"ACC-PAY-OLD-{frappe.generate_hash(length=6)}"
		doc = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": "Payment Entry",
				"reference_name": name,
				"direction": "ERPNext to Tally",
				"status": "Synced",
				"tally_masterid": "5",
				"remote_id": "ERPNEXT-POC-Test-Company-POSTED-LONG-AGO",
				"payload": '{"voucher_type": "Payment"}',
				"request_xml": self.xml,
			}
		)
		doc.insert(ignore_permissions=True, ignore_links=True)
		with patch("tally_connector.tally_connector.sync.documents.set_source_fields"):
			cancel_document("Payment Entry", name)
		cancel_xml = frappe.db.get_value("Tally Sync Log", doc.name, "request_xml")
		self.assertIn('REMOTEID="ERPNEXT-POC-Test-Company-POSTED-LONG-AGO"', cancel_xml)

	def test_a_normal_first_push_is_unaffected(self):
		only = self.log("ACC-PAY-ONLY")
		self.assertTrue(process_sync_log(only.name).ok)
		self.assertEqual(frappe.db.get_value("Tally Sync Log", only.name, "status"), "Synced")

	# a client's Tally answers ALTERED for a brand-new Debit Note. A narration lookup made before
	# the post tells a new voucher from one whose identity was already taken.

	def tagged(self, name, remote_id):
		xml = build_payment_voucher_xml(
			company=COMPANY,
			date="2026-08-18",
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
				"payload": "{}",
				"request_xml": xml,
			}
		)
		doc.insert(ignore_permissions=True, ignore_links=True)
		return doc

	def lookups(self):
		return [r for r in self.tally.requests if "ERPNextRemoteIdLookup" in (r["body"] or "")]

	def test_altered_for_a_new_voucher_is_synced_when_nothing_carried_its_id(self):
		self.tally.answer_altered_on_create = True
		log = self.tagged("ACC-PAY-NEW", "ERPNEXT-POC-Test-Company-site01-ACC-PAY-NEW")
		result = process_sync_log(log.name)
		log.reload()
		self.assertTrue(result.ok, result.error)
		self.assertEqual(log.status, "Synced")
		self.assertIn("treated as new", log.last_result)
		self.assertEqual(len(self.lookups()), 1, "looked up once, before the post")
		self.assertEqual(self.tally.voucher_count(), 1)

	def test_altered_is_still_refused_when_a_voucher_already_carried_its_id(self):
		first = self.tagged("ACC-PAY-SITE-A", "ERPNEXT-POC-Test-Company-SHARED")
		self.assertTrue(process_sync_log(first.name).ok)
		first.reload()
		second = self.tagged("ACC-PAY-SITE-B", "ERPNEXT-POC-Test-Company-SHARED")
		result = process_sync_log(second.name)
		second.reload()
		self.assertFalse(result.ok)
		self.assertEqual(second.status, "Failed")
		self.assertIn("instead of creating a new one", second.error_message)
		self.assertIn(f"already had voucher(s) {first.tally_masterid}", second.error_message)

	def test_no_usable_lookup_answer_keeps_the_guard(self):
		self.tally.answer_altered_on_create = True
		# An answer that is XML but holds no collection says nothing about what Tally has.
		self.tally.remote_id_lookup_override = "<ENVELOPE><BODY><DATA></DATA></BODY></ENVELOPE>"
		log = self.tagged("ACC-PAY-UNSURE", "ERPNEXT-POC-Test-Company-site01-ACC-PAY-UNSURE")
		self.assertFalse(process_sync_log(log.name).ok)
		self.assertIn(
			"instead of creating a new one", frappe.db.get_value("Tally Sync Log", log.name, "error_message")
		)

	def test_a_voucher_tally_already_holds_is_not_looked_up(self):
		log = self.tagged("ACC-PAY-KNOWN", "ERPNEXT-POC-Test-Company-site01-ACC-PAY-KNOWN")
		self.assertTrue(process_sync_log(log.name).ok)
		before = len(self.lookups())
		frappe.db.set_value("Tally Sync Log", log.name, "status", "Pending")
		process_sync_log(log.name, force=True)
		self.assertEqual(
			len(self.lookups()), before, "a Retry of a known voucher reads it back by MASTERID instead"
		)
