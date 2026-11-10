# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Fetch Tally company names and merge them into Tally Settings without wiping maps."""

from __future__ import annotations


def merge_company_maps(existing: list[dict] | None, fetched_names: list[str]) -> tuple[list[dict], list[str]]:
	"""Keep existing ERPNext maps and Enabled; append new Tally names; never drop rows."""
	by_name: dict[str, dict] = {}
	order: list[str] = []
	for row in existing or []:
		name = (row.get("tally_company") or "").strip()
		if not name or name in by_name:
			continue
		by_name[name] = {
			"tally_company": name,
			"erpnext_company": (row.get("erpnext_company") or "").strip() or None,
			"enabled": 1 if _as_enabled(row.get("enabled", 0)) else 0,
		}
		order.append(name)

	added: list[str] = []
	for raw in fetched_names:
		name = (raw or "").strip()
		if not name or name in by_name:
			continue
		by_name[name] = {"tally_company": name, "erpnext_company": None, "enabled": 0}
		order.append(name)
		added.append(name)

	return [by_name[name] for name in order], added


def fetch_and_merge_companies(existing_rows=None, tally_base_url=None) -> dict:
	import frappe
	from frappe import _

	from tally_connector.tally_connector.sync.outbox import get_settings
	from tally_connector.tally_connector.tally_client import TallyClient, validate_gateway_url
	from tally_connector.tally_connector.xml_builder import build_companies_collection_xml
	from tally_connector.tally_connector.xml_reader import parse_companies

	settings = get_settings()
	if not settings:
		frappe.throw(_("Tally Settings not found."))
	settings.check_permission("write")

	if tally_base_url:
		settings.tally_base_url = tally_base_url

	if not (settings.tally_base_url or "").strip():
		frappe.throw(_("Tally Base URL is required to fetch companies."))

	try:
		validate_gateway_url(settings.tally_base_url)
	except ValueError as exc:
		frappe.throw(str(exc))

	if isinstance(existing_rows, str):
		existing_rows = frappe.parse_json(existing_rows)

	client = TallyClient.from_settings(settings)
	result = client.post_xml(build_companies_collection_xml())
	if not result.ok:
		frappe.throw(_("Could not list Tally companies: {0}").format(result.error or "unknown error"))

	fetched = [record.name for record in parse_companies(result.raw or "")]
	current = _rows_from_form_or_settings(existing_rows, settings)
	merged, added = merge_company_maps(current, fetched)

	settings.set("tally_companies", [])
	for row in merged:
		settings.append("tally_companies", row)
	settings.save()

	if not fetched:
		message = _("Tally listed no companies. Only loaded companies appear in this list.")
	elif added:
		message = _("Fetched {0} company(ies) from Tally; added {1}.").format(len(fetched), len(added))
	else:
		message = _("Fetched {0} company(ies) from Tally; table already had them.").format(len(fetched))

	return {
		"ok": True,
		"fetched": fetched,
		"added": added,
		"rows": merged,
		"message": message,
	}


def _rows_from_form_or_settings(existing_rows, settings) -> list[dict]:
	if existing_rows:
		return [_row_fields(row) for row in existing_rows]
	return [_row_fields(row) for row in (settings.get("tally_companies") or [])]


def _row_fields(row) -> dict:
	return {
		"tally_company": row.get("tally_company"),
		"erpnext_company": row.get("erpnext_company"),
		"enabled": row.get("enabled", 0),
	}


def _as_enabled(value) -> bool:
	return value not in (None, "", False, 0, "0", "false", "False")
