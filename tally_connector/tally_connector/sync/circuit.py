# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Endpoint circuit breaker.

Without this, an unreachable tunnel produces one failed HTTP call *per queued document*
every retry cycle, and one alert email per document. With a few hundred vouchers in an
end-of-day batch that is a few hundred pointless calls through a dead tunnel and an inbox
full of duplicates describing a single problem.

So endpoint availability is tracked once, for the site, rather than rediscovered by every
row: the first row to find the gateway down opens the circuit, subsequent rows skip
without attempting, and a single probe closes it again.

State lives in the cache rather than a DocType field, because Phase 0A deliberately adds
no schema. A cache flush loses the outage state, which costs one extra probe and no
correctness -- the circuit fails open.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import now_datetime

CIRCUIT_TTL_SEC = 7 * 24 * 60 * 60


def _key() -> str:
	return f"tally_endpoint_down:{frappe.local.site}"


def circuit_state() -> dict | None:
	"""Current outage record, or None when the endpoint is believed healthy."""
	try:
		return frappe.cache().get_value(_key())
	except Exception:
		return None


def is_open() -> bool:
	return bool(circuit_state())


def open_circuit(error: str) -> bool:
	"""
	Record the gateway as unreachable.

	Returns True only for the transition into an outage, so callers can alert once
	instead of once per queued document.
	"""
	try:
		existing = circuit_state()
		if existing:
			existing["failures"] = int(existing.get("failures") or 0) + 1
			existing["last_error"] = (error or "")[:500]
			existing["last_seen_down"] = str(now_datetime())
			frappe.cache().set_value(_key(), existing, expires_in_sec=CIRCUIT_TTL_SEC)
			return False

		frappe.cache().set_value(
			_key(),
			{
				"since": str(now_datetime()),
				"last_seen_down": str(now_datetime()),
				"failures": 1,
				"last_error": (error or "")[:500],
			},
			expires_in_sec=CIRCUIT_TTL_SEC,
		)
		return True
	except Exception:
		frappe.log_error(title="Tally Connector: open_circuit failed")
		return False


def close_circuit() -> dict | None:
	"""
	Mark the gateway healthy again.

	Returns the outage record that just ended, or None if there was no outage, so the
	caller can report recovery and drain the backlog.
	"""
	try:
		existing = circuit_state()
		if not existing:
			return None
		frappe.cache().delete_value(_key())
		return existing
	except Exception:
		frappe.log_error(title="Tally Connector: close_circuit failed")
		return None


def describe() -> str:
	"""Short human-readable outage summary for Settings / alerts."""
	state = circuit_state()
	if not state:
		return ""
	return _("Tally gateway unreachable since {0} ({1} failed attempts). Last error: {2}").format(
		state.get("since") or "?",
		state.get("failures") or 0,
		state.get("last_error") or "unknown",
	)
