# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Tally Settings > Stop Email Alerts turns off every connector email; failures stay in the Sync Log."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector.sync import notify
from tally_connector.tally_connector.tests.helpers import (
	configure_settings,
	disable_connector,
	isolate_from_workers,
)

EXTRA_TEST_RECORD_DEPENDENCIES = ["Company"]

MANAGER = "tally.alerts.manager@example.com"


class TestEmailAlerts(IntegrationTestCase):
	def setUp(self):
		isolate_from_workers(self)
		disable_connector()
		self.addCleanup(disable_connector)
		if not frappe.db.exists("User", MANAGER):
			user = frappe.get_doc(
				{"doctype": "User", "email": MANAGER, "first_name": "Alerts", "send_welcome_email": 0}
			)
			user.insert(ignore_permissions=True)
			user.add_roles("Accounts Manager")
		self.addCleanup(lambda: configure_settings(stop_email_alerts=0) and disable_connector())
		self.log = frappe.get_doc(
			{
				"doctype": "Tally Sync Log",
				"reference_doctype": "Purchase Invoice",
				"reference_name": "PINV-ALERT-TEST",
				"direction": "ERPNext to Tally",
				"status": "Failed",
			}
		)
		self.log.insert(ignore_permissions=True, ignore_links=True)
		frappe.db.commit()

	def _sent(self, call):
		with patch("frappe.sendmail") as sendmail:
			call()
		return sendmail.call_args_list

	def _all_alerts(self):
		return {
			"sync failure": lambda: notify.notify_sync_failure(self.log.name, "boom"),
			"changed in Tally": lambda: notify.notify_tally_change(self.log.name, "Edited"),
			"gateway down": lambda: notify.notify_endpoint_down("offline", 3),
			"gateway back": lambda: notify.notify_endpoint_recovered("2026-11-17 10:00", 3),
		}

	def test_alerts_go_to_managers_by_default(self):
		configure_settings(stop_email_alerts=0)
		for name, call in self._all_alerts().items():
			sent = self._sent(call)
			self.assertEqual(len(sent), 1, name)
			self.assertIn(MANAGER, sent[0].kwargs["recipients"], name)

	def test_stop_email_alerts_sends_nothing(self):
		configure_settings(stop_email_alerts=1)
		self.assertTrue(notify.alerts_stopped())
		for name, call in self._all_alerts().items():
			self.assertEqual(self._sent(call), [], name)

	def test_a_site_that_has_not_saved_the_setting_keeps_its_emails(self):
		frappe.db.delete("Singles", {"doctype": "Tally Settings", "field": "stop_email_alerts"})
		self.assertFalse(notify.alerts_stopped())
		self.assertEqual(len(self._sent(self._all_alerts()["sync failure"])), 1)
