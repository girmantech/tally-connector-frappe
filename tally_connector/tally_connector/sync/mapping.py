# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Tally Ledger Map helpers and voucher preflight."""

from __future__ import annotations

import hashlib
import re

import frappe
from frappe import _
from frappe.utils import now_datetime

from tally_connector.tally_connector.sync.matching import (
	MAPPED,
	ErpRecord,
	MatchDecision,
	match_erp_record,
)
from tally_connector.tally_connector.sync.outbox import MappingError, get_settings
from tally_connector.tally_connector.xml_reader import LedgerRecord

PROTECTED_SOURCES = frozenset({"Manual", "CSV Import", "Created by Connector"})

TAX_GROUP = "Duties & Taxes"
# India Compliance's GST type -> the GSTDUTYHEAD Tally stores, as read from POC (verified on TallyPrime).
GST_DUTY_HEADS = {"cgst": "CGST", "sgst": "SGST/UTGST", "igst": "IGST"}


def make_unique_key(*parts: str) -> str:
	raw = "::".join(p or "" for p in parts)
	if len(raw) <= 140:
		return raw
	return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def tally_company_from_settings(settings=None) -> str:
	settings = settings or get_settings()
	company = (getattr(settings, "tally_company", None) or "").strip() if settings else ""
	if not company:
		raise MappingError(_("Set Tally Company Name in Tally Settings."))
	return company


def get_mapped_ledger_name(doctype: str, name: str, tally_company: str | None = None) -> str:
	if not doctype or not name:
		return ""
	company = tally_company or tally_company_from_settings()
	return (
		frappe.db.get_value(
			"Tally Ledger Map",
			{
				"tally_company": company,
				"erp_doctype": doctype,
				"erp_name": name,
				"status": MAPPED,
			},
			"tally_ledger_name",
		)
		or ""
	)


def ledger_group_chain(tally_company: str, ledger_name: str) -> list[str] | None:
	"""Ledger's parent group and its ancestors, from the discovery mirror. None if the ledger is not mirrored."""
	parent = frappe.db.get_value(
		"Tally Ledger", {"tally_company": tally_company, "ledger_name": ledger_name}, "parent_group"
	)
	if parent is None:
		return None
	chain: list[str] = []
	while parent and parent not in chain:
		chain.append(parent)
		# Top-level groups report their parent as "\x04 Primary", which is not a mirrored group.
		parent = frappe.db.get_value(
			"Tally Group", {"tally_company": tally_company, "group_name": parent}, "parent_group"
		)
	return chain


def assert_gst_ledgers(rows: list[tuple[str, str, str]], tally_company: str) -> None:
	"""
	Each GST tax row must reach a Tally ledger under Duties & Taxes of the same duty.
	Tally accepts a voucher with CGST on an IGST or expense ledger, and the return is then wrong.

	rows: (gst_tax_type, account, ledger). A row with no gst_tax_type is not GST to ERPNext
	(freight, TDS, or India Compliance not in use) and is not checked.
	"""
	for gst_tax_type, account, ledger in rows:
		tax = re.sub(r"_(rcm|refund)$", "", gst_tax_type or "")
		if not tax:
			continue
		values = frappe.db.get_value(
			"Tally Ledger", {"tally_company": tally_company, "ledger_name": ledger}, ["tax_type", "gst_duty_head"]
		)
		chain = ledger_group_chain(tally_company, ledger)
		if not values or not values[0] or chain is None:
			raise MappingError(
				_(
					"Tally ledger '{0}' (mapped from {1}) has no tax details in the ledger mirror. "
					"Run Discover Ledgers in Tally Settings."
				).format(ledger, account)
			)
		if TAX_GROUP not in chain:
			raise MappingError(
				_("{0} is GST, so its Tally ledger must be under {1}: '{2}' is under {3}.").format(
					account, TAX_GROUP, ledger, chain[0] if chain else "?"
				)
			)
		head = values[1] or ""
		# Cess: no cess ledger on POC yet, so its exact GSTDUTYHEAD text is not known (verified on TallyPrime).
		matches = "cess" in head.casefold() if tax.startswith("cess") else head == GST_DUTY_HEADS.get(tax, head)
		if not matches:
			raise MappingError(
				_("{0} is {1}, but its Tally ledger '{2}' has GST duty head '{3}'.").format(
					account, tax.upper(), ledger, head or _("none")
				)
			)


