# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Scheduler jobs for Tunnel Direct Push retries, health, and XML retention."""

from __future__ import annotations

from datetime import timedelta

import frappe
from frappe.utils import add_days, now_datetime

from tally_connector.tally_connector.sync.outbox import enqueue_process_sync_log, get_settings
from tally_connector.tally_connector.tally_client import TallyClient


def retry_due_sync_logs():
	"""Every 5 minutes: enqueue Pending Sync Logs that are due for retry."""
	settings = get_settings()
	if not settings or not settings.enabled:
		return

	now = now_datetime()
	_recover_stuck_in_progress(now)

	rows = frappe.get_all(
		"Tally Sync Log",
		filters={
			"status": "Pending",
			"direction": "ERPNext to Tally",
		},
		fields=["name", "next_retry_on", "attempts", "request_xml"],
		order_by="modified asc",
		limit=100,
	)

	for row in rows:
		if not row.request_xml:
			continue
		attempts = int(row.attempts or 0)
		# Fresh Pending (attempts=0, no next_retry) is enqueued on submit — skip stampede
		if row.next_retry_on is None and attempts == 0:
			continue
		if row.next_retry_on and row.next_retry_on > now:
			continue
		enqueue_process_sync_log(row.name)


def _recover_stuck_in_progress(now):
	"""If a worker died mid-push, reset In Progress older than 10 minutes to Pending."""
	cutoff = now - timedelta(minutes=10)
	stuck = frappe.get_all(
		"Tally Sync Log",
		filters={
			"status": "In Progress",
			"direction": "ERPNext to Tally",
			"modified": ("<", cutoff),
		},
		pluck="name",
		limit=50,
	)
	for name in stuck:
		frappe.db.set_value(
			"Tally Sync Log",
			name,
			{
				"status": "Pending",
				"next_retry_on": now,
				"error_message": "Recovered stuck In Progress row",
			},
			update_modified=False,
		)
	if stuck:
		frappe.db.commit()


def check_tunnel_health():
	"""Hourly lightweight Export; update Settings connection_status."""
	settings = get_settings()
	if not settings or not settings.enabled:
		return
	if not (settings.tally_base_url or "").strip():
		return

	client = TallyClient.from_settings(settings)
	result = client.test_connection(expected_company=settings.tally_company or "")
	if result.ok:
		company = result.company or settings.tally_company or "unknown"
		msg = f"Health OK at {client.endpoint}. Open company: {company}"
		frappe.db.set_single_value("Tally Settings", "connection_status", msg, update_modified=False)
	else:
		msg = f"Health check failed: {result.error or 'unknown error'}"
		frappe.db.set_single_value("Tally Settings", "connection_status", msg, update_modified=False)


def purge_synced_xml():
	"""Daily: clear request/response XML on old Synced rows (keep Failed longer)."""
	settings = get_settings()
	days = int(getattr(settings, "xml_retention_days", None) or 30) if settings else 30
	cutoff = add_days(now_datetime(), -days)
	failed_cutoff = add_days(now_datetime(), -(days * 3))

	synced = frappe.get_all(
		"Tally Sync Log",
		filters={
			"status": "Synced",
			"synced_on": ("<", cutoff),
		},
		fields=["name", "request_xml", "response_xml"],
		limit=500,
	)
	for row in synced:
		if not (row.request_xml or row.response_xml):
			continue
		frappe.db.set_value(
			"Tally Sync Log",
			row.name,
			{"request_xml": "", "response_xml": ""},
			update_modified=False,
		)

	failed = frappe.get_all(
		"Tally Sync Log",
		filters={
			"status": "Failed",
			"modified": ("<", failed_cutoff),
		},
		fields=["name", "request_xml", "response_xml"],
		limit=200,
	)
	for row in failed:
		if not (row.request_xml or row.response_xml):
			continue
		frappe.db.set_value(
			"Tally Sync Log",
			row.name,
			{"request_xml": "", "response_xml": ""},
			update_modified=False,
		)

	if synced or failed:
		frappe.db.commit()
