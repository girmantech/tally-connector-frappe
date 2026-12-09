# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Sync Customer / Supplier as Tally party ledgers.

A Customer/Supplier goes to Tally when a voucher needs it or by hand (Sync to Tally); a later
save updates the ledger the connector already handles. Before a ledger is created, the worker looks its name up in Tally: a party
ledger Tally already holds is linked, not created, and is never altered by the connector
afterwards (sync/master_links.py). That is what lets a business that imported its
Tally masters into ERPNext start syncing without duplicates.
"""

from __future__ import annotations

import frappe
from frappe import _

from tally_connector.tally_connector.sync import routing
from tally_connector.tally_connector.sync.master_links import linked_name, still_linked
from tally_connector.tally_connector.sync.outbox import (
	DIRECTION_ERP_TO_TALLY,
	MappingError,
	already_synced,
	enqueue_process_sync_log,
	find_log,
	get_or_create_log,
	get_settings,
	is_connector_enabled,
	is_rule_enabled,
	mark_failed,
	not_needed_yet,
	set_source_fields,
)
from tally_connector.tally_connector.xml_builder import (
	build_ledger_alter_xml,
	build_ledger_create_xml,
	make_ledger_remote_id,
)

PARTY_DOCTYPES = ("Customer", "Supplier")


def on_insert(doc, method=None):
	if frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch:
		return
	if doc.doctype not in PARTY_DOCTYPES:
		return
	if not is_rule_enabled(doc.doctype, DIRECTION_ERP_TO_TALLY):
		return
	try:
		sync_party_ledger(doc.doctype, doc.name, trigger="insert")
	except Exception:
		frappe.log_error(title=f"Tally Connector: {doc.doctype} insert sync failed")


def on_update(doc, method=None):
	if frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch:
		return
	if doc.doctype not in PARTY_DOCTYPES:
		return
	if not is_rule_enabled(doc.doctype, DIRECTION_ERP_TO_TALLY):
		return
	try:
		sync_party_ledger(doc.doctype, doc.name, trigger="update")
	except Exception:
		frappe.log_error(title=f"Tally Connector: {doc.doctype} update sync failed")


def on_trash(doc, method=None):
	if frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch:
		return
	if doc.doctype not in PARTY_DOCTYPES:
		return
	try:
		_inactivate_maps(doc.doctype, doc.name)
	except Exception:
		frappe.log_error(title=f"Tally Connector: {doc.doctype} trash map update failed")


def _inactivate_maps(doctype: str, name: str) -> None:
	"""Best-effort cleanup for any Tally Ledger Map row left over from the manual
	mapping tools (CSV import / Auto-Match). Not part of the auto-sync critical path."""
	if not frappe.db.exists("DocType", "Tally Ledger Map"):
		return
	rows = frappe.get_all(
		"Tally Ledger Map",
		filters={"erp_doctype": doctype, "erp_name": name, "status": ("!=", "Inactive")},
		pluck="name",
	)
	for map_name in rows:
		frappe.db.set_value("Tally Ledger Map", map_name, "status", "Inactive", update_modified=True)


@routing.per_connection
def sync_party_ledger(doctype: str, name: str, trigger: str = "manual") -> dict:
	"""Create (or, on a later change, Alter) this party's Tally ledger. Idempotent:
	safe to call repeatedly, and a no-op when nothing relevant has changed since the
	last successful push."""
	if doctype not in PARTY_DOCTYPES:
		frappe.throw(_("Only Customer and Supplier master sync is supported."))
	waiting = not_needed_yet(doctype, name, trigger)
	if waiting:
		return waiting

	doc = frappe.get_doc(doctype, name)
	settings = get_settings()

	if not is_connector_enabled(settings):
		if trigger == "manual":
			frappe.throw(_("Enable Tally Connector in Tally Settings first."))
		return {"ok": False, "skipped": True, "error": "Connector disabled"}

	existing_log_name = find_log(doctype, name)
	existing_log = frappe.get_doc("Tally Sync Log", existing_log_name) if existing_log_name else None

	try:
		payload = build_party_payload(doc, settings, existing_log=existing_log)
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

	if payload is None:
		# Diff-based skip: already Synced and nothing relevant has changed.
		return {
			"ok": True,
			"skipped": True,
			"status": "Synced",
			"tally_guid": existing_log.tally_guid if existing_log else "",
			"log_name": existing_log_name,
			"message": _("Already up to date in Tally. No changes to push."),
		}

	if payload["operation"] == "alter":
		request_xml = build_ledger_alter_xml(
			company=payload["company"],
			ledger_name=payload["ledger_name"],
			parent=payload["parent"],
			remote_id=payload["remote_id"],
			old_name=payload.get("old_name") or "",
			gstin=payload.get("gstin") or "",
			is_billwise=True,
		)
	else:
		request_xml = build_ledger_create_xml(
			company=payload["company"],
			ledger_name=payload["ledger_name"],
			parent=payload["parent"],
			remote_id=payload["remote_id"],
			is_billwise=True,
			gstin=payload.get("gstin") or "",
		)

	log_name = get_or_create_log(
		reference_doctype=doctype,
		reference_name=name,
		payload=payload,
		request_xml=request_xml,
	)
	set_source_fields(doctype, name, "Pending")
	frappe.db.commit()  # nosemgrep: frappe-manual-commit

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


def resolve_party_ledger_name(doctype: str, name: str) -> str:
	"""The Tally ledger name ERPNext intends for this party -- purely derived from
	ERPNext fields, never looked up in Tally. This is what makes master resolution
	idempotent and independent of Tally reachability."""
	doc = frappe.get_doc(doctype, name)
	settings = get_settings()
	# A party linked to a ledger Tally already held goes by Tally's own name.
	return linked_name(doctype, name) or _intended_ledger_name(
		doc, (settings.tally_company or "") if settings else ""
	)


def _parent_group(doctype: str, settings) -> str:
	if doctype == "Supplier":
		return (settings.tally_supplier_parent or "").strip() or "Sundry Creditors"
	if doctype == "Customer":
		return (settings.tally_customer_parent or "").strip() or "Sundry Debtors"
	raise MappingError(_("Unsupported party DocType: {0}").format(doctype))


def _intended_ledger_name(doc, tally_company: str = "") -> str:
	"""The party's Tally Ledger Name, else the ledger Tally Ledger Map pairs it with in this Tally company, else its own name."""
	if doc.doctype == "Supplier":
		display = (doc.get("supplier_name") or doc.name or "").strip()
	elif doc.doctype == "Customer":
		display = (doc.get("customer_name") or doc.name or "").strip()
	else:
		raise MappingError(_("Unsupported party DocType: {0}").format(doc.doctype))
	return (doc.get("tally_ledger_name") or "").strip() or _mapped_ledger_name(doc, tally_company) or display


