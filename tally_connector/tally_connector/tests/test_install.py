# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""What installing and uninstalling the app leaves on a site."""

from __future__ import annotations

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector import install
from tally_connector.tally_connector.doctype.tally_settings.tally_settings import FIXED_DIRECTIONS


class TestSyncRulesOnInstall(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.addCleanup(frappe.db.rollback)
		settings = frappe.get_single("Tally Settings")
		settings.set("sync_rules", [])
		settings.save(ignore_permissions=True)

	def rules(self):
		return [(r.document, r.direction, r.enabled) for r in frappe.get_single("Tally Settings").sync_rules]

	def test_a_new_site_lists_every_document_switched_off_in_its_direction(self):
		install.add_sync_rules()
		rules = self.rules()
		self.assertEqual(sorted(doc for doc, _direction, _enabled in rules), sorted(FIXED_DIRECTIONS))
		self.assertEqual(
			{(doc, direction) for doc, direction, _enabled in rules}, set(FIXED_DIRECTIONS.items())
		)
		self.assertFalse(
			any(enabled for _doc, _direction, enabled in rules), "nothing syncs until the user switches it on"
		)

	def test_rules_already_there_are_kept(self):
		settings = frappe.get_single("Tally Settings")
		settings.append(
			"sync_rules", {"document": "Sales Invoice", "enabled": 1, "direction": "ERPNext to Tally"}
		)
		settings.save(ignore_permissions=True)
		install.add_sync_rules()
		self.assertEqual(self.rules(), [("Sales Invoice", "ERPNext to Tally", 1)])


class TestUninstall(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.addCleanup(frappe.db.rollback)

	def job(self, method):
		doc = frappe.get_doc({"doctype": "Scheduled Job Type", "method": method, "frequency": "Daily"})
		doc.name = frappe.generate_hash(length=12)
		doc.db_insert()
		return doc.name

	def test_the_apps_scheduled_jobs_go_and_others_stay(self):
		ours = self.job("tally_connector.tally_connector.tasks.fake_job_for_test")
		theirs = self.job("other_app.tasks.fake_job_for_test")
		install.before_uninstall()
		self.assertFalse(frappe.db.exists("Scheduled Job Type", ours))
		self.assertFalse(
			frappe.get_all("Scheduled Job Type", filters={"method": ["like", "tally_connector.%"]})
		)
		self.assertTrue(frappe.db.exists("Scheduled Job Type", theirs))
