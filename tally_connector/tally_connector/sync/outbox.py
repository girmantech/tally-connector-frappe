# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import now_datetime

from tally_connector.tally_connector.sync.errors import (
	MAX_ATTEMPTS,
	classify_failure,
	next_retry_datetime,
	should_give_up,
)
from tally_connector.tally_connector.tally_client import (
	ERROR_AUTH,
	ERROR_PERMANENT,
	ERROR_TRANSIENT,
	TallyClient,
	TallyResponse,
)

DIRECTION_ERP_TO_TALLY = "ERPNext to Tally"


class MappingError(frappe.ValidationError):
	pass


def get_settings():
	if not frappe.db.exists("DocType", "Tally Settings"):
		return None
	return frappe.get_single("Tally Settings")


def is_connector_enabled(settings=None) -> bool:
	settings = settings or get_settings()
	return bool(settings and settings.enabled)


def already_synced(reference_doctype: str, reference_name: str) -> str:
	"""Return existing GUID if this document is already Synced. Empty string otherwise."""
	if not frappe.get_meta(reference_doctype).has_field("tally_sync_status"):
		return ""
	values = frappe.db.get_value(
		reference_doctype,
		reference_name,
		["tally_sync_status", "tally_guid"],
		as_dict=True,
	)
	if values and values.tally_sync_status == "Synced" and values.tally_guid:
		return values.tally_guid

	guid = frappe.db.get_value(
		"Tally Sync Log",
		{
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"direction": DIRECTION_ERP_TO_TALLY,
			"status": "Synced",
		},
		"tally_guid",
	)
	return guid or ""


def get_or_create_log(
	*,
	reference_doctype: str,
	reference_name: str,
	payload: dict,
	request_xml: str,
) -> str:
	remote_id = (payload or {}).get("remote_id") or ""
	existing = frappe.db.get_value(
		"Tally Sync Log",
		{
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"direction": DIRECTION_ERP_TO_TALLY,
		},
		"name",
	)
	if existing:
		log = frappe.get_doc("Tally Sync Log", existing)
		log.payload = frappe.as_json(payload, indent=2)
		log.request_xml = request_xml
		if remote_id:
			log.remote_id = remote_id
		if log.status != "Synced":
			log.status = "Pending"
			log.error_message = ""
			log.response_xml = ""
			log.next_retry_on = None
		log.save(ignore_permissions=True)
		return log.name

	log = frappe.get_doc(
		{
			"doctype": "Tally Sync Log",
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"direction": DIRECTION_ERP_TO_TALLY,
			"status": "Pending",
			"remote_id": remote_id,
			"attempts": 0,
			"payload": frappe.as_json(payload, indent=2),
			"request_xml": request_xml,
		}
	)
	log.insert(ignore_permissions=True)
	return log.name


def set_source_fields(doctype: str, name: str, status: str, guid: str = "", error: str = ""):
	meta = frappe.get_meta(doctype)
	values = {}
	if meta.has_field("tally_sync_status"):
		values["tally_sync_status"] = status
	if meta.has_field("tally_guid"):
		values["tally_guid"] = guid or ""
	if meta.has_field("tally_last_error"):
		values["tally_last_error"] = (error or "")[:1000]
	if values:
		frappe.db.set_value(doctype, name, values, update_modified=False)


def mark_synced(log_name: str, guid: str, response_xml: str = ""):
	guid = (guid or "").strip()
	if not guid:
		frappe.throw(_("Cannot mark Synced without a real Tally voucher id (LASTVCHID)."))
	log = frappe.get_doc("Tally Sync Log", log_name)
	log.status = "Synced"
	log.tally_guid = guid
	log.error_message = ""
	log.response_xml = response_xml
	log.synced_on = now_datetime()
	log.next_retry_on = None
	log.save(ignore_permissions=True)
	set_source_fields(log.reference_doctype, log.reference_name, "Synced", guid=guid)
	frappe.db.set_single_value("Tally Settings", "last_successful_push_on", now_datetime(), update_modified=False)
	frappe.db.commit()


def mark_failed(log_name: str, error: str, response_xml: str = "", *, notify: bool = False):
	log = frappe.get_doc("Tally Sync Log", log_name)
	log.status = "Failed"
	log.error_message = (error or "Tally sync failed")[:1000]
	log.response_xml = response_xml
	log.next_retry_on = None
	log.save(ignore_permissions=True)
	set_source_fields(
		log.reference_doctype,
		log.reference_name,
		"Failed",
		guid=log.tally_guid,
		error=log.error_message,
	)
	frappe.db.commit()
	if notify:
		from tally_connector.tally_connector.sync.notify import notify_sync_failure

		notify_sync_failure(log_name, log.error_message)


def mark_pending_retry(log_name: str, error: str, response_xml: str = "", attempts: int = 0):
	log = frappe.get_doc("Tally Sync Log", log_name)
	log.status = "Pending"
	log.error_message = (error or "Transient Tally sync failure")[:1000]
	log.response_xml = response_xml
	log.attempts = attempts
	log.next_retry_on = next_retry_datetime(attempts)
	log.save(ignore_permissions=True)
	set_source_fields(
		log.reference_doctype,
		log.reference_name,
		"Pending",
		guid=log.tally_guid,
		error=log.error_message,
	)
	frappe.db.commit()


