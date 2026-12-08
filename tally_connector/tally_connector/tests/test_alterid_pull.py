# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
The payment pull driven by Tally's voucher counter (AltVchId).

AlterTally answers the requests the pull makes, with the behaviour read live on 2026-12-07 (POC, a client's
copy): the counter rises by 1 on create, alter and cancel and by 2 on delete; a deleted voucher is gone
from every export; `$AlterId >` and `$MasterId =` filter inside the requested date range only. The real
process_payment_voucher runs; only the Payment Entry itself and the party rule are stood in for.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, getdate

from tally_connector.tally_connector.sync import payment_inbound as P
from tally_connector.tally_connector.tally_client import TallyResponse

COMPANY = "Alter Test Co"
TODAY = getdate("2026-10-21")


class AlterTally:
	def __init__(self):
		self.counter = 1000
		self.vouchers: dict[str, dict] = {}
		self.loaded = [COMPANY]
		self.requests: list[tuple[str, dict]] = []
		self.fail_next: list[str] = []  # request kinds to fail once
		self._mid = 500

	# ------------------------------------------------------------ Tally's own actions
	def add(self, guid, date, cls="Payment"):
		self.counter += 1
		self._mid += 1
		self.vouchers[guid] = dict(
			guid=guid,
			masterid=str(self._mid),
			alter=self.counter,
			date=str(date).replace("-", ""),
			cls=cls,
			cancelled=False,
		)
		return self.vouchers[guid]

	def alter(self, guid, date=None):
		self.counter += 1
		v = self.vouchers[guid]
		v["alter"] = self.counter
		if date:
			v["date"] = str(date).replace("-", "")

	def cancel(self, guid):
		self.counter += 1
		self.vouchers[guid].update(alter=self.counter, cancelled=True)

	def delete(self, guid):
		self.counter += 2
		del self.vouchers[guid]

	def other_voucher_type_changed(self):
		self.counter += 1  # a Sales or Journal voucher: the counter moves, no payment changes

	# ------------------------------------------------------------ gateway
	def post_xml(self, xml, timeout=None):
		if "ERPNextCompanyCounters" in xml:
			kind = "counter"
		elif "ERPNextReadBack" in xml:
			kind = "lookup"
		else:
			kind = (
				"ids"
				if "AllLedgerEntries" not in xml
				else (
					"masterids"
					if "ERPNextOnlyThese" in xml
					else ("changes" if "ERPNextAfterAlter" in xml else "window")
				)
			)
		info = {
			"from": (re.search(r'SVFROMDATE TYPE="Date">(\d+)<', xml) or [0, ""])[1],
			"to": (re.search(r'SVTODATE TYPE="Date">(\d+)<', xml) or [0, ""])[1],
			"after": int((re.search(r"AlterId &gt; (\d+)", xml) or [0, -1])[1]),
			"mids": re.findall(r"\$MasterId = (\d+)", xml),
			"cls": "Receipt" if "IsReceipt" in xml else "Payment",
			"company_named": "SVCURRENTCOMPANY" in xml,
		}
		self.requests.append((kind, info))
		if kind in self.fail_next:
			self.fail_next.remove(kind)
			return TallyResponse(ok=False, raw="", error="Timeout reaching Tally", error_kind="transient")
		if kind == "counter":
			rows = "".join(
				f'<COMPANY NAME="{c}"><NAME>{c}</NAME><ALTVCHID TYPE="Number"> {self.counter}</ALTVCHID></COMPANY>'
				for c in self.loaded
			)
			return TallyResponse(
				ok=True, raw=f"<ENVELOPE><BODY><DATA><COLLECTION>{rows}</COLLECTION></DATA></BODY></ENVELOPE>"
			)
		if kind == "lookup":
			mid = (re.search(r"\$MasterId = (\d+)", xml) or [0, ""])[1]
			found = [
				v
				for v in self.vouchers.values()
				if v["masterid"] == mid and info["from"] <= v["date"] <= info["to"]
			]
			return TallyResponse(ok=True, raw=self._xml(found, lookup=True))
		found = [
			v
			for v in self.vouchers.values()
			if v["cls"] == info["cls"]
			and info["from"] <= v["date"] <= info["to"]
			and v["alter"] > info["after"]
			and (not info["mids"] or v["masterid"] in info["mids"])
		]
		return TallyResponse(ok=True, raw=self._xml(found))

	@staticmethod
	def _xml(vouchers, lookup=False):
		rows = "".join(
			f'<VOUCHER REMOTEID="{v["guid"]}"><GUID>{v["guid"]}</GUID><MASTERID TYPE="Number"> {v["masterid"]}</MASTERID>'
			f'<ALTERID TYPE="Number"> {v["alter"]}</ALTERID><DATE>{v["date"]}</DATE><VOUCHERNUMBER>{v["masterid"]}</VOUCHERNUMBER>'
			f"<ISCANCELLED>{'Yes' if v['cancelled'] else 'No'}</ISCANCELLED><PARTYLEDGERNAME>Supplier X</PARTYLEDGERNAME></VOUCHER>"
			for v in vouchers
		)
		return f"<ENVELOPE><BODY><DATA><COLLECTION>{rows}</COLLECTION></DATA></BODY></ENVELOPE>"

	def kinds(self, since=0):
		return [k for k, _ in self.requests[since:]]


