# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

from __future__ import annotations

import html
import re

import frappe
from frappe import _
from frappe.utils import now_datetime

from tally_connector.tally_connector.sync import circuit, readback, routing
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
DIRECTION_TALLY_TO_ERP = "Tally to ERPNext"
# Documents that become a Tally voucher. For these the id Tally returns on import (LASTVCHID) is
# the MASTERID and goes in Tally Sync Log.tally_masterid; for masters the id is a GUID found by
# export and goes in tally_guid (A4).
VOUCHER_DOCTYPES = ("Purchase Invoice", "Payment Entry", "Sales Invoice")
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
	settings = frappe.get_single("Tally Settings")
	connection = routing.active()
	if connection:
		# In memory only: Tally Settings is never saved from sync code.
		settings.tally_company = connection.tally_company
		settings.erpnext_company = connection.erpnext_company
	return settings


def is_connector_enabled(settings=None) -> bool:
	settings = settings or get_settings()
	return bool(settings and settings.enabled)


def is_rule_enabled(document: str, direction: str, settings=None) -> bool:
	"""Opt-in per connection: no enabled Sync Rule row for this document + direction means skip."""
	settings = settings or get_settings()
	if not is_connector_enabled(settings):
		return False
	for row in settings.get("sync_rules") or []:
		if row.document == document and row.direction == direction and row.enabled:
			return True
	return False


def tally_ref(log) -> str:
	"""The id Tally needs to find this log's voucher or master: MASTERID, else the GUID (older rows)."""
	return (log.get("tally_masterid") or log.get("tally_guid") or "").strip()


def payment_rule_document(payment_type: str) -> str:
	return "Payment Entry (Receive)" if payment_type == "Receive" else "Payment Entry (Pay)"


def queue_dependency(doctype: str, name: str, sync_fn) -> str:
	"""
	Queue this master for Tally sync if it isn't already Synced, so a document that
	references it (a Purchase Invoice's Item, an Item's Item Group/UOM) doesn't try to
	post before Tally has the thing it points at.

	``sync_fn`` is the master's own ``sync_x(name, trigger=...)`` entry point. Returns the
	Sync Log to wait on, or "" if nothing needs waiting for. Raises MappingError only for a
	local failure to even queue the push (bad settings, unsupported doctype) -- a genuine
	Tally-side rejection surfaces later on the dependency's own Sync Log, which the caller
	waits on via depends_on_logs.
	"""
	if not name or already_synced(doctype, name):
		return ""
	result = sync_fn(name, trigger="auto")
	if not result.get("ok"):
		raise MappingError(
			_("Could not queue {0} {1} for Tally sync: {2}").format(
				doctype, name, result.get("error") or _("unknown error")
			)
		)
	if result.get("status") == "Pending":
		return result.get("log_name") or ""
	return ""


def site_key() -> str:
	"""
	Six characters that tell this ERPNext site apart, from its name. Derived, not stored,
	so a copy of a site restored under another name gets its own key and cannot overwrite the
	original's vouchers.
	"""
	import hashlib

	return hashlib.sha1((frappe.local.site or "").encode()).hexdigest()[:6]


def voucher_remote_id(reference_doctype: str, reference_name: str, tally_company: str) -> str:
	"""
	The REMOTEID to post or cancel this document's voucher with.

	A voucher Tally already holds keeps the REMOTEID it was posted with, from its Sync Log, so
	cancels and re-posts reach the same voucher; one posted before REMOTEIDs were stored had the
	form without a site key. Anything new gets this site's key.
	"""
	from tally_connector.tally_connector.xml_builder import make_remote_id

	rows = frappe.get_all(
		"Tally Sync Log",
		filters={
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"direction": DIRECTION_ERP_TO_TALLY,
			**routing.log_filter(),
		},
		fields=["remote_id", "tally_masterid", "tally_guid"],
		limit=1,
	)
	row = rows[0] if rows else None
	if row and tally_ref(row):
		return (row.remote_id or "").strip() or make_remote_id(tally_company, reference_name)
	return make_remote_id(tally_company, reference_name, site_key())


NARRATION_LIMIT = 250


