# Copyright (c) 2026, GirmanTech and contributors
# For license information, please see license.txt

"""Tally Ledger Map helpers and voucher preflight."""

from __future__ import annotations

import hashlib
import re

import frappe
from frappe import _
from frappe.utils import flt, now_datetime

from tally_connector.tally_connector.sync.matching import (
	AMBIGUOUS,
	MAPPED,
	ErpRecord,
	MatchDecision,
	match_erp_record,
	normalize_name,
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
			"Tally Ledger",
			{"tally_company": tally_company, "ledger_name": ledger},
			["tax_type", "gst_duty_head"],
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
		matches = (
			"cess" in head.casefold() if tax.startswith("cess") else head == GST_DUTY_HEADS.get(tax, head)
		)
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


RATE_MAP_DOCTYPE = "Tally Tax Ledger Map"
RATE_PRECISION = 3


def row_rate_shares(doc, tax) -> list[tuple[float, float]]:
	"""
	(GST rate, part of the row's base tax amount) for one tax row. An invoice with items at
	9% and 2.5% has one CGST row; ERPNext keeps the item-wise breakup in item_wise_tax_details. The
	breakup only gives the proportions (its currency is not relied on); the parts add up exactly to
	the row's base amount, the rounding difference going to the largest part. A row with no breakup
	is one part at the row's rate.
	"""
	total = flt(tax.base_tax_amount_after_discount_amount, 2)
	by_rate: dict[float, float] = {}
	for detail in doc.get("item_wise_tax_details") or []:
		if tax.get("name") and detail.get("tax_row") == tax.name:
			rate = flt(detail.rate, RATE_PRECISION)
			by_rate[rate] = by_rate.get(rate, 0.0) + flt(detail.amount)
	weight = sum(by_rate.values())
	if len(by_rate) <= 1 or not weight:
		return [(next(iter(by_rate), flt(tax.get("rate"), RATE_PRECISION)), total)]
	ordered = sorted(by_rate.items(), key=lambda pair: abs(pair[1]))
	parts, allotted = [], 0.0
	for index, (rate, amount) in enumerate(ordered):
		part = flt(total - allotted, 2) if index == len(ordered) - 1 else flt(total * amount / weight, 2)
		allotted += part
		parts.append((rate, part))
	return parts


def rate_ledgers(account: str, tally_company: str) -> dict[float, str]:
	"""The Tally ledger for each GST rate of one tax account (Tally Tax Ledger Map), {} when it has none."""
	return {
		flt(row.gst_rate, RATE_PRECISION): row.tally_ledger_name
		for row in frappe.get_all(
			RATE_MAP_DOCTYPE,
			filters={"tally_company": tally_company, "account": account},
			fields=["gst_rate", "tally_ledger_name"],
		)
	}


def resolve_tax_lines(doc, taxes, tally_company: str) -> list[list[tuple[str, float]]]:
	"""
	For each tax row, in order: [(Tally ledger, base amount)]. A rate with a Tally Tax Ledger Map row
	goes to that ledger (a client keeps "CGST Purchase @ 9%" and the like); any other part goes to the
	account's own Tally Ledger Map row, resolved together through resolve_mapped_ledgers, so an
	account with no rate rows behaves exactly as before and every gap is listed at once.
	"""
	plans, needs_default = [], set()
	for tax in taxes:
		by_rate = rate_ledgers(tax.account_head, tally_company)
		if by_rate:
			plan = [(by_rate.get(rate), amount) for rate, amount in row_rate_shares(doc, tax)]
		else:
			plan = [(None, flt(tax.base_tax_amount_after_discount_amount, 2))]
		if any(ledger is None for ledger, _amount in plan):
			needs_default.add(("Account", tax.account_head))
		plans.append((tax, plan))
	defaults = (
		resolve_mapped_ledgers(sorted(needs_default), tally_company=tally_company) if needs_default else {}
	)
	resolved = []
	for tax, plan in plans:
		parts: dict[str, float] = {}
		for ledger, amount in plan:
			ledger = ledger or defaults[("Account", tax.account_head)]
			parts[ledger] = flt(parts.get(ledger, 0.0) + amount, 2)
		resolved.append(list(parts.items()))
	return resolved


# GST Settings account type -> the word a client-style rate ledgers carry ("CGST Purchase @ 9%").
GST_ACCOUNT_SIDE = {
	"Input": "purchase",
	"Purchase Reverse Charge": "purchase",
	"Output": "sales",
	"Sales Reverse Charge": "sales",
	"Output Refund": "sales",
}
# Reverse charge accounts take only a ledger named for reverse charge, and the others never take one: an RCM
# account matched to the regular "CGST Purchase @ 9%" would post its tax as ordinary input credit.
REVERSE_CHARGE_ACCOUNT_TYPES = {"Purchase Reverse Charge", "Sales Reverse Charge"}
REVERSE_CHARGE_NAME = re.compile(r"\brcm\b|reverse", re.IGNORECASE)
GST_ACCOUNT_HEADS = {
	"cgst_account": "CGST",
	"sgst_account": "SGST/UTGST",
	"igst_account": "IGST",
	"cess_account": "Cess",
}


def suggest_rate_maps(tally_company: str, erp_company: str = "") -> dict:
	"""
	Auto-Match for rate-wise GST ledgers. For each GST account of GST Settings and each rate a Tally GST
	ledger carries (Percentage of Calculation), the one ledger with the same duty head, that rate and
	"Purchase" or "Sales" in its name, as the account's side. Two such ledgers: left for a person.
	A reverse charge account takes only a ledger with "RCM" or "Reverse" in its name; no such ledger: left
	for a person. Existing rows, typed by hand or not, are kept.
	"""
	stats = {"created": 0, "ambiguous": 0, "kept": 0}
	if not frappe.db.exists("DocType", "GST Account"):
		return stats
	ledgers = frappe.get_all(
		"Tally Ledger",
		filters={"tally_company": tally_company, "is_present": 1, "tax_type": "GST", "tax_rate": [">", 0]},
		fields=["ledger_name", "gst_duty_head", "tax_rate"],
	)
	filters = {"parenttype": "GST Settings"}
	if erp_company:
		filters["company"] = erp_company
	for row in frappe.get_all("GST Account", filters=filters, fields=["account_type", *GST_ACCOUNT_HEADS]):
		side = GST_ACCOUNT_SIDE.get(row.account_type)
		if not side:
			continue
		reverse_charge = row.account_type in REVERSE_CHARGE_ACCOUNT_TYPES
		for field, head in GST_ACCOUNT_HEADS.items():
			account = row.get(field)
			if not account:
				continue
			by_rate: dict[float, list[str]] = {}
			for ledger in ledgers:
				name = ledger.ledger_name or ""
				if (
					(ledger.gst_duty_head or "") == head
					and side in name.casefold()
					and bool(REVERSE_CHARGE_NAME.search(name)) == reverse_charge
				):
					by_rate.setdefault(flt(ledger.tax_rate, RATE_PRECISION), []).append(ledger.ledger_name)
			for rate, names in by_rate.items():
				key = make_unique_key(tally_company, account, f"{rate:g}")
				if frappe.db.exists(RATE_MAP_DOCTYPE, {"unique_key": key}):
					stats["kept"] += 1
					continue
				if len(names) != 1:
					stats["ambiguous"] += 1
					continue
				frappe.get_doc(
					{
						"doctype": RATE_MAP_DOCTYPE,
						"account": account,
						"gst_rate": rate,
						"tally_company": tally_company,
						"tally_ledger_name": names[0],
						"mapping_source": "Auto Matched",
					}
				).insert(ignore_permissions=True)
				stats["created"] += 1
	return stats


def tally_currency(erp_currency: str, tally_company: str) -> str:
	"""
	Tally's name for an ERPNext currency. Tally names a currency by its symbol ("$", "€",
	"₹"; a client's Tally and POC), the same symbol ERPNext keeps on the Currency. A Tally currency
	whose formal name is the ISO code ("INR") is matched too. ERPNext's Currency Name is the code
	("USD"), not "US Dollar". Read from the Tally Currency mirror (Discover Ledgers); refused unless
	exactly one matches.
	"""

	def norm(value):
		return " ".join((value or "").split()).casefold()

	currency = (
		frappe.get_cached_value("Currency", erp_currency, ["currency_name", "symbol"], as_dict=True) or {}
	)
	symbol = (currency.get("symbol") or "").strip()
	rows = frappe.get_all(
		"Tally Currency",
		filters={"tally_company": tally_company, "is_present": 1},
		fields=["currency_name", "expanded_symbol", "mailing_name"],
	)
	codes = {norm(erp_currency), norm(currency.get("currency_name"))} - {""}
	hits = {r.currency_name for r in rows if symbol and r.currency_name == symbol}
	hits |= {
		r.currency_name for r in rows if norm(r.expanded_symbol) in codes or norm(r.mailing_name) in codes
	}
	if len(hits) == 1:
		return hits.pop()
	if not hits:
		raise MappingError(
			_(
				"Currency {0} is not among Tally company {1}'s currencies. Create it in Tally with the symbol '{2}', then run Discover Ledgers in Tally Settings."
			).format(erp_currency, tally_company, symbol or erp_currency)
		)
	raise MappingError(
		_("Currency {0} matches several Tally currencies: {1}.").format(erp_currency, sorted(hits))
	)


def tally_base_currency(erp_company: str, tally_company: str) -> str:
	"""
	Tally's name for the company's own currency, which a foreign currency amount is converted into
	("100.00 $ @ ₹ 90/ $ = ₹ 9000.00"). Found like any other currency; when Tally's currencies do not
	settle it, ERPNext's symbol for that currency, else "₹" (what every voucher carried before).
	"""
	from tally_connector.tally_connector.voucher_model import BASE_CURRENCY

	currency = frappe.get_cached_value("Company", erp_company, "default_currency") or ""
	try:
		return tally_currency(currency, tally_company)
	except MappingError:
		return (frappe.get_cached_value("Currency", currency, "symbol") or "").strip() or BASE_CURRENCY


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
		aliases = tuple(line.strip() for line in (row.aliases or "").split("\n") if line.strip())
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
	pairs = [(erp, match_erp_record(erp, ledgers)) for erp in iter_erp_records(erp_company or None)]
	for erp, decision in _settle_shared_ledgers(pairs, company):
		stats["total"] += 1
		try:
			apply_decision(erp, decision, company)
		except frappe.ValidationError as exc:
			# One record that cannot be saved must not abort (and roll back) the whole run.
			stats["skipped"] += 1
			frappe.log_error(
				title="Tally Auto-Match skipped a record", message=f"{erp.doctype} {erp.name}: {exc}"
			)
			continue
		key = decision.status.lower()
		if key in stats:
			stats[key] += 1
		else:
			stats["skipped"] += 1
	stats["rate_ledgers"] = suggest_rate_maps(company, erp_company)
	stats["godowns"] = suggest_godown_maps(company, erp_company)
	return stats


def _godown_key(name: str) -> str:
	return " ".join((name or "").casefold().split())


def suggest_godown_maps(tally_company: str, erp_company: str = "") -> dict:
	"""
	Auto-Match for godowns: a Warehouse whose name, without ERPNext's " - <company abbr>" suffix, is
	the name of exactly one Tally godown (case and spacing ignored). Existing rows, typed by hand or not, are
	kept. ``unmatched`` names the leaf warehouses left without a row: once a company has any Godown Map row,
	a voucher from an unmapped warehouse is refused (resolve_godown), so they are reported, not hidden.
	"""
	stats = {"created": 0, "kept": 0, "ambiguous": 0, "unmatched": []}
	godowns: dict[str, list[str]] = {}
	for name in frappe.get_all(
		"Tally Godown", filters={"tally_company": tally_company, "is_present": 1}, pluck="godown_name"
	):
		godowns.setdefault(_godown_key(name), []).append(name)
	if not godowns:
		return stats
	filters = {"is_group": 0, "disabled": 0}
	if erp_company:
		filters["company"] = erp_company
	abbrs = dict(frappe.get_all("Company", fields=["name", "abbr"], as_list=True))
	for wh in frappe.get_all(
		"Warehouse", filters=filters, fields=["name", "warehouse_name", "company"], order_by="name"
	):
		if frappe.db.exists("Tally Godown Map", {"tally_company": tally_company, "warehouse": wh.name}):
			stats["kept"] += 1
			continue
		suffix = f" - {abbrs.get(wh.company) or ''}"
		bare = (
			wh.name[: -len(suffix)]
			if abbrs.get(wh.company) and wh.name.endswith(suffix)
			else (wh.warehouse_name or wh.name)
		)
		names = godowns.get(_godown_key(bare), [])
		if len(names) > 1:
			stats["ambiguous"] += 1
			stats["unmatched"].append(wh.name)
			continue
		if not names:
			stats["unmatched"].append(wh.name)
			continue
		frappe.get_doc(
			{
				"doctype": "Tally Godown Map",
				"warehouse": wh.name,
				"tally_company": tally_company,
				"tally_godown_name": names[0],
			}
		).insert(ignore_permissions=True)
		stats["created"] += 1
	return stats


def _settle_shared_ledgers(
	pairs: list[tuple[ErpRecord, MatchDecision]], tally_company: str
) -> list[tuple[ErpRecord, MatchDecision]]:
	"""
	A Customer or Supplier maps one-to-one to a Tally ledger (inbound payments find the party from it).
	Two parties often share a GSTIN (branches, an old and a new name), so both match the same ledger.

	Never pick a winner by guessing. Who keeps the ledger:
	  1. a party already mapped to it by hand or CSV (that row is protected), else
	  2. the one party whose own name is the ledger's name (after normalising), else
	  3. nobody: all of them become Ambiguous, naming each other.
	The others become Ambiguous with a note saying who holds it or who also matched.
	"""
	protected = {
		(row.tally_ledger_name or "").casefold(): (row.erp_doctype, row.erp_name)
		for row in frappe.get_all(
			"Tally Ledger Map",
			filters={
				"tally_company": tally_company,
				"status": MAPPED,
				"erp_doctype": ["in", ["Customer", "Supplier"]],
				"mapping_source": ["in", sorted(PROTECTED_SOURCES)],
			},
			fields=["erp_doctype", "erp_name", "tally_ledger_name"],
		)
	}

	claimants: dict[str, list[int]] = {}
	for index, (erp, decision) in enumerate(pairs):
		if decision.status == MAPPED and erp.doctype in ("Customer", "Supplier"):
			claimants.setdefault(decision.tally_ledger_name.casefold(), []).append(index)

	settled = list(pairs)
	for key, indexes in claimants.items():
		holder = protected.get(key)
		if len(indexes) == 1 and (
			not holder or holder == (pairs[indexes[0]][0].doctype, pairs[indexes[0]][0].name)
		):
			continue
		ledger = pairs[indexes[0]][1].tally_ledger_name
		if holder:
			winner = next((i for i in indexes if (pairs[i][0].doctype, pairs[i][0].name) == holder), None)
		else:
			by_name = [
				i
				for i in indexes
				if normalize_name(pairs[i][0].display_name) == normalize_name(ledger)
				or normalize_name(pairs[i][0].name) == normalize_name(ledger)
			]
			winner = by_name[0] if len(by_name) == 1 else None
		for i in indexes:
			if i == winner:
				continue
			others = [f"{pairs[j][0].doctype} {pairs[j][0].name}" for j in indexes if j != i]
			if holder and not winner:
				others = [f"{holder[0]} {holder[1]}"]
			why = (
				f"Tally ledger '{ledger}' is already taken by {', '.join(others)}."
				if winner is not None or holder
				else f"Tally ledger '{ledger}' also matched {', '.join(others)}, and none of them has that exact name."
			)
			settled[i] = (
				pairs[i][0],
				MatchDecision(
					status=AMBIGUOUS,
					candidates=(ledger,),
					reason=why
					+ " Set this record's Tally Ledger Name to its own ledger, or leave it unmapped.",
				),
			)
	return settled
