# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""How payment_inbound.pull_payments cuts the window into requests and when it moves the cursor."""

import itertools
import unittest
from unittest.mock import patch

import frappe
from frappe.utils import getdate

from tally_connector.tally_connector.sync import payment_inbound as P
from tally_connector.tally_connector.tally_client import TallyResponse

TODAY = "2026-10-21"


def vouchers_xml(*pairs):
	rows = "".join(f"<VOUCHER><GUID>{guid}</GUID><DATE>{date}</DATE></VOUCHER>" for guid, date in pairs)
	return f"<ENVELOPE><BODY><DATA><COLLECTION>{rows}</COLLECTION></DATA></BODY></ENVELOPE>"


class TestSlices(unittest.TestCase):
	def test_a_45_day_window_is_five_slices_oldest_first(self):
		slices = P._slices(getdate("2026-09-06"), getdate(TODAY))
		self.assertEqual(len(slices), 5)
		self.assertEqual(slices[0][0], getdate("2026-09-06"))
		self.assertEqual(slices[-1][1], getdate(TODAY))
		self.assertEqual(slices, sorted(slices))

	def test_slices_are_contiguous_and_never_overlap(self):
		slices = P._slices(getdate("2026-09-06"), getdate(TODAY))
		for (_, previous_end), (next_start, _) in itertools.pairwise(slices):
			self.assertEqual((next_start - previous_end).days, 1)
		self.assertTrue(all((end - start).days + 1 <= P.SLICE_DAYS for start, end in slices))

	def test_a_short_window_is_one_slice_and_a_single_day_works(self):
		self.assertEqual(
			P._slices(getdate("2026-10-15"), getdate("2026-10-18")),
			[(getdate("2026-10-15"), getdate("2026-10-18"))],
		)
		self.assertEqual(P._slices(getdate(TODAY), getdate(TODAY)), [(getdate(TODAY), getdate(TODAY))])

	def test_start_after_end_is_no_slices(self):
		self.assertEqual(P._slices(getdate("2026-11-01"), getdate(TODAY)), [])


class FakeClient:
	"""post_xml answers from a script: one TallyResponse per call, in order."""

	def __init__(self, *responses):
		self.responses = list(responses)
		self.requests = []

	def post_xml(self, xml, timeout=None):
		self.requests.append(xml)
		return self.responses.pop(0)


def ok(xml):
	return TallyResponse(ok=True, raw=xml)


class TestPullPayments(unittest.TestCase):
	def setUp(self):
		self.settings = frappe._dict(
			enabled=1,
			tally_company="Test Tally Co",
			inbound_payments_from="2026-09-06",
			sync_rules=[
				frappe._dict(document=P.RULE_DOCUMENT, direction=P.DIRECTION_TALLY_TO_ERP, enabled=1)
			],
		)
		self.processed = []
		self.cursor = []
		for target, new in (
			(P, ("nowdate", lambda: TODAY)),
			(
				P,
				(
					"process_payment_voucher",
					lambda v, s, raw_response="", side="Pay": self.processed.append(v.guid) or "created",
				),
			),
			# No counter stored yet, so a pull reads the whole range in slices (the Full read).
			(P, ("_company_counter", lambda client, company: (100, ""))),
			(P, ("_cursor", lambda company, side: {})),
			(
				P,
				(
					"_save_cursor",
					lambda company, side, result="", counter=None, recheck_on=None: counter is not None
					and self.cursor.append(company),
				),
			),
			(P, ("_flag_deleted_vouchers", lambda *a, **k: 0)),
		):
			p = patch.object(target, new[0], new[1])
			p.start()
			self.addCleanup(p.stop)

		# The pull holds a Redis lock and builds translated messages; a test of slicing should not
		# need a running Redis for either.
		class _Lock:
			def acquire(self, blocking=True):
				return True

			def release(self):
				pass

		for replacement in (
			patch("frappe.utils.redis_wrapper.RedisWrapper.lock", lambda self, *a, **k: _Lock()),
			patch.object(P, "_", lambda text: text),
		):
			replacement.start()
			self.addCleanup(replacement.stop)
		commit = patch("frappe.db.commit")
		commit.start()
		self.addCleanup(commit.stop)
		log_error = patch("frappe.log_error")
		self.log_error = log_error.start()
		self.addCleanup(log_error.stop)

	def pull(self, client, **kwargs):
		with patch.object(P.TallyClient, "from_settings", return_value=client):
			return P.pull_payments(self.settings, trigger=kwargs.pop("trigger", "scheduler"), **kwargs)

	def test_every_slice_is_requested_and_the_cursor_moves_once(self):
		client = FakeClient(*[ok(vouchers_xml()) for _ in range(5)])
		result = self.pull(client)
		self.assertTrue(result["ok"])
		self.assertEqual(len(client.requests), 5)
		self.assertEqual(self.cursor, ["Test Tally Co"])

	def test_vouchers_from_every_slice_are_imported(self):
		client = FakeClient(
			ok(vouchers_xml(("old", "20260907"))),
			ok(vouchers_xml()),
			ok(vouchers_xml(("mid", "20260930"))),
			ok(vouchers_xml()),
			ok(vouchers_xml(("new", "20261020"))),
		)
		result = self.pull(client)
		self.assertEqual(self.processed, ["old", "mid", "new"])
		self.assertEqual(result["created"], 3)

	def test_a_failed_slice_stops_the_pull_and_keeps_the_cursor(self):
		client = FakeClient(
			ok(vouchers_xml(("a", "20260907"))),
			ok(vouchers_xml(("b", "20260918"))),
			TallyResponse(ok=False, raw="", error="Timeout reaching Tally", error_kind="transient"),
		)
		result = self.pull(client)
		self.assertFalse(result["ok"])
		self.assertIn("Timeout", result["message"])
		self.assertEqual(len(client.requests), 3, "slices after the failed one are not requested")
		self.assertEqual(self.processed, ["a", "b"], "what was read before the failure is kept")
		self.assertEqual(self.cursor, [], "the cursor must not move on a partial pull")

	def test_a_manual_pull_raises_on_a_failed_slice(self):
		client = FakeClient(TallyResponse(ok=False, raw="", error="Timeout reaching Tally"))
		with self.assertRaises(frappe.ValidationError):
			self.pull(client, trigger="manual")
		self.assertEqual(self.cursor, [])

	def test_a_voucher_outside_its_slice_is_ignored_and_counted(self):
		# First slice is 6-15 Sep. Tally answers with a voucher dated 20 Oct as well.
		client = FakeClient(
			ok(vouchers_xml(("inside", "20260908"), ("leak", "20261020"))),
			*[ok(vouchers_xml()) for _ in range(4)],
		)
		result = self.pull(client)
		self.assertEqual(self.processed, ["inside"])
		self.assertEqual(result["out_of_window"], 1)
		self.assertIn("ignored", result["message"])

	def test_a_voucher_without_a_date_is_not_trusted(self):
		client = FakeClient(ok(vouchers_xml(("nodate", ""))), *[ok(vouchers_xml()) for _ in range(4)])
		self.pull(client)
		self.assertEqual(self.processed, [])


if __name__ == "__main__":
	unittest.main()
