# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Whitelisted APIs for the Windows agent (miniature demo)."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint

from tally_connector.tally_connector.sync.outbox import (
	DIRECTION_ERP_TO_TALLY,
	get_settings,
	mark_failed,
	mark_synced,
	tally_ref,
)

AGENT_ROLES = ("Tally Agent", "System Manager")


def assert_agent_pull_enabled():
	"""
	Agent Pull is parked; Direct Push is the product path.

	These endpoints let a caller declare a Sync Log Synced with an arbitrary GUID, so they
	stay inert unless an operator has deliberately switched the connector to Agent Pull.
	"""
	settings = get_settings()
	if not settings or (settings.get("connection_mode") or "Direct Push") != "Agent Pull":
		frappe.throw(
			_("Agent Pull is not enabled. Set Connection Mode to Agent Pull in Tally Settings."),
			frappe.PermissionError,
		)


def assert_agent():
	if frappe.session.user in ("Guest",):
		frappe.throw(_("Authentication required."), frappe.AuthenticationError)
	roles = set(frappe.get_roles())
	if not roles.intersection(AGENT_ROLES):
		frappe.throw(_("Not permitted. Assign the Tally Agent role to this user."), frappe.PermissionError)
	assert_agent_pull_enabled()


@frappe.whitelist()
def get_pending_documents(limit: int = 5):
	"""Return Pending Sync Log rows with request_xml for the agent to post to Tally."""
	assert_agent()
	limit = min(max(cint(limit) or 5, 1), 20)

	rows = frappe.get_all(
		"Tally Sync Log",
		filters={"status": "Pending", "direction": DIRECTION_ERP_TO_TALLY},
		fields=["name", "reference_doctype", "reference_name", "request_xml"],
		order_by="creation asc",
		limit=limit,
	)

	documents = []
	for row in rows:
		if not row.request_xml:
			continue
		documents.append(
			{
				"log": row.name,
				"reference_doctype": row.reference_doctype,
				"reference_name": row.reference_name,
				"request_xml": row.request_xml,
			}
		)

	return {"documents": documents}


@frappe.whitelist()
def report_sync_result(
	log: str,
	status: str,
	tally_guid: str | None = None,
	response_xml: str | None = None,
	error_message: str | None = None,
):
	"""Agent reports Tally outcome. Idempotent if the row is already Synced."""
	assert_agent()
	if not log:
		frappe.throw(_("Sync Log name is required."))

	log_doc = frappe.get_doc("Tally Sync Log", log)
	if log_doc.status == "Synced" and tally_ref(log_doc):
		return {
			"ok": True,
			"skipped": True,
			"status": "Synced",
			"tally_guid": tally_ref(log_doc),
			"message": _("Already synced."),
		}

	status = (status or "").strip()
	if status == "Synced":
		guid = (tally_guid or "").strip()
		if not guid:
			frappe.throw(_("tally_guid (Tally LASTVCHID) is required to mark Synced."))
		mark_synced(log, guid, response_xml=response_xml or "")
		return {"ok": True, "status": "Synced", "tally_guid": guid, "log": log}

	if status == "Failed":
		mark_failed(log, error_message or _("Agent reported failure"), response_xml=response_xml or "")
		return {"ok": False, "status": "Failed", "log": log, "error": error_message}

	frappe.throw(_("status must be Synced or Failed."))
