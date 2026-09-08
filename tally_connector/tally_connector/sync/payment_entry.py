# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import flt

from tally_connector.tally_connector.sync.outbox import (
	MappingError,
	abandon_pending_push,
	already_synced,
	enqueue_process_sync_log,
	get_or_create_log,
	get_settings,
	is_connector_enabled,
	mark_failed,
	queue_cancel_push,
	set_source_fields,
	set_waiting_on,
	strip_copied_tally_identity,
)
from tally_connector.tally_connector.xml_builder import (
	build_payment_voucher_xml,
	build_voucher_cancel_xml,
	make_remote_id,
)


def on_insert(doc, method=None):
	"""Amend copies tally_guid onto the new PE; strip it so submit posts a new voucher."""
	if frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch:
		return
	try:
		strip_copied_tally_identity(doc)
	except Exception:
		frappe.log_error(title="Tally Connector: Payment Entry insert identity strip failed")


def on_submit(doc, method=None):
	if frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch:
		return
	try:
		sync_payment_entry(doc.name, trigger="submit")
	except Exception:
		frappe.log_error(title="Tally Connector: Payment Entry submit failed")


def on_cancel(doc, method=None):
	if frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch:
		return
	try:
		cancel_payment_entry(doc.name)
	except Exception:
		frappe.log_error(title="Tally Connector: Payment Entry cancel failed")


def cancel_payment_entry(name: str, trigger: str = "cancel") -> dict:
	"""
	Reflect an ERPNext cancellation in Tally.

	Two distinct situations, and conflating them is how books diverge:

	* Already in Tally -> queue an explicit cancel so the voucher is voided there too.
	  Previously this only wrote a note, so a cancelled Payment Entry stayed live in Tally
	  forever with nothing flagging the disagreement.
	* Queued but never delivered -> abandon the push. Otherwise the create still fires and
	  Tally ends up with a voucher for a document ERPNext no longer has.
	"""
	settings = get_settings()
	if not is_connector_enabled(settings):
		return {"ok": False, "skipped": True, "error": "Connector disabled"}

	guid = already_synced("Payment Entry", name)
	if not guid:
		log_name = abandon_pending_push("Payment Entry", name)
		return {"ok": True, "abandoned": bool(log_name), "log_name": log_name}

	remote_id = make_remote_id(settings.tally_company, name)
	# Cancel by MASTERID (= LASTVCHID we stored as tally_guid). That is the proven
	# shape from tally_erpnext; REMOTEID alone is unproven for cancel.
	cancel_xml = build_voucher_cancel_xml(
		company=settings.tally_company,
		master_id=guid,
		remote_id=remote_id,
	)
	payload = {
		"operation": "cancel",
		"payment_entry": name,
		"company": settings.tally_company,
		"remote_id": remote_id,
		"tally_guid": guid,
		"master_id": guid,
	}

	log_name = queue_cancel_push(
		reference_doctype="Payment Entry",
		reference_name=name,
		cancel_xml=cancel_xml,
		payload=payload,
	)
	if not log_name:
		return {"ok": False, "error": "No Sync Log found to cancel against"}

	set_source_fields("Payment Entry", name, "Pending", guid=guid)
	frappe.db.commit()
	enqueue_process_sync_log(log_name, force=trigger == "manual", job_suffix="cancel")

	msg = _("Queued Tally cancellation. Open Sync Log {0} (same row as the original push).").format(
		log_name
	)
	if trigger in {"manual", "cancel"}:
		frappe.msgprint(msg, indicator="blue", alert=True)
	return {"ok": True, "status": "Pending", "log_name": log_name, "message": msg}


def sync_payment_entry(name: str, trigger: str = "manual") -> dict:
	"""Create/reuse outbox row and enqueue Direct Push (LAN or tunnel)."""
	pe = frappe.get_doc("Payment Entry", name)
	if pe.get("amended_from"):
		strip_copied_tally_identity(pe)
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
		mark_failed(log_name, error, notify=True)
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

	waiting_on = payload.get("waiting_on_sync_log") or ""
	if waiting_on:
		msg = _(
			"Payment Entry queued. Waiting for {0} {1} to sync to Tally first -- "
			"will push automatically once that completes."
		).format(pe.party_type, pe.party)
		set_waiting_on(log_name, waiting_on, message=msg)
		if trigger in {"manual", "submit"}:
			frappe.msgprint(msg, indicator="blue", alert=True)
		return {
			"ok": True,
			"status": "Pending",
			"log_name": log_name,
			"message": msg,
			"waiting_on_sync_log": waiting_on,
		}

	enqueue_process_sync_log(log_name, force=trigger == "manual")
	msg = _("Queued for Tally sync. Sync Log {0} is Pending.").format(log_name)
	if trigger == "manual":
		frappe.msgprint(msg, indicator="blue", alert=True)
	elif trigger == "submit":
		frappe.msgprint(msg, indicator="blue", alert=True)

	return {
		"ok": True,
		"status": "Pending",
		"log_name": log_name,
		"message": msg,
		"queued": True,
	}


