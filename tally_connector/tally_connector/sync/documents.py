# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
The document engine: one lifecycle for every ERPNext document that becomes a Tally voucher.

Submit -> queue a voucher push. Cancel -> cancel it in Tally, or abandon a push that never got
there. Amend -> clear the identity the amendment copied from the cancelled original.
Each document supplies only what differs, as a DocumentAdapter:

    def build(self, doc, settings) -> Built:   # what the voucher says, or raise MappingError

and registers it in ADAPTERS. A new voucher type adds an adapter, and its hooks can point straight
at on_insert / on_submit / on_cancel below.

The registry is keyed by DocType, not by rule document as first sketched: one Payment
Entry DocType has two rule documents (Pay and Receive), so the adapter picks the rule from the doc.
"""

from __future__ import annotations

from dataclasses import dataclass

import frappe
from frappe import _

from tally_connector.tally_connector.sync import routing
from tally_connector.tally_connector.sync.outbox import (
	DIRECTION_ERP_TO_TALLY,
	MappingError,
	abandon_pending_push,
	already_synced,
	enqueue_process_sync_log,
	find_log,
	get_or_create_log,
	get_settings,
	is_connector_enabled,
	is_rule_enabled,
	mark_failed,
	queue_cancel_push,
	set_source_fields,
	set_waiting_on,
	strip_copied_tally_identity,
	voucher_remote_id,
)
from tally_connector.tally_connector.voucher_model import TallyVoucher, VoucherCancel
from tally_connector.tally_connector.voucher_renderer import render_cancel, render_import

# DocType -> adapter class, by dotted path: the adapter modules import this one.
ADAPTERS = {
	"Purchase Invoice": "tally_connector.tally_connector.sync.purchase_invoice.PurchaseInvoiceAdapter",
	"Payment Entry": "tally_connector.tally_connector.sync.payment_entry.PaymentEntryAdapter",
	"Sales Invoice": "tally_connector.tally_connector.sync.sales_invoice.SalesInvoiceAdapter",
}

_JOB_PATH = "tally_connector.tally_connector.sync.documents"
_loaded: dict[str, "DocumentAdapter"] = {}


@dataclass
class Built:
	"""What an adapter produces. ``payload`` is the persisted record on the Sync Log."""

	payload: dict
	voucher: TallyVoucher


class DocumentAdapter:
	"""What differs between documents. The defaults are the quiet, background behaviour."""

	doctype = ""
	voucher_type_name = ""
	# The key naming this document in a Sync Log payload, e.g. "purchase_invoice".
	payload_key = ""
	# True: submit and cancel hooks only queue a job, so a hook's commit-happy sync path never
	# runs inside the submit transaction. False: they do the work inline and show its messages.
	run_in_background = True
	# Triggers on which the user sees "queued" alerts.
	alert_triggers = frozenset({"manual"})
	# Whether queuing a cancel tells the user (and returns the message).
	alert_on_cancel = False

	def rule_document(self, doc) -> str:
		return self.doctype

	def standard_voucher_type(self, doc) -> str:
		"""Tally's own type for this document, used when the rule names none."""
		return self.voucher_type_name

	def voucher_type(self, settings, doc) -> str:
		"""The voucher type to post with: the Sync Rule's Tally Voucher Type, else the standard name (B3)."""
		document = self.rule_document(doc)
		for row in settings.get("sync_rules") or []:
			if row.document == document and row.direction == DIRECTION_ERP_TO_TALLY:
				return (row.get("tally_voucher_type") or "").strip() or self.standard_voucher_type(doc)
		return self.standard_voucher_type(doc)

	def rule_row(self, settings, doc):
		"""This document's ERPNext to Tally Sync Rule row, or None."""
		document = self.rule_document(doc)
		for row in settings.get("sync_rules") or []:
			if row.document == document and row.direction == DIRECTION_ERP_TO_TALLY:
				return row
		return None

	def supports(self, doc) -> bool:
		"""False: this document is none of the connector's business (nothing is logged)."""
		return True

	def before_sync(self, doc) -> None:
		"""Runs first in every sync, before the connector is even known to be on."""

	def not_ready(self, doc, manual: bool) -> dict | None:
		"""A result that ends the sync early (or a throw). None: carry on."""
		return None

	def build(self, doc, settings) -> Built:
		raise NotImplementedError

	def on_mapping_failed(self, doc, error: str) -> None:
		"""A setup gap on an automatic sync; a manual one has already been thrown to the user."""

	def waiting_message(self, doc) -> str:
		return _("Waiting for a linked master to sync to Tally first.")


# A Sync Rule's Voucher Number and Reference No. choices. Blank keeps what the adapter sends.
NUMBER_BY_TALLY = "Tally numbers it"
FROM_DOCUMENT_NAME = "ERPNext document name"
FROM_SUPPLIER_BILL = "Supplier bill number"
NO_REFERENCE = "None"


