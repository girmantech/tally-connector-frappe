# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Classify Tally / tunnel failures and compute retry backoff."""

from __future__ import annotations

from datetime import timedelta

from frappe.utils import now_datetime

from tally_connector.tally_connector.tally_client import (
	ERROR_AUTH,
	ERROR_PERMANENT,
	ERROR_TRANSIENT,
	TallyResponse,
)

# Minutes between retries by attempt index (1-based after increment)
RETRY_BACKOFF_MINUTES = (1, 2, 5, 15, 30, 60)
MAX_ATTEMPTS = 10


def classify_failure(result: TallyResponse) -> str:
	"""Return ERROR_TRANSIENT | ERROR_AUTH | ERROR_PERMANENT."""
	if result.error_kind in {ERROR_TRANSIENT, ERROR_AUTH, ERROR_PERMANENT}:
		return result.error_kind

	status = result.http_status
	if status in (401, 403):
		return ERROR_AUTH
	if status in (502, 503, 504) or (status is not None and status >= 500):
		return ERROR_TRANSIENT

	err = (result.error or "").lower()
	raw = (result.raw or "").lower()
	if any(
		token in err or token in raw
		for token in (
			"timeout",
			"timed out",
			"connection refused",
			"connection reset",
			"could not reach",
			"temporarily",
			"502",
			"503",
			"504",
			"offline",
			"err_ngrok",
			"tunnel endpoint is offline",
			"will retry",
		)
	):
		return ERROR_TRANSIENT

	# ngrok free offline page is often HTTP 404 + HTML
	if result.http_status == 404 and ("ngrok" in raw or "offline" in err):
		return ERROR_TRANSIENT

	if "401" in err or "403" in err or "tunnel auth" in err or "check tunnel auth" in err:
		return ERROR_AUTH

	return ERROR_PERMANENT


def next_retry_datetime(attempts: int):
	"""Exponential-ish backoff from RETRY_BACKOFF_MINUTES based on attempt count."""
	idx = max(0, min(attempts - 1, len(RETRY_BACKOFF_MINUTES) - 1))
	minutes = RETRY_BACKOFF_MINUTES[idx]
	return now_datetime() + timedelta(minutes=minutes)


def should_give_up(attempts: int) -> bool:
	return attempts >= MAX_ATTEMPTS
