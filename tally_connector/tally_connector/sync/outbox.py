# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import now_datetime

from tally_connector.tally_connector.sync import circuit
from tally_connector.tally_connector.sync.errors import (
	MAX_ATTEMPTS,
	classify_failure,
	consumes_attempt_budget,
	endpoint_retry_datetime,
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
TALLY_IDENTITY_FIELDS = ("tally_sync_status", "tally_guid", "tally_last_error")


class MappingError(frappe.ValidationError):
	pass


def _save_log(log):
	"""
	Persist a Sync Log without re-checking that the source document still exists.

	Frappe's Document._save runs _validate_links *before* before_validate, so a
	DocType hook cannot skip this. The worker has to set the flag on the instance.

	That is correct behaviour: reference_name is identity ("which document is this
	row about"), not a live foreign key. Cancel and abandon both write this row
	after the Payment Entry is no longer a valid link target.
	"""
	log.flags.ignore_links = True
	log.save(ignore_permissions=True)


def get_settings():
	if not frappe.db.exists("DocType", "Tally Settings"):
		return None
	return frappe.get_single("Tally Settings")


def is_connector_enabled(settings=None) -> bool:
	settings = settings or get_settings()
	return bool(settings and settings.enabled)


def already_synced(reference_doctype: str, reference_name: str) -> str:
	"""
	Return the Tally id if *this* document already has a Synced Sync Log.

	Do not trust tally_sync_status / tally_guid on the source document. ERPNext Amend
	copies those custom fields onto the new document (ACC-PAY-0001-1), which is a
	different voucher and must be posted separately. The Sync Log is keyed by
	reference_name, so it is the only safe identity.
	"""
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


def _payload_operation(log) -> str:
	try:
		data = frappe.parse_json(log.payload) or {}
	except Exception:
		return ""
	if not isinstance(data, dict):
		return ""
	return (data.get("operation") or "").strip().lower()


def strip_copied_tally_identity(doc) -> bool:
	"""
	Clear connector fields copied by ERPNext Amend onto a new document.

	Those fields identify the *cancelled* original's Tally voucher. Leaving them on the
	amendment makes the UI (and previously already_synced) treat the new PE as already
	posted, so no new voucher is created.
	"""
	if not getattr(doc, "amended_from", None):
		return False
	changed = False
	values = {}
	for field in TALLY_IDENTITY_FIELDS:
		if not doc.meta.has_field(field):
			continue
		if doc.get(field):
			doc.set(field, "")
			values[field] = ""
			changed = True
	if values and not doc.is_new():
		frappe.db.set_value(doc.doctype, doc.name, values, update_modified=False)
	return changed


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
		# Every caller has already decided a real push is needed (masters.py's
		# diff-based skip returns before this point when nothing changed), including
		# on a row that was previously Synced -- e.g. a legitimate Alter after a
		# ledger name change. So this always re-arms the row, even from Synced.
		log.status = "Pending"
		log.error_message = ""
		log.response_xml = ""
		log.next_retry_on = None
		log.waiting_on_sync_log = ""
		_save_log(log)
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
	log.flags.ignore_links = True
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


def _set_last_result(log, text: str = ""):
	if log.meta.has_field("last_result"):
		log.last_result = (text or "")[:1000]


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
	if _payload_operation(log) == "cancel":
		_set_last_result(log, _("Cancelled in Tally (voucher remains in Day Book as cancelled)."))
	else:
		_set_last_result(log, _("Posted to Tally."))
	_save_log(log)
	set_source_fields(log.reference_doctype, log.reference_name, "Synced", guid=guid, error="")
	frappe.db.set_single_value("Tally Settings", "last_successful_push_on", now_datetime(), update_modified=False)
	frappe.db.commit()
	wake_dependents(log_name, "Synced")


def mark_failed(log_name: str, error: str, response_xml: str = "", *, notify: bool = False):
	log = frappe.get_doc("Tally Sync Log", log_name)
	log.status = "Failed"
	log.error_message = (error or "Tally sync failed")[:1000]
	log.response_xml = response_xml
	log.next_retry_on = None
	_set_last_result(log, "")
	_save_log(log)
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
	wake_dependents(log_name, "Failed")


def set_waiting_on(log_name: str, blocking_log_name: str, message: str = ""):
	"""
	Mark a Sync Log as blocked on another one (a master it depends on) instead of
	letting it attempt a push that would fail against Tally right now.

	The row stays Pending -- this is not a failure, just a known ordering constraint.
	``process_sync_log`` re-checks the blocking log's status on every retry tick as a
	safety net, and ``wake_dependents`` also fires immediately the moment the blocking
	log resolves, so the wait ends as soon as possible rather than on the next cron.
	"""
	log = frappe.get_doc("Tally Sync Log", log_name)
	log.status = "Pending"
	log.waiting_on_sync_log = blocking_log_name
	log.error_message = (message or _("Waiting for a linked master to sync to Tally first."))[:1000]
	log.next_retry_on = endpoint_retry_datetime()
	_save_log(log)
	frappe.db.commit()


def wake_dependents(log_name: str, resolved_status: str):
	"""
	Called once a Sync Log reaches a terminal state, to unblock anything waiting on it.

	``resolved_status`` is always "Synced" or "Failed" -- the only two outcomes a
	Sync Log can resolve to. A Tally-side naming conflict, a permanent rejection, and
	an exhausted retry budget are all just "Failed" here; there is no third state for
	a dependent to get stuck waiting on indefinitely.
	"""
	dependents = frappe.get_all(
		"Tally Sync Log",
		filters={"waiting_on_sync_log": log_name, "status": "Pending"},
		pluck="name",
	)
	if not dependents:
		return

	if resolved_status == "Synced":
		for dep_name in dependents:
			frappe.db.set_value("Tally Sync Log", dep_name, "waiting_on_sync_log", "", update_modified=False)
		frappe.db.commit()
		for dep_name in dependents:
			enqueue_process_sync_log(dep_name, force=True)
		return

	blocking_error = frappe.db.get_value("Tally Sync Log", log_name, "error_message") or _("unknown error")
	for dep_name in dependents:
		mark_failed(
			dep_name,
			_("Blocked by {0}, which failed to sync to Tally: {1}").format(log_name, blocking_error),
			notify=True,
		)


def hold_for_endpoint(log_name: str, error: str, response_xml: str = ""):
	"""
	Keep a row Pending because the gateway is unreachable, without spending an attempt.

	The row is not Failed and carries no attempt cost: nothing is known yet about whether
	this document is postable, only that nobody was listening.
	"""
	log = frappe.get_doc("Tally Sync Log", log_name)
	log.status = "Pending"
	log.error_message = (error or "Tally gateway unreachable")[:1000]
	log.response_xml = response_xml
	log.next_retry_on = endpoint_retry_datetime()
	_save_log(log)
	set_source_fields(
		log.reference_doctype,
		log.reference_name,
		"Pending",
		guid=log.tally_guid,
		error=log.error_message,
	)
	frappe.db.commit()


def on_endpoint_unreachable(error: str):
	"""Open the circuit and alert once per outage, not once per queued document."""
	if not circuit.open_circuit(error):
		return
	pending = frappe.db.count(
		"Tally Sync Log",
		{"status": "Pending", "direction": DIRECTION_ERP_TO_TALLY},
	)
	frappe.db.set_single_value(
		"Tally Settings", "connection_status", circuit.describe(), update_modified=False
	)
	from tally_connector.tally_connector.sync.notify import notify_endpoint_down

	notify_endpoint_down(error, pending_count=pending)


def on_endpoint_reachable():
	"""Close the circuit if it was open, report recovery, and drain what was waiting."""
	outage = circuit.close_circuit()
	if not outage:
		return
	pending = frappe.db.count(
		"Tally Sync Log",
		{"status": "Pending", "direction": DIRECTION_ERP_TO_TALLY},
	)
	frappe.db.set_single_value(
		"Tally Settings",
		"connection_status",
		_("Tally gateway reachable again. {0} document(s) queued.").format(pending),
		update_modified=False,
	)
	from tally_connector.tally_connector.sync.notify import notify_endpoint_recovered

	notify_endpoint_recovered(since=outage.get("since") or "", pending_count=pending)
	drain_pending()


def drain_pending(limit: int = 100):
	"""
	Re-enqueue Pending rows now that the gateway is back.

	Without this the backlog would sit until the next 5-minute cron tick even though the
	tunnel is already up.
	"""
	rows = frappe.get_all(
		"Tally Sync Log",
		filters={"status": "Pending", "direction": DIRECTION_ERP_TO_TALLY},
		fields=["name", "request_xml"],
		order_by="creation asc",
		limit=limit,
	)
	for row in rows:
		if row.request_xml:
			enqueue_process_sync_log(row.name)


def enqueue_process_sync_log(log_name: str, force: bool = False, job_suffix: str = ""):
	"""
	Queue background push; does not block Desk submit on tunnel RTT.

	``force`` is passed for human-initiated retries so they attempt immediately rather
	than being held by the endpoint circuit breaker.

	``job_suffix`` distinguishes a cancel push from a create still in flight on the same
	Sync Log row (same job_id would be deduplicated and the cancel would be dropped).
	"""
	job_id = f"tally_sync:{log_name}"
	if job_suffix:
		job_id = f"{job_id}:{job_suffix}"
	kwargs = {
		"log_name": log_name,
		"force": force,
		"queue": "short",
		"enqueue_after_commit": True,
	}
	try:
		frappe.enqueue(
			"tally_connector.tally_connector.sync.outbox.process_sync_log",
			job_id=job_id,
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


def process_sync_log(log_name: str, force: bool = False) -> TallyResponse:
	"""
	Background worker: POST Sync Log XML to Tally (LAN or tunnel).

	``force`` bypasses the endpoint circuit breaker, so a human clicking Retry gets a real
	attempt instead of being told the gateway is down -- which doubles as a manual probe.
	"""
	settings = get_settings()
	if not settings or not settings.enabled:
		result = TallyResponse(ok=False, raw="", error=_("Tally Connector is not enabled"), error_kind=ERROR_PERMANENT)
		mark_failed(log_name, result.error, notify=False)
		return result

	log = frappe.get_doc("Tally Sync Log", log_name)
	if log.status == "Synced" and log.tally_guid:
		return TallyResponse(ok=True, raw="", guid=log.tally_guid)

	if log.waiting_on_sync_log:
		blocking_status = frappe.db.get_value("Tally Sync Log", log.waiting_on_sync_log, "status")
		if blocking_status == "Synced":
			log.db_set("waiting_on_sync_log", "", update_modified=False)
			frappe.db.commit()
			log.reload()
		elif blocking_status == "Failed":
			blocking_error = (
				frappe.db.get_value("Tally Sync Log", log.waiting_on_sync_log, "error_message")
				or _("unknown error")
			)
			mark_failed(
				log_name,
				_("Blocked by {0}, which failed to sync to Tally: {1}").format(
					log.waiting_on_sync_log, blocking_error
				),
				notify=True,
			)
			return TallyResponse(
				ok=False,
				raw="",
				error=_("Linked master failed to sync; this row cannot proceed."),
				error_kind=ERROR_PERMANENT,
			)
		else:
			# Blocking log is still Pending/In Progress (or has vanished) -- keep waiting
			# without spending an attempt or touching Tally.
			log.db_set("next_retry_on", endpoint_retry_datetime(), update_modified=False)
			frappe.db.commit()
			return TallyResponse(
				ok=False,
				raw="",
				error=_("Waiting for a linked master to sync to Tally first."),
				error_kind=ERROR_TRANSIENT,
			)

	if not log.request_xml:
		result = TallyResponse(ok=False, raw="", error=_("Sync Log has no request XML"), error_kind=ERROR_PERMANENT)
		mark_failed(log_name, result.error, notify=True)
		return result

	# Skip without attempting while the gateway is known to be down. Otherwise a queued
	# batch produces one dead HTTP call per document on every retry cycle.
	if circuit.is_open() and not force:
		log.db_set("next_retry_on", endpoint_retry_datetime(), update_modified=False)
		frappe.db.commit()
		return TallyResponse(
			ok=False,
			raw="",
			error=circuit.describe() or _("Tally gateway is unreachable; will retry."),
			error_kind=ERROR_TRANSIENT,
		)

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
		# attempts is incremented only after Tally actually answers -- see below.
		attempts_before = int(log.attempts or 0)
		log.status = "In Progress"
		log.last_attempt_on = now_datetime()
		log.error_message = ""
		_save_log(log)
		frappe.db.commit()

		client = TallyClient.from_settings(settings)
		result = client.post_xml(log.request_xml)

		if result.ok and result.guid:
			on_endpoint_reachable()
			mark_synced(log_name, result.guid, response_xml=result.raw)
			return result

		if result.ok and not result.guid:
			result.ok = False
			result.error = _("Tally accepted the voucher but did not return LASTVCHID.")
			result.error_kind = ERROR_PERMANENT

		kind = classify_failure(result)
		error = result.error or _("Tally rejected the voucher")

		# The gateway was unreachable, which says nothing about whether this document is
		# postable. Hold the row without spending an attempt, and let the circuit breaker
		# stop every other queued row from rediscovering the same outage.
		if not consumes_attempt_budget(kind):
			on_endpoint_unreachable(error)
			hold_for_endpoint(log_name, error, response_xml=result.raw)
			return result

		on_endpoint_reachable()
		attempts = attempts_before + 1
		log.db_set("attempts", attempts, update_modified=False)

		if kind == ERROR_AUTH:
			error = error or _("Tunnel auth / URL rejected the request. Check Tally Settings.")
		if should_give_up(attempts):
			error = _("{0} (gave up after {1} attempts)").format(error, MAX_ATTEMPTS)

		mark_failed(log_name, error, response_xml=result.raw, notify=True)
		return result
	finally:
		try:
			lock.release()
		except Exception:
			pass


def process_direct_push(log_name: str, force: bool = False) -> TallyResponse:
	"""Alias kept for older call sites / agent docs."""
	return process_sync_log(log_name, force=force)


def find_log(reference_doctype: str, reference_name: str) -> str:
	return (
		frappe.db.get_value(
			"Tally Sync Log",
			{
				"reference_doctype": reference_doctype,
				"reference_name": reference_name,
				"direction": DIRECTION_ERP_TO_TALLY,
			},
			"name",
		)
		or ""
	)


def queue_cancel_push(
	*,
	reference_doctype: str,
	reference_name: str,
	cancel_xml: str,
	payload: dict,
) -> str:
	"""
	Re-arm this document's Sync Log to push a cancellation.

	The row is reused rather than a second one created, because a Sync Log row models the
	*current sync state* of a document, and "cancelled in Tally" is a state of the same
	document. The cost is that the original create XML is overwritten, so the create and
	the cancel are not both retained. That is the audit-trail weakness the Phase 1
	state/event split fixes (roadmap 2.8); doing it properly here would mean the schema
	change this phase deliberately avoids.
	"""
	log_name = find_log(reference_doctype, reference_name)
	if not log_name:
		return ""

	log = frappe.get_doc("Tally Sync Log", log_name)
	log.status = "Pending"
	log.request_xml = cancel_xml
	log.payload = frappe.as_json(payload, indent=2)
	log.response_xml = ""
	log.error_message = ""
	log.attempts = 0
	log.next_retry_on = None
	log.synced_on = None
	_set_last_result(log, "")
	_save_log(log)
	frappe.db.commit()
	return log_name


def abandon_pending_push(reference_doctype: str, reference_name: str) -> str:
	"""
	Stop a queued push for a document that was cancelled before it reached Tally.

	Without this the queued create would still fire and produce a voucher in Tally for a
	document that no longer exists in ERPNext -- a phantom that nothing would ever clean up.
	"""
	log_name = find_log(reference_doctype, reference_name)
	if not log_name:
		return ""

	status = frappe.db.get_value("Tally Sync Log", log_name, "status")
	if status == "Synced":
		return ""

	message = _("{0} was cancelled in ERPNext before it reached Tally. Push abandoned.").format(
		reference_doctype
	)
	log = frappe.get_doc("Tally Sync Log", log_name)
	log.status = "Failed"
	log.error_message = message[:1000]
	log.next_retry_on = None
	_save_log(log)
	set_source_fields(reference_doctype, reference_name, "Failed", error=message)
	frappe.db.commit()
	return log_name