def apply_numbering(payload: dict, rule, *, name: str, posting_date, bill_no: str = "", bill_date=None) -> dict:
	"""
	The payload with the Sync Rule's voucher number and reference applied. A blank choice leaves the payload
	exactly as the adapter built it. A supplier bill number the document lacks falls back to its name for the
	voucher number (a Manual type needs one) and to no reference.
	"""
	number = ((rule.get("voucher_number") if rule else "") or "").strip()
	reference = ((rule.get("reference") if rule else "") or "").strip()
	bill_no = (bill_no or "").strip()
	payload = dict(payload)
	if number == NUMBER_BY_TALLY:
		payload.pop("voucher_number", None)
	elif number == FROM_DOCUMENT_NAME:
		payload["voucher_number"] = name
	elif number == FROM_SUPPLIER_BILL:
		payload["voucher_number"] = bill_no or name
	if reference == NO_REFERENCE:
		payload.update(reference="", reference_date="")
	elif reference == FROM_DOCUMENT_NAME:
		payload.update(reference=name, reference_date=str(posting_date or ""))
	elif reference == FROM_SUPPLIER_BILL:
		payload.update(reference=bill_no, reference_date=str(bill_date or "") if bill_no else "")
	return payload


def adapter_for(doctype: str) -> DocumentAdapter:
	if doctype not in _loaded:
		path = ADAPTERS.get(doctype)
		if not path:
			raise KeyError(f"No Tally document adapter registered for {doctype}")
		_loaded[doctype] = frappe.get_attr(path)()
	return _loaded[doctype]


def _skip_hook() -> bool:
	return bool(frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch)


def _hook_applies(adapter: DocumentAdapter, doc) -> bool:
	if _skip_hook():
		return False
	return bool(
		is_rule_enabled(adapter.rule_document(doc), DIRECTION_ERP_TO_TALLY) and adapter.supports(doc)
	)


def on_insert(doc, method=None):
	"""Amend copies the Tally identity onto the new document; strip it so submit posts a new voucher."""
	if _skip_hook():
		return
	try:
		strip_copied_tally_identity(doc)
	except Exception:
		frappe.log_error(title=f"Tally Connector: {doc.doctype} insert identity strip failed")


def on_submit(doc, method=None):
	adapter = adapter_for(doc.doctype)
	if not _hook_applies(adapter, doc):
		return
	if adapter.run_in_background:
		set_source_fields(doc.doctype, doc.name, "Pending")
		_enqueue_job("run_sync_job", doc)
		return
	try:
		sync_document(doc.doctype, doc.name, trigger="submit")
	except Exception:
		frappe.log_error(title=f"Tally Connector: {doc.doctype} submit failed")


def on_cancel(doc, method=None):
	adapter = adapter_for(doc.doctype)
	if not _hook_applies(adapter, doc):
		return
	if adapter.run_in_background:
		_enqueue_job("run_cancel_job", doc)
		return
	try:
		cancel_document(doc.doctype, doc.name)
	except Exception:
		frappe.log_error(title=f"Tally Connector: {doc.doctype} cancel failed")


def _enqueue_job(job: str, doc) -> None:
	frappe.enqueue(
		f"{_JOB_PATH}.{job}",
		queue="short",
		enqueue_after_commit=True,
		doctype=doc.doctype,
		name=doc.name,
	)


def run_sync_job(doctype: str, name: str):
	try:
		sync_document(doctype, name, trigger="submit")
	except Exception:
		frappe.log_error(title=f"Tally Connector: {doctype} {name} sync failed")


def run_cancel_job(doctype: str, name: str):
	try:
		cancel_document(doctype, name)
	except Exception:
		frappe.log_error(title=f"Tally Connector: {doctype} {name} cancel failed")


def sync_document(doctype: str, name: str, trigger: str = "manual") -> dict:
	"""Create or re-arm this document's Sync Log and queue the push."""
	with routing.for_document(doctype, name):
		return _sync_document(doctype, name, trigger)


