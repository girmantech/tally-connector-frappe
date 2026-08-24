# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Desk APIs. Agent poll/report live in tally_connector.tally_connector.api.agent (parked)."""

import frappe
from frappe import _

from tally_connector.tally_connector.sync.outbox import get_settings
from tally_connector.tally_connector.sync.payment_entry import sync_payment_entry as _sync_payment_entry
from tally_connector.tally_connector.tally_client import TallyClient


@frappe.whitelist()
def test_connection(tally_base_url=None, tally_company=None):
	"""Probe Tally via the same client stack as production pushes (URL + auth headers)."""
	settings = get_settings()
	if not settings:
		frappe.throw(_("Tally Settings not found."))

	# Prefer unsaved form values when provided
	if tally_base_url:
		settings.tally_base_url = tally_base_url
	if tally_company is not None:
		settings.tally_company = tally_company

	if not (settings.tally_base_url or "").strip():
		frappe.throw(_("Tally Base URL is required to test the connection."))

	client = TallyClient.from_settings(settings)
	result = client.test_connection(expected_company=settings.tally_company or "")
	if result.ok:
		company = result.company or settings.tally_company or _("unknown")
		message = _("Connected to Tally at {0}. Open company: {1}").format(client.endpoint, company)
		frappe.db.set_single_value("Tally Settings", "connection_status", message)
		return {"success": True, "message": message, "company": result.company}

	error = result.error or _("Connection failed")
	frappe.db.set_single_value("Tally Settings", "connection_status", f"Error: {error}")
	return {
		"success": False,
		"message": error,
		"company": result.company,
		"error_kind": result.error_kind,
		"http_status": result.http_status,
	}


@frappe.whitelist()
def sync_payment_entry(name: str):
	pe = frappe.get_doc("Payment Entry", name)
	pe.check_permission("write")
	return _sync_payment_entry(name, trigger="manual")


@frappe.whitelist()
def retry_sync_log(name: str):
	log = frappe.get_doc("Tally Sync Log", name)
	log.check_permission("write")
	if log.reference_doctype != "Payment Entry":
		frappe.throw(_("Only Payment Entry sync is implemented in Milestone A."))
	if log.status == "Synced" and log.tally_guid:
		return {
			"ok": True,
			"skipped": True,
			"status": "Synced",
			"tally_guid": log.tally_guid,
			"message": _("Already synced to Tally. Duplicate voucher was not created."),
		}
	return _sync_payment_entry(log.reference_name, trigger="manual")
