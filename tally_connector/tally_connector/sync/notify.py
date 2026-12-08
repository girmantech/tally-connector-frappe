# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Notify Accounts / System Managers on permanent or auth sync failures."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint, get_url_to_form


def notify_sync_failure(log_name: str, error: str):
	try:
		recipients = _manager_emails()
		if not recipients:
			return

		log = frappe.get_doc("Tally Sync Log", log_name)
		link = get_url_to_form("Tally Sync Log", log_name)
		subject_ref = log.reference_name or _("Tally voucher {0}").format(log.tally_masterid or log.tally_guid or "")
		subject = _("Tally sync failed: {0} {1}").format(log.reference_doctype, subject_ref)
		# Never include tunnel secrets / auth header values
		message = _(
			"<p>Tally sync failed for <b>{0}</b> <b>{1}</b>.</p>"
			"<p>Sync Log: <a href=\"{2}\">{3}</a></p>"
			"<p>Error: {4}</p>"
			"<p>Check Tally Settings (URL, tunnel auth) and that Tally + tunnel are running.</p>"
		).format(
			frappe.utils.escape_html(log.reference_doctype),
			frappe.utils.escape_html(subject_ref),
			link,
			frappe.utils.escape_html(log_name),
			frappe.utils.escape_html((error or "")[:500]),
		)
		frappe.sendmail(
			recipients=recipients,
			subject=subject,
			message=message,
			delayed=True,
			reference_doctype="Tally Sync Log",
			reference_name=log_name,
		)
	except Exception:
		frappe.log_error(title="Tally Connector: notify_sync_failure failed")


def notify_tally_change(log_name: str, change: str):
	"""A voucher we already imported was edited or cancelled in Tally. The Payment Entry is untouched."""
	try:
		recipients = _manager_emails()
		if not recipients:
			return

		log = frappe.get_doc("Tally Sync Log", log_name)
		payload = frappe.parse_json(log.payload or "{}") or {}
		voucher = payload.get("voucher_number") or log.tally_guid
		pe_ref = log.reference_name or ""
		subject = _("Tally payment {0}: voucher {1}").format(_(change), voucher)
		pe_link = (
			'<a href="{0}">{1}</a>'.format(get_url_to_form("Payment Entry", pe_ref), frappe.utils.escape_html(pe_ref))
			if pe_ref
			else _("(none)")
		)
		message = (
			_("<p>Payment voucher <b>{0}</b> was changed in Tally after it was imported: <b>{1}</b>.</p>").format(
				frappe.utils.escape_html(voucher), frappe.utils.escape_html(_(change))
			)
			+ _("<p>Payment Entry: {0}</p>").format(pe_link)
			+ _("<p>Sync Log: <a href=\"{0}\">{1}</a></p>").format(
				get_url_to_form("Tally Sync Log", log_name), frappe.utils.escape_html(log_name)
			)
			+ _(
				"<p>The Payment Entry has <b>not</b> been changed. Check it against Tally and cancel or amend it "
				"if needed, then clear <i>Changed in Tally</i> on the Sync Log.</p>"
			)
		)
		frappe.sendmail(
			recipients=recipients,
			subject=subject,
			message=message,
			delayed=True,
			reference_doctype="Tally Sync Log",
			reference_name=log_name,
		)
	except Exception:
		frappe.log_error(title="Tally Connector: notify_tally_change failed")


def notify_endpoint_down(error: str, pending_count: int = 0):
	"""
	One alert for the outage, not one per queued document.

	Called only on the transition into an outage (see sync.circuit.open_circuit), so a
	batch of several hundred Pending rows produces a single message naming the backlog
	rather than several hundred describing the same dead tunnel.
	"""
	try:
		recipients = _manager_emails()
		if not recipients:
			return

		subject = _("Tally gateway unreachable — sync is paused")
		backlog = (
			_("<p>{0} document(s) are waiting and will sync automatically once it is back.</p>").format(
				pending_count
			)
			if pending_count
			else _("<p>Queued documents will sync automatically once it is back.</p>")
		)
		message = (
			_("<p>ERPNext cannot reach the Tally gateway.</p>")
			+ backlog
			+ _("<p>Error: {0}</p>").format(frappe.utils.escape_html((error or "")[:500]))
			+ _(
				"<p>Check that TallyPrime is open with the company loaded, and that the "
				"tunnel (ngrok / cloudflared) is running on the client PC.</p>"
			)
			+ _("<p>No action is needed in ERPNext; nothing has been marked as failed.</p>")
		)
		frappe.sendmail(recipients=recipients, subject=subject, message=message, delayed=True)
	except Exception:
		frappe.log_error(title="Tally Connector: notify_endpoint_down failed")


def notify_endpoint_recovered(since: str = "", pending_count: int = 0):
	"""Close the loop, so nobody has to guess whether the earlier alert still applies."""
	try:
		recipients = _manager_emails()
		if not recipients:
			return

		subject = _("Tally gateway is reachable again — sync resumed")
		message = (
			_("<p>ERPNext can reach the Tally gateway again.</p>")
			+ (_("<p>The outage started at {0}.</p>").format(frappe.utils.escape_html(since)) if since else "")
			+ (
				_("<p>{0} queued document(s) are being pushed now.</p>").format(pending_count)
				if pending_count
				else ""
			)
		)
		frappe.sendmail(recipients=recipients, subject=subject, message=message, delayed=True)
	except Exception:
		frappe.log_error(title="Tally Connector: notify_endpoint_recovered failed")


def alerts_stopped() -> bool:
	"""Tally Settings > Stop Email Alerts. Read raw, so a site that has not migrated yet keeps its emails."""
	rows = frappe.db.sql(
		"select value from `tabSingles` where doctype = 'Tally Settings' and field = 'stop_email_alerts'"
	)
	return bool(rows and cint(rows[0][0]))


def _manager_emails() -> list[str]:
	"""Every alert in this module asks here first; an empty list means no email is sent."""
	if alerts_stopped():
		return []
	roles = ("Accounts Manager", "System Manager")
	users = frappe.get_all(
		"Has Role",
		filters={"role": ("in", roles), "parenttype": "User"},
		pluck="parent",
	)
	emails = []
	for user in set(users):
		if user in {"Administrator", "Guest"}:
			continue
		enabled = frappe.db.get_value("User", user, ["enabled", "email"], as_dict=True)
		if enabled and enabled.enabled and enabled.email:
			emails.append(enabled.email)
	return sorted(set(emails))
