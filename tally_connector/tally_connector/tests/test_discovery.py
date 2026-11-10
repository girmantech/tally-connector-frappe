# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync.discovery import run_discovery
from tally_connector.tally_connector.tests.fake_tally import FakeTally

EXTRA_TEST_RECORD_DEPENDENCIES = []

COMPANY = "POC Test Company"


class IntegrationTestDiscovery(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.tally = FakeTally(company=COMPANY)
		self.tally.seed_group("Sundry Creditors", parent="Current Liabilities")
		self.tally.seed_ledger(
			"Acme Supplies",
			parent="Creditors - Imports",
			gstin="27AABCU9603R1ZM",
			is_billwise=True,
			aliases=["Acme"],
		)
		self.tally.seed_ledger("Cash", parent="Cash-in-Hand")
		patcher = patch("tally_connector.tally_connector.tally_client.requests.post", self.tally)
		patcher.start()
		self.addCleanup(patcher.stop)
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

	def test_discovery_upserts_ledgers_and_groups(self):
		result = run_discovery()
		self.assertTrue(result["ok"])
		self.assertGreaterEqual(result["ledgers"]["count"], 2)
		self.assertTrue(
			frappe.db.exists("Tally Ledger", {"tally_company": COMPANY, "ledger_name": "Acme Supplies"})
		)
		acme = frappe.get_doc(
			"Tally Ledger",
			{"tally_company": COMPANY, "ledger_name": "Acme Supplies"},
		)
		self.assertEqual(acme.parent_group, "Creditors - Imports")
		self.assertEqual(acme.gstin, "27AABCU9603R1ZM")
		self.assertTrue(acme.is_billwise)
		self.assertIn("Acme", (acme.aliases or "").split("\n"))
		self.assertTrue(acme.is_present)
		self.assertTrue(
			frappe.db.exists("Tally Group", {"tally_company": COMPANY, "group_name": "Sundry Creditors"})
		)

	def test_rediscovery_updates_and_marks_absent(self):
		run_discovery()
		self.tally.ledgers["Acme Supplies"]["parent"] = "Sundry Creditors"
		del self.tally.ledgers["Cash"]
		run_discovery()
		acme = frappe.get_doc("Tally Ledger", {"tally_company": COMPANY, "ledger_name": "Acme Supplies"})
		self.assertEqual(acme.parent_group, "Sundry Creditors")
		cash = frappe.get_doc("Tally Ledger", {"tally_company": COMPANY, "ledger_name": "Cash"})
		self.assertFalse(cash.is_present)