def get_mapped_godown(warehouse: str, tally_company: str | None = None) -> str:
	"""The Tally godown a Warehouse maps to, or "" when no row exists ."""
	company = tally_company or tally_company_from_settings()
	return (
		frappe.db.get_value(
			"Tally Godown Map", {"tally_company": company, "warehouse": warehouse}, "tally_godown_name"
		)
		or ""
	)


def resolve_godown(warehouse: str, tally_company: str) -> str:
	"""
	The godown for a stock line. "" means the default godown.

	A company with no Godown Map rows has not started mapping, so its vouchers stay as they
	were. Once it has rows, a Warehouse without one is refused: guessing would put stock in
	the wrong godown with no error from Tally.
	"""
	if not warehouse:
		return ""
	godown = get_mapped_godown(warehouse, tally_company)
	if godown:
		return godown
	if frappe.db.exists("Tally Godown Map", {"tally_company": tally_company}):
		raise MappingError(
			_("Warehouse {0} is not mapped to a Tally godown. Add it in Tally Godown Map.").format(warehouse)
		)
	return ""


def get_mapped_erp_names(erp_doctype: str, tally_ledger_name: str, tally_company: str) -> list[str]:
	"""Reverse of get_mapped_ledger_name: ERPNext records Mapped to this Tally ledger."""
	if not tally_ledger_name:
		return []
	return frappe.get_all(
		"Tally Ledger Map",
		filters={
			"tally_company": tally_company,
			"erp_doctype": erp_doctype,
			"tally_ledger_name": tally_ledger_name,
			"status": MAPPED,
		},
		pluck="erp_name",
	)


def resolve_mapped_ledgers(
	refs: list[tuple[str, str]],
	*,
	tally_company: str | None = None,
) -> dict[tuple[str, str], str]:
	"""
	Resolve every (doctype, name) through a Mapped row, or fail listing all gaps.

	This is the preflight: never guess a ledger name for a financial posting.
	"""
	company = tally_company or tally_company_from_settings()
	found: dict[tuple[str, str], str] = {}
	missing: list[str] = []
	for doctype, name in refs:
		mapped = get_mapped_ledger_name(doctype, name, company)
		if mapped:
			found[(doctype, name)] = mapped
		else:
			missing.append(f"{doctype} · {name}")
	if missing:
		raise MappingError(
			_(
				"Map these ledgers first: {0}. Open Tally Ledger Map, run Auto-Match, "
				"or import the mapping CSV."
			).format("; ".join(missing))
		)
	return found


def load_mirror_ledgers(tally_company: str) -> list[LedgerRecord]:
	rows = frappe.get_all(
		"Tally Ledger",
		filters={"tally_company": tally_company, "is_present": 1},
		fields=[
			"ledger_name",
			"parent_group",
			"tally_masterid",
			"tally_guid",
			"is_billwise",
			"gstin",
			"opening_balance",
			"aliases",
		],
		limit=10000,
	)
	records = []
	for row in rows:
		aliases = tuple(
			line.strip()
			for line in (row.aliases or "").split("\n")
			if line.strip()
		)
		records.append(
			LedgerRecord(
				name=row.ledger_name,
				parent=row.parent_group or "",
				masterid=row.tally_masterid or "",
				guid=row.tally_guid or "",
				is_billwise=bool(row.is_billwise),
				gstin=row.gstin or "",
				opening_balance=float(row.opening_balance or 0),
				aliases=aliases,
			)
		)
	return records


def mirror_has_ledger(tally_company: str, ledger_name: str) -> bool:
	if not ledger_name:
		return False
	return bool(
		frappe.db.exists(
			"Tally Ledger",
			{"tally_company": tally_company, "ledger_name": ledger_name, "is_present": 1},
		)
	)


def get_mirror_ledger(tally_company: str, ledger_name: str) -> dict | None:
	name = frappe.db.get_value(
		"Tally Ledger",
		{"tally_company": tally_company, "ledger_name": ledger_name, "is_present": 1},
		"name",
	)
	if not name:
		return None
	return frappe.db.get_value(
		"Tally Ledger",
		name,
		["ledger_name", "parent_group", "tally_masterid", "gstin", "is_billwise"],
		as_dict=True,
	)


def existing_map_name(tally_company: str, doctype: str, name: str) -> str:
	return (
		frappe.db.get_value(
			"Tally Ledger Map",
			{"tally_company": tally_company, "erp_doctype": doctype, "erp_name": name},
			"name",
		)
		or ""
	)