def enqueue_process_sync_log(log_name: str):
	"""Queue background push; does not block Desk submit on tunnel RTT."""
	kwargs = {
		"log_name": log_name,
		"queue": "short",
		"enqueue_after_commit": True,
	}
	try:
		frappe.enqueue(
			"tally_connector.tally_connector.sync.outbox.process_sync_log",
			job_id=f"tally_sync:{log_name}",
			deduplicate=True,
			**kwargs,
		)
	except TypeError:
		# Older Frappe without job_id/deduplicate
		frappe.enqueue(
			"tally_connector.tally_connector.sync.outbox.process_sync_log",
			**kwargs,
		)


def _push_lock_key(company: str) -> str:
	return f"tally_push:{frappe.local.site}:{company or '_'}"


def _acquire_push_lock(company: str, timeout: int = 180):
	"""Return a held lock object, or None if busy. Serialises Tally writes per company."""
	key = _push_lock_key(company)
	try:
		lock = frappe.cache().lock(key, timeout=timeout)
		if lock.acquire(blocking=False):
			return lock
	except Exception:
		# Fallback: simple NX flag if redis Lock API unavailable
		cache = frappe.cache()
		flag_key = f"lock:{key}"
		if cache.get_value(flag_key):
			return None

		class _SimpleLock:
			def release(self_inner):
				cache.delete_value(flag_key)

		cache.set_value(flag_key, 1, expires_in_sec=timeout)
		return _SimpleLock()
	return None


def process_sync_log(log_name: str) -> TallyResponse:
	"""Background worker: POST Sync Log XML to Tally (LAN or tunnel)."""
	settings = get_settings()
	if not settings or not settings.enabled:
		result = TallyResponse(ok=False, raw="", error=_("Tally Connector is not enabled"), error_kind=ERROR_PERMANENT)
		mark_failed(log_name, result.error, notify=False)
		return result

	log = frappe.get_doc("Tally Sync Log", log_name)
	if log.status == "Synced" and log.tally_guid:
		return TallyResponse(ok=True, raw="", guid=log.tally_guid)

	if not log.request_xml:
		result = TallyResponse(ok=False, raw="", error=_("Sync Log has no request XML"), error_kind=ERROR_PERMANENT)
		mark_failed(log_name, result.error, notify=True)
		return result

	company = settings.tally_company or ""
	lock = _acquire_push_lock(company)
	if lock is None:
		# Another push in flight — leave Pending; scheduler will retry soon
		log.db_set("next_retry_on", next_retry_datetime(max(int(log.attempts or 0), 1)), update_modified=False)
		frappe.db.commit()
		return TallyResponse(
			ok=False,
			raw="",
			error=_("Another Tally push is in progress; will retry."),
			error_kind=ERROR_TRANSIENT,
		)

	try:
		attempts = int(log.attempts or 0) + 1
		log.status = "In Progress"
		log.attempts = attempts
		log.last_attempt_on = now_datetime()
		log.error_message = ""
		log.save(ignore_permissions=True)
		frappe.db.commit()

		client = TallyClient.from_settings(settings)
		result = client.post_xml(log.request_xml)

		if result.ok and result.guid:
			mark_synced(log_name, result.guid, response_xml=result.raw)
			return result

		if result.ok and not result.guid:
			result.ok = False
			result.error = _("Tally accepted the voucher but did not return LASTVCHID.")
			result.error_kind = ERROR_PERMANENT

		kind = classify_failure(result)
		error = result.error or _("Tally rejected the voucher")

		if kind == ERROR_TRANSIENT and not should_give_up(attempts):
			mark_pending_retry(log_name, error, response_xml=result.raw, attempts=attempts)
			return result

		if kind == ERROR_TRANSIENT and should_give_up(attempts):
			error = _("{0} (gave up after {1} attempts)").format(error, MAX_ATTEMPTS)

		notify = kind in {ERROR_AUTH, ERROR_PERMANENT} or should_give_up(attempts)
		if kind == ERROR_AUTH:
			error = error or _("Tunnel auth / URL rejected the request. Check Tally Settings.")
		mark_failed(log_name, error, response_xml=result.raw, notify=notify)
		return result
	finally:
		try:
			lock.release()
		except Exception:
			pass


def process_direct_push(log_name: str) -> TallyResponse:
	"""Alias kept for older call sites / agent docs."""
	return process_sync_log(log_name)


def flag_cancelled_payment_entry(pe_name: str):
	"""v1: no reverse voucher — flag PE / Sync Log that ERPNext cancelled a Synced entry."""
	guid = already_synced("Payment Entry", pe_name)
	if not guid:
		return
	msg = _("Payment Entry cancelled in ERPNext. Reverse voucher was not posted to Tally (v1).")
	set_source_fields("Payment Entry", pe_name, "Synced", guid=guid, error=msg)
	log_name = frappe.db.get_value(
		"Tally Sync Log",
		{
			"reference_doctype": "Payment Entry",
			"reference_name": pe_name,
			"direction": DIRECTION_ERP_TO_TALLY,
			"status": "Synced",
		},
		"name",
	)
	if log_name:
		frappe.db.set_value(
			"Tally Sync Log",
			log_name,
			{"error_message": msg[:1000]},
			update_modified=False,
		)