def narration_with_remote_id(text: str, remote_id: str, limit: int = NARRATION_LIMIT) -> str:
	"""
	The narration, ending in "[REMOTEID]". A long one is cut before the tag, never through it: the
	check before a first post finds an existing voucher by that tag (_remote_id_carriers).
	"""
	tag = f"[{remote_id}]" if remote_id else ""
	head = (text or "").replace(tag, "").strip() if tag else (text or "").strip()
	if not tag:
		return head[:limit]
	return f"{head[: max(limit - len(tag) - 1, 0)].rstrip()} {tag}".strip()


def _remote_id_carriers(client, company: str, remote_id: str, voucher_date: str = "") -> list[str] | None:
	"""
	MASTERIDs of the vouchers in Tally whose narration carries "[remote_id]"; [] when Tally answered
	and none does; None when there is no usable answer (then nothing is concluded from it).
	"""
	from tally_connector.tally_connector.xml_builder import build_vouchers_carrying_remote_id_xml
	from tally_connector.tally_connector.xml_reader import inspect_response

	if not remote_id:
		return None
	try:
		result = client.post_xml(build_vouchers_carrying_remote_id_xml(company, remote_id, voucher_date))
	except Exception:
		return None
	raw = result.raw or ""
	if not result.ok or not raw.strip() or inspect_response(raw)[0] or "<COLLECTION" not in raw.upper():
		return None
	return [found.strip() for found in re.findall(r"<MASTERID[^>]*>([^<]*)<", raw) if found.strip()]


def already_synced(reference_doctype: str, reference_name: str) -> str:
	"""
	Return the Tally id if *this* document already has a Synced Sync Log.

	Do not trust tally_sync_status / tally_guid on the source document. ERPNext Amend
	copies those custom fields onto the new document (ACC-PAY-0001-1), which is a
	different voucher and must be posted separately. The Sync Log is keyed by
	reference_name, so it is the only safe identity.
	"""
	row = frappe.db.get_value(
		"Tally Sync Log",
		{
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"direction": DIRECTION_ERP_TO_TALLY,
			**routing.log_filter(),
			"status": "Synced",
		},
		["tally_masterid", "tally_guid"],
		as_dict=True,
	)
	return tally_ref(row) if row else ""


def _payload_operation(log) -> str:
	try:
		data = frappe.parse_json(log.payload) or {}
	except Exception:
		return ""
	if not isinstance(data, dict):
		return ""
	return (data.get("operation") or "").strip().lower()


def _guid_from_master_export(log, client, settings) -> str:
	"""Unit / Stock Group Import often returns ALTERED=1 with no LASTMASTERID."""
	try:
		payload = frappe.parse_json(log.payload) or {}
	except Exception:
		payload = {}
	if not isinstance(payload, dict):
		payload = {}
	company = (settings.tally_company or "").strip()
	if not company:
		return ""

	if log.reference_doctype == "UOM":
		unit_name = (payload.get("unit_name") or "").strip()
		if not unit_name:
			from tally_connector.tally_connector.xml_builder import tally_unit_symbol

			unit_name = tally_unit_symbol(log.reference_name)
		if not unit_name:
			return ""
		from tally_connector.tally_connector.sync.master_guid import lookup_unit_guid

		return lookup_unit_guid(client, company, unit_name)

	if log.reference_doctype == "Item Group":
		group_name = (payload.get("group_name") or "").strip() or (log.reference_name or "").strip()
		if not group_name:
			return ""
		from tally_connector.tally_connector.sync.master_guid import lookup_stock_group_guid

		return lookup_stock_group_guid(client, company, group_name)

	if log.reference_doctype in ("Customer", "Supplier"):
		ledger_name = (payload.get("ledger_name") or "").strip()
		if not ledger_name:
			return ""
		from tally_connector.tally_connector.sync.master_guid import lookup_ledger_guid

		return lookup_ledger_guid(client, company, ledger_name)

	if log.reference_doctype == "Item":
		item_name = (payload.get("item_name") or "").strip() or (log.reference_name or "").strip()
		if not item_name:
			return ""
		from tally_connector.tally_connector.sync.master_guid import lookup_stock_item_guid

		return lookup_stock_item_guid(client, company, item_name)

	return ""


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
			**routing.log_filter(),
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
		add_event(log, "Queued", request_xml=request_xml)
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
	add_event(log, "Queued", request_xml=request_xml)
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


