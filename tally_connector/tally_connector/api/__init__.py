# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Desk APIs."""

import frappe
from frappe import _

from tally_connector.tally_connector.sync import routing
from tally_connector.tally_connector.sync.masters import sync_party_ledger as _sync_party_ledger
from tally_connector.tally_connector.sync.outbox import get_settings, tally_ref
from tally_connector.tally_connector.sync.payment_entry import sync_payment_entry as _sync_payment_entry
from tally_connector.tally_connector.sync.purchase_invoice import (
	sync_purchase_invoice as _sync_purchase_invoice,
)
from tally_connector.tally_connector.sync.sales_invoice import sync_sales_invoice as _sync_sales_invoice
from tally_connector.tally_connector.sync.stock_masters import (
	sync_item as _sync_item,
)
from tally_connector.tally_connector.sync.stock_masters import (
	sync_item_group as _sync_item_group,
)
from tally_connector.tally_connector.sync.stock_masters import (
	sync_uom as _sync_uom,
)
from tally_connector.tally_connector.tally_client import TallyClient, validate_gateway_url

PARTY_DOCTYPES = ("Customer", "Supplier")


@frappe.whitelist()
def test_connection(tally_base_url: str | None = None, tally_company: str | None = None):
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
		if settings.tally_company:
			# Scoped probe: this confirms the company is loaded and reachable, not that
			# it's the one focused in the Tally UI -- "Open company" would wrongly imply
			# the latter (another company can be focused and this still succeeds).
			message = _("Connected to Tally at {0}. '{1}' is loaded and reachable.").format(
				client.endpoint, company
			)
		else:
			# No company configured yet: unscoped probe genuinely reports whichever
			# company Tally's UI currently has open.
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
def sync_purchase_invoice(name: str):
	pi = frappe.get_doc("Purchase Invoice", name)
	pi.check_permission("write")
	return _sync_purchase_invoice(name, trigger="manual")


@frappe.whitelist()
def sync_sales_invoice(name: str):
	si = frappe.get_doc("Sales Invoice", name)
	si.check_permission("write")
	return _sync_sales_invoice(name, trigger="manual")


@frappe.whitelist()
def sync_party(doctype: str, name: str):
	"""Queue Customer or Supplier ledger create to Tally."""
	if doctype not in PARTY_DOCTYPES:
		frappe.throw(_("Only Customer and Supplier can be synced as party ledgers."))
	doc = frappe.get_doc(doctype, name)
	doc.check_permission("write")
	return _sync_party_ledger(doctype, name, trigger="manual")


@frappe.whitelist()
def sync_uom(name: str):
	doc = frappe.get_doc("UOM", name)
	doc.check_permission("write")
	return _sync_uom(name, trigger="manual")


@frappe.whitelist()
def sync_item_group(name: str):
	doc = frappe.get_doc("Item Group", name)
	doc.check_permission("write")
	return _sync_item_group(name, trigger="manual")


@frappe.whitelist()
def sync_item(name: str):
	doc = frappe.get_doc("Item", name)
	doc.check_permission("write")
	return _sync_item(name, trigger="manual")


@frappe.whitelist()
def retry_sync_log(name: str):
	log = frappe.get_doc("Tally Sync Log", name)
	log.check_permission("write")
	# A retry posts the document itself, or creates a Payment Entry from Tally: the user must be allowed that too.
	if log.direction == "Tally to ERPNext":
		frappe.has_permission("Payment Entry", "create", throw=True)
	elif (
		log.reference_doctype
		and log.reference_name
		and frappe.db.exists(log.reference_doctype, log.reference_name)
	):
		frappe.get_doc(log.reference_doctype, log.reference_name).check_permission("write")
	if log.status == "Synced" and tally_ref(log):
		return {
			"ok": True,
			"skipped": True,
			"status": "Synced",
			"tally_guid": tally_ref(log),
			"message": _("Already synced to Tally."),
		}

	if log.direction == "Tally to ERPNext":
		from tally_connector.tally_connector.sync.payment_inbound import retry_inbound_log

		return retry_inbound_log(name)

	if log.reference_doctype == "Payment Entry":
		return _sync_payment_entry(log.reference_name, trigger="manual")

	if log.reference_doctype == "Purchase Invoice":
		return _sync_purchase_invoice(log.reference_name, trigger="manual")

	if log.reference_doctype == "Sales Invoice":
		return _sync_sales_invoice(log.reference_name, trigger="manual")

	if log.reference_doctype in PARTY_DOCTYPES:
		return _sync_party_ledger(log.reference_doctype, log.reference_name, trigger="manual")

	if log.reference_doctype == "UOM":
		return _sync_uom(log.reference_name, trigger="manual")

	if log.reference_doctype == "Item Group":
		return _sync_item_group(log.reference_name, trigger="manual")

	if log.reference_doctype == "Item":
		return _sync_item(log.reference_name, trigger="manual")

	frappe.throw(
		_(
			"Retry is only implemented for Payment Entry, Purchase Invoice, Sales Invoice, Customer, Supplier, UOM, Item Group, and Item (got {0})."
		).format(log.reference_doctype)
	)


def _require_settings_write():
	settings = get_settings()
	if not settings:
		frappe.throw(_("Tally Settings not found."))
	settings.check_permission("write")
	return settings


@frappe.whitelist()
def fetch_tally_companies(existing_rows: str | list | None = None, tally_base_url: str | None = None):
	"""List loaded Tally companies and merge into Tally Settings. Does not drop mapped rows."""
	_require_settings_write()
	from tally_connector.tally_connector.sync.companies import fetch_and_merge_companies

	return fetch_and_merge_companies(existing_rows=existing_rows, tally_base_url=tally_base_url)


@frappe.whitelist()
def pull_tally_payments(from_date: str | None = None):
	"""
	Import Tally Payment and Receipt vouchers now (same as the scheduled poll), for each side whose
	Sync Rule is on. from_date overrides the window start.
	"""
	_require_settings_write()
	from tally_connector.tally_connector.sync.outbox import (
		DIRECTION_TALLY_TO_ERP,
		get_settings,
		is_rule_enabled,
	)
	from tally_connector.tally_connector.sync.payment_inbound import PAY, SIDES, pull_payments

	settings = get_settings()
	sides = [
		side
		for side, config in SIDES.items()
		if is_rule_enabled(config.rule, DIRECTION_TALLY_TO_ERP, settings)
	]
	if not sides:
		# The Payment pull says which rule to add, as it always did.
		sides = [PAY]

	def pull():
		results = [pull_payments(trigger="manual", from_date=from_date or None, side=side) for side in sides]
		if len(results) == 1:
			return results[0]
		merged = {
			"ok": all(r.get("ok") for r in results),
			"message": " | ".join(r.get("message") or "" for r in results),
		}
		for key in ("created", "failed", "skipped", "out_of_window", "deleted"):
			merged[key] = sum(r.get(key) or 0 for r in results)
		return merged

	return routing.for_each(pull)


@frappe.whitelist()
def discover_masters():
	_require_settings_write()
	from tally_connector.tally_connector.sync.discovery import run_discovery

	return routing.for_each(run_discovery)


@frappe.whitelist()
def auto_match_ledgers():
	_require_settings_write()
	from tally_connector.tally_connector.sync.mapping import run_auto_match

	return routing.for_each(run_auto_match)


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
