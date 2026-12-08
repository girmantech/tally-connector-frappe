# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""A2.1: the recovering parser may not hide real damage in a Tally reply."""

import os
import unittest
from unittest.mock import patch

import frappe

from tally_connector.tally_connector.sync import payment_inbound as P
from tally_connector.tally_connector.tally_client import TallyResponse
from tally_connector.tally_connector.tests.test_payment_pull_slices import FakeClient, ok, vouchers_xml
from tally_connector.tally_connector.xml_reader import inspect_response, parse_vouchers

FIXTURE = os.path.join(
	os.path.dirname(__file__), "fixtures", "payment_vouchers_20260901_20261021_response.xml"
)


class TestInspectResponse(unittest.TestCase):
	def test_the_real_reply_with_control_characters_is_clean(self):
		with open(FIXTURE, encoding="utf-8") as f:
			raw = f.read()
		self.assertIn("&#4;", raw)  # 66 of them: expected, not reported
		self.assertEqual(inspect_response(raw), ("", []))

	def test_a_mismatched_tag_is_reported_with_its_line(self):
		raw = "<ENVELOPE>\n<A>x</B>\n</ENVELOPE>"
		fatal, notes = inspect_response(raw)
		self.assertEqual(fatal, "")
		self.assertEqual(len(notes), 1)
		self.assertIn("line 2", notes[0])
		self.assertIn("mismatch", notes[0])

	def test_a_bare_ampersand_is_reported(self):
		fatal, notes = inspect_response("<ENVELOPE><N>Tom & Jerry</N></ENVELOPE>")
		self.assertEqual(fatal, "")
		self.assertTrue(any("no name" in n for n in notes), notes)

	def test_a_cut_off_reply_is_fatal(self):
		fatal, _notes = inspect_response("<ENVELOPE><BODY><DATA><COLLECTION><VOUCHER><GUID>g</GUID>")
		self.assertIn("cut off", fatal)

	def test_something_that_is_not_xml_is_fatal(self):
		fatal, _notes = inspect_response("Gateway Timeout")
		self.assertIn("not readable", fatal)

	def test_an_empty_reply_is_not_this_functions_business(self):
		self.assertEqual(inspect_response(""), ("", []))

	def test_the_same_repair_on_one_line_is_counted_not_repeated(self):
		raw = "<ENVELOPE><N>a & b</N><N>c & d</N></ENVELOPE>"
		_fatal, notes = inspect_response(raw)
		self.assertEqual(notes, ["line 1: xmlParseEntityRef: no name (x2)"])


class TestPullAndRepairs(unittest.TestCase):
	def setUp(self):
		self.settings = frappe._dict(
			enabled=1,
			tally_company="Test Tally Co",
			inbound_payments_from="2026-09-06",
			sync_rules=[
				frappe._dict(document=P.RULE_DOCUMENT, direction=P.DIRECTION_TALLY_TO_ERP, enabled=1)
			],
		)
		self.processed, self.cursor, self.cached = [], [], {}

		class _Lock:
			def acquire(self, blocking=True):
				return True

			def release(self):
				pass

		real_cache = frappe.cache

		class _Cache:
			def __init__(inner):
				inner.store = self.cached

			def lock(inner, *a, **k):
				return _Lock()

			def get_value(inner, key):
				return inner.store.get(key)

			def set_value(inner, key, value, expires_in_sec=None):
				inner.store[key] = value

			def __getattr__(inner, name):
				# Frappe's own calls (meta and column caches, on a cold cache) use the real one.
				return getattr(real_cache, name)

			def __call__(inner):
				return inner

		for p in (
			patch.object(P, "nowdate", lambda: "2026-10-21"),
			patch.object(
				P,
				"process_payment_voucher",
				lambda v, s, raw_response="", side="Pay": self.processed.append(v.guid) or "created",
			),
			patch.object(P, "_company_counter", lambda client, company: (100, "")),
			patch.object(P, "_cursor", lambda company, side: {}),
			patch.object(
				P,
				"_save_cursor",
				lambda company, side, result="", counter=None, recheck_on=None: counter is not None
				and self.cursor.append(company),
			),
			patch.object(P, "_flag_deleted_vouchers", lambda *a, **k: 0),
			patch.object(P, "_", lambda text: text),
			patch("frappe.db.commit"),
			patch("frappe.cache", _Cache()),
		):
			p.start()
			self.addCleanup(p.stop)
		log_error = patch("frappe.log_error")
		self.log_error = log_error.start()
		self.addCleanup(log_error.stop)

	def pull(self, client):
		with patch.object(P.TallyClient, "from_settings", return_value=client):
			return P.pull_payments(self.settings, trigger="scheduler")

	def test_a_cut_off_reply_fails_the_slice_and_keeps_the_cursor(self):
		truncated = "<ENVELOPE><BODY><DATA><COLLECTION><VOUCHER><GUID>g</GUID><DATE>20260907</DATE></VOUCHER>"
		client = FakeClient(ok(truncated))
		result = self.pull(client)
		self.assertFalse(result["ok"])
		self.assertIn("unusable reply", result["message"])
		self.assertEqual(len(client.requests), 1, "later slices are not requested")
		self.assertEqual(self.processed, [])
		self.assertEqual(self.cursor, [])

	def test_a_repair_is_logged_once_and_the_vouchers_are_still_read(self):
		damaged = vouchers_xml(("g1", "20260907")).replace("</COLLECTION>", "<X>a & b</X></COLLECTION>")
		client = FakeClient(*[ok(damaged) for _ in range(5)])
		result = self.pull(client)
		self.assertTrue(result["ok"])
		self.assertEqual(self.cursor, ["Test Tally Co"])
		self.assertEqual(self.log_error.call_count, 1, "the same repair in five slices is one log")
		self.assertIn("needed repair", self.log_error.call_args.kwargs["title"])
		self.assertIn("no name", self.log_error.call_args.kwargs["message"])
		# next poll: same damage, still only one log
		client = FakeClient(*[ok(damaged) for _ in range(5)])
		self.pull(client)
		self.assertEqual(self.log_error.call_count, 1)

	def test_a_clean_reply_logs_nothing(self):
		client = FakeClient(*[ok(vouchers_xml()) for _ in range(5)])
		self.pull(client)
		self.log_error.assert_not_called()

	def test_a_transport_failure_is_not_inspected(self):
		client = FakeClient(TallyResponse(ok=False, raw="<html>", error="offline", error_kind="transient"))
		result = self.pull(client)
		self.assertIn("offline", result["message"])


if __name__ == "__main__":
	unittest.main()
