# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
B3.1: godown mirror via discovery, and the Warehouse to godown map.

The parser's expected values were read from the raw XML of a real export (POC Test Company,
fixtures/godowns_live_response.xml): one godown, "Main Location", GUID ...-00000063, MASTERID 99,
PARENT "&#4; Primary", plus a CMPINFO count node <GODOWN>13</GODOWN> that is not a godown.
"""

import os
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync.discovery import run_discovery
from tally_connector.tally_connector.sync.mapping import get_mapped_godown
from tally_connector.tally_connector.tests.fake_tally import FakeResponse, FakeTally
from tally_connector.tally_connector.tests.helpers import configure_settings
from tally_connector.tally_connector.xml_builder import build_godowns_collection_xml
from tally_connector.tally_connector.xml_reader import parse_godowns

COMPANY = "POC Test Company"
FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "godowns_live_response.xml")


class TestGodownParse(IntegrationTestCase):
	def test_the_real_export_gives_one_godown_and_not_the_count_node(self):
		with open(FIXTURE, encoding="utf-8") as f:
			raw = f.read()
		self.assertIn("<GODOWN>13</GODOWN>", raw)
		records = parse_godowns(raw)
		self.assertEqual([r.name for r in records], ["Main Location"])
		self.assertEqual(records[0].masterid, "99")
		self.assertEqual(records[0].guid, "8c0cbe9b-dc2d-4701-b81e-37e4b98a899d-00000063")
		self.assertEqual(records[0].parent, "Primary")

	def test_the_request_asks_for_godowns_of_that_company(self):
		xml = build_godowns_collection_xml("A & B")
		self.assertIn("<TYPE>Godown</TYPE>", xml)
		self.assertIn("<SVCURRENTCOMPANY>A &amp; B</SVCURRENTCOMPANY>", xml)
		self.assertNotIn("NATIVEMETHOD", xml)


class IntegrationTestGodownDiscovery(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.tally = FakeTally(company=COMPANY)
		patcher = patch("tally_connector.tally_connector.tally_client.requests.post", self.tally)
		patcher.start()
		self.addCleanup(patcher.stop)
		self.addCleanup(frappe.db.rollback)
		configure_settings(tally_base_url="http://127.0.0.1:9000", tally_company=COMPANY)
		frappe.db.delete("Tally Godown Map")
		frappe.db.delete("Tally Godown")

	def present(self):
		return sorted(
			frappe.get_all(
				"Tally Godown", filters={"tally_company": COMPANY, "is_present": 1}, pluck="godown_name"
			)
		)

	def test_discovery_fills_the_mirror(self):
		self.tally.godowns["Job Worker A"] = {"id": "120", "parent": "Main Location"}
		result = run_discovery()
		self.assertEqual(result["godowns"]["created"], 2)
		self.assertEqual(self.present(), ["Job Worker A", "Main Location"])
		row = frappe.db.get_value(
			"Tally Godown", {"godown_name": "Job Worker A"}, ["parent_godown", "tally_masterid"], as_dict=True
		)
		self.assertEqual((row.parent_godown, row.tally_masterid), ("Main Location", "120"))
		self.assertIn("Godowns 2+0 (absent 0)", result["message"])

	def test_a_second_run_updates_and_marks_what_went_away(self):
		self.tally.godowns["Job Worker A"] = {"id": "120", "parent": ""}
		run_discovery()
		del self.tally.godowns["Job Worker A"]
		result = run_discovery()
		self.assertEqual(
			(result["godowns"]["created"], result["godowns"]["updated"], result["godowns"]["absent"]),
			(0, 1, 1),
		)
		self.assertEqual(self.present(), ["Main Location"])
		self.assertEqual(frappe.db.count("Tally Godown"), 2)

	def _run_with_godown_answer(self, answer):
		real_export = self.tally._export_godowns
		self.tally._export_godowns = answer
		try:
			return run_discovery()
		finally:
			self.tally._export_godowns = real_export

	def test_a_failed_godown_read_keeps_ledgers_and_the_mirror(self):
		run_discovery()
		self.tally.seed_ledger("New Ledger", parent="Cash-in-Hand")
		result = self._run_with_godown_answer(lambda: FakeResponse(500, "Server error"))
		self.assertIn("Godowns not read", result["message"])
		self.assertNotIn("cut off", result["message"])
		self.assertTrue(
			frappe.db.exists("Tally Ledger", {"tally_company": COMPANY, "ledger_name": "New Ledger"})
		)
		self.assertEqual(self.present(), ["Main Location"])

	def test_an_answer_with_no_godowns_marks_nothing_absent(self):
		run_discovery()
		result = self._run_with_godown_answer(
			lambda: FakeResponse(
				200, "<ENVELOPE><BODY><DESC><CMPINFO><GODOWN>13</GODOWN></CMPINFO></DESC></BODY></ENVELOPE>"
			)
		)
		self.assertEqual(result["godowns"], {"error": "Tally listed no godowns"})
		self.assertEqual(self.present(), ["Main Location"])

	def test_a_cut_off_answer_marks_nothing_absent(self):
		run_discovery()
		result = self._run_with_godown_answer(
			lambda: FakeResponse(200, '<ENVELOPE><BODY><GODOWN NAME="Other"><PARENT>x</PARENT>')
		)
		self.assertIn("cut off", result["godowns"]["error"])
		self.assertEqual(self.present(), ["Main Location"])


class IntegrationTestGodownMap(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.addCleanup(frappe.db.rollback)
		configure_settings(tally_base_url="http://127.0.0.1:9000", tally_company=COMPANY)
		frappe.db.delete("Tally Godown Map")
		frappe.db.delete("Tally Godown")
		warehouses = frappe.get_all("Warehouse", filters={"is_group": 0}, pluck="name", limit=2)
		self.wh, self.wh2 = warehouses
		for name, present in (("Main Location", 1), ("Closed Godown", 0)):
			frappe.get_doc(
				{
					"doctype": "Tally Godown",
					"tally_company": COMPANY,
					"godown_name": name,
					"is_present": present,
				}
			).insert(ignore_permissions=True)

	def add(self, warehouse, godown, company=None):
		return frappe.get_doc(
			{
				"doctype": "Tally Godown Map",
				"warehouse": warehouse,
				"tally_godown_name": godown,
				"tally_company": company,
			}
		).insert(ignore_permissions=True)

	def test_a_mapped_warehouse_resolves(self):
		row = self.add(self.wh, " Main Location ")
		self.assertEqual(row.tally_company, COMPANY)
		self.assertEqual(get_mapped_godown(self.wh), "Main Location")

	def test_an_unmapped_warehouse_gives_nothing(self):
		self.assertEqual(get_mapped_godown(self.wh), "")

	def test_a_map_of_another_company_is_not_used(self):
		frappe.get_doc({"doctype": "Tally Godown", "tally_company": "Other Co", "godown_name": "Far"}).insert(
			ignore_permissions=True
		)
		self.add(self.wh, "Far", company="Other Co")
		self.assertEqual(get_mapped_godown(self.wh), "")
		self.assertEqual(get_mapped_godown(self.wh, "Other Co"), "Far")

	def test_several_warehouses_may_share_a_godown(self):
		self.add(self.wh, "Main Location")
		self.add(self.wh2, "Main Location")
		self.assertEqual(get_mapped_godown(self.wh2), "Main Location")

	def test_one_warehouse_cannot_be_mapped_twice(self):
		self.add(self.wh, "Main Location")
		with self.assertRaises(frappe.UniqueValidationError):
			self.add(self.wh, "Main Location")
		frappe.db.rollback()

	def test_a_godown_not_in_the_mirror_is_refused(self):
		with self.assertRaisesRegex(frappe.ValidationError, "not in the mirror"):
			self.add(self.wh, "Misspelt")

	def test_a_godown_gone_from_tally_is_refused(self):
		with self.assertRaisesRegex(frappe.ValidationError, "not in the mirror"):
			self.add(self.wh, "Closed Godown")