def add_event(
	log, result: str, *, operation: str = "", message: str = "", request_xml: str = "", response_xml: str = ""
):
	"""
	Append one row to the log's history (A6, R8). The parent row stays the *current* state;
	this keeps what was sent and what came back, so a cancel no longer destroys the create.
	Call before saving the log. Rows are only ever added.
	"""
	if not log.meta.has_field("events"):
		return
	log.append(
		"events",
		{
			"logged_on": now_datetime(),
			"operation": operation or _event_operation(log, result),
			"result": result,
			"message": (message or "")[:1000],
			"request_xml": request_xml or "",
			"response_xml": response_xml or "",
		},
	)


def _event_operation(log, result: str) -> str:
	"""A queued push is a Cancel, an Alter (Tally already holds an id) or a Create. Its outcome carries the same word."""
	if result != "Queued":
		for event in reversed(log.get("events") or []):
			if event.result == "Queued":
				return event.operation
	if _payload_operation(log) == "cancel":
		return "Cancel"
	return "Alter" if tally_ref(log) else "Create"


def _set_last_result(log, text: str = ""):
	if log.meta.has_field("last_result"):
		log.last_result = (text or "")[:1000]


def mark_synced(
	log_name: str,
	guid: str,
	response_xml: str = "",
	*,
	readback_result=None,
	operation: str = "",
	result_text: str = "",
):
	guid = (guid or "").strip()
	if not guid:
		frappe.throw(_("Cannot mark Synced without a real Tally voucher id (LASTVCHID)."))
	log = frappe.get_doc("Tally Sync Log", log_name)
	log.status = "Synced"
	add_event(log, "Synced", operation=operation, message=result_text, response_xml=response_xml)
	if log.reference_doctype in VOUCHER_DOCTYPES:
		log.tally_masterid = guid
		shape = readback_result.shape if readback_result else None
		if shape and shape.guid:
			# Filled by the read-back (A4.2): the real GUID and Tally's change counter now.
			log.tally_guid = shape.guid
			log.tally_alter_id = shape.alter_id
	else:
		log.tally_guid = guid
	log.error_message = ""
	log.response_xml = response_xml
	log.synced_on = now_datetime()
	log.next_retry_on = None
	if result_text:
		_set_last_result(log, result_text)
	elif _payload_operation(log) == "cancel":
		_set_last_result(log, _("Cancelled in Tally (voucher remains in Day Book as cancelled)."))
	else:
		_set_last_result(log, _("Posted to Tally."))
	_save_log(log)
	set_source_fields(log.reference_doctype, log.reference_name, "Synced", guid=guid, error="")
	frappe.db.set_single_value(
		"Tally Settings", "last_successful_push_on", now_datetime(), update_modified=False
	)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
	wake_dependents(log_name, "Synced")


def mark_failed(log_name: str, error: str, response_xml: str = "", *, notify: bool = False):
	log = frappe.get_doc("Tally Sync Log", log_name)
	log.status = "Failed"
	log.error_message = (error or "Tally sync failed")[:1000]
	add_event(log, "Failed", message=log.error_message, response_xml=response_xml)
	log.response_xml = response_xml
	log.next_retry_on = None
	_set_last_result(log, "")
	_save_log(log)
	set_source_fields(
		log.reference_doctype,
		log.reference_name,
		"Failed",
		guid=tally_ref(log),
		error=log.error_message,
	)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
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
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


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
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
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
		guid=tally_ref(log),
		error=log.error_message,
	)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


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


