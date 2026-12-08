# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
A3.4: an imported payment voucher that was deleted in Tally is flagged, but one that only moved
to another date is not. Vouchers come from the real 17-voucher fixture; the Tally replies are
hand-written in the shape of the live by-MASTERID export.
"""

import dataclasses
import os
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import payment_inbound as P
from tally_connector.tally_connector.tally_client import TallyResponse
from tally_connector.tally_connector.tests.test_payment_pull_slices import FakeClient, ok, vouchers_xml
from tally_connector.tally_connector.xml_reader import parse_vouchers

EXTRA_TEST_RECORD_DEPENDENCIES = []

FIXTURE = os.path.join(
	os.path.dirname(__file__), "fixtures", "payment_vouchers_20260901_20261021_response.xml"
)
START, END = "2026-09-01", "2026-10-21"


def export_with(guid, masterid):
	return (
		"<ENVELOPE><BODY><DATA><COLLECTION>"
		f'<VOUCHER REMOTEID="{guid}"><GUID>{guid}</GUID><PARTYLEDGERNAME>X</PARTYLEDGERNAME>'
		f'<ISCANCELLED>No</ISCANCELLED><ALTERID TYPE="Number"> 9</ALTERID><MASTERID TYPE="Number"> {masterid}</MASTERID>'
		"</VOUCHER></COLLECTION></DATA></BODY></ENVELOPE>"
	)


EMPTY = "<ENVELOPE><BODY><DATA><COLLECTION></COLLECTION></DATA></BODY></ENVELOPE>"


class TestDeletedVouchers(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		with open(FIXTURE, encoding="utf-8") as f:
			cls.vouchers = {r.voucher_number: r for r in parse_vouchers(f.read())}

	def setUp(self):
		super().setUp()
		for p in (patch("frappe.db.commit"),):
			p.start()
			self.addCleanup(p.stop)
		notify = patch("tally_connector.tally_connector.sync.notify.notify_tally_change")
		self.notify = notify.start()
		self.addCleanup(notify.stop)
		self.addCleanup(frappe.db.rollback)
		frappe.db.delete("Tally Sync Log", {"direction": "Tally to ERPNext"})

	def imported(self, number, **changes):
		v = dataclasses.replace(self.vouchers[number], **changes) if changes else self.vouchers[number]
		doc = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": "Payment Entry",
				"reference_name": f"ACC-PAY-FAKE-{number}",
				"direction": "Tally to ERPNext",
				"status": "Synced",
				"tally_guid": v.guid,
				"payload": frappe.as_json(dataclasses.asdict(v), indent=2),
			}
		)
		doc.flags.ignore_links = True
		doc.insert(ignore_permissions=True)
		return doc, v

	def flag(self, client, seen=()):
		return P._flag_deleted_vouchers(
			client, "Test Tally Co", frappe.utils.getdate(START), frappe.utils.getdate(END), set(seen)
		)

	def change(self, doc):
		return frappe.db.get_value("Tally Sync Log", doc.name, "tally_change") or ""

	def test_a_voucher_gone_from_tally_is_flagged_and_managers_are_told_once(self):
		doc, v = self.imported("41")
		self.assertEqual(self.vouchers["41"].masterid, "66")
		client = FakeClient(ok(EMPTY), ok(EMPTY))
		self.assertEqual(self.flag(client), 1)
		self.assertEqual(self.change(doc), "Deleted in Tally")
		self.notify.assert_called_once_with(doc.name, "Deleted in Tally")
		self.assertIn("$MasterId = 66", client.requests[0])
		# Its own day first, then every year; gone only when neither holds it.
		day = v.date.replace("-", "")
		self.assertIn(f'<SVFROMDATE TYPE="Date">{day}</SVFROMDATE>', client.requests[0])
		self.assertIn('<SVFROMDATE TYPE="Date">19900401</SVFROMDATE>', client.requests[1])
		self.assertEqual(self.flag(client), 0, "already flagged: no lookup, no second mail")
		self.assertEqual(len(client.requests), 2)
		self.notify.assert_called_once()

	def test_a_voucher_seen_in_the_window_is_not_a_candidate(self):
		doc, v = self.imported("41")
		client = FakeClient()
		self.assertEqual(self.flag(client, seen=[v.guid]), 0)
		self.assertEqual(client.requests, [], "no Tally call at all")
		self.assertEqual(self.change(doc), "")

	def test_a_voucher_that_only_moved_out_of_the_window_is_left_alone(self):
		doc, v = self.imported("41")
		client = FakeClient(ok(export_with(v.guid, v.masterid)))
		self.assertEqual(self.flag(client), 0)
		self.assertEqual(self.change(doc), "")
		self.notify.assert_not_called()

	def test_a_voucher_whose_date_was_changed_in_tally_is_left_alone(self):
		# Not on its last known day, but Tally still has it on another date.
		doc, v = self.imported("41")
		client = FakeClient(ok(EMPTY), ok(export_with(v.guid, v.masterid)))
		self.assertEqual(self.flag(client), 0)
		self.assertEqual(len(client.requests), 2)
		self.assertEqual(self.change(doc), "")
		self.notify.assert_not_called()

	def test_a_voucher_that_exists_under_another_guid_counts_as_gone(self):
		# The MASTERID now belongs to a different voucher (reused number).
		doc, v = self.imported("41")
		client = FakeClient(ok(export_with("someone-else-0000", v.masterid)))
		self.assertEqual(self.flag(client), 1)
		self.assertEqual(self.change(doc), "Deleted in Tally")

	def test_when_tally_cannot_answer_nothing_is_flagged_and_checking_stops(self):
		a, _ = self.imported("41")
		b, _ = self.imported("42")
		down = TallyResponse(ok=False, raw="", error="Timeout", error_kind="transient")
		client = FakeClient(down, down)
		self.assertEqual(self.flag(client), 0)
		self.assertEqual(len(client.requests), 1, "stops at the first failure instead of hammering Tally")
		self.assertEqual((self.change(a), self.change(b)), ("", ""))

	def test_a_cut_off_reply_is_not_read_as_deleted(self):
		doc, _ = self.imported("41")
		self.assertEqual(self.flag(FakeClient(ok("<ENVELOPE><BODY><DATA><COLLECTION>"))), 0)
		self.assertEqual(self.change(doc), "")

	def test_vouchers_outside_the_window_or_already_flagged_are_skipped(self):
		old, _ = self.imported("41", date="2026-08-01")
		cancelled, _ = self.imported("42")
		frappe.db.set_value("Tally Sync Log", cancelled.name, "tally_change", "Cancelled in Tally")
		client = FakeClient()
		self.assertEqual(self.flag(client), 0)
		self.assertEqual(client.requests, [])
		self.assertEqual(self.change(old), "")

	def test_a_pull_never_checks_more_than_the_cap(self):
		with patch.object(P, "MAX_DELETE_CHECKS", 2):
			docs = [self.imported(n)[0] for n in ("41", "42", "40")]
			client = FakeClient(*[ok(EMPTY)] * 5)
			self.assertEqual(self.flag(client), 2)
			self.assertEqual(len(client.requests), 4, "two lookups each: the day, then every year")
		self.assertEqual(sum(1 for d in docs if self.change(d)), 2)

	def test_the_check_runs_only_after_every_slice_was_read(self):
		spy = patch.object(P, "_flag_deleted_vouchers", return_value=0)
		spied = spy.start()
		self.addCleanup(spy.stop)
		log_error = patch("frappe.log_error")
		log_error.start()
		self.addCleanup(log_error.stop)
		settings = frappe._dict(
			enabled=1,
			tally_company="Test Tally Co",
			inbound_payments_from=START,
			sync_rules=[
				frappe._dict(document=P.RULE_DOCUMENT, direction=P.DIRECTION_TALLY_TO_ERP, enabled=1)
			],
		)

		class _Lock:
			def acquire(self, blocking=True):
				return True

			def release(self):
				pass

		class _Cache:
			def lock(self, *a, **k):
				return _Lock()

			def get_value(self, key):
				return 1

			def set_value(self, *a, **k):
				pass

		with (
			patch.object(P, "nowdate", lambda: END),
			patch.object(P, "_company_counter", lambda client, company: (100, "")),
			patch.object(P, "_cursor", lambda company, side: {}),
			patch.object(P, "_save_cursor"),
			patch.object(P, "process_payment_voucher", lambda *a, **k: "skipped"),
			patch.object(P, "_", lambda text: text),
			patch("frappe.cache", lambda: _Cache()),
			patch.object(
				P.TallyClient,
				"from_settings",
				return_value=FakeClient(ok(vouchers_xml()), TallyResponse(ok=False, raw="", error="down")),
			),
		):
			result = P.pull_payments(settings, trigger="scheduler")
		self.assertFalse(result["ok"])
		spied.assert_not_called()

		with (
			patch.object(P, "nowdate", lambda: END),
			patch.object(P, "_company_counter", lambda client, company: (100, "")),
			patch.object(P, "_cursor", lambda company, side: {}),
			patch.object(P, "_save_cursor"),
			patch.object(P, "process_payment_voucher", lambda *a, **k: "skipped"),
			patch.object(P, "_", lambda text: text),
			patch("frappe.cache", lambda: _Cache()),
			patch.object(
				P.TallyClient,
				"from_settings",
				return_value=FakeClient(*[ok(vouchers_xml()) for _ in range(6)]),
			),
		):
			result = P.pull_payments(settings, trigger="scheduler")
		self.assertTrue(result["ok"])
		spied.assert_called_once()
		self.assertEqual(result["deleted"], 0)


if __name__ == "__main__":
	import unittest

	unittest.main()
