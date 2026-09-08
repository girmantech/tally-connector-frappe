# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Desk APIs. Agent poll/report live in tally_connector.tally_connector.api.agent (parked)."""

import frappe
from frappe import _

from tally_connector.tally_connector.sync.masters import sync_party_ledger as _sync_party_ledger
from tally_connector.tally_connector.sync.outbox import get_settings
from tally_connector.tally_connector.sync.payment_entry import sync_payment_entry as _sync_payment_entry
from tally_connector.tally_connector.tally_client import TallyClient, validate_gateway_url

PARTY_DOCTYPES = ("Customer", "Supplier")


@frappe.whitelist()
def test_connection(tally_base_url=None, tally_company=None):
	"""Probe Tally via the same client stack as production pushes (URL + auth headers)."""
	settings = get_settings()
	if not settings:
		frappe.throw(_("Tally Settings not found."))

	# This request carries the stored tunnel auth secrets to whatever URL it is given,
	# so it must inherit Tally Settings' own permissions instead of being open to any
	# authenticated user.
	settings.check_permission("write")

	# Prefer unsaved form values when provided, so the form can test before saving.
	if tally_base_url:
		settings.tally_base_url = tally_base_url
	if tally_company is not None:
		settings.tally_company = tally_company

	if not (settings.tally_base_url or "").strip():
		frappe.throw(_("Tally Base URL is required to test the connection."))

	try:
		validate_gateway_url(settings.tally_base_url)
	except ValueError as exc:
		frappe.throw(str(exc))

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
def sync_party(doctype: str, name: str):
	"""Queue Customer or Supplier ledger create to Tally."""
	if doctype not in PARTY_DOCTYPES:
		frappe.throw(_("Only Customer and Supplier can be synced as party ledgers."))
	doc = frappe.get_doc(doctype, name)
	doc.check_permission("write")
	return _sync_party_ledger(doctype, name, trigger="manual")


@frappe.whitelist()
def retry_sync_log(name: str):
	log = frappe.get_doc("Tally Sync Log", name)
	log.check_permission("write")
	if log.status == "Synced" and log.tally_guid:
		return {
			"ok": True,
			"skipped": True,
			"status": "Synced",
			"tally_guid": log.tally_guid,
			"message": _("Already synced to Tally."),
		}

	if log.reference_doctype == "Payment Entry":
		return _sync_payment_entry(log.reference_name, trigger="manual")

	if log.reference_doctype in PARTY_DOCTYPES:
		return _sync_party_ledger(log.reference_doctype, log.reference_name, trigger="manual")

	frappe.throw(
		_("Retry is only implemented for Payment Entry, Customer, and Supplier (got {0}).").format(
			log.reference_doctype
		)
	)


def _require_settings_write():
	settings = get_settings()
	if not settings:
		frappe.throw(_("Tally Settings not found."))
	settings.check_permission("write")
	return settings


@frappe.whitelist()
def discover_masters():
	_require_settings_write()
	from tally_connector.tally_connector.sync.discovery import run_discovery

	return run_discovery()


@frappe.whitelist()
def auto_match_ledgers():
	_require_settings_write()
	from tally_connector.tally_connector.sync.mapping import run_auto_match

	return run_auto_match()


@frappe.whitelist()
def download_mapping_csv():
	_require_settings_write()
	from tally_connector.tally_connector.sync.mapping_csv import export_mapping_csv

	return export_mapping_csv()


@frappe.whitelist()
def import_mapping_csv(content: str):
	_require_settings_write()
	from tally_connector.tally_connector.sync.mapping_csv import import_mapping_csv as _import

	return _import(content)