@routing.routed_by_log
def process_sync_log(log_name: str, force: bool = False) -> TallyResponse:
	"""
	Background worker: POST Sync Log XML to Tally (LAN or tunnel).

	``force`` bypasses the endpoint circuit breaker, so a human clicking Retry gets a real
	attempt instead of being told the gateway is down -- which doubles as a manual probe.
	"""
	settings = get_settings()
	if not settings or not settings.enabled:
		result = TallyResponse(
			ok=False, raw="", error=_("Tally Connector is not enabled"), error_kind=ERROR_PERMANENT
		)
		mark_failed(log_name, result.error, notify=False)
		return result

	log = frappe.get_doc("Tally Sync Log", log_name)
	if log.status == "Synced" and tally_ref(log):
		return TallyResponse(ok=True, raw="", guid=tally_ref(log))

	# Failed rows (incl. abandoned after an ERPNext cancel) are re-armed only by a sync call, never pushed as-is.
	if log.status == "Failed":
		return TallyResponse(ok=False, raw="", error=log.error_message or "", error_kind=ERROR_PERMANENT)

	if log.waiting_on_sync_log:
		blocking_status = frappe.db.get_value("Tally Sync Log", log.waiting_on_sync_log, "status")
		if blocking_status == "Synced":
			log.db_set("waiting_on_sync_log", "", update_modified=False)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
			log.reload()
		elif blocking_status == "Failed":
			blocking_error = frappe.db.get_value(
				"Tally Sync Log", log.waiting_on_sync_log, "error_message"
			) or _("unknown error")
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
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
			return TallyResponse(
				ok=False,
				raw="",
				error=_("Waiting for a linked master to sync to Tally first."),
				error_kind=ERROR_TRANSIENT,
			)

	pending_dep, failed_dep = _unresolved_dependencies(log)
	if failed_dep:
		blocking_error = frappe.db.get_value("Tally Sync Log", failed_dep, "error_message") or _(
			"unknown error"
		)
		mark_failed(
			log_name,
			_("Blocked by {0}, which failed to sync to Tally: {1}").format(failed_dep, blocking_error),
			notify=True,
		)
		return TallyResponse(
			ok=False,
			raw="",
			error=_("Linked master failed to sync; this row cannot proceed."),
			error_kind=ERROR_PERMANENT,
		)
	if pending_dep:
		set_waiting_on(log_name, pending_dep)
		return TallyResponse(
			ok=False,
			raw="",
			error=_("Waiting for a linked master to sync to Tally first."),
			error_kind=ERROR_TRANSIENT,
		)

	if not log.request_xml:
		result = TallyResponse(
			ok=False, raw="", error=_("Sync Log has no request XML"), error_kind=ERROR_PERMANENT
		)
		mark_failed(log_name, result.error, notify=True)
		return result

	# Skip without attempting while the gateway is known to be down. Otherwise a queued
	# batch produces one dead HTTP call per document on every retry cycle.
	if circuit.is_open() and not force:
		log.db_set("next_retry_on", endpoint_retry_datetime(), update_modified=False)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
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
		log.db_set(
			"next_retry_on", next_retry_datetime(max(int(log.attempts or 0), 1)), update_modified=False
		)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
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
		frappe.db.commit()  # nosemgrep: frappe-manual-commit

		client = TallyClient.from_settings(settings)
		# Never send a request naming a company Tally has not loaded; Tally hangs on it.
		from tally_connector.tally_connector.sync.company_check import company_counter, company_not_loaded

		_counter, company_error = company_counter(client, company)
		if company_error:
			# No answer at all is an outage like any other (circuit, one alert); a company that is not loaded
			# only holds this row. Neither spends an attempt: nothing is known about the document yet.
			if not company_not_loaded(company_error):
				on_endpoint_unreachable(company_error)
			hold_for_endpoint(log_name, company_error)
			return TallyResponse(ok=False, raw="", error=company_error, error_kind=ERROR_TRANSIENT)
		operation = _payload_operation(log)
		is_voucher = log.reference_doctype in VOUCHER_DOCTYPES
		known_masterid = (log.tally_masterid or "").strip()
		voucher_date = _voucher_date(log) if is_voucher else ""

		# A master is looked up in Tally before it is created: found means linked, not created.
		if not is_voucher and operation == "create":
			settled = _resolve_master(client, settings, log)
			if settled is not None:
				return settled

		# A Retry of a voucher Tally may already hold (A4.2): look before posting, so a voucher that
		# exists but did not pass the check is never created a second time. A match is simply done;
		# a mismatch is posted again with the same REMOTEID, which Tally alters in place (A4.1).
		if is_voucher and operation != "cancel" and known_masterid:
			earlier = readback.read_back(
				client, company, known_masterid, log.request_xml, voucher_date=voucher_date
			)
			if earlier.state == readback.MATCH:
				on_endpoint_reachable()
				mark_synced(
					log_name, known_masterid, response_xml=log.response_xml or "", readback_result=earlier
				)
				return TallyResponse(ok=True, raw="", guid=known_masterid)
			if earlier.state == readback.UNAVAILABLE:
				return _hold_unverified(log_name, known_masterid, earlier)

		# A first post of a voucher: look for a voucher already carrying this REMOTEID, while it can still
		# be seen. After the post an altered voucher holds what we sent, so its old owner is gone.
		remote_id = _remote_id_of(log)
		carriers = None
		if (
			is_voucher
			and operation != "cancel"
			and not known_masterid
			and f"[{remote_id}]" in (log.request_xml or "")
		):
			carriers = _remote_id_carriers(client, company, remote_id, voucher_date)

		result = client.post_xml(log.request_xml)

		guid = (result.guid or "").strip()
		if guid in {"0", "0.0"}:
			guid = ""
		if result.ok and not guid:
			guid = _guid_from_master_export(log, client, settings)

		verified = None
		note = ""
		altered_new = (
			result.ok
			and guid
			and is_voucher
			and operation != "cancel"
			and not known_masterid
			and result.altered
			and not result.created
		)
		if altered_new and carriers == []:
			# Tally answered ALTERED although no voucher carried this REMOTEID before the post: a client's Tally
			# does that for a new Debit Note (manual numbering; cause not found, POC answers CREATED).
			# Nothing was overwritten, so it is checked and synced like any created voucher.
			note = _(
				"Tally answered Altered, but no voucher carried {0} before the post, so it was treated as new."
			).format(remote_id)
			altered_new = False
		if altered_new:
			# This document has no voucher in Tally yet, but Tally altered one: its REMOTEID was already
			# taken (another site, a restored copy, a reset numbering series), or an earlier attempt did
			# get through without an answer. Keep the id, so a Retry checks that voucher by read-back.
			log.db_set("tally_masterid", guid, update_modified=False)
			on_endpoint_reachable()
			error = _(
				"Tally changed its existing voucher {0} instead of creating a new one, so another voucher "
				"may already have used this document's identity ({1}). Open voucher {0} in Tally: if it is "
				"this document, click Retry; if it belonged to something else, that voucher has been "
				"overwritten and must be put back in Tally by hand."
			).format(guid, _remote_id_of(log))
			if carriers:
				error += " " + _(
					"Before the post, Tally already had voucher(s) {0} carrying this identity."
				).format(", ".join(carriers))
			mark_failed(log_name, error, response_xml=result.raw, notify=True)
			return TallyResponse(ok=False, raw=result.raw, error=error, guid=guid, error_kind=ERROR_PERMANENT)
		if result.ok and guid and is_voucher:
			if known_masterid and operation != "cancel" and result.created and guid != known_masterid:
				# REMOTEID should have made Tally alter voucher `known_masterid`. A second one appeared.
				result.ok = False
				result.error = _(
					"Tally created a new voucher (id {0}) although this document already has voucher {1}. "
					"Cancel one of them in Tally."
				).format(guid, known_masterid)
				result.error_kind = ERROR_PERMANENT
			else:
				if operation != "cancel":
					# Remember the id even if the check below cannot finish.
					log.db_set("tally_masterid", guid, update_modified=False)
				verified = readback.read_back(
					client,
					company,
					guid,
					log.request_xml,
					cancelled=operation == "cancel",
					voucher_date=voucher_date,
				)
				if verified.state == readback.UNAVAILABLE:
					return _hold_unverified(log_name, guid, verified, response_xml=result.raw)
				if verified.state != readback.MATCH:
					result.ok = False
					result.error = _(
						"Tally accepted the voucher (id {0}) but what it holds is not what was sent: {1}. "
						"Fix the cause, then Retry; the voucher in Tally is altered, not created again."
					).format(guid, verified.message())
					result.error_kind = ERROR_PERMANENT

		if result.ok and guid:
			on_endpoint_reachable()
			posted = _posted_as(verified, operation)
			mark_synced(
				log_name,
				guid,
				response_xml=result.raw,
				readback_result=verified,
				result_text=f"{posted} {note}".strip() if note else posted,
			)
			return result

		if result.ok and not guid:
			result.ok = False
			result.error = _("Tally accepted the document but did not return an id (LASTVCHID / GUID).")
			result.error_kind = ERROR_PERMANENT

		kind = classify_failure(result)
		error = result.error or _("Tally rejected the voucher")
		if is_voucher and operation != "cancel":
			error = _with_numbering_hint(error, log.request_xml, company)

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


