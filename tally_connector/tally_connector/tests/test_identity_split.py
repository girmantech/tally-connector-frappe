# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""A4: Tally Sync Log keeps a voucher's MASTERID in tally_masterid, not in tally_guid."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.patches.v1_0 import split_tally_masterid
from tally_connector.tally_connector.sync import outbox
from tally_connector.tally_connector.sync.outbox import already_synced, mark_synced, tally_ref

EXTRA_TEST_RECORD_DEPENDENCIES = []


def new_log(doctype, name, *, direction="ERPNext to Tally", status="Pending", guid="", masterid=""):
	doc = frappe.get_doc(
		{
			"doctype": "Tally Sync Log",
			"reference_doctype": doctype,
			"reference_name": name,
			"direction": direction,
			"status": status,
			"tally_guid": guid,
			"tally_masterid": masterid,
			"request_xml": "<x/>",
		}
	)
	doc.flags.ignore_links = True
	doc.insert(ignore_permissions=True)
	return doc


class TestIdentitySplit(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		for p in (
			patch("frappe.db.commit"),
			patch.object(outbox, "set_source_fields"),
			patch.object(outbox, "wake_dependents"),
			patch.object(outbox.frappe.db, "set_single_value"),
		):
			p.start()
			self.addCleanup(p.stop)
		self.addCleanup(frappe.db.rollback)
		self.tag = frappe.generate_hash(length=6)

	def test_a_synced_voucher_stores_the_id_as_masterid_only(self):
		for doctype in ("Purchase Invoice", "Payment Entry"):
			log = new_log(doctype, f"{doctype}-{self.tag}")
			mark_synced(log.name, "70", response_xml="<r/>")
			log.reload()
			self.assertEqual((log.tally_masterid, log.tally_guid), ("70", ""), doctype)
			self.assertEqual(already_synced(doctype, log.reference_name), "70")

	def test_a_synced_master_still_stores_its_guid_in_tally_guid(self):
		for doctype in ("Supplier", "Item", "UOM"):
			log = new_log(doctype, f"{doctype}-{self.tag}")
			mark_synced(log.name, "8c0cbe9b-dc2d-4701-b81e-37e4b98a899d-0000002a")
			log.reload()
			self.assertEqual(log.tally_masterid or "", "", doctype)
			self.assertTrue(log.tally_guid.endswith("2a"), doctype)
			self.assertTrue(already_synced(doctype, log.reference_name).endswith("2a"))

	def test_a_row_written_before_the_split_is_still_found(self):
		# Only tally_guid set, as every voucher row was until now: cancel must keep working.
		log = new_log("Purchase Invoice", f"PINV-{self.tag}", status="Synced", guid="65")
		self.assertEqual(already_synced("Purchase Invoice", log.reference_name), "65")
		self.assertEqual(tally_ref(log), "65")

	def test_masterid_wins_when_both_are_set(self):
		log = new_log("Purchase Invoice", f"PINV-{self.tag}", status="Synced", guid="GUID-X", masterid="70")
		self.assertEqual(already_synced("Purchase Invoice", log.reference_name), "70")

	def test_a_row_that_is_not_synced_has_no_identity(self):
		log = new_log("Purchase Invoice", f"PINV-{self.tag}", status="Failed", masterid="70")
		self.assertEqual(already_synced("Purchase Invoice", log.reference_name), "")

	def test_tally_ref_of_nothing_is_empty(self):
		self.assertEqual(tally_ref(frappe._dict()), "")
		self.assertEqual(tally_ref(frappe._dict(tally_masterid=" ", tally_guid=None)), "")


class TestSplitPatch(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.addCleanup(frappe.db.rollback)
		self.tag = frappe.generate_hash(length=6)

	def values(self, log):
		return tuple(
			v or "" for v in frappe.db.get_value("Tally Sync Log", log.name, ["tally_masterid", "tally_guid"])
		)

	def test_voucher_rows_get_a_copy_and_keep_their_old_value(self):
		pi = new_log("Purchase Invoice", f"PI-{self.tag}", status="Synced", guid="65")
		pe = new_log("Payment Entry", f"PE-{self.tag}", status="Synced", guid="41")
		failed = new_log("Purchase Invoice", f"PI2-{self.tag}", status="Failed", guid="12")
		split_tally_masterid.execute()
		self.assertEqual(self.values(pi), ("65", "65"))
		self.assertEqual(self.values(pe), ("41", "41"))
		self.assertEqual(
			self.values(failed), ("12", "12"), "a failed row that had been created before still has an id"
		)

	def test_masters_and_inbound_rows_are_not_touched(self):
		guid = "8c0cbe9b-dc2d-4701-b81e-37e4b98a899d-0000002a"
		supplier = new_log("Supplier", f"S-{self.tag}", status="Synced", guid=guid)
		inbound = new_log(
			"Payment Entry", f"IN-{self.tag}", direction="Tally to ERPNext", status="Synced", guid=guid
		)
		split_tally_masterid.execute()
		self.assertEqual(self.values(supplier), ("", guid))
		self.assertEqual(self.values(inbound), ("", guid))

	def test_a_masterid_already_set_is_not_overwritten_and_a_rerun_changes_nothing(self):
		log = new_log("Purchase Invoice", f"PI-{self.tag}", status="Synced", guid="old", masterid="70")
		empty = new_log("Purchase Invoice", f"PI3-{self.tag}", status="Pending")
		split_tally_masterid.execute()
		split_tally_masterid.execute()
		self.assertEqual(self.values(log), ("70", "old"))
		self.assertEqual(self.values(empty), ("", ""))


if __name__ == "__main__":
	import unittest

	unittest.main()