def build_payment_payload(pe, settings) -> dict:
	if pe.docstatus != 1:
		raise MappingError(_("Submit the Payment Entry before syncing to Tally."))
	if pe.payment_type != "Pay":
		raise MappingError(
			_("Milestone A only posts Payment vouchers. Use Payment Type = Pay (not {0}).").format(
				pe.payment_type
			)
		)
	assert_company_mapped(pe.company, settings)

	amount = flt(pe.paid_amount)
	if amount <= 0:
		raise MappingError(_("Paid Amount must be greater than zero."))

	if pe.get("deductions"):
		deduction_total = sum(flt(row.amount) for row in pe.deductions)
		if deduction_total:
			raise MappingError(_("Payment Entry deductions are not supported yet."))

	if not pe.party or not pe.party_type:
		raise MappingError(_("Party is required to map the Tally party ledger."))
	if pe.party_type not in ("Customer", "Supplier"):
		raise MappingError(
			_("Only Customer and Supplier parties are supported (got {0}).").format(pe.party_type)
		)
	if not pe.paid_from:
		raise MappingError(_("Paid From account is required to map the Tally cash/bank ledger."))

	# Account leg first: it is a cheap, local, side-effect-free check. Resolving the
	# party leg can queue a master sync (a real side effect), so it only happens once
	# we know the rest of the voucher is postable.
	cash_ledger = resolve_cash_ledger(pe, settings)
	party_ledger, waiting_on_sync_log = resolve_party_or_queue_master(pe, settings)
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
		"waiting_on_sync_log": waiting_on_sync_log or "",
	}


def assert_company_mapped(erp_company: str, settings):
	"""
	Refuse to post unless this ERPNext company is the one configured for Tally.

	Tally Settings holds a single tally_company, but nothing previously checked the
	document's own company against it -- so on a multi-company site every company's
	payments landed in whichever Tally company happened to be configured. That is
	invisible from ERPNext and expensive to unwind, so it fails closed here.

	This is the guard, not the feature. Per-company Tally Company Profile records are
	Phase 1 (roadmap 6); until then a site can serve exactly one ERPNext company.
	"""
	tally_company = (settings.tally_company or "").strip()
	if not tally_company:
		raise MappingError(_("Set Tally Company Name in Tally Settings."))

	mapped = (getattr(settings, "erpnext_company", "") or "").strip()
	if mapped and erp_company and mapped != erp_company:
		raise MappingError(
			_(
				"This document belongs to ERPNext company '{0}', but Tally Connector is "
				"configured for '{1}' (Tally company '{2}'). Syncing it would post into "
				"the wrong company's books."
			).format(erp_company, mapped, tally_company)
		)

	if not mapped and erp_company and _has_multiple_companies():
		raise MappingError(
			_(
				"This site has more than one ERPNext company. Set ERPNext Company in Tally "
				"Settings so the connector knows which one maps to Tally company '{0}'."
			).format(tally_company)
		)


def _has_multiple_companies() -> bool:
	return frappe.db.count("Company") > 1


def resolve_party_or_queue_master(pe, settings) -> tuple[str, str]:
	"""
	Resolve the party (Customer/Supplier) ledger name; queue the master if it hasn't
	synced to Tally yet, instead of failing the Payment Entry outright.

	Returns ``(ledger_name, waiting_on_sync_log)``. ``waiting_on_sync_log`` is empty
	when the master is already Synced; otherwise it names the master's Sync Log this
	Payment Entry must wait on.
	"""
	from tally_connector.tally_connector.sync.masters import (
		resolve_party_ledger_name,
		sync_party_ledger,
	)

	doctype, name = pe.party_type, pe.party
	ledger_name = resolve_party_ledger_name(doctype, name)

	if already_synced(doctype, name):
		return ledger_name, ""

	result = sync_party_ledger(doctype, name, trigger="auto")
	status = result.get("status")
	if status == "Synced":
		return ledger_name, ""
	if status == "Failed":
		# Only reachable for a local validation problem caught before any Tally call
		# (unsupported doctype, missing ledger name, connector disabled) -- a genuine
		# Tally-side rejection is only ever discovered later, inside the master's own
		# Sync Log attempt, and is handled by the wait/wake mechanism instead.
		raise MappingError(
			_("Could not queue {0} {1} for Tally sync: {2}").format(
				doctype, name, result.get("error") or _("unknown error")
			)
		)
	return ledger_name, result.get("log_name") or ""


def resolve_cash_ledger(pe, settings) -> str:
	"""Cash/Bank leg still requires an explicit, human-made mapping -- Accounts are
	out of scope for auto-sync and always hard-fail when unmapped."""
	from tally_connector.tally_connector.sync.mapping import resolve_mapped_ledgers

	tally_company = (settings.tally_company or "").strip()
	resolved = resolve_mapped_ledgers([("Account", pe.paid_from)], tally_company=tally_company)
	return resolved[("Account", pe.paid_from)]