def _voucher_date(log) -> str:
	"""
	The voucher's date, for looking it up in Tally: the payload's, else the document's posting
	date (a cancel payload carries none). "" when neither is known; the lookup then searches every year.
	"""
	try:
		payload = frappe.parse_json(log.payload) or {}
	except Exception:
		payload = {}
	value = payload.get("date") if isinstance(payload, dict) else ""
	if not value and log.reference_doctype and log.reference_name:
		meta = frappe.get_meta(log.reference_doctype)
		if meta.has_field("posting_date"):
			value = frappe.db.get_value(log.reference_doctype, log.reference_name, "posting_date")
	return str(value or "")


def _with_numbering_hint(error: str, request_xml: str, company: str) -> str:
	"""
	Tally answers only EXCEPTIONS (no reason) when a voucher type that numbers by hand gets no number,
	seen live on a client's Tally. The bare count says nothing, so it gets the likely cause, from the
	voucher types Discover Ledgers read. Any other answer, or a voucher sent with a number, is left as it is.
	"""
	if not re.fullmatch(r"EXCEPTIONS=\d+", (error or "").strip()):
		return error
	xml = request_xml or ""
	if re.search(r"<VOUCHERNUMBER>[^<]*\S[^<]*</VOUCHERNUMBER>", xml):
		return error
	match = re.search(r"<VOUCHERTYPENAME>([^<]*)</VOUCHERTYPENAME>", xml)
	voucher_type = html.unescape(match.group(1)).strip() if match else ""
	if not voucher_type:
		return error
	method = ""
	if company and frappe.db.exists("DocType", "Tally Voucher Type"):
		method = (
			frappe.db.get_value(
				"Tally Voucher Type",
				{"tally_company": company, "voucher_type_name": voucher_type, "is_present": 1},
				"numbering_method",
			)
			or ""
		)
	method = method.strip().casefold()
	if method == "manual":
		hint = _(
			"Voucher type {0} numbers vouchers by hand (Manual) in Tally, and no voucher number was sent. "
			"In Tally Settings, Sync Rules, choose a Voucher Number for this document, then Retry."
		).format(voucher_type)
	elif not method:
		hint = _(
			"Tally gave no reason. A common cause is voucher type {0} numbering vouchers by hand (Manual) "
			"in Tally while no voucher number was sent: choose a Voucher Number in Tally Settings, Sync Rules, "
			"then Retry."
		).format(voucher_type)
	else:
		return error
	return f"{error}: {hint}"