class _PE:
	def __init__(self, guid):
		self.name = f"ACC-PAY-ALT-{guid}"

	def insert(self, **k):
		return self

	def submit(self):
		return self


class TestAlterIdPull(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.addCleanup(frappe.db.rollback)
		frappe.db.delete("Tally Sync Log", {"direction": "Tally to ERPNext"})
		frappe.db.delete("Tally Pull Cursor", {"tally_company": COMPANY})
		self.tally = AlterTally()
		self.now = datetime(2026, 10, 21, 10, 0)
		self.today = TODAY
		self.not_supplier: set[str] = set()
		self.failing: set[str] = set()
		self.settings = frappe._dict(
			enabled=1,
			tally_company=COMPANY,
			inbound_payments_from="2026-07-01",
			sync_rules=[
				frappe._dict(document=P.RULE_DOCUMENT, direction=P.DIRECTION_TALLY_TO_ERP, enabled=1),
				frappe._dict(document=P.RECEIPT_RULE_DOCUMENT, direction=P.DIRECTION_TALLY_TO_ERP, enabled=1),
			],
		)

		def build(voucher, settings):
			if voucher.guid in self.failing:
				raise P.MappingError(f"Map Tally ledger 'Bank' for {voucher.guid}")
			return _PE(voucher.guid)

		class _Lock:
			def acquire(self, blocking=True):
				return True

			def release(self):
				pass

		for p in (
			patch.object(P, "nowdate", lambda: str(self.today)),
			patch.object(P, "now_datetime", lambda: self.now),
			patch.object(P, "build_payment_entry", build),
			patch.object(P, "build_receipt_entry", build),
			patch.object(P, "_is_supplier_payment", lambda v, c: v.guid not in self.not_supplier),
			patch.object(P, "_is_customer_receipt", lambda v, c: v.guid not in self.not_supplier),
			patch.object(P.TallyClient, "from_settings", lambda s: self.tally),
			patch("frappe.utils.redis_wrapper.RedisWrapper.lock", lambda self, *a, **k: _Lock()),
			patch("frappe.db.commit"),
			patch("frappe.log_error"),
			patch("tally_connector.tally_connector.sync.notify.notify_tally_change"),
			patch("tally_connector.tally_connector.sync.notify.notify_sync_failure"),
		):
			p.start()
			self.addCleanup(p.stop)

	# ------------------------------------------------------------ helpers
	def pull(self, side=P.PAY, **kw):
		self.mark = len(self.tally.requests)
		return P.pull_payments(self.settings, trigger=kw.pop("trigger", "scheduler"), side=side, **kw)

	def later(self, hours=0, days=0):
		self.now += timedelta(hours=hours, days=days)
		self.today = getdate(self.now.date())

	def log(self, guid, field="status"):
		return frappe.db.get_value(
			"Tally Sync Log", {"tally_guid": guid, "direction": "Tally to ERPNext"}, field
		)

	def cursor(self, side=P.PAY):
		return P._cursor(COMPANY, side)

	def kinds(self):
		return self.tally.kinds(self.mark)

	def settled(self, days=0):
		"""A first full read, then time moves on."""
		r = self.pull()
		self.assertTrue(r["ok"], r)
		if days:
			self.later(days=days)

	# ------------------------------------------------------------ first pull and quiet polls
	def test_first_pull_reads_the_range_and_stores_the_counter(self):
		self.tally.add("a", "2026-10-20")
		r = self.pull()
		self.assertEqual((r["mode"], r["created"]), (P.FULL, 1))
		self.assertEqual(self.log("a"), "Synced")
		self.assertEqual(self.cursor().last_alter_id, self.tally.counter)
		self.assertTrue(self.cursor().last_recheck_on, "a full read is a full re-check")
		self.assertEqual(self.kinds()[0], "counter")
		self.assertTrue(all(k == "window" for k in self.kinds()[1:] if k != "lookup"))

	def test_nothing_changed_means_only_the_counter_is_asked(self):
		self.settled()
		self.later(hours=1)
		r = self.pull()
		self.assertEqual(r["mode"], P.IDLE)
		self.assertEqual(self.kinds(), ["counter"])

	def test_the_counter_request_names_no_company_and_a_company_not_loaded_is_never_asked_for(self):
		self.settled()
		self.tally.loaded = ["Another Co"]
		self.tally.add("b", "2026-10-21")
		r = self.pull()
		self.assertFalse(r["ok"])
		self.assertIn("not loaded", r["message"])
		self.assertEqual(self.kinds(), ["counter"])
		self.assertFalse(self.tally.requests[self.mark][1]["company_named"])
		self.assertNotEqual(self.cursor().last_alter_id, self.tally.counter, "counter not moved")

	# ------------------------------------------------------------ changes
	def test_a_new_voucher_is_read_alone_with_the_stored_counter(self):
		self.settled()
		before = self.tally.counter
		self.tally.add("new", "2026-10-21")
		r = self.pull()
		self.assertEqual((r["mode"], r["created"]), (P.CHANGES, 1))
		changes = [i for k, i in self.tally.requests[self.mark :] if k == "changes"]
		self.assertTrue(changes and all(i["after"] == before for i in changes))
		self.assertEqual(self.cursor().last_alter_id, self.tally.counter)

	def test_a_back_dated_voucher_older_than_45_days_is_found(self):
		self.settled()
		self.tally.add("backdated", "2026-07-10")  # 103 days back, after the cut-over
		r = self.pull()
		self.assertEqual(r["created"], 1)
		self.assertEqual(self.log("backdated"), "Synced")

	def test_a_voucher_dated_before_the_cut_over_is_never_read(self):
		self.settled()
		self.tally.add("ancient", "2026-06-30")
		r = self.pull()
		self.assertEqual(r["created"], 0)
		self.assertIsNone(self.log("ancient"))
		self.assertTrue(
			all(i["from"] >= "20260701" for k, i in self.tally.requests[self.mark :] if k != "counter")
		)

	def test_another_voucher_type_moving_the_counter_imports_nothing_and_moves_on(self):
		self.settled()
		self.tally.other_voucher_type_changed()
		r = self.pull()
		self.assertEqual((r["mode"], r["created"]), (P.CHANGES, 0))
		self.assertEqual(self.cursor().last_alter_id, self.tally.counter)

	def test_an_edit_and_a_cancel_after_import_are_flagged_not_reimported(self):
		self.tally.add("e", "2026-10-20")
		self.tally.add("c", "2026-10-20")
		self.settled()
		self.tally.alter("e")
		self.tally.cancel("c")
		r = self.pull()
		self.assertEqual(r["created"], 0)
		self.assertEqual(self.log("e", "tally_change"), P.TALLY_EDITED)
		self.assertEqual(self.log("c", "tally_change"), P.TALLY_CANCELLED)
		self.assertEqual(
			frappe.db.count("Tally Sync Log", {"direction": "Tally to ERPNext", "status": "Synced"}), 2
		)

	def test_a_failed_read_keeps_the_counter_and_the_next_poll_reads_again(self):
		self.settled()
		stored = self.cursor().last_alter_id
		self.tally.add("x", "2026-10-21")
		self.tally.fail_next = ["changes"]
		r = self.pull()
		self.assertFalse(r["ok"])
		self.assertEqual(self.cursor().last_alter_id, stored)
		r = self.pull()
		self.assertEqual((r["ok"], r["created"]), (True, 1))

	# ------------------------------------------------------------ not ours, failures and the daily re-check
	def test_a_payment_that_is_not_to_a_supplier_is_skipped_once_and_not_fetched_again(self):
		self.not_supplier.add("rent")
		self.tally.add("rent", "2026-10-20")
		self.settled(days=1)
		self.assertEqual(self.log("rent"), "Skipped")
		self.tally.other_voucher_type_changed()
		r = self.pull()  # a day later: changes and the re-check
		self.assertEqual(r["created"], 0)
		self.assertNotIn("masterids", self.kinds(), "a Skipped voucher Tally did not change is left alone")

	def test_a_skipped_voucher_changed_in_tally_is_looked_at_again(self):
		self.not_supplier.add("mixed")
		self.tally.add("mixed", "2026-10-20")
		self.settled()
		self.not_supplier.discard("mixed")  # now it debits a supplier
		self.tally.alter("mixed")
		r = self.pull()
		self.assertEqual((r["created"], self.log("mixed")), (1, "Synced"))

	def test_a_failed_voucher_is_retried_by_the_daily_recheck_without_any_change_in_tally(self):
		self.failing.add("f")
		self.tally.add("f", "2026-10-20")
		self.settled()
		self.assertEqual(self.log("f"), "Failed")
		self.failing.discard("f")  # the mapping was fixed in ERPNext
		self.later(hours=1)
		self.assertEqual(self.pull()["mode"], P.IDLE, "within the day: nothing asked")
		self.later(days=1)
		r = self.pull()
		self.assertEqual(r["created"], 1)
		self.assertEqual(self.log("f"), "Synced")
		mids = [i["mids"] for k, i in self.tally.requests[self.mark :] if k == "masterids"]
		self.assertEqual(
			mids, [[self.tally.vouchers["f"]["masterid"]]], "only that voucher is fetched in full"
		)

	def test_a_deleted_voucher_is_found_by_the_daily_recheck(self):
		self.tally.add("d", "2026-10-20")
		self.settled()
		self.tally.delete("d")
		r = self.pull()
		self.assertEqual(r["deleted"], 0, "the changes read cannot see a deletion")
		self.later(days=1)
		r = self.pull()
		self.assertEqual(r["deleted"], 1)
		self.assertEqual(self.log("d", "tally_change"), P.TALLY_DELETED)

	def test_a_post_dated_voucher_is_imported_once_its_date_has_come(self):
		self.settled()
		self.tally.add("pdc", "2026-10-25")
		self.assertEqual(self.pull()["created"], 0, "dated after today")
		self.later(days=4)
		r = self.pull()
		self.assertEqual(
			(r["mode"], r["created"]), (P.RECHECK, 1), "nothing changed in Tally; the re-check finds it"
		)

	def test_a_big_recheck_fetches_a_bounded_number_and_continues_next_poll(self):
		self.failing.update({"m1", "m2", "m3"})
		for g in ("m1", "m2", "m3"):
			self.tally.add(g, "2026-10-20")
		self.settled()
		self.failing.clear()
		self.later(days=1)
		with patch.object(P, "RECHECK_FETCH_LIMIT", 2):
			r = self.pull()
			self.assertEqual((r["created"], "more to fetch" in r["message"]), (2, True))
			self.assertFalse(P._recheck_due(self.cursor()) is False, "the re-check is not marked done")
			r = self.pull()
			self.assertEqual(r["created"], 1)

	# ------------------------------------------------------------ the counter going back
	def test_a_counter_that_went_back_rereads_the_range_without_duplicates(self):
		self.tally.add("r1", "2026-10-20")
		self.settled()
		self.tally.counter -= 300  # a restore in Tally
		self.tally.add("after_restore", "2026-10-21")
		r = self.pull()
		self.assertEqual(r["mode"], P.RESET)
		self.assertEqual(r["created"], 1)
		self.assertEqual(frappe.db.count("Tally Sync Log", {"tally_guid": "r1"}), 1)
		self.assertEqual(self.cursor().last_alter_id, self.tally.counter)

	def test_a_restore_followed_by_many_entries_is_still_caught_by_the_recheck(self):
		self.settled()
		stored = self.cursor().last_alter_id
		self.tally.counter -= 50  # restore
		for i in range(60):  # enough new work to pass the stored counter again
			self.tally.add(f"n{i}", "2026-10-21") if i == 0 else self.tally.other_voucher_type_changed()
		self.assertGreater(self.tally.counter, stored)
		self.assertLessEqual(
			self.tally.vouchers["n0"]["alter"], stored, "its AlterId is below the stored counter"
		)
		self.assertEqual(self.pull()["created"], 0, "the changes read cannot see it")
		self.later(days=1)
		self.assertEqual(self.pull()["created"], 1)

	# ------------------------------------------------------------ manual pulls, sides, retry
	def test_a_manual_pull_from_a_late_date_does_not_move_the_counter(self):
		self.settled()
		stored = self.cursor().last_alter_id
		self.tally.add("late", "2026-10-21")
		r = self.pull(trigger="manual", from_date="2026-10-15")
		self.assertEqual(r["created"], 1)
		self.assertEqual(self.cursor().last_alter_id, stored, "it did not cover the whole range")

	def test_each_side_keeps_its_own_counter(self):
		self.tally.add("p", "2026-10-20")
		self.settled()
		self.tally.add("rcp", "2026-10-20", cls="Receipt")
		r = self.pull(side=P.RECEIVE)
		self.assertEqual((r["mode"], r["created"]), (P.FULL, 1))
		self.assertEqual(self.pull()["created"], 0, "the Pay side sees no new payment")

	def test_retry_fetches_only_that_voucher(self):
		self.failing.add("t")
		self.tally.add("t", "2026-10-20")
		self.tally.add("other", "2026-10-20")
		self.settled()
		self.failing.discard("t")
		self.mark = len(self.tally.requests)
		with patch.object(P, "get_settings", lambda: self.settings):
			out = P.retry_inbound_log(frappe.db.get_value("Tally Sync Log", {"tally_guid": "t"}, "name"))
		self.assertEqual(out["status"], "Synced")
		self.assertEqual(self.kinds(), ["counter", "masterids"])
		self.assertEqual(self.tally.requests[-1][1]["mids"], [self.tally.vouchers["t"]["masterid"]])
