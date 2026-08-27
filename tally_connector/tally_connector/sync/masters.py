# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Sync Customer / Supplier as Tally party ledgers via the Sync Log outbox."""

from __future__ import annotations

import frappe
from frappe import _

from tally_connector.tally_connector.sync.outbox import (
	MappingError,
	already_synced,
	enqueue_process_sync_log,
	get_or_create_log,
	get_settings,
	is_connector_enabled,
	mark_failed,
	set_source_fields,
)
from tally_connector.tally_connector.xml_builder import build_ledger_create_xml, make_ledger_remote_id

PARTY_DOCTYPES = ("Customer", "Supplier")


def on_insert(doc, method=None):
	"""Queue ledger create when a new Customer/Supplier is saved and connector is on."""
	if frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch:
		return
	if doc.doctype not in PARTY_DOCTYPES:
		return
	try:
		sync_party_ledger(doc.doctype, doc.name, trigger="insert")
	except Exception:
		frappe.log_error(title=f"Tally Connector: {doc.doctype} insert sync failed")


def sync_party_ledger(doctype: str, name: str, trigger: str = "manual") -> dict:
	"""Create/reuse Sync Log for a party ledger and enqueue Direct Push."""
	if doctype not in PARTY_DOCTYPES:
		frappe.throw(_("Only Customer and Supplier master sync is supported."))

	doc = frappe.get_doc(doctype, name)
	settings = get_settings()

	if not is_connector_enabled(settings):
		if trigger == "manual":
			frappe.throw(_("Enable Tally Connector in Tally Settings first."))
		return {"ok": False, "skipped": True, "error": "Connector disabled"}

	guid = already_synced(doctype, name)
	if guid:
		return {
			"ok": True,
			"skipped": True,
			"status": "Synced",
			"tally_guid": guid,
			"message": _("Already synced to Tally. Duplicate ledger was not created."),
		}

	try:
		payload = build_party_payload(doc, settings)
		request_xml = build_ledger_create_xml(
			company=payload["company"],
			ledger_name=payload["ledger_name"],
			parent=payload["parent"],
			remote_id=payload["remote_id"],
		)
	except MappingError as exc:
		error = str(exc)
		log_name = get_or_create_log(
			reference_doctype=doctype,
			reference_name=name,
			payload={"error": error, doctype.lower(): name},
			request_xml="",
		)
		mark_failed(log_name, error, notify=trigger == "manual")
		if trigger == "manual":
			frappe.throw(error)
		return {"ok": False, "status": "Failed", "error": error, "log_name": log_name}

	log_name = get_or_create_log(
		reference_doctype=doctype,
		reference_name=name,
		payload=payload,
		request_xml=request_xml,
	)
	set_source_fields(doctype, name, "Pending")
	frappe.db.commit()

	enqueue_process_sync_log(log_name, force=trigger == "manual")
	msg = _("Queued {0} ledger for Tally sync. Sync Log {1} is Pending.").format(doctype, log_name)
	if trigger in {"manual", "insert"}:
		frappe.msgprint(msg, indicator="blue", alert=True)

	return {
		"ok": True,
		"status": "Pending",
		"log_name": log_name,
		"message": msg,
		"queued": True,
	}


def build_party_payload(doc, settings) -> dict:
	if not settings.tally_company:
		raise MappingError(_("Set Tally Company Name in Tally Settings."))

	doctype = doc.doctype
	if doctype == "Supplier":
		parent = (settings.tally_supplier_parent or "").strip() or "Sundry Creditors"
		display = (doc.get("supplier_name") or doc.name or "").strip()
	elif doctype == "Customer":
		parent = (settings.tally_customer_parent or "").strip() or "Sundry Debtors"
		display = (doc.get("customer_name") or doc.name or "").strip()
	else:
		raise MappingError(_("Unsupported party DocType: {0}").format(doctype))

	ledger_name = (doc.get("tally_ledger_name") or "").strip() or display
	if not ledger_name:
		raise MappingError(_("Ledger name is required to sync {0} to Tally.").format(doctype))

	remote_id = make_ledger_remote_id(settings.tally_company, doctype, doc.name)

	return {
		"company": settings.tally_company,
		"doctype": doctype,
		"name": doc.name,
		"ledger_name": ledger_name,
		"parent": parent,
		"remote_id": remote_id,
	}