def _remote_id_of(log) -> str:
	match = re.search(r'REMOTEID="([^"]*)"', log.request_xml or "")
	return match.group(1) if match else (log.get("remote_id") or "")


def _posted_as(verified, operation: str) -> str:
	"""'Posted to Tally as Sales 12.': Tally's own voucher number, which may differ from the one sent (E2)."""
	shape = verified.shape if verified else None
	if operation == "cancel" or not shape or not shape.voucher_number:
		return ""
	return _("Posted to Tally as {0} {1}.").format(shape.voucher_type or _("voucher"), shape.voucher_number)


def _resolve_master(client, settings, log) -> TallyResponse | None:
	"""
	Link this master to Tally's own when Tally holds the name; None when it is to be created.
	See sync/master_links.py for the rules.
	"""
	from tally_connector.tally_connector.sync import master_links

	if log.reference_doctype not in master_links.MASTER_TYPES:
		return None
	try:
		payload = frappe.parse_json(log.payload) or {}
	except Exception:
		payload = {}
	if not isinstance(payload, dict):
		payload = {}

	outcome = master_links.resolve(client, settings, log, payload)
	if outcome.state == master_links.CREATE:
		return None

	if outcome.state == master_links.LINK:
		on_endpoint_reachable()
		record = outcome.record
		name_key = master_links.MASTER_TYPES[log.reference_doctype][1]
		payload["link"] = master_links.link_block(record, (payload.get(name_key) or "").strip())
		frappe.db.set_value(
			"Tally Sync Log", log.name, "payload", frappe.as_json(payload, indent=2), update_modified=False
		)
		tally_id = record.guid or record.masterid
		tally_type = master_links.MASTER_TYPES[log.reference_doctype][0]
		mark_synced(
			log.name,
			tally_id,
			operation="Link",
			result_text=_(
				"Linked to Tally {0} '{1}', which Tally already held. Nothing was written to Tally."
			).format(tally_type, record.name),
		)
		return TallyResponse(ok=True, raw="", guid=tally_id)

	if outcome.state == master_links.WAIT:
		on_endpoint_reachable()
		payload["depends_on_logs"] = list(outcome.depends_on)
		frappe.db.set_value(
			"Tally Sync Log", log.name, "payload", frappe.as_json(payload, indent=2), update_modified=False
		)
		set_waiting_on(
			log.name,
			outcome.depends_on[0],
			message=_("Not in Tally. The masters it needs there are being synced first."),
		)
		return TallyResponse(ok=False, raw="", error=outcome.message, error_kind=ERROR_TRANSIENT)

	if outcome.state == master_links.HOLD:
		if outcome.transient:
			on_endpoint_unreachable(outcome.message)
		hold_for_endpoint(log.name, outcome.message)
		return TallyResponse(ok=False, raw="", error=outcome.message, error_kind=ERROR_TRANSIENT)

	on_endpoint_reachable()
	mark_failed(log.name, outcome.message, notify=True)
	return TallyResponse(ok=False, raw="", error=outcome.message, error_kind=ERROR_PERMANENT)


