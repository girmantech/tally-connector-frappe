# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""
Is the Tally company loaded? Asked before any request that names it.

A request with SVCURRENTCOMPANY set to a company Tally has not loaded does not fail: Tally hangs on it and
every later request queues behind it. This check names no company, answers at once (live, 2026-12-07) and
also returns the company's voucher alteration counter (AltVchId), which the payment pull uses.
"""

from __future__ import annotations

from frappe import _

from tally_connector.tally_connector.xml_builder import build_company_counters_xml
from tally_connector.tally_connector.xml_reader import inspect_response, parse_company_counters


def company_counter(client, tally_company: str) -> tuple[int, str]:
	"""(AltVchId of the company, error). The error says whether Tally did not answer or the company is not loaded."""
	result = client.post_xml(build_company_counters_xml())
	raw = result.raw or ""
	if not result.ok:
		return 0, result.error or _("Tally gave no answer")
	unreadable, _repairs = inspect_response(raw)
	if unreadable:
		return 0, _("Tally sent an unusable reply: {0}").format(unreadable)
	counters = parse_company_counters(raw)
	wanted = (tally_company or "").strip().casefold()
	for name, value in counters.items():
		if name.casefold() == wanted:
			return value, ""
	return 0, not_loaded_message(tally_company, sorted(counters))


def not_loaded_message(tally_company: str, loaded: list[str]) -> str:
	return _("Company '{0}' is not loaded in Tally (loaded: {1}). Load it in Tally; nothing was asked of it.").format(
		tally_company, ", ".join(loaded) or _("none")
	)


def company_not_loaded(error: str) -> bool:
	return "is not loaded in Tally" in (error or "")
