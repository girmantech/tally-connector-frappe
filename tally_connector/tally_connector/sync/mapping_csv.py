# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""CSV export/import for Tally Ledger Map. Accountants fill tally_ledger_name in Excel."""

from __future__ import annotations

import csv
import io

import frappe
from frappe import _
from frappe.utils import now_datetime

from tally_connector.tally_connector.sync.mapping import (
	get_mirror_ledger,
	iter_erp_records,
	tally_company_from_settings,
)
from tally_connector.tally_connector.sync.matching import MAPPED, UNMAPPED
from tally_connector.tally_connector.sync.outbox import get_settings

CSV_COLUMNS = [
	"erp_doctype",
	"erp_name",
	"erp_company",
	"display_name",
	"gstin",
	"status",
	"tally_ledger_name",
	"tally_parent_group",
	"mapping_source",
	"match_note",
]

REVIEW_STATUSES = frozenset({"Unmapped", "Ambiguous", "Conflict"})


def export_mapping_csv(*, tally_company: str | None = None, erp_company: str | None = None) -> str:
	"""Unmapped / Ambiguous / Conflict rows, plus ERPNext records that have no map yet."""
	settings = get_settings()
	company = tally_company or tally_company_from_settings(settings)
	erp_company = erp_company or (getattr(settings, "erpnext_company", None) or "")

	buf = io.StringIO()
	writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, extrasaction="ignore")
	writer.writeheader()

	seen: set[tuple[str, str]] = set()
	maps = frappe.get_all(
		"Tally Ledger Map",
		filters={"tally_company": company, "status": ("in", list(REVIEW_STATUSES))},
		fields=[
			"erp_doctype",
			"erp_name",
			"erp_company",
			"status",
			"tally_ledger_name",
			"tally_parent_group",
			"mapping_source",
			"match_note",
		],
		limit=10000,
	)
	for row in maps:
		seen.add((row.erp_doctype, row.erp_name))
		writer.writerow(
			{
				"erp_doctype": row.erp_doctype,
				"erp_name": row.erp_name,
				"erp_company": row.erp_company or "",
				"display_name": "",
				"gstin": "",
				"status": row.status or "",
				"tally_ledger_name": row.tally_ledger_name or "",
				"tally_parent_group": row.tally_parent_group or "",
				"mapping_source": row.mapping_source or "",
				"match_note": row.match_note or "",
			}
		)

	for erp in iter_erp_records(erp_company or None):
		key = (erp.doctype, erp.name)
		if key in seen:
			continue
		if existing_map_is_mapped(company, erp.doctype, erp.name):
			continue
		writer.writerow(
			{
				"erp_doctype": erp.doctype,
				"erp_name": erp.name,
				"erp_company": erp.company,
				"display_name": erp.display_name,
				"gstin": erp.gstin,
				"status": UNMAPPED,
				"tally_ledger_name": erp.override_name,
				"tally_parent_group": "",
				"mapping_source": "",
				"match_note": "No map row yet",
			}
		)
		seen.add(key)

	return buf.getvalue()


def existing_map_is_mapped(tally_company: str, doctype: str, name: str) -> bool:
	status = frappe.db.get_value(
		"Tally Ledger Map",
		{"tally_company": tally_company, "erp_doctype": doctype, "erp_name": name},
		"status",
	)
	return status == MAPPED


def import_mapping_csv(content: str, *, tally_company: str | None = None) -> dict:
	company = tally_company or tally_company_from_settings()
	reader = csv.DictReader(io.StringIO(content or ""))
	if not reader.fieldnames or "erp_doctype" not in reader.fieldnames or "erp_name" not in reader.fieldnames:
		frappe.throw(_("CSV must include erp_doctype and erp_name columns."))

	stats = {"mapped": 0, "conflict": 0, "skipped": 0, "rows": 0}
	for raw in reader:
		row = {k: (v or "").strip() for k, v in raw.items() if k}
		if not row.get("erp_doctype") or not row.get("erp_name"):
			stats["skipped"] += 1
			continue
		stats["rows"] += 1
		outcome = _apply_import_row(row, company)
		stats[outcome] += 1
	return stats


def _save_map(doc) -> None:
	doc.flags.ignore_links = True
	doc.save(ignore_permissions=True)


def _apply_import_row(row: dict, tally_company: str) -> str:
	doctype = row["erp_doctype"]
	name = row["erp_name"]
	ledger_name = row.get("tally_ledger_name") or ""
	if not ledger_name:
		return "skipped"

	mirror = get_mirror_ledger(tally_company, ledger_name)
	map_name = frappe.db.get_value(
		"Tally Ledger Map",
		{"tally_company": tally_company, "erp_doctype": doctype, "erp_name": name},
		"name",
	)
	if map_name:
		doc = frappe.get_doc("Tally Ledger Map", map_name)
	else:
		doc = frappe.new_doc("Tally Ledger Map")
		doc.tally_company = tally_company
		doc.erp_doctype = doctype
		doc.erp_name = name
	doc.erp_company = row.get("erp_company") or doc.erp_company

	if not mirror:
		doc.status = "Conflict"
		doc.tally_ledger_name = ledger_name
		doc.mapping_source = "CSV Import"
		doc.match_note = f"'{ledger_name}' is not in the Tally ledger mirror. Discover first."
		_save_map(doc)
		return "conflict"

	taken = frappe.db.get_value(
		"Tally Ledger Map",
		{
			"tally_company": tally_company,
			"tally_ledger_name": ledger_name,
			"status": MAPPED,
		},
		["name", "erp_doctype", "erp_name"],
		as_dict=True,
	)
	own_name = doc.name if not doc.is_new() else ""
	if taken and taken.name != own_name and not (taken.erp_doctype == doctype and taken.erp_name == name):
		doc.status = "Conflict"
		doc.tally_ledger_name = ledger_name
		doc.mapping_source = "CSV Import"
		doc.match_note = (
			f"Tally ledger '{ledger_name}' is already mapped to {taken.erp_doctype} {taken.erp_name}"
		)
		_save_map(doc)
		return "conflict"

	doc.status = MAPPED
	doc.mapping_source = "CSV Import"
	doc.tally_ledger_name = mirror.ledger_name
	doc.tally_masterid = mirror.tally_masterid
	doc.tally_parent_group = mirror.parent_group
	doc.last_verified_on = now_datetime()
	doc.match_note = row.get("match_note") or "CSV import"
	_save_map(doc)
	return "mapped"