def _hold_unverified(log_name: str, masterid: str, attempt, response_xml: str = "") -> TallyResponse:
	"""
	The voucher may be in Tally but could not be read back. Hold the row without spending an
	attempt; the id is kept so the next run reads it back instead of posting again.
	"""
	error = _("Voucher {0} is in Tally but could not be checked yet: {1}").format(
		masterid, attempt.detail or _("no usable answer")
	)
	if attempt.transient:
		on_endpoint_unreachable(error)
	hold_for_endpoint(log_name, error, response_xml=response_xml)
	return TallyResponse(ok=False, raw="", error=error, error_kind=ERROR_TRANSIENT)


def _unresolved_dependencies(log) -> tuple[str, str]:
	"""
	(first still-pending, first failed) among payload["depends_on_logs"].

	waiting_on_sync_log holds a single blocker; a transaction that needs several masters
	lists them all here and waits on them one at a time.
	"""
	try:
		payload = frappe.parse_json(log.payload) or {}
	except Exception:
		return "", ""
	if not isinstance(payload, dict):
		return "", ""
	for dep in payload.get("depends_on_logs") or []:
		status = frappe.db.get_value("Tally Sync Log", dep, "status")
		if not status or status == "Synced":
			continue
		if status == "Failed":
			return "", dep
		return dep, ""
	return "", ""


def process_direct_push(log_name: str, force: bool = False) -> TallyResponse:
	"""Alias kept for older call sites / agent docs."""
	return process_sync_log(log_name, force=force)


SAVE_TRIGGERS = frozenset({"insert", "update"})


def not_needed_yet(reference_doctype: str, reference_name: str, trigger: str) -> dict | None:
	"""
	A master goes to Tally when a voucher needs it, or when someone clicks Sync to Tally. Saving one
	only updates a master the connector already handles for this Tally company (a log that is not Skipped:
	Synced, linked, or waiting to be retried after a fix). Returns the result for a save that does nothing,
	or None to carry on. Before this, every save could create a ledger: a bulk edit of 1,184 suppliers on
	production on 19 Nov made 1,184 attempts, 768 of them refused.
	"""
	if trigger not in SAVE_TRIGGERS:
		return None
	log_name = find_log(reference_doctype, reference_name)
	if log_name and frappe.db.get_value("Tally Sync Log", log_name, "status") != "Skipped":
		return None
	return {
		"ok": True,
		"skipped": True,
		"status": "",
		"message": _("{0} {1} goes to Tally when an invoice needs it, or with Sync to Tally.").format(
			_(reference_doctype), reference_name
		),
	}


def find_log(reference_doctype: str, reference_name: str) -> str:
	return (
		frappe.db.get_value(
			"Tally Sync Log",
			{
				"reference_doctype": reference_doctype,
				"reference_name": reference_name,
				"direction": DIRECTION_ERP_TO_TALLY,
				**routing.log_filter(),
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
	the cancel are not both retained. That is the audit-trail weakness step A6
	(append-only Sync Log history) fixes.
	"""
	log_name = find_log(reference_doctype, reference_name)
	if not log_name:
		return ""

	log = frappe.get_doc("Tally Sync Log", log_name)
	log.status = "Pending"
	log.request_xml = cancel_xml
	log.payload = frappe.as_json(payload, indent=2)
	add_event(log, "Queued", request_xml=cancel_xml)
	log.response_xml = ""
	log.error_message = ""
	log.attempts = 0
	log.next_retry_on = None
	log.synced_on = None
	_set_last_result(log, "")
	_save_log(log)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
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
	add_event(log, "Failed", message=log.error_message)
	_save_log(log)
	set_source_fields(reference_doctype, reference_name, "Failed", error=message)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
	return log_name
