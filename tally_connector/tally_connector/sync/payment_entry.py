# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import flt

from tally_connector.tally_connector.sync import documents
from tally_connector.tally_connector.sync.outbox import (
	MappingError,
	already_synced,
	narration_with_remote_id,
	payment_rule_document,
	strip_copied_tally_identity,
	voucher_remote_id,
)
from tally_connector.tally_connector.xml_builder import payment_voucher

DOCTYPE = "Payment Entry"


class PaymentEntryAdapter(documents.DocumentAdapter):
	"""Works inline and tells the user. Dormant where payments are made in Tally."""

	doctype = DOCTYPE
	voucher_type_name = "Payment"
	payload_key = "payment_entry"
	run_in_background = False
	alert_triggers = frozenset({"manual", "submit"})
	alert_on_cancel = True

	def rule_document(self, doc) -> str:
		return payment_rule_document(doc.payment_type)

	def before_sync(self, doc) -> None:
		if doc.get("amended_from"):
			strip_copied_tally_identity(doc)

	def build(self, doc, settings) -> documents.Built:
		payload = build_payment_payload(doc, settings)
		payload = {**payload, "voucher_type": self.voucher_type(settings, doc)}
		voucher = payment_voucher(
			date=payload["date"],
			party_ledger=payload["party_ledger"],
			cash_ledger=payload["cash_ledger"],
			amount=payload["amount"],
			narration=payload["narration"],
			remote_id=payload["remote_id"],
			voucher_type=payload["voucher_type"],
		)
		return documents.Built(payload, voucher)

	def on_mapping_failed(self, doc, error: str) -> None:
		frappe.msgprint(
			_("Payment Entry submitted, but Tally mapping failed: {0}").format(error),
			indicator="orange",
			alert=True,
		)

	def waiting_message(self, doc) -> str:
		return _(
			"Payment Entry queued. Waiting for {0} {1} to sync to Tally first -- "
			"will push automatically once that completes."
		).format(doc.party_type, doc.party)


# hooks.py points here; kept as names so hooks.py stays untouched.
on_insert = documents.on_insert
on_submit = documents.on_submit
on_cancel = documents.on_cancel


def _has_inbound_origin(name: str) -> bool:
	"""True if this Payment Entry was created by the Tally-to-ERPNext payment import."""
	return bool(
		frappe.db.exists(
			"Tally Sync Log",
			{"direction": "Tally to ERPNext", "reference_doctype": "Payment Entry", "reference_name": name},
		)
	)


def sync_payment_entry(name: str, trigger: str = "manual") -> dict:
	"""Create/reuse outbox row and enqueue Direct Push (LAN or tunnel)."""
	return documents.sync_document(DOCTYPE, name, trigger=trigger)


def cancel_payment_entry(name: str, trigger: str = "cancel") -> dict:
	return documents.cancel_document(DOCTYPE, name, trigger=trigger)


def build_payment_payload(pe, settings) -> dict:
	if pe.docstatus != 1:
		raise MappingError(_("Submit the Payment Entry before syncing to Tally."))
	if _has_inbound_origin(pe.name):
		raise MappingError(
			_(
				"This Payment Entry was created from a Tally payment voucher. Pushing it back "
				"to Tally would create a duplicate voucher there."
			)
		)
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
	remote_id = voucher_remote_id("Payment Entry", pe.name, settings.tally_company)
	narration = pe.remarks or f"ERPNext Payment Entry {pe.name}"
	if pe.name not in narration:
		narration = f"{pe.name}: {narration}"
	narration = narration_with_remote_id(narration, remote_id)

	return {
		"company": settings.tally_company,
		"party_ledger": party_ledger,
		"cash_ledger": cash_ledger,
		"amount": amount,
		"date": str(pe.posting_date),
		"narration": narration,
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
	Step B4 (per-company routing); until then a site can serve exactly one ERPNext company.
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
