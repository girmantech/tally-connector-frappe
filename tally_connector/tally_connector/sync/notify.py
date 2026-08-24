# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Notify Accounts / System Managers on permanent or auth sync failures."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import get_url_to_form


def notify_sync_failure(log_name: str, error: str):
	try:
		recipients = _manager_emails()
		if not recipients:
			return

		log = frappe.get_doc("Tally Sync Log", log_name)
		link = get_url_to_form("Tally Sync Log", log_name)
		subject = _("Tally sync failed: {0} {1}").format(log.reference_doctype, log.reference_name)
		# Never include tunnel secrets / auth header values
		message = _(
			"<p>Tally sync failed for <b>{0}</b> <b>{1}</b>.</p>"
			"<p>Sync Log: <a href=\"{2}\">{3}</a></p>"
			"<p>Error: {4}</p>"
			"<p>Check Tally Settings (URL, tunnel auth) and that Tally + tunnel are running.</p>"
		).format(
			frappe.utils.escape_html(log.reference_doctype),
			frappe.utils.escape_html(log.reference_name),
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


def _manager_emails() -> list[str]:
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
