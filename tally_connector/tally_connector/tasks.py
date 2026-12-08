# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Scheduler jobs for Tunnel Direct Push retries, health, and XML retention."""

from __future__ import annotations

from datetime import timedelta

import frappe
from frappe.utils import add_days, now_datetime

from tally_connector.tally_connector.sync import circuit, routing
from tally_connector.tally_connector.sync.outbox import (
	enqueue_process_sync_log,
	get_settings,
	on_endpoint_reachable,
	on_endpoint_unreachable,
)
from tally_connector.tally_connector.tally_client import TallyClient

ORPHAN_GRACE_MINUTES = 10


def retry_due_sync_logs():
	"""Every 5 minutes: enqueue Pending Sync Logs that are due for retry."""
	settings = get_settings()
	if not settings or not settings.enabled:
		return

	now = now_datetime()
	_recover_stuck_in_progress(now)

	# While the gateway is down, probe once rather than enqueueing the whole backlog.
	# The probe closes the circuit on success, which drains the backlog immediately.
	if circuit.is_open():
		if not _probe_endpoint(settings):
			return

	rows = frappe.get_all(
		"Tally Sync Log",
		filters={
			"status": "Pending",
			"direction": "ERPNext to Tally",
		},
		fields=["name", "next_retry_on", "attempts", "request_xml", "creation"],
		order_by="modified asc",
		limit=100,
	)

	orphan_cutoff = now - timedelta(minutes=ORPHAN_GRACE_MINUTES)
	for row in rows:
		if not row.request_xml:
			continue
		attempts = int(row.attempts or 0)
		if row.next_retry_on is None and attempts == 0:
			# Fresh Pending is enqueued on submit, so skipping it here avoids a stampede.
			# But if the submit-time enqueue never ran (worker down, Redis blip, or the
			# request errored after commit) nothing else would ever pick this row up, so
			# anything past the grace window is treated as orphaned and recovered.
			if row.creation and row.creation > orphan_cutoff:
				continue
			frappe.logger("tally").warning(
				f"Tally Connector: recovering orphaned Sync Log {row.name} "
				f"(Pending since {row.creation}, never attempted)"
			)
		elif row.next_retry_on and row.next_retry_on > now:
			continue
		enqueue_process_sync_log(row.name)


def _probe_endpoint(settings) -> bool:
	"""Single lightweight check of a gateway believed to be down. True when healthy."""
	client = TallyClient.from_settings(settings)
	result = client.test_connection(expected_company=settings.tally_company or "")
	if result.ok:
		on_endpoint_reachable()
		return True
	circuit.open_circuit(result.error or "Tally gateway unreachable")
	return False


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
		frappe.db.commit()  # nosemgrep: frappe-manual-commit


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
		# Closes the circuit and drains the backlog if this ends an outage.
		on_endpoint_reachable()
		company = result.company or settings.tally_company or "unknown"
		msg = f"Health OK at {client.endpoint}. Open company: {company}"
		frappe.db.set_single_value("Tally Settings", "connection_status", msg, update_modified=False)
		return

	# A failed health check is itself evidence the gateway is down, so it opens the
	# circuit rather than only writing a status string nobody is watching.
	on_endpoint_unreachable(result.error or "Health check failed")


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

	# The history rows keep who/when/result forever; only their XML is trimmed with the parent's.
	for row in [*synced, *failed]:
		frappe.db.sql(
			"UPDATE `tabTally Sync Event` SET request_xml = '', response_xml = '' "
			"WHERE parenttype = 'Tally Sync Log' AND parent = %s",
			row.name,
		)

	if synced or failed:
		frappe.db.commit()  # nosemgrep: frappe-manual-commit


def discover_tally_masters():
	"""Daily: refresh the Tally ledger/group mirror when the connector is enabled."""
	settings = get_settings()
	if not settings or not settings.enabled:
		return
	from tally_connector.tally_connector.sync.discovery import run_discovery


	def discover():
		try:
			run_discovery(settings)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
		except Exception:
			frappe.log_error(title="Tally Connector: scheduled discovery failed")

	routing.for_each(discover)