def apply_decision(
	erp: ErpRecord,
	decision: MatchDecision,
	tally_company: str,
	*,
	overwrite_protected: bool = False,
) -> str:
	"""Upsert a Map row from a MatchDecision. Returns the Map name."""
	map_name = existing_map_name(tally_company, erp.doctype, erp.name)
	if map_name:
		doc = frappe.get_doc("Tally Ledger Map", map_name)
		if doc.status == MAPPED and doc.mapping_source in PROTECTED_SOURCES and not overwrite_protected:
			return doc.name
		if (
			doc.status == MAPPED
			and doc.mapping_source == "Auto Matched"
			and decision.status != MAPPED
			and not overwrite_protected
		):
			# Keep a previous auto-match unless we have a better Mapped result.
			return doc.name
	else:
		doc = frappe.new_doc("Tally Ledger Map")
		doc.tally_company = tally_company
		doc.erp_doctype = erp.doctype
		doc.erp_name = erp.name

	doc.erp_company = erp.company or doc.erp_company
	doc.status = decision.status
	doc.mapping_source = decision.mapping_source or ""
	doc.tally_ledger_name = decision.tally_ledger_name if decision.status == MAPPED else ""
	doc.tally_masterid = decision.tally_masterid if decision.status == MAPPED else ""
	doc.tally_parent_group = decision.tally_parent_group if decision.status == MAPPED else ""
	note = decision.reason or ""
	if decision.candidates:
		note = (note + " | candidates: " + ", ".join(decision.candidates)).strip(" |")
	doc.match_note = note[:1000]
	if decision.status == MAPPED:
		doc.last_verified_on = now_datetime()
	doc.flags.ignore_links = True
	doc.save(ignore_permissions=True)
	return doc.name


def iter_erp_records(erp_company: str | None = None) -> list[ErpRecord]:
	records: list[ErpRecord] = []
	for doctype, name_field in (("Customer", "customer_name"), ("Supplier", "supplier_name")):
		filters = {}
		if erp_company and frappe.get_meta(doctype).has_field("company"):
			# Customer/Supplier company is optional in many sites.
			pass
		fields = ["name", name_field]
		if frappe.get_meta(doctype).has_field("gstin"):
			fields.append("gstin")
		if frappe.get_meta(doctype).has_field("tally_ledger_name"):
			fields.append("tally_ledger_name")
		for row in frappe.get_all(doctype, filters=filters, fields=fields, limit=10000):
			records.append(
				ErpRecord(
					doctype=doctype,
					name=row.name,
					display_name=(row.get(name_field) or row.name or "").strip(),
					company=erp_company or "",
					gstin=(row.get("gstin") or "").strip(),
					override_name=(row.get("tally_ledger_name") or "").strip(),
				)
			)

	account_filters = {"is_group": 0}
	if erp_company:
		account_filters["company"] = erp_company
	acc_fields = ["name", "account_name", "company"]
	if frappe.get_meta("Account").has_field("tally_ledger_name"):
		acc_fields.append("tally_ledger_name")
	for row in frappe.get_all("Account", filters=account_filters, fields=acc_fields, limit=10000):
		records.append(
			ErpRecord(
				doctype="Account",
				name=row.name,
				display_name=(row.account_name or row.name or "").strip(),
				company=row.company or erp_company or "",
				override_name=(row.get("tally_ledger_name") or "").strip(),
			)
		)
	return records


def run_auto_match(*, tally_company: str | None = None, erp_company: str | None = None) -> dict:
	settings = get_settings()
	company = tally_company or tally_company_from_settings(settings)
	erp_company = erp_company or (getattr(settings, "erpnext_company", None) or "")
	ledgers = load_mirror_ledgers(company)
	if not ledgers:
		frappe.throw(_("Discover Tally ledgers first (Tally Settings → Discover Ledgers)."))

	stats = {"mapped": 0, "unmapped": 0, "ambiguous": 0, "skipped": 0, "total": 0}
	for erp in iter_erp_records(erp_company or None):
		stats["total"] += 1
		decision = match_erp_record(erp, ledgers)
		apply_decision(erp, decision, company)
		key = decision.status.lower()
		if key in stats:
			stats[key] += 1
		else:
			stats["skipped"] += 1
	return stats