def _mapped_ledger_name(doc, tally_company: str) -> str:
	"""A Mapped Tally Ledger Map row, as Auto-Match or a CSV import made it: payments and the balance report read the same row."""
	if not tally_company:
		return ""
	return (
		frappe.db.get_value(
			"Tally Ledger Map",
			{
				"tally_company": tally_company,
				"erp_doctype": doc.doctype,
				"erp_name": doc.name,
				"status": "Mapped",
			},
			"tally_ledger_name",
		)
		or ""
	).strip()


def _stored_payload(log) -> dict:
	if not log:
		return {}
	try:
		data = frappe.parse_json(log.payload) or {}
	except Exception:
		return {}
	return data if isinstance(data, dict) else {}


def build_party_payload(doc, settings, *, existing_log=None) -> dict | None:
	"""
	Build the intended Create/Alter payload for a party ledger.

	Returns None when this is an update to an already-Synced ledger and nothing
	relevant (name/GSTIN) has actually changed -- so an unrelated save on the
	Customer/Supplier doesn't re-push an identical Alter.
	"""
	tally_company = (settings.tally_company or "").strip()
	if not tally_company:
		raise MappingError(_("Set Tally Company Name in Tally Settings."))

	doctype = doc.doctype
	parent = _parent_group(doctype, settings)

	ledger_name = _intended_ledger_name(doc, tally_company)
	if not ledger_name:
		raise MappingError(_("Ledger name is required to sync {0} to Tally.").format(doctype))

	gstin = (doc.get("gstin") or "").strip()
	remote_id = make_ledger_remote_id(tally_company, doctype, doc.name)

	linked = still_linked(existing_log, ledger_name)
	if linked:
		return None
	if linked is False:
		existing_log = None

	# A Tally id means the ledger already exists, even if a later Alter Failed.
	# Only a never-synced (or failed Create) row should retry as Create.
	is_update = bool(existing_log and existing_log.tally_guid)
	if is_update:
		prev = _stored_payload(existing_log)
		prev_ledger_name = (prev.get("ledger_name") or "").strip()
		prev_gstin = (prev.get("gstin") or "").strip()
		if existing_log.status == "Synced" and prev_ledger_name == ledger_name and prev_gstin == gstin:
			return None
		# Tally requires PARENT on Alter. Reuse the group from the last successful
		# push so a later Settings change cannot silently reparent this ledger.
		alter_parent = (prev.get("parent") or "").strip() or parent
		if not alter_parent:
			raise MappingError(
				_("Cannot alter {0} {1} in Tally: parent group is missing.").format(doctype, doc.name)
			)
		# If the last push was a failed Alter, Tally still has old_name, not ledger_name.
		if prev.get("operation") == "alter":
			old_name = (prev.get("old_name") or "").strip() or prev_ledger_name
		else:
			old_name = prev_ledger_name
		return {
			"company": tally_company,
			"doctype": doctype,
			"name": doc.name,
			"ledger_name": ledger_name,
			"parent": alter_parent,
			"remote_id": remote_id,
			"gstin": gstin,
			"operation": "alter",
			"old_name": old_name,
		}

	return {
		"company": tally_company,
		"doctype": doctype,
		"name": doc.name,
		"ledger_name": ledger_name,
		"parent": parent,
		"remote_id": remote_id,
		"gstin": gstin,
		"operation": "create",
	}
