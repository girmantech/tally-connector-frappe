# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Who may ask the connector to act: a Desk API acts only for a user allowed the thing it does."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from tally_connector.tally_connector import api


def _log(**values):
	log = MagicMock(
		status="Failed",
		reference_doctype="Sales Invoice",
		reference_name="SI-PERM-1",
		direction="ERPNext to Tally",
	)
	for key, value in values.items():
		setattr(log, key, value)
	return log


class TestRetryPermissions(IntegrationTestCase):
	def docs(self, log, reference_allowed=True):
		reference = MagicMock()
		if not reference_allowed:
			reference.check_permission.side_effect = frappe.PermissionError
		return lambda doctype, name=None, *a, **k: log if doctype == "Tally Sync Log" else reference

	def test_retrying_a_push_needs_write_on_the_document(self):
		with (
			patch.object(api.frappe, "get_doc", side_effect=self.docs(_log(), reference_allowed=False)),
			patch.object(api.frappe.db, "exists", return_value=True),
			patch.object(api, "_sync_sales_invoice") as sync,
		):
			with self.assertRaises(frappe.PermissionError):
				api.retry_sync_log("TSL-PERM")
		sync.assert_not_called()

	def test_a_user_allowed_the_document_retries_it(self):
		with (
			patch.object(api.frappe, "get_doc", side_effect=self.docs(_log())),
			patch.object(api.frappe.db, "exists", return_value=True),
			patch.object(api, "_sync_sales_invoice", return_value={"ok": True}) as sync,
		):
			self.assertEqual(api.retry_sync_log("TSL-PERM"), {"ok": True})
		sync.assert_called_once_with("SI-PERM-1", trigger="manual")

	def test_retrying_a_pull_needs_to_be_allowed_to_create_a_payment_entry(self):
		log = _log(direction="Tally to ERPNext", reference_doctype="Payment Entry", reference_name="")
		with (
			patch.object(api.frappe, "get_doc", side_effect=self.docs(log)),
			patch.object(api.frappe, "has_permission", side_effect=frappe.PermissionError) as allowed,
		):
			with self.assertRaises(frappe.PermissionError):
				api.retry_sync_log("TSL-PERM")
		allowed.assert_called_once_with("Payment Entry", "create", throw=True)