def _sync_document(doctype: str, name: str, trigger: str) -> dict:
	adapter = adapter_for(doctype)
	manual = trigger == "manual"
	doc = frappe.get_doc(doctype, name)
	adapter.before_sync(doc)
	settings = get_settings()

	if not is_connector_enabled(settings):
		if manual:
			frappe.throw(_("Enable Tally Connector in Tally Settings first."))
		return {"ok": False, "skipped": True, "error": "Connector disabled"}

	early = adapter.not_ready(doc, manual)
	if early is not None:
		return early

	guid = already_synced(doctype, name)
	if guid:
		return {
			"ok": True,
			"skipped": True,
			"status": "Synced",
			"tally_guid": guid,
			"message": _("Already synced to Tally. Duplicate voucher was not created."),
		}

	try:
		built = adapter.build(doc, settings)
		request_xml = render_import(built.voucher, built.payload["company"])
	except MappingError as exc:
		error = str(exc)
		log_name = get_or_create_log(
			reference_doctype=doctype,
			reference_name=name,
			payload={adapter.payload_key: name, "error": error},
			request_xml="",
		)
		mark_failed(log_name, error, notify=True)
		if manual:
			frappe.throw(error)
		adapter.on_mapping_failed(doc, error)
		return {"ok": False, "status": "Failed", "error": error, "log_name": log_name}

	payload = built.payload
	log_name = get_or_create_log(
		reference_doctype=doctype,
		reference_name=name,
		payload=payload,
		request_xml=request_xml,
	)
	set_source_fields(doctype, name, "Pending")
	frappe.db.commit()  # nosemgrep: frappe-manual-commit

	def alert(text):
		if trigger in adapter.alert_triggers:
			frappe.msgprint(text, indicator="blue", alert=True)

	waiting_on = payload.get("waiting_on_sync_log") or ""
	if waiting_on:
		msg = adapter.waiting_message(doc)
		set_waiting_on(log_name, waiting_on, message=msg)
		alert(msg)
		return {
			"ok": True,
			"status": "Pending",
			"log_name": log_name,
			"message": msg,
			"waiting_on_sync_log": waiting_on,
		}

	# process_sync_log waits on any master in depends_on_logs before touching Tally.
	enqueue_process_sync_log(log_name, force=manual)
	depends_on = payload.get("depends_on_logs") or []
	if depends_on:
		msg = _("Queued. Waiting for {0} master(s) to sync to Tally first.").format(len(depends_on))
	else:
		msg = _("Queued for Tally sync. Sync Log {0} is Pending.").format(log_name)
	alert(msg)
	return {"ok": True, "status": "Pending", "log_name": log_name, "message": msg, "queued": True}


def cancel_document(doctype: str, name: str, trigger: str = "cancel") -> dict:
	"""
	Reflect an ERPNext cancellation in Tally.

	Two distinct situations, and conflating them is how books diverge:

	* Already in Tally -> queue an explicit cancel so the voucher is voided there too.
	* Queued but never delivered -> abandon the push. Otherwise the create still fires and
	  Tally ends up with a voucher for a document ERPNext no longer has.
	"""
	with routing.for_document(doctype, name):
		return _cancel_document(doctype, name, trigger)


def _cancel_document(doctype: str, name: str, trigger: str) -> dict:
	adapter = adapter_for(doctype)
	settings = get_settings()
	if not is_connector_enabled(settings):
		return {"ok": False, "skipped": True, "error": "Connector disabled"}

	guid = already_synced(doctype, name)
	if not guid:
		log_name = abandon_pending_push(doctype, name)
		return {"ok": True, "abandoned": bool(log_name), "log_name": log_name}

	remote_id = voucher_remote_id(doctype, name, settings.tally_company)
	cancel_xml = render_cancel(
		VoucherCancel(guid, _posted_voucher_type(adapter, doctype, name), remote_id), settings.tally_company
	)
	payload = {
		"operation": "cancel",
		adapter.payload_key: name,
		"company": settings.tally_company,
		"remote_id": remote_id,
		"tally_guid": guid,
		"master_id": guid,
	}
	log_name = queue_cancel_push(
		reference_doctype=doctype,
		reference_name=name,
		cancel_xml=cancel_xml,
		payload=payload,
	)
	if not log_name:
		return {"ok": False, "error": "No Sync Log found to cancel against"}

	set_source_fields(doctype, name, "Pending", guid=guid)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
	enqueue_process_sync_log(log_name, force=trigger == "manual", job_suffix="cancel")

	result = {"ok": True, "status": "Pending", "log_name": log_name}
	if adapter.alert_on_cancel:
		result["message"] = _("Queued Tally cancellation. Open Sync Log {0} (same row as the original push).").format(
			log_name
		)
		if trigger in {"manual", "cancel"}:
			frappe.msgprint(result["message"], indicator="blue", alert=True)
	return result


def _posted_voucher_type(adapter: DocumentAdapter, doctype: str, name: str) -> str:
	"""
	The type this voucher was posted with, from its Sync Log, not the rule as it stands now: the
	rule may have changed since. A row from before B3 has none, and was posted with the standard name.
	"""
	stored = frappe.db.get_value("Tally Sync Log", find_log(doctype, name), "payload")
	payload = frappe.parse_json(stored or "{}") or {}
	return payload.get("voucher_type") or adapter.voucher_type_name
