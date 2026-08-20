# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import now_datetime

from tally_connector.tally_connector.tally_client import TallyClient, TallyResponse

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
		if log.status != "Synced":
			log.status = "Pending"
			log.error_message = ""
			log.response_xml = ""
		log.save(ignore_permissions=True)
		return log.name

	log = frappe.get_doc(
		{
			"doctype": "Tally Sync Log",
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"direction": DIRECTION_ERP_TO_TALLY,
			"status": "Pending",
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
	log.save(ignore_permissions=True)
	set_source_fields(log.reference_doctype, log.reference_name, "Synced", guid=guid)
	frappe.db.commit()


def mark_failed(log_name: str, error: str, response_xml: str = ""):
	log = frappe.get_doc("Tally Sync Log", log_name)
	log.status = "Failed"
	log.error_message = (error or "Tally sync failed")[:1000]
	log.response_xml = response_xml
	log.save(ignore_permissions=True)
	set_source_fields(
		log.reference_doctype,
		log.reference_name,
		"Failed",
		guid=log.tally_guid,
		error=log.error_message,
	)
	frappe.db.commit()


def process_direct_push(log_name: str) -> TallyResponse:
	settings = get_settings()
	if not settings or not settings.enabled:
		result = TallyResponse(ok=False, raw="", error=_("Tally Connector is not enabled"))
		mark_failed(log_name, result.error)
		return result

	if settings.connection_mode != "Direct Push":
		result = TallyResponse(
			ok=False,
			raw="",
			error=_("Direct Push is disabled. Connection Mode is Agent Pull; the Windows agent must post this XML."),
		)
		return result

	log = frappe.get_doc("Tally Sync Log", log_name)
	if log.status == "Synced" and log.tally_guid:
		return TallyResponse(ok=True, raw="", guid=log.tally_guid)

	if not log.request_xml:
		result = TallyResponse(ok=False, raw="", error=_("Sync Log has no request XML"))
		mark_failed(log_name, result.error)
		return result

	client = TallyClient.from_settings(settings)
	result = client.post_xml(log.request_xml)
	if result.ok and result.guid:
		mark_synced(log_name, result.guid, response_xml=result.raw)
	elif result.ok:
		result.ok = False
		result.error = _("Tally accepted the voucher but did not return LASTVCHID.")
		mark_failed(log_name, result.error, response_xml=result.raw)
	else:
		mark_failed(log_name, result.error or _("Tally rejected the voucher"), response_xml=result.raw)
	return result
