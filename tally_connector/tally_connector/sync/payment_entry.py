# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import flt

from tally_connector.tally_connector.sync.outbox import (
	MappingError,
	already_synced,
	get_or_create_log,
	get_settings,
	is_connector_enabled,
	mark_failed,
	process_direct_push,
	set_source_fields,
)
from tally_connector.tally_connector.xml_builder import build_payment_voucher_xml, make_remote_id


def on_submit(doc, method=None):
	if frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch:
		return
	try:
		sync_payment_entry(doc.name, trigger="submit")
	except Exception:
		frappe.log_error(title="Tally Connector: Payment Entry submit failed")


def sync_payment_entry(name: str, trigger: str = "manual") -> dict:
	"""Create/reuse outbox row and Direct-Push it when Settings say so."""
	pe = frappe.get_doc("Payment Entry", name)
	settings = get_settings()

	if not is_connector_enabled(settings):
		if trigger == "manual":
			frappe.throw(_("Enable Tally Connector in Tally Settings first."))
		return {"ok": False, "skipped": True, "error": "Connector disabled"}

	guid = already_synced("Payment Entry", pe.name)
	if guid:
		return {
			"ok": True,
			"skipped": True,
			"status": "Synced",
			"tally_guid": guid,
			"message": _("Already synced to Tally. Duplicate voucher was not created."),
		}

	try:
		payload = build_payment_payload(pe, settings)
		request_xml = build_payment_voucher_xml(
			company=payload["company"],
			date=payload["date"],
			party_ledger=payload["party_ledger"],
			cash_ledger=payload["cash_ledger"],
			amount=payload["amount"],
			narration=payload["narration"],
			remote_id=payload["remote_id"],
		)
	except MappingError as exc:
		error = str(exc)
		log_name = get_or_create_log(
			reference_doctype="Payment Entry",
			reference_name=pe.name,
			payload={"payment_entry": pe.name, "error": error},
			request_xml="",
		)
		mark_failed(log_name, error)
		if trigger == "manual":
			frappe.throw(error)
		frappe.msgprint(
			_("Payment Entry submitted, but Tally mapping failed: {0}").format(error),
			indicator="orange",
			alert=True,
		)
		return {"ok": False, "status": "Failed", "error": error, "log_name": log_name}

	log_name = get_or_create_log(
		reference_doctype="Payment Entry",
		reference_name=pe.name,
		payload=payload,
		request_xml=request_xml,
	)
	set_source_fields("Payment Entry", pe.name, "Pending")
	frappe.db.commit()

	if settings.connection_mode != "Direct Push":
		msg = _("Queued for Agent Pull. Sync Log {0} is Pending.").format(log_name)
		if trigger == "manual":
			frappe.msgprint(msg, alert=True)
		return {"ok": True, "status": "Pending", "log_name": log_name, "message": msg}

	result = process_direct_push(log_name)
	if result.ok:
		msg = _("Synced to Tally. GUID: {0}").format(result.guid)
		frappe.msgprint(msg, indicator="green", alert=True)
		return {
			"ok": True,
			"status": "Synced",
			"tally_guid": result.guid,
			"log_name": log_name,
			"message": msg,
		}

	mark_failed(log_name, result.error, response_xml=result.raw)
	msg = _("Tally sync failed: {0}").format(result.error)
	if trigger == "submit":
		frappe.msgprint(
			_("Payment Entry submitted, but Tally sync failed: {0}").format(result.error),
			indicator="orange",
			alert=True,
		)
	else:
		frappe.throw(msg)
	return {"ok": False, "status": "Failed", "error": result.error, "log_name": log_name}


def build_payment_payload(pe, settings) -> dict:
	if pe.docstatus != 1:
		raise MappingError(_("Submit the Payment Entry before syncing to Tally."))
	if pe.payment_type != "Pay":
		raise MappingError(
			_("Milestone A only posts Payment vouchers. Use Payment Type = Pay (not {0}).").format(
				pe.payment_type
			)
		)
	if not settings.tally_company:
		raise MappingError(_("Set Tally Company Name in Tally Settings."))

	amount = flt(pe.paid_amount)
	if amount <= 0:
		raise MappingError(_("Paid Amount must be greater than zero."))

	if pe.get("deductions"):
		deduction_total = sum(flt(row.amount) for row in pe.deductions)
		if deduction_total:
			raise MappingError(_("Payment Entry deductions are not supported yet."))

	if not pe.party or not pe.party_type:
		raise MappingError(_("Party is required to map the Tally party ledger."))
	if not pe.paid_from:
		raise MappingError(_("Paid From account is required to map the Tally cash/bank ledger."))

	party_ledger = resolve_ledger_name(pe.party_type, pe.party)
	cash_ledger = resolve_ledger_name("Account", pe.paid_from)
	remote_id = make_remote_id(settings.tally_company, pe.name)
	narration = pe.remarks or f"ERPNext Payment Entry {pe.name}"
	if pe.name not in narration:
		narration = f"{pe.name}: {narration}"
	if remote_id not in narration:
		narration = f"{narration} [{remote_id}]"

	return {
		"company": settings.tally_company,
		"party_ledger": party_ledger,
		"cash_ledger": cash_ledger,
		"amount": amount,
		"date": str(pe.posting_date),
		"narration": narration[:250],
		"remote_id": remote_id,
		"payment_entry": pe.name,
		"payment_type": pe.payment_type,
		"party_type": pe.party_type,
		"party": pe.party,
		"paid_from": pe.paid_from,
	}


def resolve_ledger_name(doctype: str, name: str) -> str:
	if not doctype or not name:
		raise MappingError(_("Cannot resolve Tally ledger without a {0}.").format(doctype or "document"))

	if frappe.get_meta(doctype).has_field("tally_ledger_name"):
		override = frappe.db.get_value(doctype, name, "tally_ledger_name")
		if override:
			return override.strip()

	if doctype == "Account":
		account_name = frappe.db.get_value("Account", name, "account_name")
		if account_name:
			return account_name.strip()

	return name.strip()
