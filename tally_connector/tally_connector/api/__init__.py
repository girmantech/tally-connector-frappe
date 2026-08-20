# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Desk APIs. Agent poll/report live in tally_connector.tally_connector.api.agent."""

import frappe
from frappe import _

from tally_connector.tally_connector.sync.outbox import get_settings
from tally_connector.tally_connector.sync.payment_entry import sync_payment_entry as _sync_payment_entry
from tally_connector.tally_connector.tally_client import TallyClient


@frappe.whitelist()
def test_connection(host=None, port=None, tally_company=None):
	settings = get_settings()
	if settings and settings.connection_mode == "Agent Pull":
		message = _(
			"Agent Pull mode: this Cloud site does not connect to Tally. "
			"Keep Tally open on the Windows PC and run the agent against http://127.0.0.1:9000."
		)
		return {"success": True, "message": message, "company": settings.tally_company}

	host = host or (settings.host if settings else None)
	port = port or (settings.port if settings else None)
	tally_company = tally_company if tally_company is not None else (settings.tally_company if settings else "")

	if not host or not port:
		frappe.throw(_("Host and Port are required to test the Tally connection."))

	client = TallyClient(host=host, port=int(port))
	result = client.test_connection(expected_company=tally_company or "")
	if result.ok:
		company = result.company or tally_company or _("unknown")
		message = _("Connected to Tally at {0}. Open company: {1}").format(client.endpoint, company)
		return {"success": True, "message": message, "company": result.company}
	return {"success": False, "message": result.error or _("Connection failed"), "company": result.company}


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
